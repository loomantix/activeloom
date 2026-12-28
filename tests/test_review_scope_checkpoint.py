"""A new review run on an over-scoped PR needs a recorded scope decision."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
if TYPE_CHECKING:
    from tests.controller_remote import ControllerRemote
else:
    remote_spec = importlib.util.spec_from_file_location("controller_remote", Path(__file__).with_name("controller_remote.py"))
    assert remote_spec and remote_spec.loader
    remote_module = importlib.util.module_from_spec(remote_spec)
    remote_spec.loader.exec_module(remote_module)
    ControllerRemote = remote_module.ControllerRemote

HEAD = "a" * 40
BASE = "b" * 40


@pytest.fixture
def controller(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> ModuleType:
    path = (
        Path(__file__).resolve().parents[1]
        / ".codex/skills/critique/scripts/local-review-handoff.py"
    )
    spec = importlib.util.spec_from_file_location("scope_controller", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    ControllerRemote(module, monkeypatch, tmp_path)
    monkeypatch.setattr(module, "_verify_signed_pr_history", lambda *_: None)
    monkeypatch.setattr(module, "_verify_head", lambda *_: None)
    return module


def start(
    controller: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    signals: dict[str, Any],
    *extra: str,
    rows: list[dict[str, Any]] | None = None,
    reserved: bool = False,
    posted: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    authorization = tmp_path / "authorization.txt"
    authorization.write_text("Review the scoped change.")
    posted = [] if posted is None else posted
    remote = ControllerRemote.for_controller(controller)
    remote.rows = list(rows or [])
    monkeypatch.setattr(controller, "_scope_signals", lambda *_: signals)
    # Never read this machine's real autonomy policy.
    monkeypatch.setattr(controller, "_restart_helper", lambda: None)
    monkeypatch.setattr(controller, "_scope_reserved_for_user", lambda _helper: reserved)

    def post(*args: Any, lifecycle_write: bool = False) -> tuple[int, bool]:
        assert lifecycle_write
        row = {"id": 20, "body": args[-1]}
        posted.append(row)
        remote.rows.append(row)
        return 20, False

    monkeypatch.setattr(controller, "_post_issue_comment", post)
    args = controller._parser().parse_args(
        [
            "start-run",
            "--repo",
            "example/repo",
            "--pr",
            "1",
            "--head",
            HEAD,
            "--base",
            BASE,
            "--tier",
            "deep",
            "--authorization-file",
            str(authorization),
            *extra,
        ]
    )
    args.handler(args)
    return posted


def signals(commits: int = 0, files: list[str] | None = None) -> dict[str, Any]:
    return {"behaviour_commits": commits, "missing_patch_files": files or []}


@pytest.mark.parametrize(
    "scope", [signals(commits=6), signals(files=["scripts/large.sh"])]
)
def test_checkpoint_refuses_a_new_run_without_a_decision(
    controller: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    scope: dict[str, Any],
) -> None:
    posted: list[dict[str, Any]] = []
    with pytest.raises(controller.HandoffError, match="scope checkpoint"):
        posted = start(controller, monkeypatch, tmp_path, scope)
    assert posted == []


def test_below_the_checkpoint_the_run_content_is_unchanged(
    controller: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    posted = start(controller, monkeypatch, tmp_path, signals(commits=5))
    record = controller._run_records(posted)[0]
    assert record["content"] == "Review the scoped change."


def test_a_decision_is_bound_after_the_engine_plan(
    controller: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    posted = start(
        controller,
        monkeypatch,
        tmp_path,
        signals(commits=10, files=["scripts/large.sh"]),
        "--order-source",
        "explicit",
        "--cycle",
        "claude,gemini",
        "--scope-decision",
        "keep",
    )
    record = controller._run_records(posted)[0]
    assert record["sequence"] == ["claude", "gemini"]
    assert record["content"].startswith(
        "<!-- local-review-sequence:v1 engines=claude,gemini -->\n\n"
        "<!-- local-review-order:v1 mode=explicit policy=none reason=named excluded=none -->\n\n"
        "<!-- local-review-scope:v1 behaviour-commits=10 missing-patch-files=1 "
        "decision=keep -->\n\n"
    )
    posted[0]["body"] = posted[0]["body"].replace("decision=keep", "decision=split")
    with pytest.raises(controller.HandoffError, match="digest"):
        controller._run_records(posted)


def test_an_active_run_replays_without_reading_scope(
    controller: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    posted = start(controller, monkeypatch, tmp_path, signals())

    def unreachable(*_: Any) -> dict[str, Any]:
        raise AssertionError("a replay must not recount scope")

    monkeypatch.setattr(controller, "_run_end", lambda *_: None)
    replayed = start(controller, monkeypatch, tmp_path, signals(), rows=posted)
    assert replayed == []
    monkeypatch.setattr(controller, "_scope_signals", unreachable)
    args = SimpleNamespace(
        repo="example/repo",
        pr=1,
        head=HEAD,
        base=BASE,
        tier="deep",
        restart=False,
        authorization_file=str(tmp_path / "authorization.txt"),
    )
    controller._start_run(args)


def test_an_active_run_with_scope_decision_replays_without_reading_scope(
    controller: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    posted = start(
        controller,
        monkeypatch,
        tmp_path,
        signals(commits=10),
        "--scope-decision",
        "keep",
    )

    def unreachable(*_: Any) -> dict[str, Any]:
        raise AssertionError("a replay must not recount scope")

    ControllerRemote.for_controller(controller).rows = posted
    monkeypatch.setattr(controller, "_run_end", lambda *_: None)
    monkeypatch.setattr(controller, "_scope_signals", unreachable)

    # Replaying with matching decision succeeds without recounting scope
    args_keep = SimpleNamespace(
        repo="example/repo",
        pr=1,
        head=HEAD,
        base=BASE,
        tier="deep",
        restart=False,
        authorization_file=str(tmp_path / "authorization.txt"),
        scope_decision="keep",
    )
    controller._start_run(args_keep)

    # Replaying without decision also adopts the recorded decision and succeeds
    args_none = SimpleNamespace(
        repo="example/repo",
        pr=1,
        head=HEAD,
        base=BASE,
        tier="deep",
        restart=False,
        authorization_file=str(tmp_path / "authorization.txt"),
    )
    controller._start_run(args_none)

    # Replaying with conflicting decision fails
    args_split = SimpleNamespace(
        repo="example/repo",
        pr=1,
        head=HEAD,
        base=BASE,
        tier="deep",
        restart=False,
        authorization_file=str(tmp_path / "authorization.txt"),
        scope_decision="split",
    )
    with pytest.raises(controller.HandoffError, match="scope decision mismatch on replay"):
        controller._start_run(args_split)


def test_signals_count_behaviour_commits_and_patchless_files(
    controller: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    def commit(message: str, parents: int = 1) -> dict[str, Any]:
        return {"commit": {"message": message}, "parents": [{}] * parents}

    def changed(
        name: str,
        *,
        patch: bool | None = False,
        lines: int = 3,
        status: str = "modified",
    ) -> dict[str, Any]:
        row: dict[str, Any] = {
            "filename": name,
            "status": status,
            "additions": lines,
            "deletions": 0,
        }
        if patch is True:
            row["patch"] = "@@"
        elif patch is None:
            row["patch"] = None
        return row

    pages = {
        "commits": [
            [
                commit("feat(loop): park a failed issue"),
                commit("fix: retry an empty pass\n\nbody"),
                commit("perf!: append events in shell"),
                commit("refactor: share statuses"),
                commit("test: cover parking"),
                commit("Merge main into the branch", parents=2),
                commit("fixup the fixture"),
            ]
        ],
        "files": [
            [
                changed("scripts/large.sh", patch=False),
                changed("scripts/null_patch.sh", patch=None),
                changed("scripts/small.sh", patch=True),
                changed("assets/logo.png", patch=False, lines=0),
                changed("scripts/gone.sh", patch=False, status="removed"),
            ]
        ],
    }

    totals = {"commits": 7, "changed_files": 5}

    def output(args: list[str], payload: Any = None) -> Any:
        if "/commits?" in args[-1]:
            return pages["commits"]
        if "/files?" in args[-1]:
            return pages["files"]
        return totals

    monkeypatch.setattr(controller, "_json_output", output)
    assert controller._scope_signals("example/repo", 1) == {
        "behaviour_commits": 3,
        "missing_patch_files": ["scripts/large.sh", "scripts/null_patch.sh"],
    }

    # GitHub caps these collections at 250 commits and 3000 files and gives a
    # capped response no marker of its own, so a short read must fail closed
    # rather than report the scope it could not see.
    totals["commits"] = 8
    with pytest.raises(controller.HandoffError, match="8 commits but returned 7"):
        controller._scope_signals("example/repo", 1)
    totals["commits"] = 7
    totals["changed_files"] = 6
    with pytest.raises(
        controller.HandoffError, match="6 changed files but returned 5"
    ):
        controller._scope_signals("example/repo", 1)


def test_a_controller_copied_without_its_skills_refuses_cleanly(tmp_path: Path) -> None:
    source = Path(__file__).resolve().parents[1] / ".codex/skills/critique/scripts/local-review-handoff.py"
    copied = tmp_path / "state/control/local-review-handoff.py"
    copied.parent.mkdir(parents=True)
    copied.write_bytes(source.read_bytes())
    spec = importlib.util.spec_from_file_location("copied_controller", copied)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with pytest.raises(module.HandoffError, match="--scope-decided-by user"):
        module._restart_helper()


def test_runner_resumes_unstarted_run_with_scope_decision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner_path = (
        Path(__file__).resolve().parents[1]
        / ".codex/skills/critique/scripts/review-chain-runner.py"
    )
    spec = importlib.util.spec_from_file_location("runner_module", runner_path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    worktree = tmp_path / "worktree"
    worktree.mkdir()
    auth = worktree / "authorization.txt"
    auth.write_text("Authorization text.")
    review_dir = tmp_path / "review-state"
    control_dir = review_dir / "control"
    control_dir.mkdir(parents=True)
    for name in module.CONTROL_FILES:
        (control_dir / name).write_text("")
    (control_dir / "review-chain-runner.py").write_text(runner_path.read_text())

    config = {
        "repo": "example/repo",
        "pr": 1,
        "worktree": str(worktree),
        "tier": "lean",
        "author": "claude",
        "trigger": None,
        "mode": "cycle",
        "plan": "gemini,claude",
        "checks": [],
        "base_argument": BASE,
        "require_dco": False,
    }
    state = {
        "version": 2,
        "config": config,
        "run_id": None,
        "base": BASE,
        "head": HEAD,
        "start_head": HEAD,
        "status": "prepared",
        "actor": "actor",
        "control_hashes": {n: module.digest(control_dir / n) for n in module.CONTROL_FILES},
    }
    (review_dir / "state.json").write_text(module.json.dumps(state))

    args_resume = SimpleNamespace(
        repo="example/repo",
        pr=1,
        tier="lean",
        author="claude",
        trigger=None,
        chain=None,
        cycle="gemini,claude",
        check=[],
        base=BASE,
        require_dco=False,
        authorization_file=str(auth),
        resume=True,
        scope_decision="keep",
        scope_decided_by="user",
        migrate_controller=None,
    )

    def fake_command(cmd: list[str]) -> str:
        if cmd == ["git", "rev-parse", "HEAD"] or "ls-remote" in cmd:
            return HEAD
        if "view" in cmd and "pr" in cmd:
            return json.dumps({
                "headRefOid": HEAD,
                "headRefName": "feat/test",
                "state": "OPEN",
                "isDraft": True,
                "headRepository": {"nameWithOwner": "example/repo"},
                "author": {"login": "actor"},
            })
        if "api" in cmd and "user" in cmd:
            return "actor"
        if "repo" in cmd and "view" in cmd:
            return "example/repo"
        if len(cmd) > 2 and "comments" in cmd[2]:
            return "[]"
        return ""

    monkeypatch.chdir(worktree)
    monkeypatch.setattr(module, "command", fake_command)

    # A resume the config check goes on to reject must leave the checkpoint
    # alone; otherwise the corrected re-run mismatches on a decision that was
    # never accepted.
    args_rejected = SimpleNamespace(**{**vars(args_resume), "tier": "deep"})
    with pytest.raises(module.Blocked, match="checkpoint exists"):
        module.Runner(args_rejected, review_dir).initialize()
    saved = json.loads((review_dir / "state.json").read_text())
    assert "scope_decision" not in saved["config"]

    resumed = module.Runner(args_resume, review_dir)
    resumed.initialize()

    assert resumed.state["config"].get("scope_decision") == "keep"
    persisted = json.loads((review_dir / "state.json").read_text())
    assert persisted["config"]["scope_decision"] == "keep"
    assert persisted["config"]["scope_decided_by"] == "user"
    assert "--scope-decision keep --scope-decided-by user" in resumed.recovery_command()

    # A decider is adopted on its own when an earlier runner saved only the decision.
    del persisted["config"]["scope_decided_by"]
    (review_dir / "state.json").write_text(json.dumps(persisted))
    again = module.Runner(args_resume, review_dir)
    again.initialize()
    assert again.state["config"]["scope_decided_by"] == "user"


def test_the_marker_records_who_decided_with_the_decision_last(
    controller: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    posted = start(
        controller,
        monkeypatch,
        tmp_path,
        signals(files=["vendor/bundle.js"]),
        "--scope-decision",
        "keep",
        "--scope-decided-by",
        "herder",
    )
    record = controller._run_records(posted)[0]
    assert record["content"].startswith(
        "<!-- local-review-scope:v1 behaviour-commits=0 missing-patch-files=1 "
        "by=herder decision=keep -->\n\n"
    )


def test_a_decider_without_a_decision_is_refused(
    controller: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    with pytest.raises(controller.HandoffError, match="requires --scope-decision"):
        start(controller, monkeypatch, tmp_path, signals(), "--scope-decided-by", "herder")


def test_a_herder_split_is_refused_before_publication(
    controller: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    with pytest.raises(controller.HandoffError, match="a split is the user's"):
        start(
            controller, monkeypatch, tmp_path, signals(commits=6),
            "--scope-decision", "split", "--scope-decided-by", "herder",
        )
    record = controller._run_records(
        start(
            controller, monkeypatch, tmp_path, signals(commits=6),
            "--scope-decision", "split", "--scope-decided-by", "user",
        )
    )[0]
    assert "by=user decision=split" in record["content"]


def test_omitted_decider_preserves_legacy_restart_fingerprint(controller: ModuleType) -> None:
    argv = [
        "start-run", "--repo", "example/repo", "--pr", "1", "--head", HEAD,
        "--base", BASE, "--tier", "deep", "--authorization-file", "authorization.txt",
        "--restart", "--restart-approval-id", "c" * 16, "--scope-decision", "keep",
    ]
    # The transaction fingerprint includes every parsed field except handler.
    parser = controller._parser()
    assert "scope_decided_by" not in vars(parser.parse_args(argv))
    assert vars(parser.parse_args([*argv, "--scope-decided-by", "user"]))["scope_decided_by"] == "user"


def approved_start(
    controller: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    record: dict[str, Any],
    *,
    stops: tuple[str, ...] = (),
    **scope: Any,
) -> SimpleNamespace | None:
    """Run `_start_run`'s approval check against a synthetic approval record."""
    started: list[SimpleNamespace] = []

    class Helper:
        ApprovalError = RuntimeError
        reserved: list[str] = []

        @staticmethod
        def _policy_report() -> dict[str, Any]:
            return {"installed": True, "configured": {}, "stops": list(stops)}

        @staticmethod
        def restart_transaction(*args: Any) -> str:
            return str(args[-1]({"deep": False, **record}, Helper.reserved.append))

    monkeypatch.setattr(controller, "_restart_helper", lambda: Helper)
    monkeypatch.setattr(controller, "_start_run_checked", started.append)
    authorization = tmp_path / "authorization.txt"
    authorization.write_text("Restart the reviewed change.")
    args = SimpleNamespace(
        repo="example/repo", pr=1, head=HEAD, base=BASE, tier="deep", restart=True,
        restart_approval_id="c" * 16, authorization_file=str(authorization), **scope,
    )
    controller._start_run(args)
    if not started:
        return None
    started[0].reserved = Helper.reserved
    return started[0]


@pytest.mark.parametrize("source", ["user-approval", "autonomy-policy"])
def test_an_approval_without_a_scope_admits_a_herder_keep(
    controller: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, source: str
) -> None:
    record = {"scope_decision": None, "source": source}
    assert approved_start(controller, monkeypatch, tmp_path, record)
    started = approved_start(
        controller, monkeypatch, tmp_path, record,
        scope_decision="keep", scope_decided_by="herder",
    )
    assert started and started.scope_decision == "keep"
    started.restart_reserve("e" * 64)
    with pytest.raises(controller.HandoffError, match="admits only a herder keep"):
        approved_start(controller, monkeypatch, tmp_path, record, scope_decision="split")


@pytest.mark.parametrize("source", ["user-approval", "autonomy-policy"])
def test_scope_stop_blocks_added_herder_keep_before_reservation(
    controller: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, source: str
) -> None:
    started = approved_start(
        controller, monkeypatch, tmp_path, {"scope_decision": None, "source": source},
        stops=("scope-decision",), scope_decision="keep", scope_decided_by="herder",
    )
    assert started
    with pytest.raises(controller.HandoffError, match="scope-decision stop"):
        started.restart_reserve("e" * 64)


def test_a_recorded_scope_binds_the_restart(
    controller: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    user = {"scope_decision": "keep", "source": "user-approval"}
    with pytest.raises(controller.HandoffError, match="differs from the restart approval"):
        approved_start(controller, monkeypatch, tmp_path, user)
    with pytest.raises(controller.HandoffError, match="not the herder"):
        approved_start(
            controller, monkeypatch, tmp_path, user,
            scope_decision="keep", scope_decided_by="herder",
        )
    assert approved_start(
        controller, monkeypatch, tmp_path, user,
        scope_decision="keep", scope_decided_by="user",
    )
    # A policy record's keep is the herder's own assessment under full auto.
    policy = {"scope_decision": "keep", "source": "autonomy-policy"}
    assert approved_start(
        controller, monkeypatch, tmp_path, policy,
        scope_decision="keep", scope_decided_by="herder",
    )


def test_a_policy_restart_refuses_a_self_asserted_user_decider(
    controller: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    for recorded in (None, "keep"):
        with pytest.raises(controller.HandoffError, match="carries no user scope decision"):
            approved_start(
                controller, monkeypatch, tmp_path,
                {"scope_decision": recorded, "source": "autonomy-policy"},
                stops=("scope-decision",), scope_decision="keep", scope_decided_by="user",
            )


@pytest.mark.parametrize("decider", [{"scope_decided_by": "herder"}, {}])
def test_scope_stop_blocks_any_keep_the_user_did_not_make(
    controller: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    decider: dict[str, str],
) -> None:
    started = approved_start(
        controller, monkeypatch, tmp_path, {"scope_decision": None, "source": "user-approval"},
        stops=("scope-decision",), scope_decision="keep", **decider,
    )
    assert started
    with pytest.raises(controller.HandoffError, match="scope-decision stop"):
        started.restart_reserve("e" * 64)


def test_scope_stop_reserves_the_users_own_keep(
    controller: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    started = approved_start(
        controller, monkeypatch, tmp_path, {"scope_decision": None, "source": "user-approval"},
        stops=("scope-decision",), scope_decision="keep", scope_decided_by="user",
    )
    assert started
    started.restart_reserve("e" * 64)
    assert started.reserved == ["e" * 64]


@pytest.mark.parametrize(
    ("decider", "reserved", "refused"),
    [
        (["--scope-decided-by", "herder"], True, True),
        (["--scope-decided-by", "user"], True, False),
        # No decider is not the user: the same test the approval path applies.
        ([], True, True),
        # With the stop off, every documented form, and an omitted decider, still starts.
        (["--scope-decided-by", "herder"], False, False),
        (["--scope-decided-by", "user"], False, False),
        ([], False, False),
    ],
)
def test_scope_stop_on_a_first_run_refuses_any_keep_the_user_did_not_make(
    controller: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    decider: list[str], reserved: bool, refused: bool,
) -> None:
    args = ("--scope-decision", "keep", *decider)
    posted: list[dict[str, Any]] = []
    if refused:
        with pytest.raises(controller.HandoffError, match="scope-decision stop"):
            start(
                controller, monkeypatch, tmp_path, signals(commits=6), *args,
                reserved=reserved, posted=posted,
            )
        assert posted == []
    else:
        start(
            controller, monkeypatch, tmp_path, signals(commits=6), *args,
            reserved=reserved, posted=posted,
        )
        assert len(posted) == 1


@pytest.mark.parametrize(
    ("report", "reserved"),
    [
        ({"installed": False, "stops": []}, False),
        ({"installed": True, "stops": []}, True),
        ({"installed": True, "configured": {}, "stops": []}, False),
        ({"installed": True, "configured": {}, "stops": ["scope-decision"]}, True),
    ],
)
def test_unreadable_installed_policy_reserves_the_scope(
    controller: ModuleType, report: dict[str, Any], reserved: bool
) -> None:
    helper = SimpleNamespace(_policy_report=lambda: report)
    assert controller._scope_reserved_for_user(helper) is reserved


def _derived_base(tmp_path: Path, manifest: str) -> str:
    import subprocess

    repo = tmp_path / "clone"
    (repo / ".review").mkdir(parents=True)
    (repo / ".review/derived-artifacts.json").write_text(manifest)
    for args in (
        ["init", "-q"],
        ["add", "-A"],
        ["-c", "user.name=Test", "-c", "user.email=test@example.invalid",
         "-c", "commit.gpgsign=false", "commit", "-qm", "base"],
    ):
        subprocess.run(["git", "-C", str(repo), *args], check=True)
    return subprocess.check_output(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], text=True
    ).strip()


@pytest.mark.parametrize(
    ("manifest_changed", "manifest", "expected"),
    [
        (False, "declared", ["scripts/large.sh"]),
        (True, "declared", ["scripts/large.sh", "vendor-bundle.js"]),
        (False, "malformed", ["scripts/large.sh", "vendor-bundle.js"]),
        (False, "array", ["scripts/large.sh", "vendor-bundle.js"]),
        (False, "incomplete", ["scripts/large.sh", "vendor-bundle.js"]),
        (True, "renamed", ["scripts/large.sh", "vendor-bundle.js"]),
    ],
)
def test_signals_leave_out_declared_derived_paths(
    controller: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    manifest_changed: bool,
    manifest: str,
    expected: list[str],
) -> None:
    text = (
        json.dumps({
            "version": 1,
            "artifacts": [{
                "name": "bundle", "paths": ["vendor-bundle.js"],
                "sources": ["src/"], "checks": ["Build"],
            }],
        })
        if manifest in ("declared", "renamed")
        else {
            "malformed": "{not json",
            "array": "[]",
            "incomplete": '{"version":1,"artifacts":[{"paths":["vendor-bundle.js"]}]}',
        }[manifest]
    )
    base_sha = _derived_base(tmp_path, text)
    monkeypatch.chdir(tmp_path / "clone")
    files = [
        {"filename": "scripts/large.sh", "status": "modified", "additions": 900, "deletions": 0},
        {"filename": "vendor-bundle.js", "status": "modified", "additions": 900, "deletions": 900},
    ]
    if manifest == "renamed":
        files.append({
            "filename": "old.json", "status": "renamed",
            "previous_filename": ".review/derived-artifacts.json",
            "additions": 0, "deletions": 0,
        })
    elif manifest_changed:
        files.append({
            "filename": ".review/derived-artifacts.json", "status": "modified",
            "additions": 1, "deletions": 1, "patch": "@@",
        })

    def output(args: list[str], payload: Any = None) -> Any:
        if "/commits?" in args[-1]:
            return [[]]
        if "/files?" in args[-1]:
            return [files]
        return {"commits": 0, "changed_files": len(files), "base": {"sha": base_sha}}

    monkeypatch.setattr(controller, "_json_output", output)
    assert controller._scope_signals("example/repo", 1)["missing_patch_files"] == expected
