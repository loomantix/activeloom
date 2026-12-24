"""Contract for horch's completion-event inbox (`horch/scripts/completion-events.py`)."""

from __future__ import annotations

import contextlib
import fcntl
import importlib.util
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "prompts/skills/horch/scripts/completion-events.py"
ROOTS = [ROOT / root / "skills/horch/scripts/completion-events.py" for root in (".claude", ".codex", ".agents")]
REPO = "example-org/example-repo"
HEAD = "a" * 40


def load(path: Path = SOURCE) -> ModuleType:
    spec = importlib.util.spec_from_file_location("horch_completion_events", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ce = load()


def run(script: Path, inbox: Path, *args: str, timeout: float = 30) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", str(script), "--inbox", str(inbox), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def build_args(pr: int = 7, outcome: str = "pr-opened") -> list[str]:
    return ["record", "--kind", "build", "--repo", REPO, "--issue", "3", "--pr", str(pr),
            "--head", HEAD, "--outcome", outcome, "--source", "i3-build"]


@pytest.mark.parametrize("script", ROOTS, ids=lambda p: p.parts[-5])
def test_every_harness_root_ships_the_source_and_round_trips(script: Path, tmp_path: Path) -> None:
    assert script.read_bytes() == SOURCE.read_bytes()
    assert os.access(script, os.X_OK)
    inbox = tmp_path / "events"
    recorded = run(script, inbox, *build_args())
    assert recorded.returncode == 0, recorded.stdout
    eid = json.loads(recorded.stdout)["id"]
    assert json.loads(recorded.stdout)["status"] == "recorded"

    pending = json.loads(run(script, inbox, "pending").stdout)
    assert [event["id"] for event in pending["events"]] == [eid]
    assert pending["events"][0]["pr"] == 7 and pending["events"][0]["head"] == HEAD

    woke = run(script, inbox, "wait", "--timeout", "5", "--interval", "0.1")
    assert woke.returncode == 0 and json.loads(woke.stdout)["events"][0]["id"] == eid

    acked = run(script, inbox, "ack", "--id", eid)
    assert json.loads(acked.stdout) == {"id": eid, "status": "acknowledged"}
    assert json.loads(run(script, inbox, "pending").stdout) == {"events": [], "invalid": 0}


def test_event_is_durable_before_it_is_visible_to_waiters(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    inbox = ce.Inbox(tmp_path / "events")
    order: list[str] = []
    real_fsync, real_link = os.fsync, os.link

    def fsync(fd: int) -> None:
        order.append("fsync")
        real_fsync(fd)

    def link(src: str, dst: os.PathLike[str] | str) -> None:
        # The source is complete and parseable at the moment it becomes visible.
        assert ce.validate(json.loads(Path(src).read_text()))
        order.append("link")
        real_link(src, dst)

    monkeypatch.setattr(ce.os, "fsync", fsync)
    monkeypatch.setattr(ce.os, "link", link)
    event = ce.build_event(kind="build", repo=REPO, outcome="pr-opened", issue=3, pr=7, head=HEAD)
    assert inbox.record(event) == "recorded"
    assert order.index("fsync") < order.index("link")


def test_failed_persistence_never_wakes_a_waiter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    inbox = ce.Inbox(tmp_path / "events")

    def broken_fsync(fd: int) -> None:
        raise OSError(5, "I/O error")

    monkeypatch.setattr(ce.os, "fsync", broken_fsync)
    event = ce.build_event(kind="build", repo=REPO, outcome="pr-opened", issue=3, pr=7, head=HEAD)
    with pytest.raises(OSError):
        inbox.record(event)
    assert inbox.wait(timeout=0.3, interval=0.05) is None
    assert list(inbox.pending_dir.iterdir()) == [] and list(inbox.tmp_dir.iterdir()) == []


def test_waiter_wakes_promptly_on_a_new_event(tmp_path: Path) -> None:
    inbox = ce.Inbox(tmp_path / "events")
    result: dict[str, object] = {}

    def waiter() -> None:
        started = time.monotonic()
        result["found"] = inbox.wait(timeout=30, interval=0.05)
        result["elapsed"] = time.monotonic() - started

    thread = threading.Thread(target=waiter)
    thread.start()
    time.sleep(0.2)
    event = ce.build_event(kind="review-run", repo=REPO, outcome="converged", pr=7, head=HEAD, run_id="run-1")
    inbox.record(event)
    thread.join(timeout=10)
    assert not thread.is_alive()
    assert result["found"]["events"] == [event]  # type: ignore[index]
    assert result["elapsed"] < 5  # type: ignore[operator]


def test_delivery_requires_a_durable_pending_link(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    inbox = ce.Inbox(tmp_path / "events")
    event = ce.build_event(kind="build", repo=REPO, outcome="question", issue=3)
    with monkeypatch.context() as patch:
        def fail_sync(path: Path) -> None:
            assert path == inbox.pending_dir
            raise OSError("directory sync failed")

        patch.setattr(ce, "_fsync_dir", fail_sync)
        with pytest.raises(OSError):
            inbox.record(event)
        with pytest.raises(OSError):
            inbox.wait(timeout=1, interval=0.1)
        with pytest.raises(OSError):
            inbox.record(event)
    assert inbox.pending()["events"] == [event]


def test_ack_retry_syncs_destination_before_removing_source(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    inbox = ce.Inbox(tmp_path / "events")
    event = ce.build_event(kind="build", repo=REPO, outcome="question", issue=3)
    inbox.record(event)
    with monkeypatch.context() as patch:
        def fail_sync(path: Path) -> None:
            assert path == inbox.acked_dir
            raise OSError("directory sync failed")

        patch.setattr(ce, "_fsync_dir", fail_sync)
        for _ in range(2):
            with pytest.raises(OSError):
                inbox.ack(event["id"])
            assert (inbox.pending_dir / (event["id"] + ".json")).exists()
    assert inbox.ack(event["id"]) == "already-acknowledged"
    assert inbox.pending()["events"] == []


def test_duplicate_and_replayed_events_change_nothing(tmp_path: Path) -> None:
    inbox = ce.Inbox(tmp_path / "events")
    first = ce.build_event(kind="build", repo=REPO, outcome="pr-opened", issue=3, pr=7, head=HEAD, at="2026-01-01T00:00:00Z")
    replay = ce.build_event(kind="build", repo=REPO, outcome="pr-opened", issue=3, pr=7, head=HEAD,
                            source="i3-build", at="2026-01-01T00:05:00Z")
    assert first["id"] == replay["id"]
    assert inbox.record(first) == "recorded"
    assert inbox.record(replay) == "duplicate"
    assert inbox.pending()["events"] == [first]

    assert inbox.ack(first["id"]) == "acknowledged"
    snapshot = sorted(p.name for p in inbox.acked_dir.iterdir())
    assert inbox.ack(first["id"]) == "already-acknowledged"
    # A replay after acknowledgement does not re-open the event or wake a waiter.
    assert inbox.record(replay) == "duplicate"
    assert inbox.pending() == {"events": [], "invalid": 0}
    assert inbox.wait(timeout=0.2, interval=0.05) is None
    assert sorted(p.name for p in inbox.acked_dir.iterdir()) == snapshot

    moved = ce.build_event(kind="build", repo=REPO, outcome="pr-opened", issue=3, pr=7, head="b" * 40)
    assert moved["id"] != first["id"]
    assert inbox.record(moved) == "recorded"


def _race_recorders(inbox: Any, monkeypatch: pytest.MonkeyPatch, count: int = 6) -> list[str]:
    """Start `count` recorders of one event together, each pausing between its duplicate check and its link."""
    real_mkstemp = ce.tempfile.mkstemp

    def slow_mkstemp(*args: Any, **kwargs: Any) -> tuple[int, str]:
        time.sleep(0.2)  # Every unlocked recorder passes the duplicate check inside this window.
        fd, path = real_mkstemp(*args, **kwargs)
        return fd, str(path)

    monkeypatch.setattr(ce.tempfile, "mkstemp", slow_mkstemp)
    event = ce.build_event(kind="build", repo=REPO, outcome="pr-opened", issue=3, pr=7, head=HEAD)
    barrier = threading.Barrier(count)
    outcomes: list[str] = []

    def recorder() -> None:
        barrier.wait()
        try:
            outcomes.append(inbox.record(event))
        except OSError as error:
            outcomes.append(f"error {error.errno}")

    threads = [threading.Thread(target=recorder) for _ in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    return sorted(outcomes)


def test_concurrent_recorders_persist_one_event(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    inbox = ce.Inbox(tmp_path / "events")
    assert _race_recorders(inbox, monkeypatch) == ["duplicate"] * 5 + ["recorded"]
    assert len(inbox.pending()["events"]) == 1


def test_the_concurrency_race_needs_the_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # The same race with the lock disabled must break, or the test above proves nothing about the lock.
    inbox = ce.Inbox(tmp_path / "events")
    monkeypatch.setattr(inbox, "_lock", contextlib.nullcontext)
    assert _race_recorders(inbox, monkeypatch) != ["duplicate"] * 5 + ["recorded"]


def test_a_stuck_lock_holder_times_out_without_changing_the_inbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    inbox = ce.Inbox(tmp_path / "events")
    event = ce.build_event(kind="build", repo=REPO, outcome="question", issue=3)
    inbox.record(event)
    planted = inbox.pending_dir / ("1" * 32 + ".json")
    planted.write_text("{}")
    monkeypatch.setattr(ce, "LOCK_TIMEOUT_SECONDS", 0.3)
    holder = os.open(inbox.root / ".lock", os.O_RDWR)
    try:
        fcntl.flock(holder, fcntl.LOCK_EX)
        commands = [build_args(pr=8), ["ack", "--id", event["id"]], ["wait", "--timeout", "5", "--interval", "0.1"]]
        for command in commands:
            started = time.monotonic()
            assert ce.main(["--inbox", str(inbox.root), *command]) == 2
            assert time.monotonic() - started < 3
            assert json.loads(capsys.readouterr().out) == {"status": "invalid", "reason": "inbox lock timeout"}
    finally:
        os.close(holder)
    assert sorted(p.name for p in inbox.pending_dir.iterdir()) == sorted([f"{event['id']}.json", planted.name])
    assert list(inbox.acked_dir.iterdir()) == [] and list(inbox.quarantine_dir.iterdir()) == []
    assert inbox.ack(event["id"]) == "acknowledged"


def test_the_default_lock_timeout_is_bounded() -> None:
    assert 0 < ce.LOCK_TIMEOUT_SECONDS <= 30


def test_a_same_head_event_without_a_new_run_id_is_left_to_the_watchdog(tmp_path: Path) -> None:
    inbox = ce.Inbox(tmp_path / "events")
    first = ce.build_event(kind="build", repo=REPO, outcome="question", issue=3, at="2026-01-01T00:00:00Z")
    assert inbox.record(first) == "recorded"
    assert inbox.ack(first["id"]) == "acknowledged"
    # A second question from the same build carries the same identity: it is a duplicate and wakes nothing.
    second = ce.build_event(kind="build", repo=REPO, outcome="question", issue=3, source="i3-build",
                            at="2026-01-01T01:00:00Z")
    assert inbox.record(second) == "duplicate"
    assert inbox.wait(timeout=0.2, interval=0.05) is None
    # A new run ID is what makes a same-kind, same-head event distinct.
    rerun = ce.build_event(kind="review-run", repo=REPO, outcome="ended", pr=7, head=HEAD, run_id="run-1")
    assert inbox.record(rerun) == "recorded" and inbox.ack(rerun["id"]) == "acknowledged"
    again = ce.build_event(kind="review-run", repo=REPO, outcome="ended", pr=7, head=HEAD, run_id="run-2")
    assert inbox.record(again) == "recorded"
    assert inbox.wait(timeout=1, interval=0.05) == {"events": [again], "invalid": 0}


def test_wait_times_out_to_the_watchdog(tmp_path: Path) -> None:
    inbox = tmp_path / "events"
    started = time.monotonic()
    result = run(SOURCE, inbox, "wait", "--timeout", "0.5", "--interval", "0.1")
    assert result.returncode == 124
    assert json.loads(result.stdout) == {"status": "watchdog"}
    assert time.monotonic() - started < 10


@pytest.mark.parametrize("args", [["--timeout", "301"], ["--timeout", "0"], ["--timeout", "5", "--interval", "6"]])
def test_wait_never_extends_past_the_watchdog_interval(tmp_path: Path, args: list[str]) -> None:
    result = run(SOURCE, tmp_path / "events", "wait", *args)
    assert result.returncode == 2


def test_wait_defaults_to_the_300_second_watchdog() -> None:
    assert ce.WATCHDOG_SECONDS == 300
    assert ce._parser().parse_args(["--inbox", "/x", "wait"]).timeout == 300


@pytest.mark.parametrize(
    "overrides",
    [
        {"repo": "not a repo"},
        {"head": "abc"},
        {"head": None},
        {"pr": 0},
        {"issue": None, "pr": None, "head": None},
        {"source": "free text with spaces"},
        {"run_id": "x" * 200},
        {"kind": "review-run", "run_id": None},
        {"kind": "ready-flip", "pr": None, "head": None},
    ],
)
def test_events_carry_identifiers_only(overrides: dict[str, object]) -> None:
    fields = {"kind": "build", "repo": REPO, "outcome": "pr-opened", "issue": 3, "pr": 7, "head": HEAD}
    fields.update(overrides)
    with pytest.raises(ce.EventError):
        ce.build_event(**fields)


def glance_args(outcome: str, *extra: str) -> list[str]:
    return ["record", "--kind", "glance", "--repo", REPO, "--pr", "7", "--head", HEAD,
            "--outcome", outcome, "--source", "pr7-herder", *extra]


@pytest.mark.parametrize("outcome", ["clean", "findings", "blocked"])
def test_a_glance_records_each_result_outcome_without_a_run_id(tmp_path: Path, outcome: str) -> None:
    inbox = tmp_path / "events"
    recorded = run(SOURCE, inbox, *glance_args(outcome))
    assert recorded.returncode == 0, recorded.stdout
    assert json.loads(recorded.stdout)["status"] == "recorded"
    (event,) = json.loads(run(SOURCE, inbox, "pending").stdout)["events"]
    assert (event["kind"], event["outcome"], event["pr"], event["head"], event["run_id"]) == (
        "glance", outcome, 7, HEAD, None)


@pytest.mark.parametrize(
    ("args", "reason"),
    [
        (["--pr", "7"], "head required with pr"),
        (["--head", HEAD], "issue or pr required"),
        (["--issue", "3"], "pr required for this kind"),
        (["--issue", "3", "--head", HEAD], "pr required for this kind"),
        (["--pr", "7", "--head", HEAD, "--run-id", "run-1"], "run_id not allowed for glance"),
    ],
)
def test_a_glance_needs_a_pr_and_head_and_takes_no_run_id(tmp_path: Path, args: list[str], reason: str) -> None:
    inbox = tmp_path / "events"
    refused = run(SOURCE, inbox, "record", "--kind", "glance", "--repo", REPO, "--outcome", "findings", *args)
    assert refused.returncode == 2
    assert json.loads(refused.stdout) == {"status": "invalid", "reason": reason}
    assert json.loads(run(SOURCE, inbox, "pending").stdout) == {"events": [], "invalid": 0}


@pytest.mark.parametrize("outcome", ["ended", "converged", "ready", "pr-opened"])
def test_a_glance_takes_only_its_result_marker_outcomes(outcome: str) -> None:
    with pytest.raises(ce.EventError, match="invalid outcome for glance"):
        ce.build_event(kind="glance", repo=REPO, outcome=outcome, pr=7, head=HEAD)


@pytest.mark.parametrize("kind", ["build", "review-run", "ready-flip", "dep-fix"])
@pytest.mark.parametrize("outcome", ["clean", "findings"])
def test_only_glances_accept_the_new_outcomes(kind: str, outcome: str) -> None:
    with pytest.raises(ce.EventError, match="invalid outcome"):
        ce.build_event(kind=kind, repo=REPO, outcome=outcome, pr=7, head=HEAD,
                       run_id="run-1" if kind == "review-run" else None)


def test_a_review_run_still_requires_a_run_id(tmp_path: Path) -> None:
    refused = run(SOURCE, tmp_path / "events", "record", "--kind", "review-run", "--repo", REPO, "--pr", "1",
                  "--head", HEAD, "--outcome", "ended", "--source", "pr1-herder")
    assert refused.returncode == 2
    assert json.loads(refused.stdout) == {"status": "invalid", "reason": "run_id required for review-run"}


def test_unknown_or_extra_fields_are_rejected(tmp_path: Path) -> None:
    event = ce.build_event(kind="build", repo=REPO, outcome="pr-opened", issue=3, pr=7, head=HEAD)
    with pytest.raises(ce.EventError):
        ce.validate({**event, "message": "anything"})
    with pytest.raises(ce.EventError):
        ce.validate({**event, "pr": 8})  # id no longer matches identity
    result = run(SOURCE, tmp_path / "events", "record", "--kind", "build", "--repo", REPO,
                 "--outcome", "summary", "--issue", "3")
    assert result.returncode != 0


def test_ack_of_unknown_event_is_an_error_and_writes_nothing(tmp_path: Path) -> None:
    inbox = tmp_path / "events"
    result = run(SOURCE, inbox, "ack", "--id", "0" * 32)
    assert result.returncode == 2
    assert json.loads(result.stdout)["status"] == "invalid"
    assert list((inbox / "acked").iterdir()) == []
    assert run(SOURCE, inbox, "ack", "--id", "../escape").returncode == 2


def test_a_malformed_pending_file_wakes_once_then_is_quarantined(tmp_path: Path) -> None:
    inbox = ce.Inbox(tmp_path / "events")
    (inbox.pending_dir / ("1" * 32 + ".json")).write_text('{"schema": "other"}')
    assert inbox.wait(timeout=1, interval=0.05) == {"events": [], "invalid": 1}
    assert list(inbox.pending_dir.iterdir()) == []
    assert [p.name.split(".json.")[0] for p in inbox.quarantine_dir.iterdir()] == ["1" * 32]
    started = time.monotonic()
    assert inbox.wait(timeout=0.5, interval=0.05) is None
    assert time.monotonic() - started >= 0.4


def _misnamed_event(path: Path) -> None:
    path.write_text(json.dumps(ce.build_event(kind="build", repo=REPO, outcome="question", issue=3)))


def _symlink_to_event(path: Path) -> None:
    target = path.parent.parent / "outside.json"
    event = ce.build_event(kind="build", repo=REPO, outcome="question", issue=3)
    target.write_text(json.dumps(event))
    path.with_name(f"{event['id']}.json").symlink_to(target)


def _unreadable(path: Path) -> None:
    if os.geteuid() == 0:
        pytest.skip("root ignores file permissions")
    path.write_text("{}")
    path.chmod(0)


@pytest.mark.parametrize(
    "plant",
    [
        lambda p: (p / "notes.json").write_bytes(b"\xff"),
        lambda p: _misnamed_event(p / ("2" * 32 + ".json")),
        lambda p: (p / ("3" * 32 + ".json")).mkdir(),
        lambda p: _symlink_to_event(p / "unused.json"),
        lambda p: (p / ("4" * 32 + ".json")).write_text("[" * 200_000),
        lambda p: (p / ("5" * 32 + ".json")).write_text(" " * (ce.MAX_EVENT_BYTES + 1)),
        lambda p: _unreadable(p / ("6" * 32 + ".json")),
    ],
    ids=["undecodable", "misnamed", "directory", "symlink", "deeply-nested", "oversized", "unreadable"],
)
def test_unreadable_entries_are_reported_once_and_cleared(tmp_path: Path, plant: Any) -> None:
    inbox = ce.Inbox(tmp_path / "events")
    plant(inbox.pending_dir)
    assert inbox.pending() == {"events": [], "invalid": 1}
    assert inbox.pending() == {"events": [], "invalid": 0}
    assert len(list(inbox.quarantine_dir.iterdir())) == 1
    recorded = run(SOURCE, inbox.root, *build_args())
    assert json.loads(recorded.stdout)["status"] == "recorded"
    assert len(inbox.pending()["events"]) == 1


def test_wait_reports_a_transient_read_error_and_delivers_after_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    inbox = ce.Inbox(tmp_path / "events")
    event = ce.build_event(kind="build", repo=REPO, outcome="question", issue=3)
    inbox.record(event)
    real_open = os.open

    def failing_open(path: Any, flags: int, *args: Any) -> int:
        if str(path).startswith(f"{inbox.pending_dir}{os.sep}"):
            raise OSError(5, "I/O error")
        return real_open(path, flags, *args)

    monkeypatch.setattr(ce.os, "open", failing_open)
    assert ce.main(["--inbox", str(inbox.root), "wait"]) == 2
    assert json.loads(capsys.readouterr().out) == {"status": "invalid", "reason": "inbox error 5"}
    monkeypatch.undo()
    assert inbox.pending() == {"events": [event], "invalid": 0}


def test_ack_refuses_a_symlinked_pending_entry(tmp_path: Path) -> None:
    inbox = ce.Inbox(tmp_path / "events")
    event = ce.build_event(kind="build", repo=REPO, outcome="question", issue=3)
    outside = tmp_path / "outside.json"
    outside.write_text(json.dumps(event))
    (inbox.pending_dir / f"{event['id']}.json").symlink_to(outside)
    result = run(SOURCE, inbox.root, "ack", "--id", event["id"])
    assert result.returncode == 2
    assert json.loads(result.stdout) == {"status": "invalid", "reason": "pending entry is not a regular file"}
    assert list(inbox.acked_dir.iterdir()) == []
    assert outside.read_text() == json.dumps(event)


def test_ack_refuses_to_write_through_a_symlinked_acknowledgement(tmp_path: Path) -> None:
    inbox = ce.Inbox(tmp_path / "events")
    event = ce.build_event(kind="build", repo=REPO, outcome="question", issue=3)
    inbox.record(event)
    outside = tmp_path / "outside.json"
    (inbox.acked_dir / f"{event['id']}.json").symlink_to(outside)
    result = run(SOURCE, inbox.root, "ack", "--id", event["id"])
    assert result.returncode == 2
    assert json.loads(result.stdout) == {"status": "invalid", "reason": "acknowledged entry is not a regular file"}
    assert not outside.exists()
    assert inbox.pending()["events"] == [event]


@pytest.mark.parametrize("symlink", [False, True])
def test_replayed_ack_preserves_a_mismatched_pending_entry(tmp_path: Path, symlink: bool) -> None:
    inbox = ce.Inbox(tmp_path / "events")
    event = ce.build_event(kind="build", repo=REPO, outcome="question", issue=3)
    inbox.record(event)
    pending = inbox.pending_dir / f"{event['id']}.json"
    acked = inbox.acked_dir / pending.name
    acked.write_bytes(pending.read_bytes())
    if symlink:
        pending.unlink()
        pending.symlink_to(acked)
    with pytest.raises(ce.EventError, match="does not match acknowledgement"):
        inbox.ack(event["id"])
    assert pending.exists() and pending.is_symlink() == symlink
    assert json.loads(pending.read_bytes()) == event


def test_ack_refuses_a_pending_entry_that_is_not_the_event(tmp_path: Path) -> None:
    inbox = ce.Inbox(tmp_path / "events")
    eid = "7" * 32
    (inbox.pending_dir / f"{eid}.json").write_text("{}")
    with pytest.raises(ce.EventError, match="not this event"):
        inbox.ack(eid)
    assert list(inbox.acked_dir.iterdir()) == []


def test_ack_refuses_a_valid_event_filed_under_another_id(tmp_path: Path) -> None:
    inbox = ce.Inbox(tmp_path / "events")
    other = ce.build_event(kind="build", repo=REPO, outcome="failed", issue=4)
    eid = "7" * 32
    (inbox.pending_dir / f"{eid}.json").write_text(json.dumps(other))
    with pytest.raises(ce.EventError, match="not this event"):
        inbox.ack(eid)
    assert list(inbox.acked_dir.iterdir()) == []
    assert json.loads((inbox.pending_dir / f"{eid}.json").read_text()) == other


def test_ack_rolls_back_when_the_pending_entry_is_swapped_before_the_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inbox = ce.Inbox(tmp_path / "events")
    event = ce.build_event(kind="build", repo=REPO, outcome="question", issue=3)
    inbox.record(event)
    pending = inbox.pending_dir / f"{event['id']}.json"
    real_link = ce.os.link
    real_fstat = os.fstat
    verified_fds: list[int] = []

    def remember_verified_fd(fd: int) -> os.stat_result:
        verified_fds.append(fd)
        return real_fstat(fd)

    def swap_then_link(src: Any, dst: Any, **kwargs: Any) -> None:
        # The original inode must stay pinned even on filesystems that recycle inode numbers.
        assert os.path.samestat(pending.stat(), real_fstat(verified_fds[-1]))
        # Replace the verified entry with a different file holding the same event between check and link.
        replacement = inbox.pending_dir / "replacement.tmp"
        replacement.write_bytes(pending.read_bytes())
        os.replace(replacement, pending)
        real_link(src, dst, **kwargs)

    monkeypatch.setattr(ce.os, "fstat", remember_verified_fd)
    monkeypatch.setattr(ce.os, "link", swap_then_link)
    with pytest.raises(ce.EventError, match="changed during acknowledgement"):
        inbox.ack(event["id"])
    monkeypatch.undo()
    assert list(inbox.acked_dir.iterdir()) == []
    assert inbox.pending()["events"] == [event]


def test_sync_targets_ship_the_rendered_helper_to_every_harness() -> None:
    manifest = yaml.safe_load((ROOT / "scripts/sync-targets.yml").read_text())
    rendered = set((ROOT / "prompts/rendered-files.txt").read_text().split())
    for harness in manifest["harnesses"].values():
        path = f"{harness['root']}/skills/horch/scripts/completion-events.py"
        rows = [row for row in harness["targets"] if row.get("source") == path]
        assert rows == [{"source": path, "destination": path, "substitutions": [], "mode": "0755"}], path
        assert path in rendered
        assert (ROOT / path).read_bytes() == SOURCE.read_bytes()
    roots = sorted(harness["root"] for harness in manifest["harnesses"].values())
    assert roots == sorted(script.parts[-5] for script in ROOTS)
    shared = (manifest.get("shared") or {}).get("targets") or []
    assert not [row for row in shared if "completion-events.py" in str(row.get("source"))]


def test_inbox_must_be_private_and_absolute(tmp_path: Path) -> None:
    target = tmp_path / "real"
    target.mkdir()
    (tmp_path / "link").symlink_to(target)
    assert run(SOURCE, tmp_path / "link", "pending").returncode == 2
    assert run(SOURCE, Path("relative/events"), "pending").returncode == 2
    ce.Inbox(tmp_path / "events")
    assert (tmp_path / "events").stat().st_mode & 0o077 == 0
    (tmp_path / "events" / "pending").chmod(0o770)
    assert run(SOURCE, tmp_path / "events", "pending").returncode == 2


def test_fifo_is_reported_without_blocking_wait(tmp_path: Path) -> None:
    inbox = ce.Inbox(tmp_path / "events")
    os.mkfifo(inbox.pending_dir / ("1" * 32 + ".json"))
    result = run(SOURCE, inbox.root, "wait", "--timeout", "1", "--interval", "0.1", timeout=3)
    assert result.returncode == 0
    assert json.loads(result.stdout) == {"events": [], "invalid": 1}
    again = run(SOURCE, inbox.root, "wait", "--timeout", "0.5", "--interval", "0.1", timeout=3)
    assert again.returncode == 124
