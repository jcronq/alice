"""Generic OpenAI-compatible HTTP completion client.

A thin async HTTP wrapper around any OpenAI-schema chat-completions
endpoint. The wire format is OpenAI's ``/chat/completions``; the
backend behind it can be anything that speaks that schema — Qwen
served by vllm / llama.cpp, the OpenAI API itself, Groq, Together,
Anyscale, a self-hosted LiteLLM proxy, etc. Model is configured
per-instance via the ``model`` constructor argument, not baked into
the client.

Two public entry points:

* :meth:`LLMClient.complete` — send a single prompt, return the
  parsed JSON object the assistant emits. Used by call sites whose
  expected output schema is "the assistant returns a JSON object";
  the caller validates the inner shape.
* :meth:`LLMClient.classify` — cozylobe-specific helper that builds
  the urgency/intent classification prompt and parses the structured
  response into a :class:`QwenClassification`. The ``event`` arg is
  duck-typed (kind / entity_id / payload / received_at), not bound
  to any concrete class — the original ``CozyHemEvent`` annotation
  was dropped to keep ``core`` free of sibling-package imports. The
  proper fix is to lift ``classify`` out of the generic client into
  a cozylobe wrapper; tracked as follow-up to PR #437.

**Graceful degrade contract** (design's "lobe-goes-quiet-on-link-loss"
requirement): when the endpoint is unreachable, :meth:`classify` and
:meth:`complete` raise :class:`LLMUnreachable`. Callers catch it,
log once, and either skip reasoning entirely or fall back to
hardcoded rules. The client must never fabricate output when the
model is down. Do NOT retry inside this client — backoff happens in
the supervisor.

In-container the default endpoint is the LiteLLM proxy
(``LITELLM_BASE_URL=http://alice-litellm:4000/v1``), the single seam
for all local-model traffic — matches viewer.lobe_labeler + thinking's
stage_b/d call sites so backend moves never touch this code again.
Fallback is the direct aimax1 llama-server (swift-qwen4, 10.20.30.177:8033) for
dev outside the container.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from typing import Any, Optional

import httpx

__all__ = [
    "DEFAULT_ENDPOINT",
    "DEFAULT_MODEL",
    "LLMClient",
    "LLMUnreachable",
    "QwenClassification",
]


log = logging.getLogger(__name__)


# Default endpoint. In-container this is the LiteLLM proxy
# (LITELLM_BASE_URL=http://alice-litellm:4000/v1), the single seam for
# all local-model traffic. Fallback is the direct aimax1 llama-server
# (swift-qwen4, 10.20.30.177:8033) for dev outside the container. NOTE: the
# base includes ``/v1`` (the OpenAI convention these sites share);
# :meth:`_post_chat` appends only ``/chat/completions``.
DEFAULT_ENDPOINT = os.environ.get(
    "LITELLM_BASE_URL", "http://10.20.30.177:8033/v1"
)

# Virtual model name resolved by sandbox/litellm/config.yaml -> the
# aimax1 swift-qwen4 llama-server (:8033). The LAN llama.cpp server ignores the model field,
# so this also works against the direct fallback. The default value is
# qwen-specific because it names the actual local backend; the
# constant name itself is backend-neutral so non-cozylobe callers can
# inject their own model string.
#
# Uses ``LITELLM_NARRATOR_MODEL`` rather than the shared
# ``LITELLM_QWEN_MODEL`` so the cozylobe narrator/classifier can be
# repointed independently of the alice_thinking stage_b/d call sites
# (which still read ``LITELLM_QWEN_MODEL``). Prior to issue #420 both
# call sites shared a single knob, which meant repointing
# ``LITELLM_BASE_URL`` at an alternate LiteLLM proxy forced both onto
# the same backend or 404'd one of them.
DEFAULT_MODEL = os.environ.get("LITELLM_NARRATOR_MODEL", "")

# Bearer token for the LiteLLM proxy (its master key). Empty in dev/tests
# and against the direct LAN fallback (unauthenticated) — the
# Authorization header is only sent when this is non-empty.
DEFAULT_API_KEY = os.environ.get("LITELLM_MASTER_KEY", "")

# Log the resolved local-model config once at import so a 404 storm
# against an alternate LiteLLM proxy (e.g. a shared corporate proxy
# repointed via LITELLM_BASE_URL) is diagnosable without grepping each
# module. See issue #420.
log.info(
    "core.llm_client config: model=%s endpoint=%s",
    DEFAULT_MODEL,
    DEFAULT_ENDPOINT,
)

# Per the qwen-prompt design: low temperature for structured output,
# high enough for some flexibility in pattern recognition.
DEFAULT_TEMPERATURE = 0.4

# Per the wake-loop design: qwen 27b inference is ~2-5s; cap a single
# call at 30s so a hung endpoint surfaces as :class:`LLMUnreachable`
# rather than wedging the wake loop indefinitely.
DEFAULT_TIMEOUT_SECONDS = 30.0


class LLMUnreachable(RuntimeError):
    """Raised when the LLM endpoint is unreachable or errored.

    The wake loop catches this and skips the reasoning step for the
    event (or falls back to hardcoded rules for CRITICAL events). Do
    not retry inside this client — backoff happens in the supervisor.
    """


@dataclass(frozen=True)
class QwenClassification:
    """One classification of one CozyHem event.

    Shape mirrors the qwen-prompt design's output JSON object
    (urgency + intent + summary + reasoning). Multiple-action outputs
    from a batched call are flattened to one classification per event
    by the wake loop; richer batching ships in a follow-up.

    Name is a holdover from the qwen-only era of this client; the
    shape is generic over any OpenAI-compatible backend that follows
    the cozylobe prompt template. Rename to ``LLMClassification``
    when the classify-helper split lands (see PR #436 BLOCKED ON).

    Attributes:
        urgency: One of ``"CRITICAL" | "HIGH" | "MEDIUM" | "LOW"``.
            CRITICAL is reserved for the hardcoded fast-path and is
            never produced by the model itself.
        intent: One of ``"notify" | "act" | "log" | "investigate"``.
        summary: One-line human-readable summary.
        reasoning: Brief explanation (max 20 words per the prompt).
        raw: The unparsed JSON object the model returned. Escape hatch
            for inspection; structured handlers should rely on the
            typed fields above.
    """

    urgency: str
    intent: str
    summary: str
    reasoning: str
    raw: dict


class LLMClient:
    """Thin async HTTP wrapper around any OpenAI-compatible chat API.

    Endpoint, model, API key, temperature, and timeout are all
    configured per-instance. The wire format is OpenAI's
    ``/chat/completions``; the backend can be anything that speaks
    that schema.

    Inject ``http_client_factory`` in tests so we don't open real
    sockets. The factory returns an :class:`httpx.AsyncClient`-shaped
    async context manager.
    """

    def __init__(
        self,
        endpoint: str = DEFAULT_ENDPOINT,
        *,
        model: str = DEFAULT_MODEL,
        api_key: str = DEFAULT_API_KEY,
        temperature: float = DEFAULT_TEMPERATURE,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        max_tokens: int | None = None,
        http_client_factory=None,
    ) -> None:
        if not model:
            raise ValueError(
                "LLMClient model is not configured; set LITELLM_NARRATOR_MODEL "
                "or pass model explicitly"
            )
        self._endpoint = endpoint.rstrip("/")
        self._model = model
        self._api_key = api_key
        self._temperature = temperature
        self._timeout_seconds = timeout_seconds
        self._max_tokens = max_tokens
        self._http_client_factory = http_client_factory or (
            lambda: httpx.AsyncClient(timeout=timeout_seconds)
        )

    async def classify(
        self,
        event: Any,
        *,
        context: Optional[dict] = None,
    ) -> QwenClassification:
        """Send one event to the model and parse the structured response.

        Raises :class:`LLMUnreachable` on any network / HTTP / parse
        failure. The wake loop catches it; this method does NOT retry.
        """
        prompt = self._build_prompt(event, context or {})
        blob = await self._post_chat(prompt)
        return self._parse_response(blob)

    async def complete(self, prompt: str, *, system_prompt: str = "") -> dict:
        """Send a raw user prompt; return the assistant's parsed JSON
        object verbatim. Used by call sites whose output schema differs
        from the urgency/intent template (Phase 2 motion-cortex pipeline,
        future custom prompts).

        Raises :class:`LLMUnreachable` on network / HTTP failure OR
        when the assistant's content is not valid JSON. Does NOT enforce
        a top-level key shape — that's the caller's job.
        """
        blob = await self._post_chat(prompt, system_prompt=system_prompt)
        try:
            content = blob["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise LLMUnreachable(
                f"llm response missing choices[0].message.content: {exc}"
            ) from exc
        try:
            parsed = json.loads(content)
        except json.JSONDecodeError as exc:
            raise LLMUnreachable(
                f"llm returned non-JSON content: {exc}"
            ) from exc
        if not isinstance(parsed, dict):
            raise LLMUnreachable(
                f"llm content is not a JSON object: {type(parsed).__name__}"
            )
        return parsed

    async def complete_text(self, prompt: str, *, system_prompt: str = "") -> str:
        """Send a raw user prompt; return assistant text content.

        Use this for small utility calls whose output is deliberately
        plain text rather than JSON. It shares the same configured
        OpenAI-compatible endpoint/model/auth seam as :meth:`complete`.
        """
        blob = await self._post_chat(prompt, system_prompt=system_prompt)
        try:
            return str(blob["choices"][0]["message"]["content"] or "")
        except (KeyError, IndexError, TypeError) as exc:
            raise LLMUnreachable(
                f"llm response missing choices[0].message.content: {exc}"
            ) from exc

    async def _post_chat(self, prompt: str, *, system_prompt: str = "") -> dict:
        """Low-level POST against the OpenAI-compatible chat endpoint.

        Shared between :meth:`classify` and :meth:`complete` so the
        network wiring (auth header, thinking-off flag, exception
        funnel) only lives in one place. Returns the raw response JSON.
        """
        body = self._chat_body(prompt, system_prompt=system_prompt)
        headers = self._auth_headers()
        try:
            client_cm = self._http_client_factory()
            async with client_cm as client:
                response = await client.post(
                    f"{self._endpoint}/chat/completions",
                    json=body,
                    headers=headers,
                )
                response.raise_for_status()
                return response.json()
        except (httpx.HTTPError, json.JSONDecodeError, OSError) as exc:
            raise LLMUnreachable(
                f"llm endpoint {self._endpoint} unreachable or errored: {exc}"
            ) from exc

    def complete_text_sync(
        self,
        prompt: str,
        *,
        system_prompt: str = "",
        client: Any = None,
    ) -> str:
        """Synchronous text completion for sync workers.

        ``client`` may be an ``httpx.Client``-compatible test double. If
        omitted, a short-lived ``httpx.Client`` is constructed and closed.
        """
        blob = self._post_chat_sync(prompt, system_prompt=system_prompt, client=client)
        try:
            return str(blob["choices"][0]["message"]["content"] or "")
        except (KeyError, IndexError, TypeError) as exc:
            raise LLMUnreachable(
                f"llm response missing choices[0].message.content: {exc}"
            ) from exc

    def _post_chat_sync(
        self,
        prompt: str,
        *,
        system_prompt: str = "",
        client: Any = None,
    ) -> dict:
        body = self._chat_body(prompt, system_prompt=system_prompt)
        headers = self._auth_headers()
        owns_client = client is None
        try:
            client = client or httpx.Client(timeout=self._timeout_seconds)
            resp = client.post(
                f"{self._endpoint}/chat/completions",
                json=body,
                headers=headers,
            )
            if hasattr(resp, "raise_for_status"):
                resp.raise_for_status()
            elif getattr(resp, "status_code", 200) >= 400:
                raise LLMUnreachable(
                    f"llm endpoint {self._endpoint} returned "
                    f"{getattr(resp, 'status_code', '?')}: "
                    f"{getattr(resp, 'text', '')[:200]}"
                )
            return resp.json()
        except (httpx.HTTPError, json.JSONDecodeError, OSError) as exc:
            raise LLMUnreachable(
                f"llm endpoint {self._endpoint} unreachable or errored: {exc}"
            ) from exc
        finally:
            if owns_client and client is not None:
                client.close()

    def _chat_body(self, prompt: str, *, system_prompt: str = "") -> dict:
        messages = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": prompt})
        body = {
            "model": self._model,
            "messages": messages,
            "temperature": self._temperature,
            "stream": False,
            # The Qwen3.6 builds are reasoning models: with thinking on
            # they spend the token budget on ``reasoning_content`` and
            # return ``content=""`` — which would make :meth:`_parse_response`
            # see no JSON. Classification is a closed-form task, so turn
            # thinking off (same fix viewer.lobe_labeler uses). LiteLLM's
            # ``drop_params: true`` strips this safely if a backend ignores it.
            "chat_template_kwargs": {"enable_thinking": False},
        }
        if self._max_tokens is not None:
            body["max_tokens"] = self._max_tokens
        return body

    def _auth_headers(self) -> dict | None:
        return {"authorization": f"Bearer {self._api_key}"} if self._api_key else None

    def _build_prompt(self, event: Any, context: dict) -> str:
        """Render the qwen-prompt template from the design note.

        Walking-skeleton scope: single-event prompt rather than the
        full 30s batched window. The output schema is the same; the
        wake loop unpacks a one-element ``actions`` list to a single
        :class:`QwenClassification`.
        """
        event_summary = json.dumps(
            [
                {
                    "id": "event_0",
                    "type": event.kind,
                    "entity": event.entity_id,
                    "payload": event.payload,
                    "ts": event.received_at,
                }
            ],
            separators=(",", ":"),
        )
        context_json = json.dumps(context, separators=(",", ":"))
        return (
            "You are a home automation reasoning engine. Analyze the "
            "events below and return structured actions.\n\n"
            f"EVENTS (batched, ~30s window):\n{event_summary}\n\n"
            f"CONTEXT (from lobe scratch space):\n{context_json}\n\n"
            "RULES:\n"
            "1. CRITICAL events (doorbell, motion indoors at night, security) "
            "are handled by hardcoded rules upstream — do not classify them.\n"
            "2. You process HIGH, MEDIUM, and LOW events.\n"
            "3. Each action has one intent: notify, act, log, or investigate.\n"
            "4. NEVER propose \"act\" for high-impact actions (door locks, "
            "HVAC changes, anthem power).\n"
            "5. If unsure, prefer \"log\" — never escalate uncertain events.\n\n"
            "RETURN ONLY a JSON object with this structure:\n"
            "{\n"
            "  \"actions\": [\n"
            "    {\n"
            "      \"urgency\": \"HIGH\" | \"MEDIUM\" | \"LOW\",\n"
            "      \"intent\": \"notify\" | \"act\" | \"log\" | \"investigate\",\n"
            "      \"entity_ids\": [\"...\"],\n"
            "      \"summary\": \"one-line summary\",\n"
            "      \"reasoning\": \"max 20 words\"\n"
            "    }\n"
            "  ]\n"
            "}\n\n"
            "No preamble. No markdown. No explanation outside the JSON object."
        )

    def _parse_response(self, blob: dict) -> QwenClassification:
        """Pull the assistant content out of the OpenAI-style response
        envelope and parse the inner JSON object. Strict on shape —
        anything we don't recognize becomes ``LLMUnreachable`` so the
        supervisor degrades gracefully.
        """
        try:
            content = blob["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise LLMUnreachable(
                f"llm response missing choices[0].message.content: {exc}"
            ) from exc

        try:
            parsed = json.loads(content)
        except json.JSONDecodeError as exc:
            raise LLMUnreachable(
                f"llm returned non-JSON content: {exc}"
            ) from exc

        actions = parsed.get("actions") if isinstance(parsed, dict) else None
        if not actions or not isinstance(actions, list):
            raise LLMUnreachable(
                "llm response missing or empty 'actions' list"
            )

        first = actions[0]
        if not isinstance(first, dict):
            raise LLMUnreachable("llm action is not a dict")

        return QwenClassification(
            urgency=str(first.get("urgency", "LOW")),
            intent=str(first.get("intent", "log")),
            summary=str(first.get("summary", "")),
            reasoning=str(first.get("reasoning", "")),
            raw=parsed,
        )
