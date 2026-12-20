"""GitLab paths of the hreview Lean helpers (ADR 0022, Phase 1 slice 3).

The run controller, herd configuration and the staging CI gate reach GitLab
only through review-ledger commands; these tests stub that one seam.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import subprocess
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
REPO = "example/group/dogfood"
HEAD = "a" * 40
MOVED = "d" * 40


def load(path: Path, name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def controller(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    module = load(
        ROOT / "packages/review-ledger/protocol/local-review-handoff.py", "gitlab_controller"
    )
    monkeypatch.setattr(module, "FORGE_KIND", "gitlab")

    def no_gh(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("gh must not run on GitLab")

    monkeypatch.setattr(module, "_run_gh", no_gh)
    return module


class Ledger:
    """Answers ledger commands from a table keyed by subcommand."""

    def __init__(self, replies: dict[str, Any]) -> None:
        self.replies = replies
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str]) -> Any:
        self.calls.append(args)
        reply = self.replies[args[0]]
        return reply(args) if callable(reply) else reply


def note(note_id: int, body: str, login: str = "review-bot") -> dict[str, Any]:
    return {"id": note_id, "body": body, "user": {"login": login}}


def test_controller_reads_actor_head_and_own_notes(
    controller: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    ledger = Ledger({
        "whoami": {"login": "review-bot"},
        "mr-view": {"head": HEAD, "state": "OPEN"},
        "mr-notes": [note(1, "mine"), note(2, "theirs", "someone-else")],
    })
    monkeypatch.setattr(controller, "_ledger_json", ledger)
    assert controller._current_actor() == "review-bot"
    controller._verify_live_head(REPO, 7, HEAD)
    with pytest.raises(controller.HandoffError, match="MR head mismatch"):
        controller._verify_live_head(REPO, 7, MOVED)
    assert [row["id"] for row in controller._actor_comments(REPO, 7)] == [1]
    assert ["mr-notes", "--repo", REPO, "--pr", "7"] in ledger.calls


def test_controller_posts_and_verifies_a_note(
    controller: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    posted: list[dict[str, Any]] = []
    bodies: list[str] = []

    def post(args: list[str]) -> dict[str, Any]:
        bodies.append(Path(args[args.index("--body-file") + 1]).read_text(encoding="utf-8"))
        posted.append(note(9, bodies[-1]))
        return posted[-1]

    ledger = Ledger({
        "whoami": {"login": "review-bot"},
        "mr-post-note": post,
        "mr-note": lambda args: posted[-1],
    })
    monkeypatch.setattr(controller, "_ledger_json", ledger)
    monkeypatch.setattr(controller, "_actor_comments", lambda *_: list(posted))
    body = "<!-- local-review-run:v1 example -->\nStarted."
    comment_id, replayed = controller._post_issue_comment(
        REPO, 7, "<!-- local-review-run:v1", body, lifecycle_write=True
    )
    assert (comment_id, replayed) == (9, False)
    assert bodies == [body]
    assert ["mr-note", "--repo", REPO, "--pr", "7", "--comment-id", "9"] in ledger.calls
    with pytest.raises(controller.HandoffError, match="needs its merge request"):
        controller._verify_issue_comment(REPO, 9, body)


def test_controller_scope_signals_from_mr_inputs(
    controller: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(controller, "_ledger_json", Ledger({
        "mr-scope-inputs": {
            "commits": [
                {"sha": HEAD, "parents": 1, "headline": "feat(parser): add"},
                {"sha": MOVED, "parents": 2, "headline": "fix: merge main"},
                {"sha": "e" * 40, "parents": 1, "headline": "docs: notes"},
            ],
            "files": [
                {"path": "src/a.ts", "deleted": False, "patch": True},
                {"path": "data/big.json", "deleted": False, "patch": False},
                {"path": "old/gone.bin", "deleted": True, "patch": False},
            ],
        },
    }))
    assert controller._scope_signals(REPO, 7) == {
        "behaviour_commits": 1,
        "missing_patch_files": ["data/big.json"],
    }


def test_controller_refuses_malformed_scope_inputs(
    controller: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(controller, "_ledger_json", Ledger({
        "mr-scope-inputs": {"commits": [{"sha": HEAD}], "files": []},
    }))
    with pytest.raises(controller.HandoffError, match="malformed MR commits"):
        controller._scope_signals(REPO, 7)


def test_controller_refuses_silent_mode_on_gitlab(
    controller: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    import argparse

    monkeypatch.setenv(controller.SILENT_FORCE_ENV, "1")
    with pytest.raises(controller.HandoffError, match="not available on GitLab yet"):
        controller._enter_silent_scope(argparse.Namespace(repo=REPO, pr=7, silent=False))
    assert controller.SILENT_SCOPE is None


def test_controller_restart_marker_accepts_a_subgroup_project(controller: ModuleType) -> None:
    marker = (
        "<!-- local-review-restart:v1 source=user-approval id=0123456789abcdef "
        f"policy-sha256=none repo={REPO} pr=7 head={HEAD} ended-run=none "
        "ended-outcome=none budget-used=none -->"
    )
    match = controller.RESTART_V1_RE.fullmatch(marker)
    assert match and match["repo"] == REPO


def test_controller_resolves_github_without_the_ledger(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    module = load(
        ROOT / "packages/review-ledger/protocol/local-review-handoff.py", "github_controller"
    )
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(
        ["git", "-C", str(tmp_path), "remote", "add", "origin", "https://github.com/example/dogfood"],
        check=True,
    )
    monkeypatch.chdir(tmp_path)

    def no_ledger(_args: list[str]) -> Any:
        raise AssertionError("a GitHub repository needs no ledger call")

    monkeypatch.setattr(module, "_ledger_json", no_ledger)
    assert module._on_gitlab() is False


@pytest.mark.parametrize(
    ("config", "origin", "asks"),
    [
        ("forge: gitlab\n", "https://code.example.com/example/dogfood", True),
        ("harnesses: [claude]\n", "git@gitlab.com:example/dogfood.git", True),
        ("harnesses: [claude]\n", "https://github.com/example/dogfood", False),
    ],
)
def test_controller_asks_the_ledger_whenever_gitlab_is_possible(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, config: str, origin: str, asks: bool
) -> None:
    module = load(
        ROOT / "packages/review-ledger/protocol/local-review-handoff.py", "probe_controller"
    )
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "remote", "add", "origin", origin], check=True)
    (tmp_path / ".activeloom-config.yml").write_text(config, encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    assert module._may_be_gitlab() is asks


def test_gitlab_reviewer_binding(monkeypatch: pytest.MonkeyPatch) -> None:
    entry = load(ROOT / "prompts/skills/hreview/scripts/reviewer-entry.py", "gitlab_entry")
    args = argparse.Namespace(repo=REPO, pr=7, head=HEAD)
    mr = {"head": HEAD, "baseRef": "main", "state": "OPEN", "crossProject": False}
    ledger = Path("ledger")
    origin = f"git@forge.example:{REPO}.git"
    remote = {"line": MOVED + "\trefs/heads/main"}

    def run(*cmd: Any) -> str:
        return {
            ("git", "remote", "get-url", "origin"): origin,
            ("git", "check-ref-format", "refs/heads/main"): "",
            ("git", "ls-remote", "--exit-code", "origin", "refs/heads/main"): remote["line"],
            ("node", ledger, "mr-view", "--repo", REPO, "--pr", "7"): json.dumps(mr),
            ("node", ledger, "whoami"): '{"login":"review-bot"}',
        }[cmd]

    monkeypatch.setattr(entry, "run", run)
    assert entry.gitlab_binding(ledger, "forge.example", args) == ("main", MOVED, "review-bot")
    with pytest.raises(ValueError, match="origin"):
        entry.gitlab_binding(ledger, "other.example", args)
    # Each refusal clause on its own: a moved head, a non-open MR, a fork MR.
    open_mr = dict(mr)
    for change in ({"head": MOVED}, {"state": "CLOSED"}, {"crossProject": True}):
        mr.update(open_mr, **change)
        with pytest.raises(ValueError, match="same-project MR and exact candidate head"):
            entry.gitlab_binding(ledger, "forge.example", args)
    mr.update(open_mr)
    # The live target tip must name the requested ref and be a full SHA.
    for line in (MOVED + "\trefs/heads/other", "not-a-sha\trefs/heads/main"):
        remote["line"] = line
        with pytest.raises(ValueError, match="target branch"):
            entry.gitlab_binding(ledger, "forge.example", args)


@pytest.mark.parametrize(
    ("origin", "host", "accepted"),
    [
        (f"ssh://git@forge.example:2222/{REPO}.git", "forge.example", True),
        (f"git@forge.example:{REPO}.git", "forge.example:8443", True),
        (f"https://forge.example:8443/{REPO}", "forge.example:8443", True),
        (f"https://forge.example:9999/{REPO}", "forge.example:8443", False),
        (f"https://forge.example/{REPO}", "forge.example:8443", False),
        (f"https://forge.example:9999/{REPO}", "forge.example", False),
        (f"https://forge.example:443/{REPO}", "forge.example", True),
        (f"https://forge.example/{REPO}", "FORGE.EXAMPLE", True),
        (f"git+ssh://git@forge.example/{REPO}.git", "forge.example", True),
        (f"https://forge.example/{REPO.upper()}/", "forge.example", True),
        (f"https://other.example:8443/{REPO}", "forge.example:8443", False),
        (f"https://forge.example/{REPO}-fork", "forge.example", False),
        (f"https://forge.example/{REPO}?x=1", "forge.example", False),
        (f"file:///srv/{REPO}", "forge.example", False),
    ],
)
def test_gitlab_reviewer_binding_compares_host_names(
    monkeypatch: pytest.MonkeyPatch, origin: str, host: str, accepted: bool
) -> None:
    entry = load(ROOT / "prompts/skills/hreview/scripts/reviewer-entry.py", "gitlab_entry_hosts")
    args = argparse.Namespace(repo=REPO, pr=7, head=HEAD)
    mr = {"head": HEAD, "baseRef": "main", "state": "OPEN", "crossProject": False}
    ledger = Path("ledger")

    def run(*cmd: Any) -> str:
        return {
            ("git", "remote", "get-url", "origin"): origin,
            ("git", "check-ref-format", "refs/heads/main"): "",
            ("git", "ls-remote", "--exit-code", "origin", "refs/heads/main"): MOVED + "\trefs/heads/main",
            ("node", ledger, "mr-view", "--repo", REPO, "--pr", "7"): json.dumps(mr),
            ("node", ledger, "whoami"): '{"login":"review-bot"}',
        }[cmd]

    monkeypatch.setattr(entry, "run", run)
    if accepted:
        assert entry.gitlab_binding(ledger, host, args)[0] == "main"
    else:
        with pytest.raises(ValueError, match="origin"):
            entry.gitlab_binding(ledger, host, args)


def test_gitlab_split_and_restart_reads(controller: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    herd = load(ROOT / "prompts/skills/hreview/scripts/herd-config.py", "gitlab_split")
    repo = "example/dogfood"
    view = dict(iid=7, head=HEAD, headRef="topic", baseRef="main", state="OPEN",
                draft=True, crossProject=False, description=None, changesCount="1")
    ledger = Ledger({
        "mr-view": view, "mr-notes": [], "whoami": {"login": "review-bot"},
        "mr-scope-inputs": {"files": [{"path": "new", "previousPath": "old"}]},
    })
    monkeypatch.setattr(herd, "_review_controller", lambda: controller)
    monkeypatch.setattr(herd, "_split_records", lambda _repo: [])
    monkeypatch.setattr(controller, "_ledger_json", ledger)
    monkeypatch.setattr(controller, "_require_lifecycle_owner", lambda *_: {"state": "none"})
    assert herd._restart_inventory(repo, 7, HEAD)["budget_used"] == 0
    assert herd._split_origin(repo, 7) is None
    assert herd._live_pr_scope(repo, 7) == (HEAD, ["new", "old"], "main")
    herd._verify_replacement_pr(repo, 7, "topic", "main", paths=["old", "new"])
    view["crossProject"] = True
    with pytest.raises(herd.SplitError, match="fork"):
        herd._live_pr_scope(repo, 7)


def test_herd_state_reads_a_gitlab_merge_request(monkeypatch: pytest.MonkeyPatch) -> None:
    herd = load(ROOT / "prompts/skills/hreview/scripts/herd-config.py", "gitlab_herd")
    fake = load(
        ROOT / "packages/review-ledger/protocol/local-review-handoff.py", "herd_controller"
    )
    monkeypatch.setattr(fake, "FORGE_KIND", "gitlab")
    views = iter([{"state": "MERGED"}, {"state": "LOCKED"}])
    seen_timeouts: list[float | None] = []

    def fake_ledger(_args: list[str], *, cwd: Path | None = None, timeout: float | None = None) -> Any:
        seen_timeouts.append(timeout)
        return next(views)

    monkeypatch.setattr(fake, "_ledger_json", fake_ledger)
    monkeypatch.setattr(herd, "_review_controller", lambda: fake)
    assert herd._github_state(REPO, 7) == "MERGED"
    assert herd._github_state(REPO, 7) is None
    assert seen_timeouts == [30, 30]

    def refuse(_args: list[str], **_kwargs: Any) -> Any:
        raise fake.HandoffError("GitLab operation failed")

    monkeypatch.setattr(fake, "_ledger_json", refuse)
    assert herd._github_state(REPO, 7) is None


def test_approve_transition_accepts_gitlab_usernames(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    herd = load(ROOT / "prompts/skills/hreview/scripts/herd-config.py", "gitlab_herd_transition")
    fake = load(
        ROOT / "packages/review-ledger/protocol/local-review-handoff.py", "herd_transition_ctrl"
    )
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(fake, "FORGE_KIND", "gitlab")
    monkeypatch.setattr(herd, "_review_controller", lambda: fake)
    run_id = "a" * 64
    from_actor = "first.last"
    to_actor = "project_42_bot_deadbeef"
    phrase = f"transition 7 101 {from_actor} to {to_actor} at {HEAD}"
    result = herd.approve_transition("example/dogfood", 7, HEAD, run_id, 101, from_actor, to_actor, 4, phrase)
    assert result["binding"]["from_actor"] == from_actor
    assert result["binding"]["to_actor"] == to_actor

    monkeypatch.setattr(fake, "FORGE_KIND", "github")
    with pytest.raises(herd.UsageError, match="invalid transition run or actors"):
        herd.approve_transition("example/dogfood", 7, HEAD, run_id, 102, from_actor, to_actor, 4, phrase)


def test_herd_gc_uses_each_units_snapshot_forge_not_cwd(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    herd = load(ROOT / "prompts/skills/hreview/scripts/herd-config.py", "gitlab_herd_gc")
    fake = load(
        ROOT / "packages/review-ledger/protocol/local-review-handoff.py", "herd_gc_ctrl"
    )
    snap_dir = tmp_path / "snap"
    snap_dir.mkdir()
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    (scratch / "snapshots.json").write_text(
        json.dumps({"policy": {"sha": HEAD, "path": str(snap_dir), "lease": str(tmp_path / "l")}})
    )
    # CWD is cached as GitHub, but the scratch unit's snapshot is on GitLab.
    monkeypatch.setattr(fake, "FORGE_KIND", "github")
    monkeypatch.setattr(fake, "_forge_kind_at", lambda cwd, timeout=None: "gitlab" if cwd == snap_dir else "github")
    ledger_calls: list[tuple[list[str], Path | None, float | None]] = []

    def fake_ledger(args: list[str], *, cwd: Path | None = None, timeout: float | None = None) -> Any:
        ledger_calls.append((args, cwd, timeout))
        return {"state": "MERGED"}

    monkeypatch.setattr(fake, "_ledger_json", fake_ledger)
    monkeypatch.setattr(herd, "_review_controller", lambda: fake)
    token = herd._SCRATCH_TREE.set(scratch)
    try:
        assert herd._github_state(REPO, 7) == "MERGED"
    finally:
        herd._SCRATCH_TREE.reset(token)
    assert ledger_calls == [(["mr-view", "--repo", REPO, "--pr", "7"], snap_dir, 30)]

    # Without a snapshot, a GitLab CWD does not query GitLab for an unrelated repo.
    monkeypatch.setattr(fake, "FORGE_KIND", "gitlab")
    monkeypatch.setattr(herd, "_cwd_origin_matches_repo", lambda _repo: False)
    no_snap = tmp_path / "no-snap"
    no_snap.mkdir()
    token = herd._SCRATCH_TREE.set(no_snap)
    try:
        assert herd._github_state("other/repo", 7) is None
    finally:
        herd._SCRATCH_TREE.reset(token)


def test_controller_ledger_json_and_on_gitlab_resolution(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ctrl = load(
        ROOT / "packages/review-ledger/protocol/local-review-handoff.py", "gitlab_ctrl_wiring"
    )
    monkeypatch.setattr(ctrl, "FORGE_KIND", None)
    monkeypatch.setattr(ctrl, "_may_be_gitlab", lambda cwd=None: True)

    def fake_run(cmd: list[str], **_kw: Any) -> Any:
        return SimpleNamespace(returncode=0, stdout='{"kind": "gitlab"}', stderr="")

    monkeypatch.setattr(ctrl.subprocess, "run", fake_run)
    assert ctrl._on_gitlab() is True

    monkeypatch.setattr(ctrl, "FORGE_KIND", None)
    monkeypatch.setattr(
        ctrl.subprocess,
        "run",
        lambda *_a, **_kw: SimpleNamespace(returncode=0, stdout='{"kind": "other"}', stderr=""),
    )
    with pytest.raises(ctrl.HandoffError, match="unknown forge"):
        ctrl._on_gitlab()

    monkeypatch.setattr(
        ctrl.subprocess,
        "run",
        lambda *_a, **_kw: SimpleNamespace(returncode=1, stdout="", stderr="boom"),
    )
    with pytest.raises(ctrl.HandoffError, match="boom"):
        ctrl._ledger_json(["forge"])

    monkeypatch.setattr(
        ctrl.subprocess,
        "run",
        lambda *_a, **_kw: SimpleNamespace(returncode=0, stdout="not-json", stderr=""),
    )
    with pytest.raises(ctrl.HandoffError, match="invalid JSON"):
        ctrl._ledger_json(["forge"])


@pytest.fixture(params=[".codex", ".agents"])
def gate(request: pytest.FixtureRequest) -> ModuleType:
    return load(
        ROOT / request.param / "skills/ship-staging/scripts/check-pr-checks.py",
        f"ship_checks_gitlab_{request.param[1:]}",
    )


def pipeline_gate(verdict: str, merge_status: str = "mergeable") -> dict[str, Any]:
    return {"verdict": verdict, "reason": f"pipeline is {verdict}", "mergeStatus": merge_status}


def test_ship_gate_passes_a_green_mergeable_mr(
    gate: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, ...]] = []

    def ledger(*args: str) -> Any:
        calls.append(args)
        return pipeline_gate("green")

    monkeypatch.setattr(gate, "ledger", ledger)
    assert gate.verify_gitlab(REPO, "7", HEAD, ["test"]) == {
        "head": HEAD, "verdict": "green", "merge_status": "mergeable",
    }
    assert calls == [("pipeline-gate", "--repo", REPO, "--pr", "7", "--head", HEAD, "--job", "test")]


@pytest.mark.parametrize(
    ("reply", "message"),
    [
        (pipeline_gate("pending"), "still pending"),
        (pipeline_gate("stale"), "No CI evidence at the head"),
        (pipeline_gate("none"), "No CI evidence at the head"),
        (pipeline_gate("red"), "not acceptable for merge"),
        (pipeline_gate("green", "conflict"), "not mergeable"),
        ({"reason": "missing verdict"}, "Invalid pipeline gate response"),
    ],
)
def test_ship_gate_refuses_anything_but_green(
    gate: ModuleType, monkeypatch: pytest.MonkeyPatch, reply: dict[str, Any], message: str
) -> None:
    monkeypatch.setattr(gate, "ledger", lambda *_args: reply)
    with pytest.raises(ValueError, match=message):
        gate.verify_gitlab(REPO, "7", HEAD, [])


def test_ship_gate_refuses_job_allowlist_on_github(
    gate: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(gate, "on_gitlab", lambda: False)
    monkeypatch.setattr(
        "sys.argv", ["check-pr-checks.py", "--repo", "a/b", "--pr", "1", "--head", HEAD, "--job", "x"]
    )
    assert gate.main() == 1
    assert "only to GitLab" in capsys.readouterr().err


def test_ship_gate_fails_closed_when_gitlab_ledger_is_missing(
    gate: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(gate, "_may_be_gitlab", lambda: True)
    monkeypatch.setattr(gate, "LEDGER", tmp_path / "missing-review-ledger.js")
    with pytest.raises(ValueError, match="require the review ledger helper"):
        gate.on_gitlab()

    monkeypatch.setattr(gate, "_may_be_gitlab", lambda: False)
    assert gate.on_gitlab() is False


def test_ship_gate_forge_detection_and_main_gitlab_dispatch(
    gate: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # _may_be_gitlab() checks .activeloom-config.yml and origin URL.
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".activeloom-config.yml").write_text("forge: gitlab\n")
    monkeypatch.setattr(
        gate.subprocess,
        "run",
        lambda cmd, **_kw: SimpleNamespace(
            returncode=0,
            stdout=str(repo) if "rev-parse" in cmd else "https://github.com/a/b.git",
            stderr="",
        ),
    )
    assert gate._may_be_gitlab() is True

    (repo / ".activeloom-config.yml").write_text("review_tier: lean\n")
    assert gate._may_be_gitlab() is False

    # on_gitlab() resolves via ledger("forge") and refuses unknown kinds.
    fake_ledger = tmp_path / "review-ledger.js"
    fake_ledger.write_text("// stub\n")
    monkeypatch.setattr(gate, "LEDGER", fake_ledger)
    monkeypatch.setattr(gate, "_may_be_gitlab", lambda: True)
    monkeypatch.setattr(gate, "ledger", lambda *_args: {"kind": "gitlab"})
    assert gate.on_gitlab() is True
    monkeypatch.setattr(gate, "ledger", lambda *_args: {"kind": "unknown"})
    with pytest.raises(ValueError, match="Could not resolve the repository forge"):
        gate.on_gitlab()

    # main() dispatches to verify_gitlab when on_gitlab() is True.
    monkeypatch.setattr(gate, "on_gitlab", lambda: True)
    monkeypatch.setattr(gate, "ledger", lambda *_args: pipeline_gate("green"))
    monkeypatch.setattr(
        "sys.argv", ["check-pr-checks.py", "--repo", REPO, "--pr", "7", "--head", HEAD, "--job", "test"]
    )
    assert gate.main() == 0
    assert json.loads(capsys.readouterr().out)["verdict"] == "green"

    monkeypatch.setattr(gate, "ledger", lambda *_args: pipeline_gate("red"))
    assert gate.main() == 1
    assert "not acceptable for merge" in capsys.readouterr().err


def test_ship_gate_copies_match() -> None:
    codex = ROOT / ".codex/skills/ship-staging/scripts/check-pr-checks.py"
    agents = ROOT / ".agents/skills/ship-staging/scripts/check-pr-checks.py"
    assert codex.read_bytes() == agents.read_bytes()


def test_lifecycle_fixture_is_shared_with_the_ledger() -> None:
    fixture = json.loads(
        (ROOT / "tests/fixtures/forge-contract/gitlab-merge-request-lifecycle.json").read_text()
    )
    mr = fixture["responses"]["GET projects/example%2Fdogfood/merge_requests/7"]
    assert mr["draft"] is True and mr["title"].startswith("Draft: ")
