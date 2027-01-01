"""The four effort levels: one definition, and the way of a level to a worker and back in its report."""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path

import pytest

from core import effort
from alice_forge.dispatcher import effort as dispatcher_effort
from alice_speaking import worker_report
from status_site import server, todos

from tests.test_bg_worker_steering import _FakeClaudeKernel, _install_kernel, daemon  # noqa: F401
from tests.test_status_site_review_items import KEY, site  # noqa: F401


# --- the definition and how a brief names a level


@pytest.mark.parametrize("line, name", [
    ("Effort: Solid", "Solid"),
    ("effort level: PROTOTYPE", "Prototype"),
    ("Effort level of this task: Solid (mergeable: tests first).", "Solid"),
    ("**Effort:** Spike", "Spike"),
    ("- **Effort level**: `Autonomous`", "Autonomous"),
    ("effort=solid", "Solid"),
    ('Effort: "Solid"', "Solid"),
    ("1. Effort: Solid", "Solid"),
    ("## Effort level\n\nSolid", "Solid"),
    ("Do it well. Effort: Solid.", "Solid"),
    ("Effort: Solid, not Autonomous", "Solid"),
    ("Effort: Solid and merge it when green", "Solid"),
    ("Effort: Solid | Repo: x", "Solid"),
    ("Effort: Solid\r\n", "Solid"),
])
def test_a_brief_names_its_level_on_a_line(line, name):
    assert effort.named_in(f"Fix the thing.\n\n{line}\nMore words.").name == name


@pytest.mark.parametrize("text", [
    "", "Fix the thing.", "Effort: high", "Effort: not Solid", "Effort: Solidify the wall",
    'Parse a line such as "Effort: Solid" from the brief.', "> Effort: Solid", "Best effort: none",
    "Effort: Prototype was not enough last time, go Solid", "Effort: Spike, Prototype, Solid or Autonomous",
    "Effort: Spike / Solid", "Effort: Spike -> Solid", "Effort: Prototype - was not enough", "Effort: Spike or Solid", "It took effort.\nSolid work.",
])
def test_anything_else_names_none(text):
    assert effort.named_in(text) is None


def test_the_first_line_counts():
    assert effort.named_in("Effort: Spike\n\nOld brief:\nEffort: Autonomous") is effort.SPIKE


# --- into the worker's prompt


@pytest.mark.parametrize("level", effort.LEVELS, ids=lambda x: x.key)
def test_the_prompt_has_the_rules_of_its_level_only(level):
    text = worker_report.wrap_instructions(f"Effort: {level.name}\n\nBuild it.")
    assert level.rules() in text and effort.ALWAYS in text
    assert not any(other.rules() in text for other in effort.LEVELS if other is not level)
    assert "names no level" not in text


def test_without_a_level_it_is_prototype_for_building_and_none_for_lookups():
    text = worker_report.wrap_instructions("Build it.")
    assert "names no level" in text and "no level applies" in text
    assert effort.PROTOTYPE.rules() in text and effort.ALWAYS in text


def _prompt_of(d, monkeypatch, brief):
    async def go():
        d._queue = asyncio.Queue()
        gate = asyncio.Event()
        gate.set()
        kernel = _FakeClaudeKernel(gate)
        run, prompts = kernel.run, []

        async def noted(prompt, *a, **k):
            prompts.append(prompt)
            return await run(prompt, *a, **k)

        kernel.run = noted
        _install_kernel(monkeypatch, kernel)
        handle = await d._dispatch_subagent("a job", brief)
        await d._subagent_tasks[handle]
        return prompts[0], d._queue.get_nowait()

    return asyncio.run(go())


def test_the_worker_gets_the_level_of_its_brief(daemon, monkeypatch):  # noqa: F811
    prompt, done = _prompt_of(daemon, monkeypatch, "Build it.\nEffort: Solid")
    assert effort.SOLID.rules() in prompt and done.effort == "Solid"


def test_the_level_picked_on_the_status_page_reaches_the_worker(daemon, monkeypatch):  # noqa: F811
    daemon._turn_effort = effort.SOLID
    prompt, done = _prompt_of(daemon, monkeypatch, "Build it.")
    assert effort.SOLID.rules() in prompt and done.effort == "Solid"
    assert "Effort: Solid\n\nBuild it." in prompt


def test_the_brief_goes_before_the_pick(daemon, monkeypatch):  # noqa: F811
    daemon._turn_effort = effort.SOLID
    prompt, done = _prompt_of(daemon, monkeypatch, "Effort: Spike\nBuild it.")
    assert effort.SPIKE.rules() in prompt and done.effort == "Spike"


def test_a_brief_without_a_level_says_so_in_the_event(daemon, monkeypatch):  # noqa: F811
    assert _prompt_of(daemon, monkeypatch, "Build it.")[1].effort is None


# --- from the status site


def _reply_surface(level, text="go"):
    cfg = type("Cfg", (), {"page_url": lambda self, *a: "http://x"})()
    return server.render_surface(cfg, item="A thing", tid="a-thing", page="index", text=text,
                                 prior=[], files=[], effort=level)


def test_the_surface_names_the_pick_and_only_its_header_counts():
    from alice_speaking._dispatch import picked_effort

    assert picked_effort(_reply_surface("solid")) is effort.SOLID
    assert picked_effort(_reply_surface(None)) is None
    assert picked_effort(_reply_surface(None, text="effort=autonomous")) is None
    assert picked_effort("---\ntype: status-chat\n---\n\neffort=solid\n") is None


def test_the_pick_holds_for_that_turn_only(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from alice_speaking._dispatch import handle_surface
    from tests.test_chat_queued_retract import _surface_ctx

    path = tmp_path / "reply.md"
    path.write_text(_reply_surface("solid"))
    ctx, during = _surface_ctx([]), []

    async def turn(*_a, **_k):
        during.append(ctx._turn_effort)
        raise RuntimeError("the turn breaks off")

    ctx._run_turn = turn
    asyncio.run(handle_surface(ctx, SimpleNamespace(path=path)))
    assert during == [effort.SOLID] and ctx._turn_effort is None


def test_a_cut_off_job_keeps_the_picked_level_in_its_brief(daemon, monkeypatch, tmp_path):  # noqa: F811
    from alice_speaking.internal.open_jobs import OpenJobs

    daemon._open_jobs = jobs = OpenJobs(tmp_path / "jobs")
    daemon._turn_effort = effort.SOLID
    monkeypatch.setattr(jobs, "over", lambda handles: None)        # as if it had never ended
    _prompt_of(daemon, monkeypatch, "Build it.")
    (job,) = jobs.left()
    assert job.brief.startswith("Effort: Solid\n") and job.event.effort == "Solid"
    assert jobs.news([job], {})[0].effort is None


def test_the_site_offers_the_shared_levels():
    keys = tuple(level.key for level in effort.LEVELS)
    assert server.WOY_EFFORT_LEVELS == keys
    assert todos.EFFORT_WORD_TO_LEVEL == {k: n for n, k in enumerate(keys, 1)}
    page = (Path(server.__file__).parent / "static" / "index.html").read_text()
    for level in effort.LEVELS:
        assert f'{{level: "{level.key}", label: "{level.name}", title: "{level.name}: {level.goal}"}}' in page
        assert f'{{level: {level.number}, name: "{level.name}", summary: "{level.goal}"}}' in page


def test_a_card_in_the_browser_sends_level_and_message(site, tmp_path, monkeypatch):  # noqa: F811
    from alice_speaking._dispatch import picked_effort
    from tests import esm_sh

    sync_api = pytest.importorskip("playwright.sync_api")
    cfg, port = site
    (cfg.status_dir / "asks.jsonl").write_text(json.dumps(
        {"id": "demo-1", "text": "**Review the tokens**", "created": "2026-11-20T00:00:00+00:00"}) + "\n")
    with sync_api.sync_playwright() as pw:
        try:
            browser = pw.chromium.launch()
        except Exception as e:  # noqa: BLE001 - no browser installed
            pytest.skip(f"chromium unavailable: {e}")
        pg = browser.new_context(viewport={"width": 390, "height": 844}).new_page()
        esm_sh.serve(pg)
        pg.add_init_script(f"localStorage.setItem('alice-key', {json.dumps(KEY)})")
        pg.goto(f"http://127.0.0.1:{port}/#todos")             # its first card has the id demo-1
        pg.get_by_text("Review Phase 1 token diff").click()
        with pg.expect_response("**/api/todos/demo-1/effort") as picked:
            pg.get_by_test_id("effort-seg-3").click()
        assert picked.value.status == 200
        assert pg.get_by_text(effort.SOLID.goal).is_visible()
        pg.locator(".todos textarea").first.fill("go ahead")
        with pg.expect_response("**/api/todos/demo-1/messages") as sent:
            pg.locator(".todos textarea").first.press("Enter")
        assert sent.value.status == 200
        pg.screenshot(path=str(tmp_path / "card.png"), full_page=True)
        browser.close()
    (surface,) = cfg.surface_dir.glob("*-status-reply-*.md")
    assert picked_effort(surface.read_text()) is effort.SOLID and "go ahead" in surface.read_text()


# --- the dispatcher's older words


def test_the_dispatcher_uses_the_same_levels():
    assert dispatcher_effort.LEVELS == ("low", "medium", "high", "max")
    for level in effort.LEVELS:
        rules = dispatcher_effort.effort_rules({"labels": [f"effort:{level.old_name}"]})
        assert rules.startswith(f"Effort: {level.name}.") and level.live_try in rules and effort.ALWAYS in rules


def test_its_default_still_means_work_that_is_ready_to_merge():
    rules = dispatcher_effort.effort_rules({})
    for said in ("to spec", "test plan", "targeted suite", "CI delta", "merge it yourself"):
        assert said in rules
    assert "draft" not in rules and "Don't merge" not in rules


def test_who_builds_nothing_is_not_told_to_open_a_pull_request():
    from alice_forge.dispatcher import constants, spawn

    for key in (("sm:selected", "art:code"), ("sm:selected", "art:research_note")):
        text = spawn.compose_spawn_prompt({"number": 1}, constants.SPAWN_MAP[key])
        assert "how deep you dig" in text and "Where it goes" not in text and effort.ALWAYS in text


def test_the_build_lane_gets_the_level_too():
    from alice_forge.dispatcher import spawn

    text = spawn.compose_speaking_spawn_prompt({"number": 1, "labels": ["effort:high"]})
    assert "Effort: Solid." in text and "a draft pull request" in text


@pytest.mark.parametrize("author, level", [("jcronq", "high"), ("a-stranger", "medium")])
@pytest.mark.parametrize("state", ["sm:selected", "sm:designed"])
def test_a_level_in_a_comment_reaches_the_spawn(tmp_path, author, level, state):
    from alice_forge import dispatcher as sm

    issue = {"number": 7, "title": "t", "body": "b", "author": {"login": "jcronq"}, "createdAt": "2026-05-01T00:00:00Z",
             "labels": [{"name": state}, {"name": "art:code"}]}
    got = []

    def spawn(issue, *_a, **_k):
        got.append(dispatcher_effort.read_effort(issue))
        return "id"

    sm.run(repo="jcronq/alice", state_path=tmp_path / "s.json", enable_spawn=True, enable_cleanup=False,
           enable_verify=False, list_issues=lambda repo: [issue],
           list_comments=lambda repo, n: [{"author": {"login": author}, "body": "[SM] effort=high"}],
           post_comment=lambda *a, **k: None, edit_labels=lambda *a, **k: None, find_linked_pr=lambda *a, **k: None,
           has_live_spawn=lambda n: False, count_running=lambda: 0, spawn=spawn,
           has_live_speaking_spawn=lambda n: False, count_running_speaking=lambda: 0, spawn_speaking=spawn,
           trusted_authors=frozenset({"jcronq"}), log=lambda m: None)
    assert got == [level]


@pytest.mark.parametrize("word, is_", [("solid", "high"), ("Autonomous", "max"), ("low", "low")])
def test_the_dispatcher_reads_both_kinds_of_words(word, is_):
    assert dispatcher_effort.read_effort({"comments": [{"body": f"[SM] effort={word}"}]}) == is_
    assert dispatcher_effort.read_effort({"labels": [f"effort:{word}"]}) == is_


# --- the report


def _report(**fields):
    suite = {"passed": 3, "failed": 0, "errors": 0, "skipped": 0}
    return {"kind": "code", "effort": "Solid", "commit_sha": "a" * 40, "full_suite_after": suite, **fields}


def test_the_asked_for_report_names_the_level():
    block = re.search(r"```json\n(.*?)```", worker_report.WORKER_REPORT_PREAMBLE, re.S).group(1)
    assert json.loads(block)["effort"] == "Solid"


def test_built_work_without_any_level_is_an_issue():
    assert any("effort" in i for i in worker_report.validate_worker_report(_report(effort=None)))
    assert worker_report.validate_worker_report(_report(effort=None), asked=effort.SOLID) == []
    assert worker_report.validate_worker_report({"kind": "research", "live_verified": "a/note.md"}) == []


def test_below_solid_what_was_tried_stands_in_for_the_whole_suite():
    tried = "pytest tests/test_x.py: 4 passed; opened the page once"
    assert worker_report.validate_worker_report(
        _report(effort="Prototype", full_suite_after=None, live_verified=tried)) == []
    assert worker_report.validate_worker_report(_report(effort="Prototype", full_suite_after=None, live_verified="ok"))
    assert worker_report.validate_worker_report(_report(full_suite_after=None, live_verified=tried))


def test_a_worker_gets_no_cheaper_by_naming_a_lower_level():
    report = _report(effort="Spike", full_suite_after=None, live_verified="ran it once and it printed the answer")
    assert worker_report.validate_worker_report(report, asked=effort.SPIKE) == []
    assert worker_report.validate_worker_report(report, asked=effort.SOLID)


@pytest.mark.parametrize("asked, said, expected", [
    ("Solid", "Solid", "Effort: Solid."),
    ("Solid", None, "Effort: Solid, as briefed. Its report names none."),
    ("Solid", "Prototype", "Effort: Prototype, but the brief said Solid."),
    (None, "prototype", "Effort: Prototype, assumed by the worker: the brief named none."),
    (None, "Prototype (assumed)", "Effort: Prototype, assumed by the worker: the brief named none."),
    ("Solid", "high", "Effort: Solid."),
    (None, None, "Effort: no level named."),
])
def test_what_the_completion_message_says(asked, said, expected):
    assert worker_report.effort_line(effort.by_name(asked), {"effort": said}) == expected
    if said is None:
        assert worker_report.effort_line(effort.by_name(asked), None) == expected
