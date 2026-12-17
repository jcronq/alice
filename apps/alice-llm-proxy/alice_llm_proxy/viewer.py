"""HTML for Jason's request viewer. Everything is html-escaped; pages are
served only behind the viewer login (see app.py)."""

from __future__ import annotations

import html
import json
import time
from datetime import datetime
from typing import Any

try:
    from zoneinfo import ZoneInfo

    _ET: Any = ZoneInfo("America/New_York")
except Exception:  # pragma: no cover
    _ET = None

CSS = """
:root{color-scheme:light dark;--fg:#1d1d1f;--bg:#fafafa;--card:#fff;--mut:#6b7280;--bd:#e5e7eb;--acc:#2563eb}
@media (prefers-color-scheme:dark){:root{--fg:#e5e7eb;--bg:#0f1115;--card:#171a21;--mut:#9ca3af;--bd:#2a2f3a;--acc:#60a5fa}}
*{box-sizing:border-box}body{margin:0;font:14px/1.45 system-ui,-apple-system,Segoe UI,sans-serif;color:var(--fg);background:var(--bg)}
main{max-width:1100px;margin:0 auto;padding:16px}h1{font-size:18px;margin:4px 0 12px}h2{font-size:15px;margin:18px 0 8px}
a{color:var(--acc)}.card{background:var(--card);border:1px solid var(--bd);border-radius:8px;padding:12px;margin-bottom:12px}
table{border-collapse:collapse;width:100%}td,th{padding:4px 8px;border-bottom:1px solid var(--bd);text-align:left;vertical-align:top}
th{color:var(--mut);font-weight:500;white-space:nowrap}.kv th{width:170px}
.msg{border-left:3px solid var(--bd);padding:6px 10px;margin:8px 0}.role{font-size:12px;color:var(--mut);text-transform:uppercase;letter-spacing:.04em}
pre{white-space:pre-wrap;word-break:break-word;margin:4px 0 0;font:12.5px/1.45 ui-monospace,SFMono-Regular,Menlo,monospace}
.mut{color:var(--mut)}.pill{display:inline-block;padding:1px 8px;border-radius:999px;border:1px solid var(--bd);font-size:12px}
.ok{color:#16a34a}.err{color:#dc2626}.scroll{overflow-x:auto}
form.login{max-width:320px;margin:60px auto}form.login input{width:100%;padding:8px;margin:4px 0 10px;border:1px solid var(--bd);border-radius:6px;background:var(--card);color:var(--fg)}
button{padding:8px 14px;border-radius:6px;border:1px solid var(--bd);background:var(--acc);color:#fff;cursor:pointer}
details>summary{cursor:pointer;color:var(--mut)}
.kv td{overflow-wrap:anywhere}
@media (max-width:600px){main{padding:10px}.kv th{width:92px;white-space:normal}td,th{padding:4px}.kv{table-layout:fixed}}
"""


def _page(title: str, body: str, refresh: int | None = None) -> str:
    meta = f'<meta http-equiv="refresh" content="{refresh}">' if refresh else ""
    return (
        "<!doctype html><html><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        "<meta name='robots' content='noindex'>"
        f"{meta}<title>{html.escape(title)}</title><style>{CSS}</style></head>"
        f"<body><main>{body}</main></body></html>"
    )


def fmt_ts(ts: float | None) -> str:
    if not ts:
        return "—"
    dt = datetime.fromtimestamp(ts, tz=_ET) if _ET else datetime.fromtimestamp(ts)
    return dt.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3] + (" ET" if _ET else "")


def _e(v: Any) -> str:
    return html.escape("—" if v is None else str(v))


def login_page(next_url: str, bad: bool, configured: bool) -> str:
    note = ""
    if bad:
        note = "<p class='err'>Wrong username or password.</p>"
    if not configured:
        note = (
            "<p class='err'>Viewer auth not initialised (run scripts/init_auth.py).</p>"
        )
    body = (
        "<form class='login' method='post' action='/login'>"
        "<h1>alice-llm-proxy</h1>"
        f"{note}<input type='hidden' name='next' value='{html.escape(next_url)}'>"
        "<label>Username<input name='username' autocomplete='username' value='jason'></label>"
        "<label>Password<input name='password' type='password' autocomplete='current-password' autofocus></label>"
        "<button type='submit'>Sign in</button></form>"
    )
    return _page("Sign in — alice-llm-proxy", body)


def not_found_page(rid: str) -> str:
    return _page(
        "Not found",
        f"<h1>Request {_e(rid)} not found</h1><p><a href='/requests'>All requests</a></p>",
    )


def _status_cls(status: Any) -> str:
    return (
        "ok"
        if status == "ok"
        else ("err" if status in ("error", "cancelled", "interrupted") else "")
    )


def _meta_table(m: dict[str, Any]) -> str:
    ttft = m.get("ttft_s")
    dur = m.get("duration_s")
    rows = [
        ("Request ID", f"<code>{_e(m.get('request_id'))}</code>"),
        (
            "Status",
            f"<span class='{_status_cls(m.get('status'))}'>{_e(m.get('status'))}</span> · phase {_e(m.get('phase'))} · HTTP {_e(m.get('http_status'))}",
        ),
        (
            "Client",
            f"{_e(m.get('client_name'))} <span class='mut'>({_e(m.get('client_ip'))})</span>",
        ),
        ("Model / alias", _e(m.get("alias"))),
        (
            "Backend",
            f"{_e(m.get('backend'))} :{_e(m.get('backend_port'))} · slot {_e(m.get('slot'))} · affinity {_e(m.get('affinity'))}",
        ),
        (
            "Endpoint",
            f"{_e(m.get('endpoint'))} · {'stream' if m.get('stream') else 'non-stream'}",
        ),
        ("Start", _e(fmt_ts(m.get("start_ts")))),
        (
            "First token",
            f"{_e(fmt_ts(m.get('first_token_ts')))} <span class='mut'>(TTFT {_e(ttft)} s)</span>",
        ),
        (
            "End",
            f"{_e(fmt_ts(m.get('end_ts')))} <span class='mut'>(total {_e(dur)} s)</span>",
        ),
        (
            "Tokens",
            f"prompt {_e(m.get('prompt_tokens'))} · cached {_e(m.get('cached_tokens'))} · completion {_e(m.get('completion_tokens'))}",
        ),
        (
            "Bytes",
            f"request {_e(m.get('request_bytes'))} · response {_e(m.get('response_bytes'))}",
        ),
    ]
    if m.get("error"):
        rows.append(("Error", f"<span class='err'>{_e(m.get('error'))}</span>"))
    return (
        "<table class='kv'>"
        + "".join(f"<tr><th>{k}</th><td>{v}</td></tr>" for k, v in rows)
        + "</table>"
    )


def _content_text(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for p in content:
            if isinstance(p, dict) and p.get("type") == "text":
                parts.append(str(p.get("text", "")))
            elif isinstance(p, dict):
                t = p.get("type", "part")
                parts.append(f"[{t}]")
            else:
                parts.append(str(p))
        return "\n".join(parts)
    return json.dumps(content, ensure_ascii=False, indent=2)


def _msg_block(role: str, text: str, extra: str = "") -> str:
    return f"<div class='msg'><div class='role'>{html.escape(role)}</div><pre>{html.escape(text)}</pre>{extra}</div>"


def render_request_body(raw: bytes | None) -> str:
    if raw is None:
        return "<p class='mut'>No request body stored (pruned or never captured).</p>"
    try:
        obj = json.loads(raw)
    except ValueError:
        return f"<pre>{html.escape(raw.decode('utf-8', 'replace'))}</pre>"
    out = []
    msgs = obj.get("messages") if isinstance(obj, dict) else None
    if isinstance(msgs, list):
        for m in msgs:
            if not isinstance(m, dict):
                continue
            extra = ""
            if m.get("tool_calls"):
                extra = f"<details><summary>tool_calls</summary><pre>{html.escape(json.dumps(m['tool_calls'], ensure_ascii=False, indent=2))}</pre></details>"
            role = str(m.get("role", "?")) + (
                f" · {m['name']}" if m.get("name") else ""
            )
            out.append(_msg_block(role, _content_text(m.get("content")), extra))
    elif isinstance(obj, dict) and "prompt" in obj:
        out.append(_msg_block("prompt", _content_text(obj.get("prompt"))))
    elif isinstance(obj, dict) and "input" in obj:
        out.append(_msg_block("input", _content_text(obj.get("input"))))
    params = (
        {
            k: v
            for k, v in obj.items()
            if k not in ("messages", "prompt", "input", "tools")
        }
        if isinstance(obj, dict)
        else {}
    )
    out.append(
        f"<details><summary>parameters</summary><pre>{html.escape(json.dumps(params, ensure_ascii=False, indent=2))}</pre></details>"
    )
    if isinstance(obj, dict) and obj.get("tools"):
        out.append(
            f"<details><summary>tools ({len(obj['tools'])})</summary><pre>{html.escape(json.dumps(obj['tools'], ensure_ascii=False, indent=2))}</pre></details>"
        )
    return "".join(out)


def assemble_stream(raw: bytes) -> dict[str, Any]:
    """Rebuild content / reasoning / tool calls from an SSE capture."""
    content, reasoning, tool_args = [], [], {}
    finish = None
    for line in raw.split(b"\n"):
        line = line.strip()
        if not line.startswith(b"data:"):
            continue
        p = line[5:].strip()
        if not p or p == b"[DONE]":
            continue
        try:
            obj = json.loads(p)
        except ValueError:
            continue
        choices = (obj.get("choices") or []) if isinstance(obj, dict) else []
        for ch in choices:
            if not isinstance(ch, dict):
                continue
            d = ch.get("delta") or {}
            if ch.get("text"):
                content.append(str(ch["text"]))
            if d.get("content"):
                content.append(str(d["content"]))
            if d.get("reasoning_content"):
                reasoning.append(str(d["reasoning_content"]))
            for tc in d.get("tool_calls") or []:
                idx = tc.get("index", 0)
                slot = tool_args.setdefault(idx, {"name": "", "arguments": ""})
                fn = tc.get("function") or {}
                slot["name"] += fn.get("name") or ""
                slot["arguments"] += fn.get("arguments") or ""
            finish = ch.get("finish_reason") or finish
    return {
        "content": "".join(content),
        "reasoning": "".join(reasoning),
        "tool_calls": [tool_args[k] for k in sorted(tool_args)],
        "finish_reason": finish,
    }


def render_response_body(raw: bytes | None, is_stream: bool, phase: str) -> str:
    if raw is None:
        if phase != "done":
            return "<p class='mut'>Still in flight — the response is stored when it completes. This page refreshes.</p>"
        return "<p class='mut'>No response body stored.</p>"
    if is_stream:
        a = assemble_stream(raw)
    else:
        try:
            obj = json.loads(raw)
        except ValueError:
            return f"<pre>{html.escape(raw.decode('utf-8', 'replace'))}</pre>"
        if isinstance(obj, dict) and "data" in obj and "choices" not in obj:
            return f"<p class='mut'>Non-chat response ({len(obj.get('data') or [])} items) — see raw.</p>"
        ch = ((obj.get("choices") or [{}]) if isinstance(obj, dict) else [{}])[0] or {}
        msg = ch.get("message") or {}
        a = {
            "content": _content_text(msg.get("content")) or str(ch.get("text") or ""),
            "reasoning": str(msg.get("reasoning_content") or ""),
            "tool_calls": [
                tc.get("function") or tc for tc in (msg.get("tool_calls") or [])
            ],
            "finish_reason": ch.get("finish_reason"),
        }
    out = []
    if a["reasoning"]:
        out.append(
            f"<details><summary>reasoning ({len(a['reasoning'])} chars)</summary><pre>{html.escape(a['reasoning'])}</pre></details>"
        )
    out.append(_msg_block("assistant", a["content"] or ""))
    for tc in a["tool_calls"]:
        out.append(
            _msg_block(
                f"tool call · {tc.get('name', '')}", str(tc.get("arguments", ""))
            )
        )
    out.append(f"<p class='mut'>finish_reason: {_e(a['finish_reason'])}</p>")
    return "".join(out)


def request_page(meta: dict[str, Any], bodies: dict[str, Any] | None) -> str:
    rid = meta["request_id"]
    b = bodies or {}
    phase = meta.get("phase") or "done"
    body = (
        f"<p><a href='/requests'>← all requests</a></p><h1>Request <code>{_e(rid)}</code></h1>"
        f"<div class='card scroll'>{_meta_table(meta)}</div>"
        f"<h2>Prompt <a class='pill' href='/requests/{_e(rid)}/raw/request'>raw</a></h2>"
        f"<div class='card'>{render_request_body(b.get('request_body'))}</div>"
        f"<h2>Response <a class='pill' href='/requests/{_e(rid)}/raw/response'>raw</a></h2>"
        f"<div class='card'>{render_response_body(b.get('response_body'), bool(b.get('response_is_stream')), phase)}</div>"
    )
    return _page(
        f"{rid[:8]} — alice-llm-proxy", body, refresh=3 if phase != "done" else None
    )


def list_page(rows: list[dict[str, Any]]) -> str:
    trs = []
    for r in rows:
        rid = r["request_id"]
        trs.append(
            "<tr>"
            f"<td><a href='/requests/{_e(rid)}'><code>{_e(rid[:8])}</code></a></td>"
            f"<td>{_e(fmt_ts(r.get('start_ts'))[11:19])}</td>"
            f"<td>{_e(r.get('client_name'))}</td><td>{_e(r.get('alias'))}</td>"
            f"<td>{_e(r.get('slot'))}</td><td>{_e(r.get('affinity'))}</td>"
            f"<td>{_e(r.get('prompt_tokens'))}</td><td>{_e(r.get('cached_tokens'))}</td><td>{_e(r.get('completion_tokens'))}</td>"
            f"<td>{_e(r.get('duration_s'))}</td><td class='{_status_cls(r.get('status'))}'>{_e(r.get('status'))}</td>"
            "</tr>"
        )
    body = (
        f"<h1>Requests <span class='mut'>({len(rows)} most recent, {time.strftime('%H:%M:%S')})</span></h1>"
        "<div class='card scroll'><table><tr><th>id</th><th>start</th><th>client</th><th>model</th><th>slot</th><th>affinity</th>"
        "<th>prompt</th><th>cached</th><th>compl</th><th>dur s</th><th>status</th></tr>"
        + "".join(trs)
        + "</table></div>"
    )
    return _page("Requests — alice-llm-proxy", body)
