"""Auto-detection of out-of-band approval files (approve-restart / approve-transition) by horch (#853)."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import threading
import time
from datetime import timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.usefixtures("offline_github")

REPO = "acme/widgets"
OTHER_REPO = "acme/other"
HEAD = "a" * 40
RUN_ID = "b" * 64
HORCH_SCRIPT = ROOT / "prompts/skills/horch/scripts/completion-events.py"
WAITING_SCRIPT = ROOT / "prompts/skills/horch/scripts/waiting.py"
HERD_CONFIG_SCRIPT = ROOT / "prompts/skills/hreview/scripts/herd-config.py"


def _load(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ce = _load("horch_ce_approval", HORCH_SCRIPT)
herd = _load("herd_config_approval", HERD_CONFIG_SCRIPT)


@pytest.fixture(autouse=True)
def isolated_xdg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("TMPDIR", str(tmp_path / "tmp"))
    return tmp_path


def _horch_inbox(root: Path, repo: str = REPO, workspace: str = "main") -> Any:
    flat = repo.replace("/", "__")
    return ce.Inbox(root / "cache" / "activeloom-herd" / flat / "horch" / workspace / "events")


def test_completion_events_validates_approval_kind() -> None:
    for outcome in ("restart-approved", "transition-approved"):
        event = ce.build_event(
            kind="approval",
            repo=REPO,
            outcome=outcome,
            pr=42,
            head=HEAD,
            run_id="0123456789abcdef",
            source="herd-config",
        )
        assert event["kind"] == "approval"
        assert event["outcome"] == outcome
        assert event["pr"] == 42 and event["head"] == HEAD

    # Distinct approval IDs at the same head produce distinct event IDs.
    first = ce.build_event(kind="approval", repo=REPO, outcome="restart-approved", pr=42, head=HEAD, run_id="1" * 16)
    second = ce.build_event(kind="approval", repo=REPO, outcome="restart-approved", pr=42, head=HEAD, run_id="2" * 16)
    assert first["id"] != second["id"]

    with pytest.raises(ce.EventError, match="invalid outcome for approval"):
        ce.build_event(kind="approval", repo=REPO, outcome="ready", pr=42, head=HEAD)
    with pytest.raises(ce.EventError, match="pr required"):
        ce.build_event(kind="approval", repo=REPO, outcome="restart-approved", issue=42)
    with pytest.raises(ce.EventError, match="head required"):
        ce.build_event(kind="approval", repo=REPO, outcome="restart-approved", pr=42)


def test_approve_restart_emits_event_to_active_repo_inboxes_only(isolated_xdg: Path) -> None:
    ws_a = _horch_inbox(isolated_xdg, REPO, "ws-a")
    ws_b = _horch_inbox(isolated_xdg, REPO, "ws-b")
    other = _horch_inbox(isolated_xdg, OTHER_REPO, "ws-a")

    record = herd.approve_restart(REPO, 42, HEAD, 4, False, None, "restart 42\n")

    for inbox in (ws_a, ws_b):
        pending = inbox.pending()
        assert pending["invalid"] == 0 and len(pending["events"]) == 1
        event = pending["events"][0]
        assert event["kind"] == "approval"
        assert event["outcome"] == "restart-approved"
        assert event["repo"] == REPO
        assert event["pr"] == 42
        assert event["head"] == HEAD
        assert event["run_id"] == record["id"]
        assert event["source"] == "herd-config"

    assert other.pending() == {"events": [], "invalid": 0}


def test_approve_transition_emits_event_and_check_transition_verifies(
    isolated_xdg: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    inbox = _horch_inbox(isolated_xdg, REPO, "main")
    phrase = herd.transition_phrase(42, 101, "alice", "bob", HEAD)
    record = herd.approve_transition(REPO, 42, HEAD, RUN_ID, 101, "alice", "bob", 4, phrase)

    pending = inbox.pending()["events"]
    assert len(pending) == 1
    assert pending[0]["kind"] == "approval"
    assert pending[0]["outcome"] == "transition-approved"
    assert pending[0]["pr"] == 42
    assert pending[0]["head"] == HEAD
    assert pending[0]["run_id"] == record["id"]

    # check-transition verifies the approval on disk (exit 0) and rejects mismatches/expiry (exit 4).
    assert herd.main(["check-transition", "--repo", REPO, "--pr", "42", "--head", HEAD]) == 0
    checked = json.loads(capsys.readouterr().out)
    assert checked["id"] == record["id"]
    assert herd.main(["check-transition", "--repo", REPO, "--pr", "42", "--head", "f" * 40]) == 4
    capsys.readouterr()

    later = herd._now() + timedelta(hours=5)
    monkeypatch.setattr(herd, "_now", lambda: later)
    assert herd.main(["check-transition", "--repo", REPO, "--pr", "42", "--head", HEAD]) == 4


@pytest.mark.parametrize(("field", "value"), [("run_id", None), ("from_actor", "bob"), ("to_actor", [])])
def test_transition_discovery_rejects_invalid_identity(field: str, value: Any) -> None:
    phrase = herd.transition_phrase(42, 101, "alice", "bob", HEAD)
    record = herd.approve_transition(REPO, 42, HEAD, RUN_ID, 101, "alice", "bob", 4, phrase)
    path = Path(record.pop("path"))
    record["binding"][field] = value
    path.write_text(json.dumps(record))
    with pytest.raises(herd.ApprovalError):
        herd.check_transition(REPO, 42, HEAD)


def test_transition_resume_selects_exact_run_comment(capsys: pytest.CaptureFixture[str]) -> None:
    for comment in (101, 102):
        phrase = herd.transition_phrase(42, comment, "alice", "bob", HEAD)
        record = herd.approve_transition(REPO, 42, HEAD, RUN_ID, comment, "alice", "bob", 4, phrase)
    args = ["check-transition", "--repo", REPO, "--pr", "42", "--head", HEAD, "--run-comment-id", "101"]
    assert herd.main(args) == 0
    assert json.loads(capsys.readouterr().out)["binding"]["run_comment_id"] == 101
    assert herd.main([*args, "--approval-id", record["id"]]) == 4


def test_check_transition_pending_consumed_supersedes_and_invalid_args(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Invalid run_comment_id fails fast with UsageError (exit 2), including bool for Python callers.
    assert herd.main(["check-transition", "--repo", REPO, "--pr", "42", "--head", HEAD, "--run-comment-id", "0"]) == 2
    capsys.readouterr()
    with pytest.raises(herd.UsageError):
        herd.check_transition(REPO, 42, HEAD, run_comment_id=True)

    # Pending (intent set, used None) surfaces a pending-transaction diagnostic instead of "no valid".
    phrase = herd.transition_phrase(42, 101, "alice", "bob", HEAD)
    record = herd.approve_transition(REPO, 42, HEAD, RUN_ID, 101, "alice", "bob", 4, phrase)
    path = Path(record.pop("path"))
    record["intent"] = "d" * 64
    path.write_text(json.dumps(record))
    assert herd.main(["check-transition", "--repo", REPO, "--pr", "42", "--head", HEAD]) == 4
    err = capsys.readouterr().err
    assert "transition transaction pending" in err and record["id"] in err

    # Consumed (used set) is rejected as no valid transition approval.
    record["used"] = record["binding"]["created"]
    path.write_text(json.dumps(record))
    assert herd.main(["check-transition", "--repo", REPO, "--pr", "42", "--head", HEAD]) == 4
    assert "no valid transition approval" in capsys.readouterr().err

    # Non-canonical filename is rejected even with a valid record body.
    supersedes = "c" * 64
    sup_phrase = herd.transition_phrase(42, 102, "alice", "bob", HEAD, supersedes)
    sup_record = herd.approve_transition(REPO, 42, HEAD, RUN_ID, 102, "alice", "bob", 4, sup_phrase, supersedes)
    sup_path = Path(sup_record["path"])
    forged = sup_path.with_name(f"transition-42-102-{HEAD}-forged.json")
    sup_path.rename(forged)
    assert herd.main(["check-transition", "--repo", REPO, "--pr", "42", "--head", HEAD, "--run-comment-id", "102"]) == 4
    capsys.readouterr()

    # Canonical superseding transition record is accepted.
    forged.rename(sup_path)
    assert herd.main(["check-transition", "--repo", REPO, "--pr", "42", "--head", HEAD, "--run-comment-id", "102"]) == 0
    checked = json.loads(capsys.readouterr().out)
    assert checked["id"] == sup_record["id"]
    assert checked["binding"]["supersedes"] == supersedes


def test_failed_confirmation_emits_no_event(isolated_xdg: Path) -> None:
    inbox = _horch_inbox(isolated_xdg, REPO, "main")
    with pytest.raises(herd.UsageError):
        herd.approve_restart(REPO, 42, HEAD, 4, False, None, "wrong\n")
    with pytest.raises(herd.UsageError):
        herd.approve_transition(REPO, 42, HEAD, RUN_ID, 101, "alice", "bob", 4, "wrong\n")
    assert inbox.pending() == {"events": [], "invalid": 0}


def test_waiter_wakes_immediately_on_approve_restart(isolated_xdg: Path) -> None:
    inbox = _horch_inbox(isolated_xdg, REPO, "main")
    result: dict[str, Any] = {}

    def waiter() -> None:
        started = time.monotonic()
        result["found"] = inbox.wait(timeout=30, interval=0.05)
        result["elapsed"] = time.monotonic() - started

    thread = threading.Thread(target=waiter)
    thread.start()
    time.sleep(0.15)
    record = herd.approve_restart(REPO, 42, HEAD, 4, False, None, "restart 42\n")
    thread.join(timeout=10)

    assert not thread.is_alive()
    assert result["elapsed"] < 5
    events = result["found"]["events"]
    assert len(events) == 1
    assert events[0]["kind"] == "approval"
    assert events[0]["outcome"] == "restart-approved"
    assert events[0]["run_id"] == record["id"]


def test_offline_approval_stays_on_disk_and_is_picked_up_on_resume_reconcile(isolated_xdg: Path) -> None:
    # 1. No horch inbox exists when the owner runs approve-restart (horch is offline).
    horch_root = isolated_xdg / "cache" / "activeloom-herd" / "acme__widgets" / "horch"
    assert not horch_root.exists()

    record = herd.approve_restart(REPO, 42, HEAD, 4, False, None, "restart 42\n")
    assert Path(record["path"]).is_file()
    # Offline emission does not create phantom horch directories.
    assert not horch_root.exists()

    # 2. Later, horch resumes with a waiting ledger holding a restart-approval item and reconciles.
    state_dir = horch_root / "main"
    state_dir.mkdir(parents=True, mode=0o700)

    fake_bin = isolated_xdg / "bin"
    fake_bin.mkdir()
    badge_log = isolated_xdg / "badge.log"

    herdr = fake_bin / "herdr"
    herdr.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        f"log = open({str(badge_log)!r}, 'a')\n"
        "log.write(' '.join(sys.argv[1:]) + '\\n')\n"
        "log.close()\n"
        "if sys.argv[1:3] == ['agent', 'list']:\n"
        "    print(json.dumps({'result': {'agents': [{'pane_id': 'w1:p1', 'name': 'horch', 'workspace_id': 'w1'}]}}))\n"
        "else:\n"
        "    print(json.dumps({'ok': True}))\n"
    )
    herdr.chmod(0o755)

    gh = fake_bin / "gh"
    gh.write_text(
        "#!/usr/bin/env python3\n"
        "import json\n"
        f"print(json.dumps({{'data': {{'repository': {{'p42': {{'state': 'OPEN', 'isDraft': True, 'headRefOid': {HEAD!r}, 'mergeable': 'MERGEABLE', 'mergeStateStatus': 'CLEAN', 'statusCheckRollup': None}}}}}}}}))\n"
    )
    gh.chmod(0o755)

    handoff = isolated_xdg / "fake-handoff.py"
    handoff.write_text(
        "#!/usr/bin/env python3\n"
        "import json\n"
        "print(json.dumps({'run_id': 'run-1', 'state': 'ended', 'transition_required': False, 'scope_decision_required': False}))\n"
    )
    handoff.chmod(0o755)

    env = {**os.environ, "PATH": f"{fake_bin}:{os.environ['PATH']}"}
    owner = [
        "--state-dir", str(state_dir),
        "--repo", REPO,
        "--workspace", "main",
        "--workspace-id", "w1",
        "--owner-pane", "w1:p1",
        "--owner-agent", "horch",
    ]

    raised = subprocess.run(
        [
            sys.executable, "-I", str(WAITING_SCRIPT), "raise", *owner,
            "--kind", "review", "--reason", "restart-approval",
            "--target-type", "pr", "--target", "42",
            "--head", HEAD, "--run-id", "run-1",
        ],
        capture_output=True, text=True, env=env, check=False,
    )
    assert raised.returncode == 0, raised.stdout + raised.stderr
    item_id = json.loads(raised.stdout)["id"]

    reconciled = subprocess.run(
        [
            sys.executable, "-I", str(WAITING_SCRIPT), "reconcile", *owner,
            "--herd-config", str(HERD_CONFIG_SCRIPT),
            "--handoff", str(handoff),
        ],
        capture_output=True, text=True, env=env, check=False,
    )
    assert reconciled.returncode == 0, reconciled.stdout + reconciled.stderr
    payload = json.loads(reconciled.stdout)
    assert any(entry["id"] == item_id and entry["code"] == "restart-approved" for entry in payload["resolved"])
    assert payload["count"] == 0
    assert "--clear-token horch_waiting" in badge_log.read_text()


def test_unsafe_inbox_never_fails_approval(isolated_xdg: Path, capsys: pytest.CaptureFixture[str]) -> None:
    good = _horch_inbox(isolated_xdg, REPO, "good")
    horch_root = isolated_xdg / "cache" / "activeloom-herd" / "acme__widgets" / "horch"
    bad_ws = horch_root / "bad"
    bad_ws.mkdir(parents=True)
    bad_events = bad_ws / "events"
    bad_events.mkdir(mode=0o777)
    bad_events.chmod(0o777)

    # Symlinked events dir pointing to a private 0o700 target outside horch must be skipped.
    symlink_target = isolated_xdg / "outside-events"
    symlink_target.mkdir(mode=0o700)
    symlink_target.chmod(0o700)
    sym_ws = horch_root / "sym"
    sym_ws.mkdir(parents=True)
    (sym_ws / "events").symlink_to(symlink_target)

    # Private 0o700 events dir with unsafe 0o777 pending subdir triggers Inbox.record() error isolation.
    broken_ws = horch_root / "broken"
    broken_events = broken_ws / "events"
    broken_events.mkdir(parents=True, mode=0o700)
    broken_events.chmod(0o700)
    broken_pending = broken_events / "pending"
    broken_pending.mkdir(mode=0o777)
    broken_pending.chmod(0o777)

    record = herd.approve_restart(REPO, 42, HEAD, 4, False, None, "restart 42\n")
    assert Path(record["path"]).is_file()
    assert len(good.pending()["events"]) == 1
    assert list(symlink_target.iterdir()) == []
    assert "warning: approval recorded, but 1 of 2 horch inboxes were not notified" in capsys.readouterr().err


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory modes")
def test_unreadable_workspace_never_fails_approval(
    isolated_xdg: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    good = _horch_inbox(isolated_xdg, REPO, "good")
    locked = isolated_xdg / "cache" / "activeloom-herd" / "acme__widgets" / "horch" / "bad"
    locked.mkdir()
    locked.chmod(0)
    try:
        record = herd.approve_restart(REPO, 42, HEAD, 4, False, None, "restart 42\n")
    finally:
        locked.chmod(0o700)
    assert Path(record["path"]).is_file()
    assert len(good.pending()["events"]) == 1
    assert capsys.readouterr().err == ""


def test_missing_event_helper_warns_and_keeps_approval(
    isolated_xdg: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _horch_inbox(isolated_xdg, REPO, "main")
    monkeypatch.setattr(herd, "__file__", str(isolated_xdg / "skills" / "hreview" / "scripts" / "herd-config.py"))
    record = herd.approve_restart(REPO, 42, HEAD, 4, False, None, "restart 42\n")
    assert Path(record["path"]).is_file()
    assert "1 of 1 horch inboxes were not notified (FileNotFoundError" in capsys.readouterr().err


@pytest.mark.parametrize("root", [".claude", ".codex", ".agents"])
def test_horch_skill_documents_approval_autopickup_without_chat_reply(root: str) -> None:
    horch = (ROOT / root / "skills/horch/SKILL.md").read_text()
    assert "and then tell you to continue" not in horch
    assert "include the restart words" not in horch
    assert "do not ask the user to reply in chat or type `--restart` after running it" in horch
    assert "--kind approval" in horch
    assert "restart-approved" in horch
    assert "transition-approved" in horch
    assert "check-transition --repo $repo --pr <n> --head <head>" in horch
    assert "--approval-id <run_id>" in horch
    assert "$W resolve --id <id>" in horch
    assert "offline" in horch.lower()
    assert "matching open wait in this workspace" in horch
    assert "--run-comment-id <run_comment_id>" in horch
    assert "to the approval `id`" in horch
    assert "only after verified publication" in horch
    assert "`chain-exhausted`, `scope-decision`, or `chain-blocked` on an ended run" in horch
    assert "only a record whose `scope_decision` is `keep`" in horch
    assert "still pending in `state.md`" in horch
    assert "rerun the saved `transition-run` command" in horch
