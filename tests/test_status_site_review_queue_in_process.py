"""``status_site.sources.review_queue``: the open pull requests and designs in
review that the *In flight* tier shows. The queries live in
``alice_forge.review_queue_renderer`` (tests/test_review_queue_renderer.py)."""

from __future__ import annotations

from status_site.sources import review_queue as rq


def test_fetch_passes_repos_from_config():
    """``fetch`` should read the same config key #622 introduced and
    pass the resulting repo lists down to the inner fetchers."""

    class FakeRunner:
        def __init__(self):
            self.cmds = []

        def __call__(self, cmd):
            self.cmds.append(list(cmd))
            import subprocess

            return subprocess.CompletedProcess(
                args=list(cmd), returncode=0, stdout="[]", stderr=""
            )

    runner = FakeRunner()

    def fake_cfg():
        return {
            "repos_pr": ["jcronq/alice", "jcronq/modern-mud"],
            "repos_design_review": ["jcronq/alice"],
        }

    rq.fetch(runner=runner, cfg_loader=fake_cfg)

    repos_design = [cmd[cmd.index("--repo") + 1]
                    for cmd in runner.cmds if cmd[1] == "issue"]
    repos_pr = [cmd[cmd.index("--repo") + 1]
                for cmd in runner.cmds if cmd[1] == "pr"]
    assert repos_design == ["jcronq/alice"]
    assert repos_pr == ["jcronq/alice", "jcronq/modern-mud"]
