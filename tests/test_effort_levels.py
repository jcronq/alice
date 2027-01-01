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


# --- the definition and how a brief names a level


@pytest.mark.parametrize("line, name", [
    ("Effort: Solid", "Solid"),
    ("effort level: PROTOTYPE", "Prototype"),
    ("Effort level of this task: Solid (mergeable: tests first).", "Solid"),
    ("**Effort:** Spike", "Spike"),
    ("- **Effort level**: `Autonomous`", "Autonomous"),
    ("effort=solid", "Solid"),
])
def test_a_brief_names_its_level_on_a_line(line, name):
    assert effort.named_in(f"Fix the thing.\n\n{line}\nMore words.").name == name


@pytest.mark.parametrize("text", [
    "", "Fix the thing.", "Effort: high", "Effort: not Solid", "Effort: Solidify the wall",
    'Parse a line such as "Effort: Solid" from the brief.', "> Effort: Solid", "Best effort: none",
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


# --- the dispatcher's older words


def test_the_dispatcher_says_the_same():
    assert dispatcher_effort.LEVELS == ("low", "medium", "high", "max")
    for level in effort.LEVELS:
        rules = dispatcher_effort.EFFORT_RULES[level.old_name]
        assert rules.startswith(f"Effort: {level.name}.") and level.tests in rules and effort.ALWAYS in rules
    # The lane merges by itself, so the level's own word on merging would contradict its rules.
    assert "Don't merge" not in dispatcher_effort.EFFORT_RULES["medium"]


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
    (None, None, "Effort: no level named."),
])
def test_what_the_completion_message_says(asked, said, expected):
    assert worker_report.effort_line(effort.by_name(asked), {"effort": said}) == expected
    if said is None:
        assert worker_report.effort_line(effort.by_name(asked), None) == expected
