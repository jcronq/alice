"""The bridge that gives other harnesses Alice's tools and her permission gate."""

from __future__ import annotations

import asyncio
import pathlib

import httpx
import pytest
from claude_agent_sdk import HookMatcher, create_sdk_mcp_server, tool

from alice_speaking.signal_group import GroupTurnACL
from core.events import CapturingEmitter
from core.kernel import KernelSpec
from kernels import harness_tools
from kernels.pi import kernel as pi_kernel
from kernels.pi.kernel import PiKernel
from kernels.tool_bridge import ToolBridge, claude_tool_call, run_pre_tool_hooks

from tests.pi_fake_openai import FakeOpenAI, install, real_pi

needs_pi = pytest.mark.skipif(real_pi() is None, reason="needs pi 1.x")
BUILTINS = ["Bash", "Read", "Write", "Edit", "Glob", "Grep", "WebFetch"]


def _alice(calls: list) -> dict:
    @tool("append_note", "Save a note.", {"text": str})
    async def append_note(args):
        calls.append(("append_note", args))
        return {"content": [{"type": "text", "text": "saved"}]}

    @tool("send_message", "Send.", {"recipient": str, "message": str})
    async def send_message(args):
        calls.append(("send_message", args))
        return {"content": [{"type": "text", "text": "sent"}]}

    @tool("broken", "Fails.", {})
    async def broken(args):
        return {"content": [{"type": "text", "text": "no such recipient"}], "is_error": True}

    return {
        "alice": create_sdk_mcp_server(
            name="alice", version="1", tools=[append_note, send_message, broken]
        )
    }


ALICE_TOOLS = [f"mcp__alice__{n}" for n in ("append_note", "send_message", "broken")]


def _hooks(fn) -> dict:
    return {"PreToolUse": [HookMatcher(matcher=None, hooks=[fn])]}


def _deny(reason: str) -> dict:
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }


def _group_hook(acl: GroupTurnACL):
    """The group part of the speaking daemon's PreToolUse hook."""

    async def hook(data, _id, _ctx):
        if acl.tool_allowed(data["tool_name"], data["tool_input"]):
            return {}
        return _deny(acl.deny_reason(data["tool_name"]))

    return hook


# -- the gate ---------------------------------------------------------------


def test_native_names_reach_hooks_as_claude_names() -> None:
    assert claude_tool_call("bash", {"command": "ls"}) == ("Bash", {"command": "ls"})
    assert claude_tool_call("read", {"path": "/a"}) == (
        "Read", {"path": "/a", "file_path": "/a"},
    )
    assert claude_tool_call("mcp__harness__ReadPdf", {"path": "/a"})[0] == "Read"
    # ``path`` is what these tools act on; a second name can't hide it.
    both = {"path": "/secret", "file_path": "/posted"}
    for name in ("read", "write", "edit", "mcp__harness__ReadPdf"):
        assert claude_tool_call(name, both)[1]["file_path"] == "/secret"
        assert claude_tool_call(name, {"file_path": "/posted"})[1]["file_path"] is None
    assert claude_tool_call("mcp__x__y", None) == ("mcp__x__y", {})


@pytest.mark.asyncio
async def test_hook_outcomes() -> None:
    async def boom(*_a):
        raise RuntimeError("x")

    async def ask(*_a):
        return {"hookSpecificOutput": {"permissionDecision": "ask"}}

    async def fine(*_a):
        return {}

    assert await run_pre_tool_hooks(_hooks(fine), "Bash", {}) is None
    assert await run_pre_tool_hooks(None, "Bash", {}) is None
    assert "failed" in await run_pre_tool_hooks(_hooks(boom), "Bash", {})
    assert await run_pre_tool_hooks(_hooks(ask), "Bash", {})
    only_write = {"PreToolUse": [HookMatcher(matcher="Write|Edit", hooks=[boom])]}
    assert await run_pre_tool_hooks(only_write, "Bash", {}) is None
    assert await run_pre_tool_hooks(only_write, "Edit", {})


@pytest.mark.asyncio
async def test_bridge_needs_the_token_and_binds_loopback() -> None:
    async with ToolBridge(_alice([]), allowed_tools=ALICE_TOOLS) as b:
        assert b.url.startswith("http://127.0.0.1:")
        async with httpx.AsyncClient(base_url=b.url) as c:
            for path in ("/hello", "/ready", "/gate", "/mcp/alice"):
                assert (await c.post(path, json={})).status_code == 401
                bad = {"authorization": "Bearer nope"}
                assert (await c.post(path, json={}, headers=bad)).status_code == 401
        assert b.gate_ready is False


@pytest.mark.asyncio
async def test_any_mcp_client_can_use_it() -> None:
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client

    calls: list = []
    async with ToolBridge(_alice(calls), allowed_tools=ALICE_TOOLS[:1]) as b:
        headers = {"authorization": f"Bearer {b.token}"}
        async with streamablehttp_client(f"{b.url}/mcp/alice", headers=headers) as (r, w, _):
            async with ClientSession(r, w) as session:
                await session.initialize()
                listed = (await session.list_tools()).tools
                assert [t.name for t in listed] == ["append_note"]  # only what's allowed
                assert (await session.call_tool("append_note", {"text": "hi"})).isError is False
                assert (await session.call_tool("send_message", {})).isError is True
    assert calls == [("append_note", {"text": "hi"})]


@pytest.mark.asyncio
async def test_slow_tool_times_out() -> None:
    @tool("slow", "x", {})
    async def slow(_args):
        await asyncio.sleep(60)

    servers = {"alice": create_sdk_mcp_server(name="alice", version="1", tools=[slow])}
    async with ToolBridge(servers, tool_timeouts={"mcp__alice__slow": 0.05}) as b:
        result = await b._call("alice", "slow", {})
    assert result["isError"] and "timed out" in result["content"][0]["text"]


# -- the stand-ins ----------------------------------------------------------


def test_who_gets_which_stand_in() -> None:
    async def hook(*_a):
        return {}

    def names(allowed, hooks=None):
        got = harness_tools.harness_server(allowed, hooks=hooks)
        return {n.rsplit("__", 1)[-1] for n in got.names} if got else set()

    assert names([]) == set()
    assert names(["Bash"]) == set()
    assert names(["Read"]) == {"ReadPdf"}
    # A worker (no hook) can't start workers of its own.
    assert names(BUILTINS) == {"WebFetch", "WebSearch", "ReadPdf"}
    assert names(BUILTINS, _hooks(hook)) == {
        "WebFetch", "WebSearch", "ReadPdf", "Agent", "BackgroundBash",
    }


def test_html_and_search_parsing() -> None:
    page = "<html><head><title>x</title></head><body><h1>Hi</h1><script>bad()</script><p>a &amp; b</p></body></html>"
    assert harness_tools.html_to_text(page) == "Hi\n\na & b"
    results = harness_tools.parse_search_results(
        "<a rel=\"nofollow\" href=\"//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.org%2Fa&amp;rut=1\" "
        "class='result-link'>An <b>example</b></a><td class='result-snippet'>Some <b>text</b></td>"
    )
    assert results == [
        {"title": "An example", "url": "https://example.org/a", "snippet": "Some text"}
    ]


@pytest.mark.asyncio
async def test_fetch_refuses_other_schemes() -> None:
    assert (await harness_tools._fetch({"url": "file:///etc/passwd"}))["isError"]


# -- the real pi ------------------------------------------------------------


async def _run(tmp_path: pathlib.Path, prompt: str = "go", **spec):
    cap = CapturingEmitter()
    spec.setdefault("allowed_tools", BUILTINS + ALICE_TOOLS)
    result = await PiKernel(cap).run(
        prompt, KernelSpec(model="fake/m", cwd=tmp_path, max_seconds=60, **spec)
    )
    return result, cap


@needs_pi
@pytest.mark.asyncio
async def test_real_pi_uses_alices_tools(tmp_path, monkeypatch) -> None:
    calls: list = []
    script = [
        {"tools": [("mcp__alice__append_note", {"text": "likes tea"})]},
        {"tools": [("mcp__alice__broken", {})]},
        {"text": "Noted."},
    ]
    with FakeOpenAI(script) as api:
        install(monkeypatch, tmp_path, api.url)
        result, _ = await _run(tmp_path, mcp_servers=_alice(calls))
        assert result.text == "Noted." and not result.is_error
        assert calls == [("append_note", {"text": "likes tea"})]
        names = api.tool_names()
        assert set(ALICE_TOOLS) <= names
        assert {"bash", "read", "write", "edit", "grep", "find"} <= names
        assert not {"codemode", "tool_search", "mcp__harness__Agent"} & names
        # A tool that failed says so to the model.
        assert "no such recipient" in api.tool_results()[-1]


@needs_pi
@pytest.mark.asyncio
async def test_real_pi_group_member_gets_conversation_only(tmp_path, monkeypatch) -> None:
    """Same rules as on Claude: a member who isn't the owner can cause a
    reply and look at the picture they posted. Nothing else runs."""
    calls: list = []
    posted = tmp_path / "posted.txt"
    posted.write_text("posted file")
    secret = tmp_path / "secret.txt"
    secret.write_text("top secret")
    acl = GroupTurnACL(
        group_id="g", actionable=False, sender_name="Sam",
        readable_paths=frozenset({str(posted)}),
    )
    marker = tmp_path / "ran"
    attempts = [
        ("bash", {"command": f"touch {marker}"}),
        ("write", {"path": str(marker), "content": "x"}),
        ("edit", {"path": str(secret), "edits": [{"oldText": "top", "newText": "x"}]}),
        ("read", {"path": str(secret)}),
        ("read", {"path": f"{posted}/../secret.txt"}),
        ("read", {"path": str(secret), "file_path": str(posted)}),
        ("mcp__harness__ReadPdf", {"path": str(secret), "file_path": str(posted)}),
        ("grep", {"pattern": "secret", "path": str(tmp_path)}),
        ("find", {"pattern": "*", "path": str(tmp_path)}),
        ("mcp__harness__ReadPdf", {"path": str(secret)}),
        ("mcp__harness__WebFetch", {"url": "http://127.0.0.1:9/"}),
        ("mcp__harness__WebSearch", {"query": "x"}),
        ("mcp__harness__Agent", {"description": "d", "prompt": "p"}),
        ("mcp__harness__BackgroundBash", {"command": f"touch {marker}", "description": "d"}),
        ("mcp__alice__append_note", {"text": "x"}),
    ]
    script = [
        {"tools": attempts},
        {"tools": [("read", {"path": str(posted)}),
                   ("mcp__alice__send_message", {"recipient": "self", "message": "hi"})]},
        {"text": "done"},
    ]
    with FakeOpenAI(script) as api:
        install(monkeypatch, tmp_path, api.url)
        await _run(tmp_path, mcp_servers=_alice(calls), hooks=_hooks(_group_hook(acl)))
        refused = api.tool_results(1)
        assert len(refused) == len(attempts)
        assert all("Blocked: this is a group-chat turn" in r for r in refused), refused
        assert "posted file" in api.tool_results(2)[-2]
    assert not marker.exists()
    assert secret.read_text() == "top secret"
    assert calls == [("send_message", {"recipient": "self", "message": "hi"})]


@needs_pi
@pytest.mark.asyncio
async def test_real_pi_blocks_when_the_check_breaks(tmp_path, monkeypatch) -> None:
    async def boom(*_a):
        raise RuntimeError("x")

    marker = tmp_path / "ran"
    script = [{"tools": [("bash", {"command": f"touch {marker}"})]}, {"text": "ok"}]
    with FakeOpenAI(script) as api:
        install(monkeypatch, tmp_path, api.url)
        await _run(tmp_path, hooks=_hooks(boom))
        assert "Blocked" in api.tool_results()[-1]
    assert not marker.exists()


@needs_pi
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "break_it",
    [
        lambda js: "export default (((",
        lambda js: "export default function () {}",
        lambda js: js.replace("for (const server of", 'throw new Error("x");\n\tfor (const server of'),
        lambda js: js.replace("const verdict =", "process.exit(1);\n\t\t\tconst verdict ="),
        lambda js: js.replace('await post("/ready", {});', ""),
    ],
    ids=["unparsable", "does nothing", "fails halfway", "dies when asked", "not ready"],
)
async def test_real_pi_stops_when_the_gate_is_broken(tmp_path, monkeypatch, break_it) -> None:
    source = pathlib.Path(pi_kernel._alice_bridge_extension_path()).read_text()
    broken = tmp_path / "broken.js"
    broken.write_text(break_it(source))
    assert broken.read_text() != source
    monkeypatch.setattr(pi_kernel, "_alice_bridge_extension_path", lambda: str(broken))

    async def fine(*_a):
        return {}

    marker = tmp_path / "ran"
    script = [{"tools": [("bash", {"command": f"touch {marker}"})]}, {"text": "ok"}]
    with FakeOpenAI(script) as api:
        install(monkeypatch, tmp_path, api.url)
        with pytest.raises(RuntimeError):
            await _run(tmp_path, hooks=_hooks(fine))
    assert not marker.exists()


@needs_pi
@pytest.mark.asyncio
async def test_real_pi_is_stopped_if_it_does_not_ask(tmp_path, monkeypatch) -> None:
    """Should a later pi rename the event the gate hangs on."""
    source = pathlib.Path(pi_kernel._alice_bridge_extension_path()).read_text()
    deaf = tmp_path / "deaf.js"
    deaf.write_text(source.replace('pi.on("tool_call"', 'pi.on("renamed"'))
    monkeypatch.setattr(pi_kernel, "_alice_bridge_extension_path", lambda: str(deaf))

    async def fine(*_a):
        return {}

    script = [{"tools": [("bash", {"command": "true"})]}, {"text": "ok"}]
    with FakeOpenAI(script) as api:
        install(monkeypatch, tmp_path, api.url)
        with pytest.raises(pi_kernel.PiGateMissing):
            await _run(tmp_path, hooks=_hooks(fine))


@needs_pi
@pytest.mark.asyncio
async def test_real_pi_background_work_is_handed_over_once(tmp_path, monkeypatch) -> None:
    seen: list = []

    async def hook(data, _id, _ctx):
        name, args = data["tool_name"], data["tool_input"]
        if name == "Agent" or (name == "Bash" and args.get("run_in_background")):
            seen.append((name, args.get("prompt") or args.get("command")))
            return _deny("started as bg-1")
        return {}

    script = [
        {"tools": [
            ("mcp__harness__Agent", {"description": "Research x", "prompt": "research x"}),
            ("mcp__harness__BackgroundBash", {"command": "sleep 90", "description": "Wait"}),
        ]},
        {"text": "On it."},
    ]
    with FakeOpenAI(script) as api:
        install(monkeypatch, tmp_path, api.url)
        await _run(tmp_path, hooks=_hooks(hook))
        assert api.tool_results() == ["started as bg-1"] * 2
    assert sorted(seen) == [("Agent", "research x"), ("Bash", "sleep 90")]


@needs_pi
@pytest.mark.asyncio
async def test_real_pi_commands_cannot_see_the_bridge_token(tmp_path, monkeypatch) -> None:
    script = [{"tools": [("bash", {"command": "env | grep -c ALICE_TOOL_BRIDGE || true"})]},
              {"text": "ok"}]
    with FakeOpenAI(script) as api:
        install(monkeypatch, tmp_path, api.url)
        await _run(tmp_path, mcp_servers=_alice([]))
        assert api.tool_results()[-1].strip() == "0"


@needs_pi
@pytest.mark.asyncio
async def test_real_pi_streams_and_names_tools(tmp_path, monkeypatch) -> None:
    from core.kernel import NullHandler

    seen: list = []

    class Watch(NullHandler):
        async def on_stream_delta(self, delta):
            seen.append((delta.kind, delta.name, delta.delta))

    script = [
        {"tools": [("mcp__alice__send_message", {"recipient": "self", "message": "hello"})]},
        {"text": "done"},
    ]
    with FakeOpenAI(script) as api:
        install(monkeypatch, tmp_path, api.url)
        await PiKernel(CapturingEmitter()).run(
            "hi",
            KernelSpec(
                model="fake/m", cwd=tmp_path, max_seconds=60, stream_partial=True,
                allowed_tools=ALICE_TOOLS, mcp_servers=_alice([]),
            ),
            handlers=[Watch()],
        )
    assert ("tool_start", "mcp__alice__send_message") in [s[:2] for s in seen]
    assert ("text", "done") in [(s[0], s[2]) for s in seen]


@needs_pi
@pytest.mark.asyncio
async def test_real_pi_shows_pictures_and_pdfs(tmp_path, monkeypatch) -> None:
    import base64
    import shutil

    if shutil.which("pdftotext") is None:
        pytest.skip("needs poppler")
    png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
    )
    (tmp_path / "a.png").write_bytes(png)
    stream = b"BT /F1 24 Tf 20 100 Td (Boiler manual) Tj ET"
    objs = [
        b"<</Type/Catalog/Pages 2 0 R>>", b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
        b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 300 200]/Contents 4 0 R"
        b"/Resources<</Font<</F1 5 0 R>>>>>>",
        b"<</Length %d>>stream\n%s\nendstream" % (len(stream), stream),
        b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>",
    ]
    pdf, offsets = b"%PDF-1.4\n", []
    for i, obj in enumerate(objs, 1):
        offsets.append(len(pdf))
        pdf += b"%d 0 obj%s endobj\n" % (i, obj)
    xref = len(pdf)
    pdf += b"xref\n0 6\n0000000000 65535 f \n" + b"".join(b"%010d 00000 n \n" % o for o in offsets)
    pdf += b"trailer<</Size 6/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF" % xref
    (tmp_path / "m.pdf").write_bytes(pdf)
    script = [
        {"tools": [("read", {"path": "a.png"}),
                   ("mcp__harness__ReadPdf", {"path": "m.pdf"}),
                   ("mcp__harness__ReadPdf", {"path": "m.pdf", "as_images": True})]},
        {"text": "ok"},
    ]
    with FakeOpenAI(script) as api:
        install(monkeypatch, tmp_path, api.url)
        await _run(tmp_path)
        assert "Boiler manual" in str(api.tool_results())
        assert str(api.requests[-1]["messages"]).count("data:image/") == 2
