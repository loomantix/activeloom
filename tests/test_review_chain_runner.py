"""The runner owns progression; fake workers never choose or start a next pass."""

from __future__ import annotations

from collections.abc import Iterator
import fcntl
import importlib.util
import json
import os
import re
import select
import shlex
import signal
import shutil
import subprocess
import sys
import time
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from tests.agy_policy import (
    ALLOWED_POLICY,
    BLOCKED_CASES,
    BLOCKED_IDS,
    FAKE_API_KEY,
    Setup,
    allow,
    with_policy,
    write_active_helper,
)

if TYPE_CHECKING:
    from tests.controller_remote import ControllerRemote
else:
    remote_spec = importlib.util.spec_from_file_location("controller_remote", Path(__file__).with_name("controller_remote.py"))
    assert remote_spec and remote_spec.loader
    remote_module = importlib.util.module_from_spec(remote_spec)
    remote_spec.loader.exec_module(remote_module)
    ControllerRemote = remote_module.ControllerRemote


pytestmark = [pytest.mark.regression, pytest.mark.usefixtures("offline_github")]

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / ".codex/skills/critique/scripts"
HEAD = "a" * 40
BASE = "b" * 40
CAPACITY = "Selected model is at capacity. Please try a different model."


@pytest.fixture
def capacity_harness(harness: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    module = harness.module
    original_environment = harness.runner.environment
    original_managed = module.managed
    controls = SimpleNamespace(
        failures=1, cleanup_denied=False, exit_code=1, side_effect=None
    )
    launches: list[dict[str, str | None]] = []

    def environment(self: Any, engine: str) -> dict[str, str]:
        env = original_environment(self, engine)
        settings = self.state.setdefault("review_settings", {})
        settings.setdefault(
            "codex",
            {
                "engine": "codex",
                "model": "gpt-6-astra",
                "effort": "max",
                "source": "user profile",
                "fallback": {"model": "gpt-5.6-sol", "effort": "medium"},
            },
        )
        if engine == "codex":
            selected = self.selected_settings(engine)
            env.update(
                ACTIVELOOM_REVIEW_MODEL=selected["model"],
                ACTIVELOOM_REVIEW_EFFORT=selected["effort"],
            )
        return dict(env)

    def managed(
        argv: list[str],
        log: Path,
        env: dict[str, str],
        timeout: int = 3600,
        **_: Any,
    ) -> None:
        if (
            "AGENT_LOOP_REVIEW_RESULT_FILE" in env
            and env["AGENT_LOOP_REVIEW_ENGINE"] == "codex"
        ):
            launches.append(
                {
                    "model": env.get("ACTIVELOOM_REVIEW_MODEL"),
                    "effort": env.get("ACTIVELOOM_REVIEW_EFFORT"),
                }
            )
            if controls.failures:
                controls.failures -= 1
                module.save(
                    Path(env["ACTIVELOOM_LAUNCH_STATE"]),
                    {
                        "version": 1,
                        "attempt_id": env["ACTIVELOOM_ATTEMPT_ID"],
                        "phase": "execution",
                        "review_started": None,
                    },
                )
                log.write_text(
                    json.dumps({"type": "turn.failed", "error": {"message": CAPACITY}})
                    + "\n"
                )
                if controls.side_effect:
                    controls.side_effect(log.parent)
                if controls.cleanup_denied:
                    raise module.Blocked("process-group cleanup denied")
                raise module.ProcessFailure("capacity failure", controls.exit_code)
        original_managed(argv, log, env, timeout)

    monkeypatch.setattr(harness.runner, "environment", environment)
    monkeypatch.setattr(module, "managed", managed)
    return SimpleNamespace(harness=harness, controls=controls, launches=launches)


@pytest.mark.parametrize(
    "events,expected",
    [
        ([{"type": "error", "message": CAPACITY}], True),
        ([{"type": "turn.failed", "error": {"message": CAPACITY}}], True),
        (
            [
                {
                    "type": "item.completed",
                    "item": {"type": "command_execution", "output": CAPACITY},
                }
            ],
            False,
        ),
        ([{"type": "error", "message": CAPACITY}, {"type": "turn.completed"}], False),
        ([{"type": "error", "message": "Authentication failed"}], False),
        ([{"type": "error", "message": CAPACITY}, {"type": "item.started"}], False),
        ([{"type": "error", "message": "Rate limit exceeded"}], False),
        (
            [
                {"type": "error", "message": CAPACITY},
                {"type": "turn.failed", "error": {"message": "Network disconnected"}},
            ],
            False,
        ),
    ],
)
@pytest.mark.fast
def test_capacity_recognition_uses_only_terminal_json_events(
    tmp_path: Path, events: list[dict[str, Any]], expected: bool
) -> None:
    log = tmp_path / "worker.log"
    log.write_text(
        "ERROR: " + CAPACITY + "\n" + "\n".join(json.dumps(event) for event in events)
    )
    assert load("review-chain-runner").capacity_rejected(log) is expected


def test_capacity_fallback_preserves_run_budget_and_uses_medium(
    capacity_harness: Any,
) -> None:
    h = capacity_harness.harness
    runner = h.runner(h.args, h.directory)
    assert runner.run() == "converged"
    assert capacity_harness.launches == [
        {"model": "gpt-6-astra", "effort": "max"},
        {"model": "gpt-5.6-sol", "effort": "medium"},
        {"model": "gpt-5.6-sol", "effort": "medium"},
    ]
    assert len(runner.state["completed"]) == 4
    assert len(runner.state["attempts"]) == 5
    failed, fallback = runner.state["attempts"][:2]
    assert failed["phase"] == "capacity_failed"
    assert failed["round"] == fallback["round"] == 1
    assert (h.directory / failed["folder"] / "worker.log").is_file()
    assert fallback["settings"] == {"model": "gpt-5.6-sol", "effort": "medium"}
    assert (
        "model gpt-5.6-sol, effort medium (capacity fallback)"
        in runner.settings_line("codex")
    )


def test_fallback_capacity_exhaustion_never_loops(capacity_harness: Any) -> None:
    h = capacity_harness.harness
    capacity_harness.controls.failures = 2
    runner = h.runner(h.args, h.directory)
    with pytest.raises(h.module.Blocked, match="fallback is also at capacity"):
        runner.run()
    assert len(capacity_harness.launches) == 2
    assert runner.state["completed"] == []
    h.args.resume = True
    with pytest.raises(h.module.Blocked, match="fallback is also at capacity"):
        h.runner(h.args, h.directory).run()
    assert len(capacity_harness.launches) == 2


@pytest.mark.parametrize(
    "case",
    [
        "cleanup",
        "timeout",
        "result",
        "threads",
        "comments",
        "head",
        "missing-fallback",
        "log",
    ],
)
def test_unsafe_capacity_failures_cannot_launch_fallback(
    capacity_harness: Any, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    h = capacity_harness.harness
    controls = capacity_harness.controls
    runner = h.runner(h.args, h.directory)
    if case == "cleanup":
        controls.cleanup_denied = True
    elif case == "timeout":
        controls.exit_code = 124
    elif case == "result":
        controls.side_effect = lambda folder: (folder / "result.json").write_text("{}")
    elif case in ("threads", "comments"):
        original = getattr(h.runner, case)

        def mutate(folder: Path) -> None:
            monkeypatch.setattr(
                runner, case, lambda path: h.module.save(path, ["changed"])
            )

        controls.side_effect = mutate
        assert original
    elif case == "head":
        controls.side_effect = lambda folder: monkeypatch.setattr(
            runner, "boundary", lambda: "f" * 40
        )
    elif case == "missing-fallback":
        controls.side_effect = lambda folder: runner.state["review_settings"][
            "codex"
        ].pop("fallback")
    else:
        recover = runner.recover_capacity

        def tamper(pending: dict[str, Any]) -> None:
            (h.directory / pending["folder"] / "worker.log").write_text("changed")
            recover(pending)

        monkeypatch.setattr(runner, "recover_capacity", tamper)
    with pytest.raises(h.module.Blocked):
        runner.run()
    assert len(capacity_harness.launches) == 1
    assert runner.state["completed"] == []


def test_capacity_fallback_resumes_an_interrupted_preparation(
    capacity_harness: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = capacity_harness.harness
    runner = h.runner(h.args, h.directory)
    original = h.module.save
    interrupted = False

    def save(path: Path, value: Any) -> None:
        nonlocal interrupted
        if path.name.startswith("recovery-") and not interrupted:
            interrupted = True
            raise OSError("injected fallback snapshot interruption")
        original(path, value)

    monkeypatch.setattr(h.module, "save", save)
    with pytest.raises(OSError, match="injected fallback"):
        runner.run()
    h.args.resume = True
    resumed = h.runner(h.args, h.directory)
    assert resumed.run() == "converged"
    assert len(capacity_harness.launches) == 3
    assert len(resumed.state["attempts"]) == 5


@pytest.mark.parametrize("evidence", ["comments", "threads", "result", "log", "unchanged"])
def test_prepared_capacity_retry_rechecks_evidence_before_launch(
    capacity_harness: Any, monkeypatch: pytest.MonkeyPatch, evidence: str
) -> None:
    h = capacity_harness.harness
    runner = h.runner(h.args, h.directory)
    recover = runner.recover_capacity

    def interrupt(pending: dict[str, Any]) -> None:
        recover(pending)
        raise OSError("interrupted after fallback preparation")

    monkeypatch.setattr(runner, "recover_capacity", interrupt)
    with pytest.raises(OSError, match="after fallback preparation"):
        runner.run()
    before = h.module.read(h.directory / "state.json")
    assert before["pending"]["phase"] == "prepared"
    h.args.resume = True
    resumed = h.runner(h.args, h.directory)
    if evidence in ("comments", "threads"):
        monkeypatch.setattr(
            resumed, evidence, lambda path: h.module.save(path, ["changed"])
        )
    elif evidence in ("result", "log"):
        origin = h.directory / before["attempts"][0]["folder"]
        name = "result.json" if evidence == "result" else "worker.log"
        (origin / name).write_text("{}")
    if evidence == "unchanged":
        assert resumed.run() == "converged"
        assert resumed.state["run_id"] == before["run_id"]
    else:
        with pytest.raises(h.module.Blocked, match="evidence changed"):
            resumed.run()
        assert len(capacity_harness.launches) == 1
        assert resumed.state["completed"] == []


@pytest.mark.parametrize("recovery", ["capacity", "preflight"])
@pytest.mark.parametrize("cut", ["stage", "publish"])
def test_recovery_snapshot_survives_process_termination(
    capacity_harness: Any, monkeypatch: pytest.MonkeyPatch, recovery: str, cut: str
) -> None:
    h = capacity_harness.harness
    if recovery == "preflight":
        capacity_harness.controls.failures = 0
        h.controls.preflight = True
        with pytest.raises(h.module.Blocked):
            h.runner(h.args, h.directory).run()
        h.args.resume = h.args.recover_preflight = True
        h.controls.preflight = False
    replace = h.module.os.replace

    def terminate(source: Any, target: Any) -> None:
        path = Path(target)
        if (
            cut == "stage" and path.name.startswith("recovery-")
            or cut == "publish" and path.name.startswith("before-")
            and (path.parent.name == "fallback" or path.parent.name.startswith("retry-"))
        ):
            os._exit(91)
        replace(source, target)

    monkeypatch.setattr(h.module.os, "replace", terminate)
    child = os.fork()
    if child == 0:
        # A real exit bypasses save()'s finally block, unlike an injected error.
        try:
            h.runner(h.args, h.directory).run()
        finally:
            os._exit(92)
    _, status = os.waitpid(child, 0)
    assert os.waitstatus_to_exitcode(status) == 91
    monkeypatch.setattr(h.module.os, "replace", replace)
    before = h.module.read(h.directory / "state.json")
    capacity_harness.controls.failures = 0
    h.args.resume = True
    resumed = h.runner(h.args, h.directory)
    assert resumed.run() == "converged"
    assert resumed.state["run_id"] == before["run_id"]
    assert len(resumed.state["attempts"]) == 5


AGY_IDLE_LINES = (
    "I0919 10:00:00.000 root agent idle; waiting up to 5s for 2 background task(s)\n"
    "I0919 10:00:05.000 terminating 2 background task(s) on exit\n"
)

AGY_PARTIAL_LANE_PROGRESS = (
    "Security reviewer lane completed with no findings.\n"
    "Test analyzer reported findings. Awaiting the final comment/docs lane.\n"
)


@pytest.fixture
def idle_harness(harness: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Agy ends its print turn with review lanes still in the background."""
    module = harness.module
    harness.args.chain = "codex,gemini,codex,gemini"
    wrapped = module.managed
    controls = SimpleNamespace(
        idle=1,
        engine="gemini",
        side_effect=None,
        with_result=False,
        exit_code=0,
        log_text="Waiting for lane results.\n" + AGY_IDLE_LINES,
    )
    idle_launches: list[str] = []

    def managed(
        argv: list[str],
        log: Path,
        env: dict[str, str],
        timeout: int = 3600,
        **_: Any,
    ) -> None:
        if (
            "AGENT_LOOP_REVIEW_RESULT_FILE" in env
            and env["AGENT_LOOP_REVIEW_ENGINE"] == controls.engine
            and controls.idle
        ):
            controls.idle -= 1
            idle_launches.append(env["AGENT_LOOP_REVIEW_ENGINE"])
            module.save(
                Path(env["ACTIVELOOM_LAUNCH_STATE"]),
                {
                    "version": 1,
                    "attempt_id": env["ACTIVELOOM_ATTEMPT_ID"],
                    "phase": "execution",
                    "review_started": None,
                },
            )
            if controls.with_result:
                wrapped(argv, log, env, timeout)
            with log.open("a") as stream:
                stream.write(controls.log_text)
            if controls.side_effect:
                controls.side_effect(log.parent)
            if controls.exit_code:
                raise module.ProcessFailure("agy exited", controls.exit_code)
            return
        wrapped(argv, log, env, timeout)

    monkeypatch.setattr(module, "managed", managed)
    return SimpleNamespace(
        harness=harness, controls=controls, idle_launches=idle_launches
    )


@pytest.mark.parametrize(
    "text,expected",
    [
        (AGY_IDLE_LINES, True),
        (
            "root agent idle; waiting up to 5s for 1 background task(s)\n"
            "other output\n"
            "terminating 1 background task(s) on exit\n",
            True,
        ),
        (AGY_IDLE_LINES.splitlines(keepends=True)[0], False),
        (AGY_IDLE_LINES.splitlines(keepends=True)[1], False),
        ("".join(reversed(AGY_IDLE_LINES.splitlines(keepends=True))), False),
        (
            "root agent idle; waiting up to 5s for 0 background task(s)\n"
            "terminating 0 background task(s) on exit\n",
            False,
        ),
        (
            "The log said root agent idle; waiting up to 5s for 2 background task(s) here.\n"
            "It then said terminating 2 background task(s) on exit, as quoted.\n",
            False,
        ),
        (
            "I will wait for the three review subagents to finish analyzing the diff.\n"
            "I will wait for the remaining two subagents to finish.\n"
            "I will wait for the final reviewer subagent to finish.\n",
            True,
        ),
        ("I will wait for the final reviewer subagent to finish.\n", False),
        (
            "A log quoted: I will wait for two subagents to finish.\n"
            "Another quoted wait for one subagent to finish.\n",
            False,
        ),
    ],
)
@pytest.mark.fast
def test_agy_idle_exit_recognition_is_specific(
    tmp_path: Path, text: str, expected: bool
) -> None:
    log = tmp_path / "worker.log"
    log.write_text(text)
    assert load("review-chain-runner").agy_idle_exit(log) is expected


def test_agy_idle_exit_retries_the_same_round_once(
    idle_harness: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    h = idle_harness.harness
    runner = h.runner(h.args, h.directory)
    assert runner.run() == "converged"
    assert idle_harness.idle_launches == ["gemini"]
    assert h.launches == ["codex", "gemini", "codex", "gemini"]
    assert len(runner.state["completed"]) == 4
    assert [(p["engine"], p["round"]) for p in runner.state["completed"]] == [
        ("codex", 1),
        ("gemini", 1),
        ("codex", 2),
        ("gemini", 2),
    ]
    assert len(runner.state["attempts"]) == 5
    failed, retry = runner.state["attempts"][1:3]
    assert failed["phase"] == "idle_exit_failed"
    assert failed["failure_reason"] == "agy_idle_exit"
    assert failed["exit_status"] == 0
    assert (failed["engine"], failed["round"]) == (retry["engine"], retry["round"])
    assert retry["folder"] == failed["folder"] + "/idle-retry"
    assert (h.directory / failed["folder"] / "worker.log").is_file()
    assert f"Agy idle exit: retrying gemini pass 1 once at {HEAD}" in (
        capsys.readouterr().out
    )


@pytest.mark.parametrize(
    "log_text,failure_reason,retry_dir",
    [
        (AGY_PARTIAL_LANE_PROGRESS, "agy_incomplete_exit", "incomplete-retry"),
        (AGY_IDLE_LINES, "agy_idle_exit", "idle-retry"),
    ],
    ids=["partial-lane-progress", "cli-idle-lines"],
)
def test_agy_incomplete_exit_with_noop_marker_retries_once(
    idle_harness: Any,
    monkeypatch: pytest.MonkeyPatch,
    log_text: str,
    failure_reason: str,
    retry_dir: str,
) -> None:
    h = idle_harness.harness
    runner = h.runner(h.args, h.directory)
    idle_harness.controls.log_text = log_text

    def post_noop_marker(_: Path) -> None:
        monkeypatch.setattr(
            runner,
            "comments",
            lambda path: h.module.save(
                path,
                [
                    {
                        "id": 17,
                        "author": "test-actor",
                        "body": (
                            "<!-- local-review-refactor:v1 engine=gemini "
                            f"head={HEAD} outcome=no-op -->\n\n"
                            "Cleanup completed with no changes."
                        ),
                    }
                ],
            ),
        )

    idle_harness.controls.side_effect = post_noop_marker
    assert runner.run() == "converged"
    assert idle_harness.idle_launches == ["gemini"]
    failed, retry = runner.state["attempts"][1:3]
    assert failed["failure_reason"] == failure_reason
    assert retry["folder"] == failed["folder"] + f"/{retry_dir}"


def test_second_agy_partial_lane_exit_blocks(idle_harness: Any) -> None:
    h = idle_harness.harness
    idle_harness.controls.idle = 2
    idle_harness.controls.log_text = AGY_PARTIAL_LANE_PROGRESS
    runner = h.runner(h.args, h.directory)
    with pytest.raises(h.module.Blocked, match="no further retry"):
        runner.run()
    assert idle_harness.idle_launches == ["gemini", "gemini"]
    assert len(runner.state["completed"]) == 1
    h.args.resume = True
    with pytest.raises(h.module.Blocked, match="no further retry"):
        h.runner(h.args, h.directory).run()
    assert idle_harness.idle_launches == ["gemini", "gemini"]
    assert h.launches == ["codex"]


def test_agy_partial_lane_exit_with_unrelated_comment_blocks(
    idle_harness: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = idle_harness.harness
    runner = h.runner(h.args, h.directory)
    idle_harness.controls.log_text = AGY_PARTIAL_LANE_PROGRESS

    def post_unrelated_comment(_: Path) -> None:
        monkeypatch.setattr(
            runner,
            "comments",
            lambda path: h.module.save(
                path,
                [{"id": 18, "author": "test-actor", "body": "Ordinary comment"}],
            ),
        )

    idle_harness.controls.side_effect = post_unrelated_comment
    with pytest.raises(h.module.Blocked, match="review evidence changed"):
        runner.run()
    assert idle_harness.idle_launches == ["gemini"]
    assert len(runner.state["completed"]) == 1


@pytest.mark.parametrize(
    "marker", ["missing", "preflight", "foreign-attempt", "version", "symlink"]
)
def test_agy_clean_exit_without_execution_marker_is_not_retried(
    idle_harness: Any, marker: str
) -> None:
    h = idle_harness.harness
    idle_harness.controls.log_text = AGY_PARTIAL_LANE_PROGRESS

    def replace_marker(folder: Path) -> None:
        path = folder / "launch.json"
        evidence = h.module.read(path)
        path.unlink()
        if marker == "preflight":
            h.module.save(path, {**evidence, "phase": "preflight"})
        elif marker == "foreign-attempt":
            h.module.save(path, {**evidence, "attempt_id": "0" * 32})
        elif marker == "version":
            h.module.save(path, {**evidence, "version": 2})
        elif marker == "symlink":
            h.module.save(folder / "launch-target.json", evidence)
            path.symlink_to(folder / "launch-target.json")

    idle_harness.controls.side_effect = replace_marker
    runner = h.runner(h.args, h.directory)
    with pytest.raises(h.module.Blocked, match="returned no result"):
        runner.run()
    assert idle_harness.idle_launches == ["gemini"]
    assert runner.state["pending"]["phase"] == "returned"
    assert runner.state["attempts"][-1]["failure_reason"] is None


@pytest.mark.parametrize(
    "change",
    ["wrong-actor", "wrong-engine", "wrong-head", "extra-comment", "blank-body"],
)
@pytest.mark.fast
def test_agy_incomplete_comment_exception_is_exact(change: str) -> None:
    module = load("review-chain-runner")
    marker: dict[str, Any] = {
        "id": 17,
        "author": "test-actor",
        "body": (
            "<!-- local-review-refactor:v1 engine=gemini "
            f"head={HEAD} outcome=no-op -->\n\nCleanup completed with no changes."
        ),
    }
    current = [marker]
    if change == "wrong-actor":
        marker = {**marker, "author": "someone-else"}
        current = [marker]
    elif change == "wrong-engine":
        marker = {**marker, "body": marker["body"].replace("gemini", "codex")}
        current = [marker]
    elif change == "wrong-head":
        marker = {**marker, "body": marker["body"].replace(HEAD, BASE)}
        current = [marker]
    elif change == "blank-body":
        current = [{**marker, "body": "  \n"}]
    else:
        current.append({"id": 18, "author": "test-actor", "body": "extra"})
    assert not module.allowed_agy_incomplete_comments(
        [], current, "test-actor", HEAD
    )


@pytest.mark.parametrize(
    "change,allowed",
    [
        ("unchanged", True),
        ("edited", False),
        ("deleted", False),
        ("reordered", False),
    ],
)
@pytest.mark.fast
def test_agy_incomplete_comment_exception_keeps_prior_comments(
    change: str, allowed: bool
) -> None:
    module = load("review-chain-runner")
    prior = [
        {"id": 11, "author": "test-actor", "body": "first"},
        {"id": 12, "author": "someone-else", "body": "second"},
    ]
    marker = {
        "id": 17,
        "author": "test-actor",
        "body": (
            "<!-- local-review-refactor:v1 engine=gemini "
            f"head={HEAD} outcome=no-op -->"
        ),
    }
    current = {
        "unchanged": [*prior, marker],
        "edited": [prior[0], {**prior[1], "body": "edited"}, marker],
        "deleted": [prior[0], marker, {**marker, "id": 18}],
        "reordered": [prior[1], prior[0], marker],
    }[change]
    assert (
        module.allowed_agy_incomplete_comments(prior, current, "test-actor", HEAD)
        is allowed
    )


@pytest.mark.fast
def test_agy_incomplete_comment_leading_whitespace_allowed() -> None:
    module = load("review-chain-runner")
    marker: dict[str, Any] = {
        "id": 17,
        "author": "test-actor",
        "body": (
            "\n\n<!-- local-review-refactor:v1 engine=gemini "
            f"head={HEAD} outcome=no-op -->\n\nCleanup completed with no changes."
        ),
    }
    assert module.allowed_agy_incomplete_comments(
        [], [marker], "test-actor", HEAD
    )


def test_second_agy_idle_exit_blocks(idle_harness: Any) -> None:
    h = idle_harness.harness
    idle_harness.controls.idle = 2
    runner = h.runner(h.args, h.directory)
    with pytest.raises(h.module.Blocked, match="no further retry"):
        runner.run()
    assert idle_harness.idle_launches == ["gemini", "gemini"]
    assert len(runner.state["completed"]) == 1
    h.args.resume = True
    with pytest.raises(h.module.Blocked, match="no further retry"):
        h.runner(h.args, h.directory).run()
    assert idle_harness.idle_launches == ["gemini", "gemini"]
    assert h.launches == ["codex"]


@pytest.mark.parametrize(
    "first_log,second_log",
    [
        (AGY_IDLE_LINES, AGY_PARTIAL_LANE_PROGRESS),
        (AGY_PARTIAL_LANE_PROGRESS, AGY_IDLE_LINES),
    ],
    ids=["idle-then-partial", "partial-then-idle"],
)
def test_mixed_agy_incomplete_exits_block_on_second_exit(
    idle_harness: Any, first_log: str, second_log: str
) -> None:
    h = idle_harness.harness
    idle_harness.controls.idle = 2
    idle_harness.controls.log_text = first_log

    def switch_log(_: Path) -> None:
        idle_harness.controls.log_text = second_log

    idle_harness.controls.side_effect = switch_log
    runner = h.runner(h.args, h.directory)
    with pytest.raises(h.module.Blocked, match="no further retry"):
        runner.run()
    assert idle_harness.idle_launches == ["gemini", "gemini"]
    assert len(runner.state["completed"]) == 1
    h.args.resume = True
    with pytest.raises(h.module.Blocked, match="no further retry"):
        h.runner(h.args, h.directory).run()
    assert idle_harness.idle_launches == ["gemini", "gemini"]
    assert h.launches == ["codex"]


@pytest.mark.parametrize(
    "case", ["head", "threads", "comments", "result", "partial", "exit"]
)
@pytest.mark.parametrize(
    "log_text", [AGY_IDLE_LINES, AGY_PARTIAL_LANE_PROGRESS], ids=["idle", "partial"]
)
def test_unsafe_agy_incomplete_exit_is_not_retried(
    idle_harness: Any,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    log_text: str,
) -> None:
    h = idle_harness.harness
    controls = idle_harness.controls
    controls.log_text = log_text
    runner = h.runner(h.args, h.directory)
    if case == "head":
        controls.side_effect = lambda folder: monkeypatch.setattr(
            runner, "boundary", lambda: "f" * 40
        )
    elif case in ("threads", "comments"):
        controls.side_effect = lambda folder: monkeypatch.setattr(
            runner, case, lambda path: h.module.save(path, ["changed"])
        )
    elif case == "result":
        controls.side_effect = lambda folder: (folder / "result.json").write_text("{}")
    elif case == "partial":
        controls.side_effect = lambda folder: (
            folder / "result.json.recovery.json"
        ).write_text("{}")
    else:
        controls.exit_code = 1
    # The fake ledger helper reports an invalid result as a failed node call.
    with pytest.raises((h.module.Blocked, subprocess.CalledProcessError)):
        runner.run()
    assert idle_harness.idle_launches == ["gemini"]
    assert h.launches == ["codex"]
    assert len(runner.state["completed"]) == 1
    assert len(runner.state["attempts"]) == 2


@pytest.mark.parametrize(
    "evidence", ["comments", "threads", "result", "partial", "log", "unchanged"]
)
@pytest.mark.parametrize(
    "log_text,recovery,retry_dir",
    [
        (AGY_IDLE_LINES, "recover_idle_exit", "idle-retry"),
        (AGY_PARTIAL_LANE_PROGRESS, "recover_incomplete_exit", "incomplete-retry"),
    ],
    ids=["idle", "partial"],
)
def test_prepared_agy_retry_rechecks_evidence_before_launch(
    idle_harness: Any,
    monkeypatch: pytest.MonkeyPatch,
    evidence: str,
    log_text: str,
    recovery: str,
    retry_dir: str,
) -> None:
    h = idle_harness.harness
    idle_harness.controls.log_text = log_text
    runner = h.runner(h.args, h.directory)
    recover = getattr(runner, recovery)

    def interrupt(pending: dict[str, Any]) -> None:
        recover(pending)
        raise OSError("interrupted after retry preparation")

    monkeypatch.setattr(runner, recovery, interrupt)
    with pytest.raises(OSError, match="after retry preparation"):
        runner.run()
    before = h.module.read(h.directory / "state.json")
    assert before["pending"]["phase"] == "prepared"
    assert before["pending"]["folder"].endswith(f"/{retry_dir}")
    h.args.resume = True
    resumed = h.runner(h.args, h.directory)
    if evidence in ("comments", "threads"):
        monkeypatch.setattr(
            resumed, evidence, lambda path: h.module.save(path, ["changed"])
        )
    elif evidence in ("result", "partial", "log"):
        origin = h.directory / before["attempts"][1]["folder"]
        name = {
            "result": "result.json",
            "partial": "result.json.recovery.json",
            "log": "worker.log",
        }[evidence]
        (origin / name).write_text("{}")
    if evidence == "unchanged":
        assert resumed.run() == "converged"
        assert resumed.state["run_id"] == before["run_id"]
        assert idle_harness.idle_launches == ["gemini"]
    else:
        with pytest.raises(h.module.Blocked, match="evidence changed"):
            resumed.run()
        assert idle_harness.idle_launches == ["gemini"]
        assert len(resumed.state["completed"]) == 1


def test_agy_idle_lines_after_a_written_result_are_ordinary_success(
    idle_harness: Any,
) -> None:
    h = idle_harness.harness
    idle_harness.controls.with_result = True
    runner = h.runner(h.args, h.directory)
    assert runner.run() == "converged"
    assert idle_harness.idle_launches == ["gemini"]
    assert len(runner.state["attempts"]) == 4
    assert all(a["phase"] == "returned" for a in runner.state["attempts"])


def test_idle_text_from_another_engine_is_not_retried(idle_harness: Any) -> None:
    h = idle_harness.harness
    idle_harness.controls.engine = "codex"
    runner = h.runner(h.args, h.directory)
    with pytest.raises(h.module.Blocked, match="returned no result"):
        runner.run()
    assert idle_harness.idle_launches == ["codex"]
    assert runner.state["attempts"][0]["phase"] == "returned"
    assert runner.state["pending"]["phase"] == "returned"


STDIN_BANNER = "Reading additional input from stdin...\n"


@pytest.mark.parametrize(
    "text,expected",
    [
        (STDIN_BANNER, True),
        ("", True),
        (STDIN_BANNER + 'thread.started {"type": "thread.started"} as text\n', True),
        (STDIN_BANNER + json.dumps({"type": "error", "message": "x"}) + "\n", True),
        (STDIN_BANNER + json.dumps({"type": "thread.started", "thread_id": "t"}) + "\n", False),
        (json.dumps({"type": "turn.started"}) + "\n" + json.dumps({"type": "thread.started"}), False),
    ],
)
@pytest.mark.fast
def test_codex_startup_stall_recognition_needs_the_json_event(
    tmp_path: Path, text: str, expected: bool
) -> None:
    log = tmp_path / "worker.log"
    log.write_text(text)
    assert load("review-chain-runner").codex_startup_stalled(log) is expected


@pytest.mark.fast
def test_codex_startup_stall_requires_a_regular_log(tmp_path: Path) -> None:
    module = load("review-chain-runner")
    assert module.codex_startup_stalled(tmp_path / "missing.log") is False
    target = tmp_path / "target.log"
    target.write_text(STDIN_BANNER)
    link = tmp_path / "link.log"
    link.symlink_to(target)
    assert module.codex_startup_stalled(link) is False


def test_managed_worker_never_inherits_an_open_stdin_pipe(tmp_path: Path) -> None:
    module = load("review-chain-runner")
    program = (
        "import os, sys\n"
        "data = sys.stdin.read()\n"
        "a, b = os.fstat(0), os.stat(os.devnull)\n"
        "print((a.st_dev, a.st_ino) == (b.st_dev, b.st_ino), repr(data))\n"
    )
    read_end, write_end = os.pipe()
    saved = os.dup(0)
    os.dup2(read_end, 0)
    try:
        # The write end stays open: a worker inheriting this stdin never sees EOF.
        module.managed(
            [sys.executable, "-c", program],
            tmp_path / "worker.log",
            dict(os.environ),
            10,
        )
    finally:
        os.dup2(saved, 0)
        for fd in (saved, read_end, write_end):
            os.close(fd)
    assert (tmp_path / "worker.log").read_text() == "True ''\n"


def test_managed_stops_a_worker_that_never_starts(tmp_path: Path) -> None:
    module = load("review-chain-runner")
    log = tmp_path / "worker.log"
    marker = tmp_path / "survived"
    program = (
        "import pathlib, sys, time\n"
        f"print({STDIN_BANNER.strip()!r}, flush=True)\n"
        "time.sleep(20)\n"
        f"pathlib.Path({str(marker)!r}).write_text('late')\n"
    )
    with pytest.raises(module.StartupStalled, match="no thread.started event") as caught:
        module.managed(
            [sys.executable, "-c", program],
            log,
            dict(os.environ),
            30,
            startup_event="thread.started",
            startup_seconds=0.5,
        )
    assert not marker.exists()
    assert caught.value.cleanup_completed is True


def test_managed_keeps_a_worker_that_started(tmp_path: Path) -> None:
    module = load("review-chain-runner")
    started = json.dumps({"type": "thread.started", "thread_id": "t"})
    program = f"import time; print({started!r}, flush=True); time.sleep(2.0)"
    module.managed(
        [sys.executable, "-c", program],
        tmp_path / "worker.log",
        dict(os.environ),
        30,
        startup_event="thread.started",
        startup_seconds=1.0,
    )


def test_managed_without_a_startup_event_never_stalls(tmp_path: Path) -> None:
    module = load("review-chain-runner")
    module.managed(
        [sys.executable, "-c", "import time; time.sleep(1)"],
        tmp_path / "worker.log",
        dict(os.environ),
        30,
        startup_seconds=0.1,
    )


def test_codex_launcher_detaches_stdin_before_execution() -> None:
    lines = [
        line.strip()
        for line in (SCRIPTS / "run-codex-review.py").read_text().splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    marker = lines.index('launch_state("execution")')
    assert lines[marker - 3 : marker] == [
        "devnull = os.open(os.devnull, os.O_RDONLY)",
        "os.dup2(devnull, 0)",
        "os.close(devnull)",
    ]


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, "3600"), ("1", "1"), ("3599", "3599"), ("3600", "3600")],
)
def test_codex_launcher_accepts_bounded_review_timeout(
    monkeypatch: pytest.MonkeyPatch, value: str | None, expected: str
) -> None:
    module = load("run-codex-review")
    if value is None:
        monkeypatch.delenv("LOCAL_REVIEW_PASS_TIMEOUT_SECONDS", raising=False)
    else:
        monkeypatch.setenv("LOCAL_REVIEW_PASS_TIMEOUT_SECONDS", value)
    assert module.review_timeout_seconds() == expected


@pytest.mark.parametrize("value", ["", "0", "3601", "1.5", "no"])
def test_codex_launcher_rejects_invalid_review_timeout(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    module = load("run-codex-review")
    monkeypatch.setenv("LOCAL_REVIEW_PASS_TIMEOUT_SECONDS", value)
    with pytest.raises(ValueError, match="integer from 1 through 3600"):
        module.review_timeout_seconds()


def test_codex_gemini_launcher_defaults_to_sixty_minutes() -> None:
    launcher = (SCRIPTS / "run-agy-review.sh").read_text()
    assert "LOCAL_REVIEW_PASS_TIMEOUT_SECONDS:-3600" in launcher


@pytest.fixture
def stall_harness(harness: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Codex hangs before thread.started and the watchdog stops it."""
    module = harness.module
    wrapped = module.managed
    controls = SimpleNamespace(
        stalls=1, engine="codex", side_effect=None, started=False, cleanup_denied=False,
        cleanup_completed=False,
    )
    stalled: list[str | None] = []

    def managed(
        argv: list[str],
        log: Path,
        env: dict[str, str],
        timeout: int = 3600,
        **kwargs: Any,
    ) -> None:
        if (
            "AGENT_LOOP_REVIEW_RESULT_FILE" in env
            and env["AGENT_LOOP_REVIEW_ENGINE"] == controls.engine
            and controls.stalls
        ):
            controls.stalls -= 1
            stalled.append(kwargs.get("startup_event"))
            module.save(
                Path(env["ACTIVELOOM_LAUNCH_STATE"]),
                {
                    "version": 1,
                    "attempt_id": env["ACTIVELOOM_ATTEMPT_ID"],
                    "phase": "execution",
                    "review_started": None,
                },
            )
            text = STDIN_BANNER
            if controls.started:
                text += json.dumps({"type": "thread.started"}) + "\n"
            log.write_text(text)
            if controls.side_effect:
                controls.side_effect(log.parent)
            if controls.cleanup_denied:
                raise module.CleanupBlocked(
                    "codex exit not confirmed; process-group cleanup denied",
                    4242,
                    None,
                    False,
                )
            error = module.StartupStalled("codex emitted no thread.started event")
            if controls.cleanup_completed:
                error.cleanup_completed = True
            raise error
        wrapped(argv, log, env, timeout)

    monkeypatch.setattr(module, "managed", managed)
    return SimpleNamespace(harness=harness, controls=controls, stalled=stalled)


def test_codex_startup_stall_retries_the_same_round_once(
    stall_harness: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    h = stall_harness.harness
    runner = h.runner(h.args, h.directory)
    assert runner.run() == "converged"
    # The runner armed the watchdog for the Codex launch.
    assert stall_harness.stalled == ["thread.started"]
    assert h.launches == ["codex", "claude", "codex", "claude"]
    assert [(p["engine"], p["round"]) for p in runner.state["completed"]] == [
        ("codex", 1),
        ("claude", 1),
        ("codex", 2),
        ("claude", 2),
    ]
    assert len(runner.state["attempts"]) == 5
    failed, retry = runner.state["attempts"][:2]
    assert failed["phase"] == "startup_stall_failed"
    assert failed["failure_reason"] == "codex_startup_stall"
    assert failed["exit_status"] is None
    assert (failed["engine"], failed["round"]) == (retry["engine"], retry["round"])
    assert retry["folder"] == failed["folder"] + "/stall-retry"
    assert (h.directory / failed["folder"] / "worker.log").is_file()
    assert f"Codex startup stall: retrying codex pass 1 once at {HEAD}" in (
        capsys.readouterr().out
    )


def test_second_codex_startup_stall_blocks(stall_harness: Any) -> None:
    h = stall_harness.harness
    stall_harness.controls.stalls = 2
    runner = h.runner(h.args, h.directory)
    with pytest.raises(h.module.Blocked, match="no further retry"):
        runner.run()
    assert len(stall_harness.stalled) == 2
    assert runner.state["completed"] == []
    h.args.resume = True
    with pytest.raises(h.module.Blocked, match="no further retry"):
        h.runner(h.args, h.directory).run()
    assert len(stall_harness.stalled) == 2
    assert h.launches == []


@pytest.mark.parametrize(
    "case", ["head", "threads", "comments", "result", "partial", "started", "cleanup"]
)
def test_unsafe_codex_startup_stall_is_not_retried(
    stall_harness: Any, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    h = stall_harness.harness
    controls = stall_harness.controls
    runner = h.runner(h.args, h.directory)
    if case == "head":
        controls.side_effect = lambda folder: monkeypatch.setattr(
            runner, "boundary", lambda: "f" * 40
        )
    elif case in ("threads", "comments"):
        controls.side_effect = lambda folder: monkeypatch.setattr(
            runner, case, lambda path: h.module.save(path, ["changed"])
        )
    elif case == "result":
        controls.side_effect = lambda folder: (folder / "result.json").write_text("{}")
    elif case == "partial":
        controls.side_effect = lambda folder: (
            folder / "result.json.recovery.json"
        ).write_text("{}")
    elif case == "started":
        controls.started = True
    else:
        controls.cleanup_denied = True
    with pytest.raises(h.module.Blocked):
        runner.run()
    assert len(stall_harness.stalled) == 1
    assert h.launches == []
    assert runner.state["completed"] == []
    assert len(runner.state["attempts"]) == 1


@pytest.mark.parametrize("case", ["receipt", "no-receipt", "denied"])
def test_launch_records_cleanup_only_with_a_receipt(stall_harness: Any, case: str) -> None:
    h = stall_harness.harness
    stall_harness.controls.engine = "claude"
    stall_harness.controls.cleanup_completed = case == "receipt"
    stall_harness.controls.cleanup_denied = case == "denied"
    runner = h.runner(h.args, h.directory)
    with pytest.raises(h.module.Blocked):
        runner.run()
    attempt = h.module.read(h.directory / "state.json")["attempts"][-1]
    assert (attempt["engine"], attempt["exit_status"]) == ("claude", None)
    assert attempt["cleanup_completed"] is (case == "receipt")


def test_another_engine_stall_is_not_retried(stall_harness: Any) -> None:
    h = stall_harness.harness
    stall_harness.controls.engine = "claude"
    runner = h.runner(h.args, h.directory)
    with pytest.raises(h.module.Blocked, match="no thread.started"):
        runner.run()
    # Only Codex arms the watchdog; this fake stall stands in for any failure.
    assert stall_harness.stalled == [None]
    assert runner.state["attempts"][1]["phase"] == "execution_failed"


def test_checkpoint_blocked_without_result_stays_blocked_on_resume(
    idle_harness: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = idle_harness.harness
    # A checkpoint written before either Agy incomplete-exit classifier existed.
    recognize_idle = h.module.agy_idle_exit
    recognize_incomplete = h.module.agy_incomplete_exit
    monkeypatch.setattr(h.module, "agy_idle_exit", lambda log: False)
    monkeypatch.setattr(h.module, "agy_incomplete_exit", lambda log: False)
    with pytest.raises(h.module.Blocked, match="returned no result"):
        h.runner(h.args, h.directory).run()
    saved = h.module.read(h.directory / "state.json")
    assert saved["pending"]["phase"] == "returned"
    monkeypatch.setattr(h.module, "agy_idle_exit", recognize_idle)
    monkeypatch.setattr(h.module, "agy_incomplete_exit", recognize_incomplete)
    h.args.resume = True
    with pytest.raises(h.module.Blocked, match="returned no result"):
        h.runner(h.args, h.directory).run()
    assert idle_harness.idle_launches == ["gemini"]
    assert h.launches == ["codex"]


def load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(params=[False, True], ids=["standalone", "inside-review-worker"])
def enclosing_review(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    result = tmp_path / "enclosing-result.json"
    sentinel = "Original enclosing review evidence\n"
    result.write_text(sentinel)
    if request.param:
        for name, value in {
            "AGENT_LOOP_REVIEW_RESULT_FILE": str(result),
            "AGENT_LOOP_REVIEW_ENGINE": "claude",
            "AGENT_LOOP_REVIEW_ROUND": "1",
            "AGENT_LOOP_REVIEW_BASE_SHA": BASE,
            "AGENT_LOOP_PR_HEAD_SHA": HEAD,
        }.items():
            monkeypatch.setenv(name, value)
    yield
    assert result.read_text() == sentinel


@pytest.fixture
def harness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, enclosing_review: None
) -> Any:
    # This is a synthetic top-level controller, even when pytest itself runs
    # inside a real reviewer. Inherited worker state otherwise makes fake
    # validation commands look like launches and can overwrite the real result.
    for name in list(os.environ):
        if name.startswith(("AGENT_LOOP_", "ACTIVELOOM_")):
            monkeypatch.delenv(name)
    module = load("review-chain-runner")
    controller = load("local-review-handoff")
    directory = tmp_path / "checkpoint"
    directory.mkdir()
    authorization = tmp_path / "authorization.txt"
    authorization.write_text(
        "Review this synthetic PR; controller integrity selects Deep trigger 3."
    )
    args = SimpleNamespace(
        repo="example/repo",
        pr=1,
        base=BASE,
        tier="deep",
        author="codex",
        trigger=3,
        chain="codex,claude,codex,claude",
        cycle=None,
        check=[f'{sys.executable} -c "pass"'],
        require_dco=False,
        resume=False,
        authorization_file=str(authorization),
    )
    events: list[dict[str, Any]] = []
    launches: list[str] = []
    check_launches: list[tuple[list[str], dict[str, str]]] = []
    controls = SimpleNamespace(
        head=HEAD,
        outcome="clean",
        exit_code=0,
        missing=False,
        fail_attest=False,
        fail_check=False,
        preflight=False,
        finalization_failure=False,
        fail_recovery=False,
        start_restart=False,
    )
    monkeypatch.setattr(
        module, "command", lambda argv: BASE if argv[0] == "git" else "test-actor"
    )
    real_managed = module.managed
    # A real child writes one bounded result. It cannot call the controller or
    # schedule another reviewer. Only Runner.run can produce the whole chain.
    worker = tmp_path / "worker.py"
    worker.write_text("""import json, os, pathlib, sys
p = pathlib.Path(os.environ["AGENT_LOOP_REVIEW_RESULT_FILE"])
status = sys.argv[1]
if status != "missing":
    result = dict(version=3, status=status, engine=os.environ["AGENT_LOOP_REVIEW_ENGINE"],
        round=int(os.environ["AGENT_LOOP_REVIEW_ROUND"]), baseSha=os.environ["AGENT_LOOP_REVIEW_BASE_SHA"],
        beforeSha=os.environ["AGENT_LOOP_PR_HEAD_SHA"], afterSha=os.environ["AGENT_LOOP_PR_HEAD_SHA"],
        classification=None, findingFingerprints=[], finalLaneComplete=status != "blocked")
    if status == "blocked": result["blocker"] = "Synthetic blocked review"
    p.write_text(json.dumps(result))
sys.exit(int(sys.argv[2]))
""")

    def managed(
        argv: list[str],
        log: Path,
        env: dict[str, str],
        timeout: int = 3600,
        **_: Any,
    ) -> None:
        if "AGENT_LOOP_REVIEW_RESULT_FILE" in env:
            if controls.preflight:
                module.save(
                    Path(env["ACTIVELOOM_LAUNCH_STATE"]),
                    {
                        "version": 1,
                        "attempt_id": env["ACTIVELOOM_ATTEMPT_ID"],
                        "phase": "preflight",
                        "review_started": False,
                        "failure_reason": "dirty_surface",
                    },
                )
                log.write_text("synthetic preflight rejection\n")
                raise module.ProcessFailure("synthetic preflight failure", 1)
            launches.append(env["AGENT_LOOP_REVIEW_ENGINE"])
            result_path = Path(env["AGENT_LOOP_REVIEW_RESULT_FILE"])
            try:
                real_managed(
                    [
                        sys.executable,
                        str(worker),
                        "missing" if controls.missing else controls.outcome,
                        str(controls.exit_code),
                    ],
                    log,
                    env,
                    10,
                )
            finally:
                # The real sidecar is written by the worker before it exits, so
                # it must survive a cleanup failure raised on the way out.
                if controls.finalization_failure and result_path.is_file():
                    candidate = module.read(result_path)
                    module.save(
                        result_path,
                        {
                            **candidate,
                            "status": "blocked",
                            "finalLaneComplete": False,
                            "blocker": "Synthetic finalization failure",
                        },
                    )
                    module.save(
                        Path(str(result_path) + ".recovery.json"),
                        {"candidate": candidate, "blocked": module.digest(result_path)},
                    )
        elif controls.fail_check:
            raise module.Blocked("synthetic gate failure")
        else:
            check_launches.append((argv, env))
            real_managed(argv, log, env, 10)

    monkeypatch.setattr(module, "managed", managed)

    class FakeRunner(module.Runner):  # type: ignore[misc, name-defined]
        def preflight(self) -> None:
            pass

        def repository_root(self) -> Path:
            return Path.cwd().resolve()

        def target_revision(self) -> str:
            return BASE

        def merge_base(self, target: str, head: str) -> str:
            return BASE

        def validation_contract(self, revision: str) -> dict[str, Any] | None:
            return None

        def environment(self, engine: str) -> dict[str, str]:
            return {
                k: v
                for k, v in os.environ.items()
                if not k.startswith(("AGENT_LOOP_", "ACTIVELOOM_"))
            }

        def boundary(self) -> str:
            return str(controls.head)

        def dco(self, head: str) -> None:
            pass

        def threads(self, path: Path) -> list[int]:
            module.save(path, [])
            return []

        def comments(self, path: Path) -> None:
            module.save(path, [])

        def helper(self, name: str, *parts: str) -> dict[str, Any]:
            operation = parts[0]
            arguments = list(parts[1:])
            if "--restart" in arguments:
                arguments.remove("--restart")
                controls.start_restart = True
            options = dict(zip(arguments[::2], arguments[1::2], strict=True))
            plan = {
                "comment_id": 1,
                "run_id": "d" * 64,
                "base": BASE,
                "start_head": HEAD,
                "tier": args.tier,
                "max_rounds": controller.TIER_CAPS[args.tier],
                "sequence": (args.chain or args.cycle).split(","),
                "plan_mode": "chain" if args.chain else "cycle",
            }
            if operation in ("start-run", "authorize-pass"):
                return {"run_id": plan["run_id"], "verified": True}
            if operation == "next-pass":
                return dict(controller._sequence_decision(events, plan, options["--head"]))
            if operation == "validate-result":
                # Exercise the real vendored result validator, not a fake pass.
                result = subprocess.run(
                    ["node", str(SCRIPTS / "review-ledger.js"), *parts],
                    capture_output=True,
                    text=True,
                    check=True,
                )
                return dict(json.loads(result.stdout))
            if operation == "classify-effect":
                return {"effect": "non-behavioral"}
            if operation == "recover-result":
                if controls.fail_recovery:
                    raise module.Blocked("synthetic finalization verification failure")
                result_path = Path(options["--result-file"])
                receipt_path = Path(str(result_path) + ".recovery.json")
                assert (
                    module.digest(receipt_path) == options["--expected-recovery-sha256"]
                )
                receipt = module.read(receipt_path)
                current = module.read(result_path)
                if (
                    current != receipt["candidate"]
                    and module.digest(result_path) != receipt["blocked"]
                ):
                    raise module.Blocked("saved result changed")
                module.save(result_path, receipt["candidate"])
                return {"verified": True}
            if operation == "attest":
                marker = (
                    f"<!-- local-review-pass:v3 engine={options['--engine']} round={options['--round']} "
                    f"base={BASE} head={options['--head']} result-sha256={options['--expected-result-sha256']} -->\nReviewed."
                )
                if not any(e["body"] == marker for e in events):
                    events.append({"id": len(events) + 2, "body": marker})
                if controls.fail_attest:
                    controls.fail_attest = False
                    raise module.Blocked(
                        "synthetic interruption after remote attestation"
                    )
            return {"verified": True}

    return SimpleNamespace(
        module=module,
        args=args,
        directory=directory,
        runner=FakeRunner,
        controls=controls,
        events=events,
        launches=launches,
        check_launches=check_launches,
        real_managed=real_managed,
    )


@pytest.fixture
def validation_repair_harness(harness: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    h = harness
    wrapped = h.module.managed
    controls = SimpleNamespace(failures=1, exit_status=1, interrupt=False)
    repair_logs: list[str] = []

    def managed(argv: list[str], log: Path, env: dict[str, str], *args: Any, **kwargs: Any) -> None:
        if "AGENT_LOOP_REVIEW_RESULT_FILE" in env:
            if evidence := env.get("ACTIVELOOM_VALIDATION_FAILURE_LOG"):
                assert Path(evidence).read_text() == "synthetic required gate failure\n"
                repair_logs.append(evidence)
        elif controls.failures:
            controls.failures -= 1
            log.write_text("synthetic required gate failure\n")
            if controls.interrupt:
                raise KeyboardInterrupt
            raise h.module.ProcessFailure("synthetic required gate failure", controls.exit_status)
        wrapped(argv, log, env, *args, **kwargs)

    monkeypatch.setattr(h.module, "managed", managed)
    return SimpleNamespace(harness=h, controls=controls, repair_logs=repair_logs)


@pytest.mark.parametrize("engine", ["codex", "claude", "gemini"])
@pytest.mark.parametrize("repair_changes", [True, False])
@pytest.mark.parametrize(
    ("original_classification", "repair_classification"),
    [("material", "material"), ("minor", "minor"), ("minor", "material"), ("material", "minor")],
)
def test_changed_candidate_validation_repairs_preserve_original_transition(
    validation_repair_harness: Any, monkeypatch: pytest.MonkeyPatch, engine: str,
    repair_changes: bool, original_classification: str, repair_classification: str,
) -> None:
    v = validation_repair_harness
    h = v.harness
    h.args.chain = f"{engine}," + ("claude" if engine == "codex" else "codex")
    wrapped = h.module.managed

    def managed(argv: list[str], log: Path, env: dict[str, str], *args: Any, **kwargs: Any) -> None:
        wrapped(argv, log, env, *args, **kwargs)
        if "AGENT_LOOP_REVIEW_RESULT_FILE" in env and (
            len(h.launches) == 1 or len(h.launches) == 2 and repair_changes
        ):
            path = Path(env["AGENT_LOOP_REVIEW_RESULT_FILE"])
            result = h.module.read(path)
            h.controls.head = ("c" if len(h.launches) == 1 else "e") * 40
            result.update(
                status="changed", afterSha=h.controls.head,
                classification=original_classification if len(h.launches) == 1 else repair_classification,
                findingFingerprints=["original-finding" if len(h.launches) == 1 else "repair-finding"],
            )
            h.module.save(path, result)

    monkeypatch.setattr(h.module, "managed", managed)
    runner = h.runner(h.args, h.directory)
    runner.run()
    assert len(v.repair_logs) == 1
    assert h.launches == [engine, engine, h.args.chain.split(",")[1]]
    original = h.module.read(h.directory / "pass-1/result.json")
    repair = h.module.read(h.directory / "pass-1/validation-retry/result.json")
    combined = h.module.read(h.directory / "pass-1/validation-retry/combined-result.json")
    assert original["beforeSha"] == HEAD
    assert original["afterSha"] == repair["beforeSha"] == "c" * 40
    assert combined["beforeSha"] == HEAD
    assert combined["afterSha"] == repair["afterSha"] == ("e" if repair_changes else "c") * 40
    assert combined["status"] == "changed"
    assert combined["classification"] == (
        "material" if "material" in (original_classification, repair_classification if repair_changes else None)
        else "minor"
    )
    assert combined["findingFingerprints"] == ["original-finding"] + (
        ["repair-finding"] if repair_changes else []
    )
    assert len(runner.state["completed"]) == 2
    assert runner.state["run_id"] == "d" * 64


def test_blocked_changed_candidate_repair_is_not_recovered_automatically(
    validation_repair_harness: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = validation_repair_harness.harness
    wrapped = h.module.managed

    def managed(argv: list[str], log: Path, env: dict[str, str], *args: Any, **kwargs: Any) -> None:
        wrapped(argv, log, env, *args, **kwargs)
        if "AGENT_LOOP_REVIEW_RESULT_FILE" in env and len(h.launches) == 1:
            path = Path(env["AGENT_LOOP_REVIEW_RESULT_FILE"])
            result = h.module.read(path)
            h.controls.head = "c" * 40
            result.update(status="changed", afterSha=h.controls.head, classification="material",
                          findingFingerprints=["original-finding"])
            h.module.save(path, result)
            h.controls.outcome = "blocked"

    monkeypatch.setattr(h.module, "managed", managed)
    runner = h.runner(h.args, h.directory)
    with pytest.raises(h.module.Blocked, match="blocked validation repair requires explicit recovery"):
        runner.run()
    assert runner.state["head"] == HEAD
    assert runner.state["completed"] == []


@pytest.mark.parametrize("engine", ["codex", "claude", "gemini"])
def test_failed_validation_repairs_once_without_resetting_run_or_round(
    validation_repair_harness: Any, engine: str,
) -> None:
    v = validation_repair_harness
    h = v.harness
    other = "claude" if engine == "codex" else "codex"
    h.args.chain = f"{engine},{other},{engine},{other}"
    runner = h.runner(h.args, h.directory)
    assert runner.run() == "converged"
    assert h.launches == [engine, engine, other, engine, other]
    assert len(runner.state["attempts"]) == 5
    failed, repaired = runner.state["attempts"][:2]
    assert (failed["engine"], failed["round"]) == (repaired["engine"], repaired["round"])
    assert repaired["folder"] == failed["folder"] + "/validation-retry"
    assert len(v.repair_logs) == 1
    assert (h.directory / failed["folder"] / "result.json").is_file()
    assert not (h.directory / failed["folder"] / "validated.json").exists()
    assert runner.state["run_id"] == "d" * 64
    assert len(runner.state["completed"]) == 4


def test_validation_repair_failure_remains_blocked_on_repeated_resumes(
    validation_repair_harness: Any,
) -> None:
    v = validation_repair_harness
    h = v.harness
    v.controls.failures = 10
    for _ in range(3):
        runner = h.runner(h.args, h.directory)
        with pytest.raises(h.module.ProcessFailure):
            runner.run()
        h.args.resume = True
        assert len(runner.state["attempts"]) == 2
        assert runner.state["completed"] == []
        assert runner.state["run_id"] == "d" * 64
    assert h.launches == ["codex", "codex"]


@pytest.mark.parametrize("exit_status", [-9, 0, 124, 137])
def test_uncertain_or_timeout_validation_does_not_launch_repair(
    validation_repair_harness: Any, exit_status: int,
) -> None:
    v = validation_repair_harness
    h = v.harness
    v.controls.exit_status = exit_status
    runner = h.runner(h.args, h.directory)
    with pytest.raises(h.module.ProcessFailure):
        runner.run()
    assert h.launches == ["codex"]
    assert len(runner.state["attempts"]) == 1


def test_validation_interruption_does_not_authorize_repair(validation_repair_harness: Any) -> None:
    v = validation_repair_harness
    h = v.harness
    v.controls.interrupt = True
    runner = h.runner(h.args, h.directory)
    with pytest.raises(KeyboardInterrupt):
        runner.run()
    assert h.launches == ["codex"]
    assert runner.state["pending"]["phase"] == "returned"


def test_interrupted_validation_retry_staging_reuses_the_same_slot(
    validation_repair_harness: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    v = validation_repair_harness
    h = v.harness
    original = h.runner.stage_retry

    def interrupted(self: Any, *args: Any) -> Path:
        original(self, *args)
        raise KeyboardInterrupt

    monkeypatch.setattr(h.runner, "stage_retry", interrupted)
    with pytest.raises(KeyboardInterrupt):
        h.runner(h.args, h.directory).run()
    saved = h.module.read(h.directory / "state.json")
    assert saved["pending"]["phase"] == "validation_failed"
    assert len(saved["attempts"]) == 1
    monkeypatch.setattr(h.runner, "stage_retry", original)
    h.args.resume = True
    runner = h.runner(h.args, h.directory)
    assert runner.run() == "converged"
    assert len(v.repair_logs) == 1
    assert len(runner.state["attempts"]) == 5
    assert runner.state["run_id"] == saved["run_id"]


@pytest.mark.parametrize("mutation", ["none", "log", "result", "snapshot", "head", "ledger"])
def test_validation_recovery_rechecks_saved_evidence_on_resume(
    validation_repair_harness: Any, monkeypatch: pytest.MonkeyPatch, mutation: str,
) -> None:
    v = validation_repair_harness
    h = v.harness
    recover = h.runner.recover_validation

    def stop(self: Any, pending: Any) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(h.runner, "recover_validation", stop)
    with pytest.raises(KeyboardInterrupt):
        h.runner(h.args, h.directory).run()
    before = h.module.read(h.directory / "state.json")
    assert before["pending"]["phase"] == "validation_failed"
    folder = h.directory / before["pending"]["folder"]
    if mutation in {"log", "result", "snapshot"}:
        path = {"log": "check-0.log", "result": "result.json", "snapshot": "validation-threads.json"}[mutation]
        (folder / path).write_text("tampered")
    elif mutation == "head":
        monkeypatch.setattr(h.runner, "boundary", lambda self: "e" * 40)
    elif mutation == "ledger":
        monkeypatch.setattr(h.runner, "decision", lambda self, head: {"status": "exhausted"})
    monkeypatch.setattr(h.runner, "recover_validation", recover)
    h.args.resume = True
    runner = h.runner(h.args, h.directory)
    if mutation == "none":
        assert runner.run() == "converged"
        assert len(runner.state["attempts"]) == 5
    else:
        with pytest.raises(h.module.Blocked):
            runner.run()
        assert len(h.launches) == 1
    assert runner.state["run_id"] == before["run_id"]


@pytest.mark.parametrize("failures", [1, 2])
def test_refused_validation_repair_falls_back_to_gate_rerun(
    validation_repair_harness: Any, monkeypatch: pytest.MonkeyPatch, failures: int,
) -> None:
    v = validation_repair_harness
    h = v.harness
    v.controls.failures = failures
    recover = h.runner.recover_validation

    def stop(self: Any, pending: Any) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(h.runner, "recover_validation", stop)
    with pytest.raises(KeyboardInterrupt):
        h.runner(h.args, h.directory).run()
    saved = h.module.read(h.directory / "state.json")
    (h.directory / saved["pending"]["folder"] / "validation-threads.json").write_text("tampered")
    monkeypatch.setattr(h.runner, "recover_validation", recover)
    h.args.resume = True
    with pytest.raises(h.module.Blocked, match="repair refused"):
        h.runner(h.args, h.directory).run()
    saved = h.module.read(h.directory / "state.json")
    assert saved["pending"]["phase"] == "returned"
    assert saved["pending"]["validation_repair_refused"] is True
    runner = h.runner(h.args, h.directory)
    if failures == 1:
        assert runner.run() == "converged"
        assert h.launches == ["codex", "claude", "codex", "claude"]
    else:
        with pytest.raises(h.module.ProcessFailure):
            runner.run()
        assert h.launches == ["codex"]
        assert runner.state["pending"]["phase"] == "returned"
    assert v.repair_logs == []


def test_pending_pass_without_pre_pass_digests_gets_no_repair(
    validation_repair_harness: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    v = validation_repair_harness
    h = v.harness
    original = h.runner.record_validation_failure

    def legacy(self: Any, pending: Any, *args: Any) -> bool:
        pending.pop("before_threads_sha256")
        pending.pop("before_comments_sha256")
        return bool(original(self, pending, *args))

    monkeypatch.setattr(h.runner, "record_validation_failure", legacy)
    runner = h.runner(h.args, h.directory)
    with pytest.raises(h.module.ProcessFailure):
        runner.run()
    assert h.launches == ["codex"]
    assert runner.state["pending"]["phase"] == "returned"


@pytest.mark.parametrize("order", ["retry-then-repair", "repair-then-retry", "failed-repair-posts"])
def test_validation_repair_composes_with_another_retry_of_the_pass(
    provider_500_harness: Any, validation_repair_harness: Any,
    monkeypatch: pytest.MonkeyPatch, order: str,
) -> None:
    p = provider_500_harness
    v = validation_repair_harness
    h = v.harness
    h.args.chain = "claude,codex,claude,codex"
    posted: list[dict[str, Any]] = []
    inner = h.module.managed
    workers = 0

    def managed(argv: list[str], log: Path, env: dict[str, str], *args: Any, **kwargs: Any) -> None:
        nonlocal workers
        worker = "AGENT_LOOP_REVIEW_RESULT_FILE" in env
        if worker:
            workers += 1
            if order != "retry-then-repair":
                p.controls.failures = int(workers == 2)
        inner(argv, log, env, *args, **kwargs)
        # The clean candidate posts, as a first pass does with its refactor latch.
        if worker and not posted:
            posted.append({"id": 99, "body": "candidate"})

    monkeypatch.setattr(h.module, "managed", managed)
    monkeypatch.setattr(
        h.runner, "comments", lambda self, path: h.module.save(path, list(posted))
    )
    if order == "failed-repair-posts":
        p.controls.side_effect = lambda folder: posted.append({"id": 100, "body": "repair"})
    runner = h.runner(h.args, h.directory)
    if order == "failed-repair-posts":
        with pytest.raises(h.module.Blocked, match="requires reconciliation"):
            runner.run()
        assert runner.state["pending"]["phase"] == "provider_500_failed"
        return
    assert runner.run() == "converged"
    # The retried repair launch receives the same failed-gate evidence again.
    assert len(v.repair_logs) == (1 if order == "retry-then-repair" else 2)
    assert len(set(v.repair_logs)) == 1
    assert len(p.failures_seen) == 1
    assert [a["engine"] for a in runner.state["attempts"][:3]] == ["claude"] * 3


def test_one_invocation_runs_all_fixed_steps(harness: Any) -> None:
    runner = harness.runner(harness.args, harness.directory)
    assert runner.run() == "converged"
    assert harness.launches == ["codex", "claude", "codex", "claude"]
    assert len(runner.state["completed"]) == 4


@pytest.mark.parametrize("existing", [False, True])
def test_setup_combines_tier_and_reuses_unchanged_cross_engine_roster(
    harness: Any, monkeypatch: pytest.MonkeyPatch, existing: bool
) -> None:
    h = harness
    calls: list[tuple[str, ...]] = []
    original = h.runner.helper

    def helper(self: Any, name: str, *parts: str) -> dict[str, Any]:
        calls.append(parts)
        if parts[0] == "read-roster" and existing:
            return {"present": True, "version": 2, "author": "codex",
                    "reviewers": ["claude"], "head": "e" * 40}
        return dict(original(self, name, *parts))

    monkeypatch.setattr(h.runner, "helper", helper)
    assert h.runner(h.args, h.directory).run() == "converged"
    started = next(parts for parts in calls if parts[0] == "start-run")
    assert started[started.index("--trigger") + 1] == "3"
    assert not any(parts[0] == "post-pr-comment" for parts in calls)
    assert sum(parts[0] == "post-roster" for parts in calls) == int(not existing)
    if not existing:
        assert (h.directory / "roster.txt").read_text() == (
            "Review author: Codex. Independent reviewers: Claude.\n"
        )


@pytest.fixture
def start_run_harness(harness: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Record what the runner passes to `start-run`; `realized` is the controller's order."""
    harness.starts, harness.rosters, harness.realized = [], [], None
    original = harness.runner.helper

    def helper(self: Any, name: str, *parts: str) -> dict[str, Any]:
        if parts[0] == "start-run":
            harness.starts.append(list(parts))
            return {"run_id": "d" * 64, "verified": True, "sequence": harness.realized}
        if parts[0] == "post-roster":
            harness.rosters.append(parts[parts.index("--reviewers") + 1])
        return dict(original(self, name, *parts))

    monkeypatch.setattr(harness.runner, "helper", helper)
    return harness


def test_the_users_scope_decision_reaches_start_run(start_run_harness: Any) -> None:
    h = start_run_harness
    h.args.scope_decision, h.args.scope_decided_by = "keep", "user"
    assert h.runner(h.args, h.directory).run() == "converged"
    [start] = h.starts
    assert start[start.index("--scope-decision"):] == ["--scope-decision", "keep", "--scope-decided-by", "user"]
    assert start[start.index("--order-source") + 1] == "explicit" and "--exclude" not in start


@pytest.fixture
def run_main(start_run_harness: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """The real command line, up to `start-run`."""
    h, common = start_run_harness, tmp_path / "git"
    original = h.module.command
    monkeypatch.setattr(h.module, "command", lambda argv: (
        str(common) if argv == ["git", "rev-parse", "--git-common-dir"] else str(original(argv))
    ))
    monkeypatch.setattr(h.module, "Runner", h.runner)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state-home"))
    h.checkpoint = common / "activeloom-review" / "example-repo-1" / "state.json"

    def main(*flags: str) -> int:
        return int(h.module.main([
            "--repo", "example/repo", "--pr", "1", "--base", BASE, "--tier", "deep", "--trigger", "3",
            "--author", "codex", "--authorization-file", h.args.authorization_file,
            "--check", h.args.check[0], *flags,
        ]))

    h.main = main
    return h


def test_the_command_line_carries_the_users_scope_decision(run_main: Any) -> None:
    run_main.main("--chain", "codex,claude,codex,claude", "--scope-decision", "keep", "--scope-decided-by", "user")
    [start] = run_main.starts
    assert start[start.index("--scope-decision"):] == ["--scope-decision", "keep", "--scope-decided-by", "user"]


def test_the_command_line_carries_every_exclusion(run_main: Any, profile_start: Any) -> None:
    run_main.realized = ["claude", "gemini"]
    run_main.main("--cycle", "claude,gemini", "--until-converged", "--order-source", "profile",
                  "--exclude", "codex:authorship-ineligible")
    assert run_main.module.read(run_main.checkpoint)["config"]["exclude"] == ["codex:authorship-ineligible"]


def test_a_refused_start_can_be_replaced(run_main: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    h = run_main
    helper = h.runner.helper

    def refuse(self: Any, name: str, *parts: str) -> dict[str, Any]:
        if parts[0] == "start-run":
            raise h.module.Blocked("reserved order")
        return dict(helper(self, name, *parts))

    monkeypatch.setattr(h.runner, "helper", refuse)
    first = ["--chain", "claude,codex"]
    assert h.main(*first) == 2
    refused = h.module.read(h.checkpoint)
    assert refused["run_id"] is None
    # The same plan still needs --resume, and --resume never changes the plan.
    assert h.main(*first) == 2 and h.main("--chain", "codex,claude", "--resume") == 2
    assert h.module.read(h.checkpoint)["config"] == refused["config"]
    monkeypatch.setattr(h.runner, "helper", helper)
    assert h.main("--chain", "codex,claude,codex,claude", "--restart") == 0
    assert "--restart" in h.starts[-1]
    # Once a run exists, only its own arguments continue it.
    state = h.module.read(h.checkpoint)
    h.module.save(h.checkpoint, {**state, "status": "blocked"})
    assert h.main("--chain", "claude,codex") == 2 and h.main("--chain", "claude,codex", "--restart") == 2
    assert h.module.read(h.checkpoint)["config"] == state["config"]


@pytest.mark.parametrize(("stderr", "shown"), [
    ("local-review-handoff: scope checkpoint: re-run start-run with --scope-decision keep", True),
    ("local-review-handoff: pending order; with restart authority, use --restart", True),
    ("local-review-handoff: GitHub operation failed: secret detail --restart", False),
    ("local-review-handoff: ledger helper command failed: secret detail --restart", False),
    ("local-review-handoff: use --restart\nsecret detail", False),
    ("secret detail --restart", False),
])
def test_only_the_controllers_own_reason_is_shown(stderr: str, shown: bool) -> None:
    module = load("review-chain-runner")
    with pytest.raises(module.Blocked) as error:
        module.command([sys.executable, "-c", "import sys; sys.exit(sys.argv[1])", stderr])
    assert (stderr in str(error.value)) is shown
    assert shown or "secret" not in str(error.value)


@pytest.fixture
def profile_start(start_run_harness: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("ACTIVELOOM_REVIEW_PROFILE", str(tmp_path / "review-profile.json"))
    subprocess.run(
        [sys.executable, "-I", str(SCRIPTS / "review-profile.py"), "init", "--accept-defaults",
         "order.deep=codex,claude,gemini", "order_mode.deep=random"],
        capture_output=True, check=True,
    )
    h = start_run_harness
    h.args.chain, h.args.cycle = None, "claude,gemini"
    h.args.order_source, h.args.exclude = "profile", ["codex:authorship-ineligible"]
    return h


@pytest.mark.parametrize("excluded", [[], ["codex:typo"], ["codex:unavailable", "codex:unavailable"]])
def test_invalid_profile_start_leaves_no_checkpoint(profile_start: Any, excluded: list[str]) -> None:
    h = profile_start
    h.args.exclude = excluded
    with pytest.raises(h.module.Blocked, match="exclude|reason"):
        h.runner(h.args, h.directory).initialize()
    assert not (h.directory / "state.json").exists()
    h.args.exclude = ["codex:authorship-ineligible"]
    h.runner(h.args, h.directory).initialize()
    assert (h.directory / "state.json").is_file()


def test_a_profile_plan_is_recorded_as_profile_and_follows_the_realized_order(profile_start: Any) -> None:
    h = profile_start
    h.realized = ["gemini", "claude"]
    runner = h.runner(h.args, h.directory)
    runner.initialize()
    # The fake ledger replays `args.cycle`, so it must serve the drawn order.
    h.args.cycle = "gemini,claude"
    runner.initialize = lambda: None
    runner.run()
    [start] = h.starts
    at = start.index("--order-source")
    assert start[at : at + 6] == [
        "--order-source", "profile", "--exclude", "codex:authorship-ineligible", "--cycle", "claude,gemini",
    ]
    assert h.rosters == ["gemini,claude"]
    assert h.launches[:2] == ["gemini", "claude"]
    assert runner.engines() == ["gemini", "claude"]
    command = runner.recovery_command()
    assert "--cycle claude,gemini" in command
    assert "--order-source profile --exclude codex:authorship-ineligible" in command
    h.args.cycle, h.args.resume = "claude,gemini", True
    h.runner(h.args, h.directory).initialize()


@pytest.mark.parametrize("flags", [
    ["--chain", "claude,gemini", "--order-source", "profile"],
    ["--chain", "claude,gemini", "--exclude", "codex:unavailable"],
])
def test_profile_flags_need_a_profile_cycle(harness: Any, flags: list[str]) -> None:
    with pytest.raises(SystemExit):
        harness.module.main(["--repo", "example/repo", "--pr", "1", "--base", BASE, "--tier", "lean", "--author",
                             "codex", "--authorization-file", harness.args.authorization_file, *flags])


def test_restart_authorization_reaches_start_run(harness: Any) -> None:
    harness.args.restart = True
    runner = harness.runner(harness.args, harness.directory)
    assert runner.run() == "converged"
    assert harness.controls.start_restart is True
    assert runner.state["config"]["restart"] is True


@pytest.mark.parametrize("terminal", ["converged", "plan-complete", "exhausted"])
def test_restart_archives_completed_checkpoint_and_starts_fresh_run(
    harness: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, terminal: str
) -> None:
    module = harness.module
    common = tmp_path / "git"
    directory = common / "activeloom-review" / "example-repo-1"
    original_command = module.command

    def command(argv: list[str]) -> str:
        if argv == ["git", "rev-parse", "--git-common-dir"]:
            return str(common)
        return str(original_command(argv))

    monkeypatch.setattr(module, "command", command)
    monkeypatch.setattr(module, "Runner", harness.runner)
    arguments = [
        "--repo",
        "example/repo",
        "--pr",
        "1",
        "--base",
        BASE,
        "--tier",
        "deep",
        "--trigger",
        "3",
        "--author",
        "codex",
        "--chain",
        "codex,claude,codex,claude",
        "--check",
        harness.args.check[0],
        "--authorization-file",
        harness.args.authorization_file,
    ]
    assert module.main(arguments) == 0
    first = module.read(directory / "state.json")
    first["status"] = terminal
    module.save(directory / "state.json", first)
    harness.events.clear()  # The fake ledger does not scope attestations by run ID.

    assert module.main(arguments) == 2
    assert module.read(directory / "state.json") == first
    assert module.main([*arguments, "--restart"]) == 0
    archive = directory.with_name(directory.name + "-run-" + first["run_id"])
    assert module.read(archive / "state.json") == first
    assert module.read(directory / "state.json")["config"]["restart"] is True
    assert harness.controls.start_restart is True


@pytest.mark.parametrize("status", ["prepared", "running", "blocked"])
def test_restart_preserves_nonterminal_checkpoint(
    harness: Any, tmp_path: Path, status: str
) -> None:
    directory = harness.directory
    state = {"status": status, "run_id": "d" * 64, "pending": None}
    harness.module.save(directory / "state.json", state)

    with pytest.raises(harness.module.Blocked, match="nonterminal"):
        harness.module.archive_terminal_checkpoint(directory)

    assert harness.module.read(directory / "state.json") == state
    assert not directory.with_name(directory.name + "-run-" + state["run_id"]).exists()


def test_restart_preserves_checkpoint_when_archive_already_exists(
    harness: Any, tmp_path: Path
) -> None:
    directory = harness.directory
    state = {"status": "exhausted", "run_id": "d" * 64, "pending": None}
    harness.module.save(directory / "state.json", state)
    archive = tmp_path / (directory.name + "-run-" + state["run_id"])
    archive.mkdir()

    with pytest.raises(harness.module.Blocked, match="archive already exists"):
        harness.module.archive_terminal_checkpoint(directory)

    assert harness.module.read(directory / "state.json") == state
    assert archive.is_dir()


@pytest.fixture
def classification_harness(harness: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    h = harness
    managed_before = h.module.managed
    helper_before = h.runner.helper
    controls = SimpleNamespace(late_failure=True, fail_derivation=False)

    def managed(argv: list[str], log: Path, env: dict[str, str], *args: Any, **kwargs: Any) -> None:
        managed_before(argv, log, env, *args, **kwargs)
        if "AGENT_LOOP_REVIEW_RESULT_FILE" in env and len(h.launches) == 1:
            path = Path(env["AGENT_LOOP_REVIEW_RESULT_FILE"])
            result = h.module.read(path)
            h.controls.head = "c" * 40
            result.update(status="changed", afterSha=h.controls.head,
                          classification="minor", findingFingerprints=["finding"])
            h.module.save(path, result)

    def helper(self: Any, name: str, *parts: str) -> dict[str, Any]:
        if parts[0] == "classify-effect":
            return {"effect": "non-behavioral" if controls.late_failure else "behavioral"}
        if parts[0] == "attest" and controls.late_failure:
            raise h.module.Blocked("minor classification requires a non-behavioral change range")
        if parts[0] == "write-result":
            if controls.fail_derivation:
                raise h.module.Blocked("interrupted classification derivation")
            options = dict(zip(parts[1::2], parts[2::2], strict=True))
            path = Path(options["--result-file"])
            original = h.module.read(path.parent.parent / "result.json")
            assert options["--classification"] == "material"
            h.module.save(path, {**original, "classification": "material"})
            return {"verified": True}
        return dict(helper_before(self, name, *parts))

    monkeypatch.setattr(h.module, "managed", managed)
    monkeypatch.setattr(h.runner, "helper", helper)
    with pytest.raises(h.module.Blocked, match="minor classification"):
        h.runner(h.args, h.directory).run()
    controls.late_failure = False
    h.args.resume = True
    return SimpleNamespace(harness=h, controls=controls)


def test_late_classification_recovery_preserves_result_validation_and_budget(classification_harness: Any) -> None:
    h = classification_harness.harness
    before = h.module.read(h.directory / "state.json")
    folder = h.directory / "pass-1"
    originals = {name: (folder / name).read_bytes() for name in ("result.json", "validated.json", "historical.json")}
    runner = h.runner(h.args, h.directory)
    assert runner.run() == "converged"
    assert runner.state["run_id"] == before["run_id"]
    assert h.launches == ["codex", "claude", "codex", "claude"]
    assert len(runner.state["attempts"]) == 4
    for name, content in originals.items():
        assert (folder / name).read_bytes() == content
    recovered = h.module.read(folder / "classification-recovery/result.json")
    assert recovered == {**h.module.read(folder / "result.json"), "classification": "material"}
    assert (folder / "classification-recovery/validated.json").is_file()


@pytest.mark.parametrize("changed", [None, "result.json", "historical.json", "validated.json", "unknown-exit"])
def test_late_classification_recovery_resumes_and_rejects_changed_evidence(classification_harness: Any, changed: str | None) -> None:
    h = classification_harness.harness
    controls = classification_harness.controls
    controls.fail_derivation = True
    with pytest.raises(h.module.Blocked, match="interrupted classification"):
        h.runner(h.args, h.directory).run()
    state = h.module.read(h.directory / "state.json")
    assert state["pending"]["classification_origin"]
    if changed == "unknown-exit":
        state["attempts"][0]["exit_status"] = None
        h.module.save(h.directory / "state.json", state)
    elif changed:
        path = h.directory / "pass-1" / changed
        path.write_text(path.read_text() + "\n")
    controls.fail_derivation = False
    if changed:
        with pytest.raises(h.module.Blocked):
            h.runner(h.args, h.directory).run()
        assert h.launches == ["codex"]
    else:
        assert h.runner(h.args, h.directory).run() == "converged"
        assert h.launches == ["codex", "claude", "codex", "claude"]


def test_completed_result_recovery_keeps_the_run_and_owed_pass(harness: Any) -> None:
    harness.controls.finalization_failure = True
    harness.controls.fail_recovery = True
    with pytest.raises(harness.module.Blocked, match="finalization verification"):
        harness.runner(harness.args, harness.directory).run()
    original = harness.module.read(harness.directory / "state.json")
    assert original["pending"]["phase"] == "returned"
    assert original["pending"]["result_recovery_sha256"]
    assert original["completed"] == []
    assert harness.launches == ["codex"]
    harness.controls.fail_recovery = False
    harness.controls.finalization_failure = False
    harness.args.resume = True
    resumed = harness.runner(harness.args, harness.directory)
    assert resumed.run() == "converged"
    assert resumed.state["run_id"] == original["run_id"]
    assert harness.launches == ["codex", "claude", "codex", "claude"]
    assert len(resumed.state["attempts"]) == 4


@pytest.mark.parametrize(
    "changed", ["receipt", "snapshot", "result", "late-receipt", "unknown-exit"]
)
def test_completed_result_recovery_rejects_unbound_evidence(
    harness: Any, changed: str
) -> None:
    harness.controls.finalization_failure = True
    harness.controls.fail_recovery = True
    with pytest.raises(harness.module.Blocked):
        harness.runner(harness.args, harness.directory).run()
    state = harness.module.read(harness.directory / "state.json")
    pending = state["pending"]
    folder = harness.directory / pending["folder"]
    if changed in ("receipt", "snapshot", "result"):
        name = {
            "receipt": "result.json.recovery.json",
            "snapshot": "historical.json",
            "result": "result.json",
        }[changed]
        path = folder / name
        path.write_text(path.read_text() + "\n")
    elif changed == "late-receipt":
        pending.pop("result_recovery_sha256")
    else:
        pending["phase"] = "launching"
    harness.module.save(harness.directory / "state.json", state)
    harness.controls.fail_recovery = False
    harness.args.resume = True
    with pytest.raises(harness.module.Blocked):
        harness.runner(harness.args, harness.directory).run()
    assert harness.launches == ["codex"]
    assert not harness.events


def test_completed_result_recovery_replays_after_attestation_interruption(harness: Any) -> None:
    harness.controls.finalization_failure = True
    harness.controls.fail_attest = True
    with pytest.raises(harness.module.Blocked, match="after remote attestation"):
        harness.runner(harness.args, harness.directory).run()
    harness.controls.finalization_failure = False
    harness.args.resume = True
    resumed = harness.runner(harness.args, harness.directory)
    assert resumed.run() == "converged"
    assert harness.launches == ["codex", "claude", "codex", "claude"]
    assert len(resumed.state["completed"]) == 4


def test_cycle_stops_on_verified_convergence(harness: Any) -> None:
    harness.args.chain, harness.args.cycle = None, "codex,claude"
    runner = harness.runner(harness.args, harness.directory)
    assert runner.run() == "converged"
    assert harness.launches == ["codex", "claude"]


def test_tier_publication_reaches_real_ledger_dispatch(
    harness: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import shutil

    node = shutil.which("node")
    assert node
    original = harness.runner.helper
    checked: list[str] = []

    # Preserve setup recovery for a run started by an older controller without tier_in_run.
    harness.runner(harness.args, harness.directory).initialize()
    harness.module.save(
        harness.directory / "state.json",
        {
            **harness.module.read(harness.directory / "state.json"),
            "run_id": "d" * 64,
            "metadata_posted": False,
        },
    )
    harness.args.resume = True
    runner = harness.runner(harness.args, harness.directory)

    def helper(self: Any, name: str, *parts: str) -> dict[str, Any]:
        if parts[0] == "post-pr-comment":
            # Let the real parser/dispatcher validate the call, but make gh
            # unavailable so this test cannot perform any external mutation.
            result = subprocess.run(
                [node, str(SCRIPTS / "review-ledger.js"), *parts],
                env={**os.environ, "PATH": str(tmp_path)},
                capture_output=True,
                text=True,
            )
            assert result.returncode != 0
            assert "post-pr-comment requires" not in result.stderr
            assert "GitHub operation failed" in result.stderr
            checked.append(parts[parts.index("--head") + 1])
        return dict(original(self, name, *parts))

    monkeypatch.setattr(harness.runner, "helper", helper)
    assert runner.run() == "converged"
    assert checked == [HEAD]



@pytest.mark.parametrize("failure", ["authorization", "base", "copy"])
def test_initialization_failure_can_be_retried(
    harness: Any, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    authorization = Path(harness.args.authorization_file)
    content = authorization.read_text()
    original_command = harness.module.command
    original_copy = harness.module.shutil.copyfile
    if failure == "authorization":
        authorization.unlink()
    elif failure == "base":

        def missing_base(argv: list[str]) -> str:
            if argv[:3] == ["git", "rev-parse", "--verify"]:
                raise harness.module.Blocked("synthetic missing base")
            return str(original_command(argv))

        monkeypatch.setattr(harness.module, "command", missing_base)
    else:

        def interrupted_copy(source: Path, target: Path) -> None:
            raise OSError("synthetic interrupted copy")

        monkeypatch.setattr(harness.module.shutil, "copyfile", interrupted_copy)
    with pytest.raises((OSError, harness.module.Blocked)):
        harness.runner(harness.args, harness.directory).run()
    assert not (harness.directory / "state.json").exists()
    assert not harness.launches
    authorization.write_text(content)
    monkeypatch.setattr(harness.module, "command", original_command)
    monkeypatch.setattr(harness.module.shutil, "copyfile", original_copy)
    assert harness.runner(harness.args, harness.directory).run() == "converged"
    assert len(harness.launches) == 4


def test_resume_retries_unlaunched_thread_snapshot(
    harness: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = harness.runner.threads

    def unavailable(self: Any, path: Path) -> list[int]:
        raise harness.module.Blocked("synthetic network failure")

    monkeypatch.setattr(harness.runner, "threads", unavailable)
    with pytest.raises(harness.module.Blocked, match="network failure"):
        harness.runner(harness.args, harness.directory).run()
    state = harness.module.read(harness.directory / "state.json")
    assert state["pending"] is None
    assert not harness.launches
    monkeypatch.setattr(harness.runner, "threads", original)
    harness.args.resume = True
    resumed = harness.runner(harness.args, harness.directory)
    assert resumed.run() == "converged"
    assert resumed.state["run_id"] == state["run_id"]
    assert len(harness.launches) == 4


@pytest.mark.parametrize("directory", ["control", "pass-1"])
def test_preparation_refuses_symlink_directories(
    harness: Any, tmp_path: Path, directory: str
) -> None:
    target = tmp_path / "external"
    target.mkdir()
    (harness.directory / directory).symlink_to(target, target_is_directory=True)
    with pytest.raises(harness.module.Blocked, match="cannot be a symlink"):
        harness.runner(harness.args, harness.directory).run()
    assert not list(target.iterdir())
    assert not harness.launches


def test_uncheckpointed_worker_evidence_is_preserved(harness: Any) -> None:
    folder = harness.directory / "pass-1"
    folder.mkdir()
    evidence = folder / "worker.log"
    evidence.write_text("Existing worker evidence")
    with pytest.raises(harness.module.Blocked, match="uncheckpointed pass evidence"):
        harness.runner(harness.args, harness.directory).run()
    assert evidence.read_text() == "Existing worker evidence"
    assert not harness.launches


@pytest.mark.parametrize("failure", ["missing", "blocked", "exit", "check"])
def test_worker_failure_never_starts_next_engine(harness: Any, failure: str) -> None:
    if failure == "missing":
        harness.controls.missing = True
    elif failure == "blocked":
        harness.controls.outcome = "blocked"
    elif failure == "exit":
        harness.controls.exit_code = 1
    else:
        harness.controls.fail_check = True
    runner = harness.runner(harness.args, harness.directory)
    with pytest.raises(harness.module.Blocked):
        runner.run()
    assert harness.launches == ["codex"]
    assert runner.state["completed"] == []
    assert harness.events == []


PROVIDER_500 = (
    "API Error: 500 Internal server error. This is a server-side issue, "
    "usually temporary — try again in a moment.\n"
)


@pytest.fixture
def provider_500_harness(harness: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    original = harness.module.managed
    controls = SimpleNamespace(
        failures=1, side_effect=None, log=PROVIDER_500, exit_status=1,
        marker_phase="execution", engine="claude",
    )
    failures_seen: list[str] = []

    def managed(
        argv: list[str], log: Path, env: dict[str, str], timeout: int = 3600,
        **kwargs: Any,
    ) -> None:
        if (
            "AGENT_LOOP_REVIEW_RESULT_FILE" in env
            and env["AGENT_LOOP_REVIEW_ENGINE"] == controls.engine
            and controls.failures
        ):
            controls.failures -= 1
            failures_seen.append(env["ACTIVELOOM_ATTEMPT_ID"])
            harness.module.save(
                Path(env["ACTIVELOOM_LAUNCH_STATE"]),
                {
                    "version": 1,
                    "attempt_id": env["ACTIVELOOM_ATTEMPT_ID"],
                    "phase": controls.marker_phase,
                    "review_started": None,
                },
            )
            log.write_text(controls.log)
            if controls.side_effect:
                controls.side_effect(log.parent)
            raise harness.module.ProcessFailure(
                f"{controls.engine} exited", controls.exit_status
            )
        original(argv, log, env, timeout, **kwargs)

    monkeypatch.setattr(harness.module, "managed", managed)
    return SimpleNamespace(harness=harness, controls=controls, failures_seen=failures_seen)


@pytest.mark.parametrize(
    "text,expected",
    [
        (PROVIDER_500, True),
        ("bash: warning: setlocale: LC_ALL: unavailable\n" + PROVIDER_500, True),
        (
            "bash: warning: setlocale: LC_ALL: unavailable\n"
            "bash: warning: setlocale: LC_CTYPE: unavailable\n" + PROVIDER_500,
            True,
        ),
        ("reviewer output\n" + PROVIDER_500, False),
        (PROVIDER_500 + "reviewer output\n", False),
        ("API Error: 401 Unauthorized\n", False),
        ("API Error: 500 Internal server error.\n" * 2, False),
    ],
)
@pytest.mark.fast
def test_claude_provider_500_recognition_requires_sole_diagnostic(
    tmp_path: Path, text: str, expected: bool
) -> None:
    log = tmp_path / "worker.log"
    log.write_text(text)
    assert load("review-chain-runner").claude_provider_500(log) is expected


@pytest.mark.fast
def test_claude_provider_500_recognition_rejects_large_or_linked_logs(
    tmp_path: Path,
) -> None:
    recognize = load("review-chain-runner").claude_provider_500
    # One line, so only the size cap can reject it.
    oversized = tmp_path / "worker.log"
    oversized.write_text(PROVIDER_500.rstrip("\n") + "x" * 4096 + "\n")
    assert recognize(oversized) is False
    # Content that would otherwise match, so only the symlink check can reject it.
    target = tmp_path / "target.log"
    target.write_text(PROVIDER_500)
    link = tmp_path / "linked.log"
    link.symlink_to(target)
    assert recognize(link) is False
    assert recognize(tmp_path / "missing.log") is False


def test_claude_provider_500_retries_same_pass_without_spending_a_round(
    provider_500_harness: Any,
) -> None:
    h = provider_500_harness.harness
    runner = h.runner(h.args, h.directory)
    assert runner.run() == "converged"
    assert [(p["engine"], p["round"]) for p in runner.state["completed"]] == [
        ("codex", 1), ("claude", 1), ("codex", 2), ("claude", 2),
    ]
    assert len(runner.state["attempts"]) == 5
    failed, retry = runner.state["attempts"][1:3]
    assert failed["phase"] == "provider_500_failed"
    assert failed["failure_reason"] == "claude_provider_500"
    assert (failed["engine"], failed["round"]) == (retry["engine"], retry["round"])
    assert retry["folder"] == failed["folder"] + "/provider-retry"


def test_another_engine_provider_500_is_not_retried(
    provider_500_harness: Any,
) -> None:
    h = provider_500_harness.harness
    provider_500_harness.controls.engine = "codex"
    runner = h.runner(h.args, h.directory)
    with pytest.raises(h.module.Blocked, match="codex exited"):
        runner.run()
    assert len(provider_500_harness.failures_seen) == 1
    assert runner.state["attempts"][0]["phase"] == "execution_failed"
    assert runner.state["completed"] == []


def test_second_claude_provider_500_blocks(provider_500_harness: Any) -> None:
    h = provider_500_harness.harness
    provider_500_harness.controls.failures = 2
    runner = h.runner(h.args, h.directory)
    with pytest.raises(h.module.Blocked, match="no further retry"):
        runner.run()
    assert len(provider_500_harness.failures_seen) == 2
    assert len(runner.state["completed"]) == 1
    h.args.resume = True
    with pytest.raises(h.module.Blocked, match="no further retry"):
        h.runner(h.args, h.directory).run()
    assert len(provider_500_harness.failures_seen) == 2


@pytest.mark.parametrize(
    "case", ["head", "threads", "comments", "result", "partial", "log", "timeout", "marker"]
)
def test_unsafe_claude_provider_500_does_not_retry(
    provider_500_harness: Any, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    h = provider_500_harness.harness
    runner = h.runner(h.args, h.directory)
    if case == "head":
        provider_500_harness.controls.side_effect = lambda folder: monkeypatch.setattr(
            runner, "boundary", lambda: "f" * 40
        )
    elif case in ("threads", "comments"):
        provider_500_harness.controls.side_effect = lambda folder: monkeypatch.setattr(
            runner, case, lambda path: h.module.save(path, ["changed"])
        )
    elif case in ("result", "partial"):
        filename = "result.json" if case == "result" else "result.json.recovery.json"
        provider_500_harness.controls.side_effect = lambda folder: (
            folder / filename
        ).write_text("{}")
    else:
        if case == "log":
            provider_500_harness.controls.log = "reviewer output\n" + PROVIDER_500
        elif case == "timeout":
            provider_500_harness.controls.exit_status = 124
        else:
            provider_500_harness.controls.marker_phase = "ready"
    with pytest.raises(h.module.Blocked):
        runner.run()
    assert len(provider_500_harness.failures_seen) == 1
    assert len(runner.state["completed"]) == 1


@pytest.mark.parametrize("evidence", ["unchanged", "log", "threads", "result"])
def test_prepared_provider_retry_rechecks_evidence_on_resume(
    provider_500_harness: Any, monkeypatch: pytest.MonkeyPatch, evidence: str
) -> None:
    h = provider_500_harness.harness
    runner = h.runner(h.args, h.directory)
    recover = runner.recover_provider_500

    def interrupt(pending: dict[str, Any]) -> None:
        recover(pending)
        raise OSError("interrupted after provider-retry preparation")

    monkeypatch.setattr(runner, "recover_provider_500", interrupt)
    with pytest.raises(OSError, match="after provider-retry preparation"):
        runner.run()
    before = h.module.read(h.directory / "state.json")
    assert before["pending"]["phase"] == "prepared"
    h.args.resume = True
    resumed = h.runner(h.args, h.directory)
    origin = h.directory / before["attempts"][1]["folder"]
    if evidence == "log":
        (origin / "worker.log").write_text(PROVIDER_500 + "changed\n")
    elif evidence == "threads":
        monkeypatch.setattr(
            resumed, "threads", lambda path: h.module.save(path, ["changed"])
        )
    elif evidence == "result":
        (origin / "result.json").write_text("{}")
    if evidence == "unchanged":
        assert resumed.run() == "converged"
        assert resumed.state["run_id"] == before["run_id"]
    else:
        with pytest.raises(h.module.Blocked, match="evidence changed"):
            resumed.run()
        assert len(provider_500_harness.failures_seen) == 1


def test_resume_reconciles_attestation_without_rerunning_worker(harness: Any) -> None:
    harness.controls.fail_attest = True
    with pytest.raises(harness.module.Blocked, match="after remote attestation"):
        harness.runner(harness.args, harness.directory).run()
    harness.args.resume = True
    resumed = harness.runner(harness.args, harness.directory)
    assert resumed.run() == "converged"
    assert harness.launches == ["codex", "claude", "codex", "claude"]
    assert len(harness.events) == 4


def test_resume_can_rerun_failed_gate_not_the_worker(harness: Any) -> None:
    harness.controls.fail_check = True
    with pytest.raises(harness.module.Blocked):
        harness.runner(harness.args, harness.directory).run()
    harness.controls.fail_check = False
    harness.args.resume = True
    assert harness.runner(harness.args, harness.directory).run() == "converged"
    assert len(harness.launches) == 4


def test_clean_unchanged_pass_cites_the_gate_already_passed_at_that_head(
    harness: Any,
) -> None:
    h = harness
    runner = h.runner(h.args, h.directory)
    assert runner.run() == "converged"
    assert len(h.launches) == 4
    assert len(h.check_launches) == 1
    first = h.directory / "pass-1" / "validated.json"
    assert "cited_gate" not in h.module.read(first)
    gate = shlex.join(shlex.split(h.args.check[0]))
    for number in range(2, 5):
        folder = h.directory / f"pass-{number}"
        assert h.module.read(folder / "validated.json")["cited_gate"] == {
            "pass": "pass-1",
            "head": HEAD,
            "validated_sha256": h.module.digest(first),
        }
        assert not (folder / "check-0.log").exists()
        # The attestation still names the gating commands and the exact head.
        summary = (folder / "summary.txt").read_text()
        assert f"at {HEAD}." in summary
        assert "passed at this exact head in pass-1 of this run" in summary
        assert summary.endswith(gate + "\n")
    assert "passed at this exact head:\n" in (
        h.directory / "pass-1" / "summary.txt"
    ).read_text()


def test_first_pass_after_resume_runs_the_gate_before_any_citation(
    harness: Any,
) -> None:
    h = harness
    h.controls.fail_attest = True
    with pytest.raises(h.module.Blocked, match="after remote attestation"):
        h.runner(h.args, h.directory).run()
    assert len(h.check_launches) == 1
    h.args.resume = True
    assert h.runner(h.args, h.directory).run() == "converged"
    # Pass 1 keeps its saved receipt; pass 2 has no gate from this process to
    # cite and runs one, which passes 3 and 4 then cite.
    assert len(h.check_launches) == 2
    cited = [
        h.module.read(h.directory / f"pass-{number}" / "validated.json")
        .get("cited_gate", {})
        .get("pass")
        for number in range(1, 5)
    ]
    assert cited == [None, None, "pass-2", "pass-2"]


@pytest.mark.parametrize(
    "case",
    [
        "citable",
        "no-earlier-gate",
        "changed",
        "head-moved",
        "recorded-head-differs",
        "different-gates",
        "different-policy",
        "repair-pass",
        "repair-refused",
    ],
)
def test_gate_is_cited_only_for_a_clean_unchanged_pass_under_the_same_contract(
    harness: Any, case: str
) -> None:
    h = harness
    runner = h.runner(h.args, h.directory)
    runner.state = {"head": HEAD, "config": {"validation_policy_revision": BASE}}
    validation = {"mode": "contract-v1", "gates": ["full"], "commands": []}
    (h.directory / "pass-1").mkdir()
    h.module.save(h.directory / "pass-1" / "validated.json", {"head": HEAD})
    runner.passed_gates[HEAD] = {
        "identity": runner.gate_identity(validation),
        "pass": "pass-1",
    }
    pending: dict[str, Any] = {"before": HEAD}
    result = {"status": "clean"}
    if case == "no-earlier-gate":
        runner.passed_gates.clear()
    elif case == "changed":
        result["status"] = "changed"
    elif case == "head-moved":
        pending["before"] = BASE
    elif case == "recorded-head-differs":
        runner.state["head"] = BASE
    elif case == "different-gates":
        validation = {**validation, "gates": ["backend"]}
    elif case == "different-policy":
        runner.state["config"]["validation_policy_revision"] = HEAD
    elif case == "repair-pass":
        pending["validation_origin"] = "attempt"
    elif case == "repair-refused":
        pending["validation_repair_refused"] = True
    citation = runner.citable_gate(pending, HEAD, result, validation)
    if case == "citable":
        assert citation is not None and citation["pass"] == "pass-1"
    else:
        assert citation is None


@pytest.mark.parametrize("case", ["changed-receipt", "chained", "outside", "other-head"])
def test_saved_gate_citation_is_rechecked_against_the_cited_receipt(
    harness: Any, case: str
) -> None:
    h = harness
    runner = h.runner(h.args, h.directory)
    assert runner.run() == "converged"
    saved = h.module.read(h.directory / "pass-2" / "validated.json")
    citation = saved.pop("cited_gate")
    assert runner.verify_gate_citation(citation, saved) == "pass-1"
    message = "cannot verify"
    if case == "changed-receipt":
        (h.directory / "pass-1" / "validated.json").write_text("{}")
        message = "evidence changed"
    elif case == "chained":
        # Only a gate the runner ran counts, never another citation.
        citation = {
            "pass": "pass-3",
            "head": HEAD,
            "validated_sha256": h.module.digest(
                h.directory / "pass-3" / "validated.json"
            ),
        }
        message = "does not cover"
    elif case == "outside":
        citation = {**citation, "pass": "../pass-1"}
    elif case == "other-head":
        citation = {**citation, "head": BASE}
    with pytest.raises(h.module.Blocked, match=message):
        runner.verify_gate_citation(citation, saved)


@pytest.mark.parametrize("cited_receipt", ["intact", "changed"])
def test_resumed_pass_rechecks_its_saved_gate_citation(
    harness: Any, cited_receipt: str
) -> None:
    h = harness

    interrupted = h.runner(h.args, h.directory)
    helper = interrupted.helper

    def interrupt_first_claude_pass(name: str, *parts: str) -> dict[str, Any]:
        if parts[0] == "attest" and "claude" in parts:
            h.controls.fail_attest = True
        return dict(helper(name, *parts))

    interrupted.helper = interrupt_first_claude_pass
    # Pass 2 saves its citation of pass 1, then stops before it is recorded.
    with pytest.raises(h.module.Blocked, match="after remote attestation"):
        interrupted.run()
    saved = h.module.read(h.directory / "pass-2" / "validated.json")
    assert saved["cited_gate"]["pass"] == "pass-1"
    h.args.resume = True
    resumed = h.runner(h.args, h.directory)
    if cited_receipt == "changed":
        (h.directory / "pass-1" / "validated.json").write_text("{}")
        with pytest.raises(h.module.Blocked, match="evidence changed"):
            resumed.run()
        assert len(h.launches) == 2
        return
    assert resumed.run() == "converged"
    assert h.module.read(h.directory / "pass-2" / "validated.json") == saved
    assert "in pass-1 of this run" in (
        h.directory / "pass-2" / "summary.txt"
    ).read_text()
    # Pass 3 is the first validated by the new process, so it runs the gate.
    assert len(h.check_launches) == 2


def test_resume_rejects_changed_plan_and_tampered_snapshot(harness: Any) -> None:
    harness.controls.fail_check = True
    with pytest.raises(harness.module.Blocked):
        harness.runner(harness.args, harness.directory).run()
    harness.args.resume = True
    harness.args.chain = "claude,codex"
    with pytest.raises(harness.module.Blocked, match="same plan"):
        harness.runner(harness.args, harness.directory).run()
    harness.args.chain = "codex,claude,codex,claude"
    (harness.directory / "control/local-review-handoff.py").write_text("tampered")
    with pytest.raises(harness.module.Blocked, match="launcher changed"):
        harness.runner(harness.args, harness.directory).run()
    assert len(harness.launches) == 1


def validation_contract(
    module: ModuleType,
    *,
    base_environment: dict[str, str] | None = None,
    policy_revision: str = BASE,
) -> dict[str, Any]:
    document = {
        "schema_version": 1,
        "fallback_gate": "full",
        "gates": {
            "backend": {
                "paths": ["apps/backend/**", "packages/shared/**"],
                "commands": [{"argv": [sys.executable, "-c", "pass"]}],
                "environment": {"NODE_ENV": "development"},
            },
            "full": {
                "commands": [{"argv": [sys.executable, "-c", "pass"]}],
                "environment": {"CI": "true"},
            },
        },
    }
    raw = json.dumps(document).encode()
    return {
        "mode": "contract-v1",
        "path": module.VALIDATION_CONTRACT,
        "policy_revision": policy_revision,
        "manifest_sha256": module.hashlib.sha256(raw).hexdigest(),
        "contract": module.parse_validation_contract(raw),
        "base_environment": base_environment or {"PATH": "/test/bin"},
    }


def test_target_revision_pins_the_live_base_tip_not_a_stale_base_ref_oid(
    harness: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    live = "c" * 40
    calls: list[list[str]] = []

    def command(argv: list[str]) -> str:
        calls.append(argv)
        if argv[:2] == ["gh", "pr"]:
            assert "baseRefOid" not in argv
            return "staging"
        if argv[:2] == ["git", "ls-remote"]:
            assert argv[-1] == "refs/heads/staging"
            return f"{live}\trefs/heads/staging"
        if argv[:2] == ["git", "fetch"]:
            return ""
        raise AssertionError(argv)

    monkeypatch.setattr(harness.module, "command", command)
    runner = harness.runner(harness.args, harness.directory)
    assert harness.module.Runner.target_revision(runner) == live
    assert calls[-1] == ["git", "fetch", "--quiet", "--no-tags", "origin", live]


def test_repository_contract_selects_gate_and_scrubs_ambient_environment(
    harness: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = harness
    contract = validation_contract(h.module, policy_revision=HEAD)
    revisions: list[str] = []
    h.args.check = None
    monkeypatch.setenv("VITEST_MAX_WORKERS", "99")
    monkeypatch.setenv("EXAMPLE_SECRET", "must-not-leak")
    monkeypatch.setattr(h.runner, "target_revision", lambda self: HEAD)

    def contract_for_revision(self: Any, revision: str) -> dict[str, Any]:
        revisions.append(revision)
        return contract

    monkeypatch.setattr(
        h.runner,
        "validation_contract",
        contract_for_revision,
    )
    monkeypatch.setattr(
        h.runner, "changed_paths", lambda self, base, head: ["apps/backend/api.py"]
    )

    runner = h.runner(h.args, h.directory)
    assert runner.run() == "converged"
    assert runner.state["config"]["checks"] == []
    assert runner.state["config"]["validation"] == contract
    assert runner.state["config"]["validation_policy_revision"] == HEAD
    assert revisions == [HEAD]
    # Later clean passes on the unchanged head cite the first pass's gate.
    assert h.check_launches == [
        (
            [sys.executable, "-c", "pass"],
            {"PATH": "/test/bin", "NODE_ENV": "development"},
        )
    ]
    for number in range(1, 5):
        receipt = h.module.read(h.directory / f"pass-{number}" / "validated.json")
        assert receipt["mode"] == "contract-v1"
        assert receipt["gates"] == ["backend"]
        assert receipt["manifest_sha256"] == contract["manifest_sha256"]
        assert receipt.get("cited_gate", {}).get("pass") == (
            None if number == 1 else "pass-1"
        )


def test_repository_contract_adds_fallback_for_unmatched_paths(harness: Any) -> None:
    runner = harness.runner(harness.args, harness.directory)
    runner.state = {
        "base": BASE,
        "config": {
            "checks": [],
            "validation": validation_contract(harness.module),
        },
    }
    runner.changed_paths = lambda base, head: [
        "apps/backend/api.py",
        "docs/operator.md",
    ]
    resolved = runner.resolved_validation(HEAD)
    assert resolved["gates"] == ["backend", "full"]
    assert [command["environment"] for command in resolved["commands"]] == [
        {"PATH": "/test/bin", "NODE_ENV": "development"},
        {"PATH": "/test/bin", "CI": "true"},
    ]


def test_always_gate_does_not_claim_fallback_path_coverage(harness: Any) -> None:
    contract = validation_contract(harness.module)
    contract["contract"]["gates"] = {
        "baseline": {
            "paths": [],
            "always": True,
            "commands": [["just", "lint"]],
            "environment": {},
        },
        **contract["contract"]["gates"],
    }
    runner = harness.runner(harness.args, harness.directory)
    runner.state = {
        "base": BASE,
        "config": {"checks": [], "validation": contract},
    }
    runner.changed_paths = lambda base, head: ["docs/operator.md"]

    resolved = runner.resolved_validation(HEAD)
    assert resolved["gates"] == ["baseline", "full"]


def test_repository_contract_rejects_legacy_checks_after_opt_in(
    harness: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    contract = validation_contract(harness.module)
    monkeypatch.setattr(
        harness.runner, "validation_contract", lambda self, base: contract
    )
    with pytest.raises(harness.module.Blocked, match="remove --check"):
        harness.runner(harness.args, harness.directory).run()
    assert harness.launches == []


def test_new_run_requires_the_pull_request_merge_base(
    harness: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        harness.runner, "merge_base", lambda self, target, head: HEAD
    )
    with pytest.raises(harness.module.Blocked, match="pull request merge base"):
        harness.runner(harness.args, harness.directory).run()
    assert harness.launches == []


def test_runner_requires_the_repository_worktree_root(
    harness: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        harness.runner, "repository_root", lambda self: Path.cwd().parent
    )
    with pytest.raises(harness.module.Blocked, match="worktree root"):
        harness.runner(harness.args, harness.directory).run()
    assert harness.launches == []


def test_legacy_repository_still_requires_a_check(harness: Any) -> None:
    harness.args.check = None
    with pytest.raises(harness.module.Blocked, match="pass --check"):
        harness.runner(harness.args, harness.directory).run()
    assert harness.launches == []


def test_repository_contract_rejects_environment_drift_on_resume(
    harness: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness.args.check = None
    harness.controls.fail_check = True
    monkeypatch.setenv("HOME", "/first/home")
    monkeypatch.setattr(
        harness.runner,
        "validation_contract",
        lambda self, base: validation_contract(
            harness.module, base_environment={"HOME": os.environ["HOME"]}
        ),
    )
    monkeypatch.setattr(
        harness.runner, "changed_paths", lambda self, base, head: ["docs/change.md"]
    )
    with pytest.raises(harness.module.Blocked, match="synthetic gate failure"):
        harness.runner(harness.args, harness.directory).run()
    assert harness.launches == ["codex"]

    harness.args.resume = True
    harness.controls.fail_check = False
    monkeypatch.setenv("HOME", "/second/home")
    with pytest.raises(harness.module.Blocked, match="same plan"):
        harness.runner(harness.args, harness.directory).run()
    assert harness.launches == ["codex"]


def test_validation_contract_is_loaded_from_pinned_base(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = load("review-chain-runner")
    repository = tmp_path / "repo"
    repository.mkdir()

    def git(*args: str) -> str:
        result = subprocess.run(
            ["git", *args], cwd=repository, capture_output=True, text=True, check=True
        )
        return result.stdout.strip()

    git("init", "-q")
    git("config", "user.name", "Test User")
    git("config", "user.email", "test@example.com")
    manifest = repository / module.VALIDATION_CONTRACT
    valid = {
        "schema_version": 1,
        "fallback_gate": "full",
        "gates": {"full": {"commands": [{"argv": ["true"]}]}},
    }
    manifest.write_text(json.dumps(valid))
    git("add", module.VALIDATION_CONTRACT)
    git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD")
    manifest.write_text('{"schema_version": 999}')
    git("add", module.VALIDATION_CONTRACT)
    git("commit", "-qm", "head changes its own contract")
    monkeypatch.chdir(repository)

    runner = module.Runner(SimpleNamespace(), tmp_path / "state")
    contract = runner.validation_contract(base)
    assert contract is not None
    assert contract["contract"] == module.parse_validation_contract(
        json.dumps(valid).encode()
    )
    assert contract["manifest_sha256"] == module.hashlib.sha256(
        json.dumps(valid).encode()
    ).hexdigest()


def test_standalone_contract_validation_supports_adoption_prs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    module = load("review-chain-runner")
    document = {
        "schema_version": 1,
        "fallback_gate": "full",
        "gates": {"full": {"commands": [{"argv": ["true"]}]}},
    }
    path = tmp_path / module.VALIDATION_CONTRACT
    path.write_text(json.dumps(document))
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    nested = tmp_path / "nested"
    nested.mkdir()
    (nested / module.VALIDATION_CONTRACT).write_text(json.dumps(document))
    monkeypatch.chdir(nested)
    assert module.main(["--validate-contract"]) == 2
    assert "worktree root" in capsys.readouterr().err
    monkeypatch.chdir(tmp_path)

    assert module.main(["--validate-contract"]) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["status"] == "valid"
    assert output["gates"] == ["full"]
    assert output["sha256"] == module.digest(path)


def test_standalone_contract_validation_rejects_invalid_or_linked_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    module = load("review-chain-runner")
    path = tmp_path / module.VALIDATION_CONTRACT
    path.write_text('{"schema_version": true}')
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    monkeypatch.chdir(tmp_path)
    assert module.main(["--validate-contract"]) == 2
    assert "validation contract invalid" in capsys.readouterr().err

    target = tmp_path / "target.json"
    target.write_text(
        '{"schema_version":1,"fallback_gate":"full","gates":'
        '{"full":{"commands":[{"argv":["true"]}]}}}'
    )
    path.unlink()
    path.symlink_to(target)
    assert module.main(["--validate-contract"]) == 2
    assert "expected a regular file" in capsys.readouterr().err


@pytest.mark.parametrize(
    "mutate,message",
    [
        (lambda value: value.update(schema_version=2), "schema_version"),
        (lambda value: value.update(schema_version=True), "schema_version"),
        (lambda value: value.update(extra=True), "unknown contract field"),
        (
            lambda value: value["gates"]["backend"].update(environment={"API_TOKEN": "x"}),
            "forbidden environment name",
        ),
        (
            lambda value: value["gates"]["backend"].update(commands=[{"argv": "test"}]),
            "argv arrays",
        ),
        (
            lambda value: value["gates"]["backend"].update(paths=[]),
            "paths or always true",
        ),
        (
            lambda value: value["gates"]["backend"].update(always=True),
            "not both",
        ),
    ],
)
@pytest.mark.fast
def test_validation_contract_rejects_unsafe_or_ambiguous_schema(
    mutate: Any, message: str
) -> None:
    module = load("review-chain-runner")
    document = {
        "schema_version": 1,
        "fallback_gate": "full",
        "gates": {
            "backend": {
                "paths": ["apps/backend/**"],
                "commands": [{"argv": ["just", "test", "backend"]}],
            },
            "full": {"commands": [{"argv": ["just", "test"]}]},
        },
    }
    mutate(document)
    with pytest.raises(module.Blocked, match=message):
        module.parse_validation_contract(json.dumps(document).encode())


@pytest.mark.fast
def test_validation_contract_rejects_duplicate_json_keys() -> None:
    module = load("review-chain-runner")
    raw = b'{"schema_version":1,"schema_version":1,"fallback_gate":"full","gates":{}}'
    with pytest.raises(module.Blocked, match="duplicate validation contract key"):
        module.parse_validation_contract(raw)


@pytest.mark.parametrize(
    "path,pattern,expected",
    [
        ("apps/backend/api.py", "apps/backend/**", True),
        ("apps/backend/services/api.py", "apps/backend/**", True),
        ("apps/backend/services/api.py", "apps/*", False),
        ("README.md", "**/*.md", True),
        ("docs/guide.md", "**/*.md", True),
        ("docs/guide.rst", "**/*.md", False),
    ],
)
@pytest.mark.fast
def test_validation_path_matching_is_slash_aware(
    path: str, pattern: str, expected: bool
) -> None:
    assert load("review-chain-runner").validation_path_matches(path, pattern) is expected


def test_resume_cannot_promote_unknown_worker_exit(harness: Any) -> None:
    harness.controls.exit_code = 1
    with pytest.raises(harness.module.Blocked):
        harness.runner(harness.args, harness.directory).run()
    harness.args.resume = True
    harness.args.recover_preflight = True
    with pytest.raises(harness.module.Blocked, match="exit is unknown"):
        harness.runner(harness.args, harness.directory).run()
    assert len(harness.launches) == 1


def test_dco_checks_every_non_merge_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = load("review-chain-runner")
    args = SimpleNamespace()
    runner = module.Runner(args, tmp_path)
    runner.state = {"config": {"require_dco": True}, "base": BASE}
    monkeypatch.setattr(
        module,
        "command",
        lambda argv: HEAD if "rev-list" in argv else "Unsigned commit",
    )
    with pytest.raises(module.Blocked, match="DCO sign-off missing"):
        runner.dco(HEAD)
    monkeypatch.setattr(
        module,
        "command",
        lambda argv: HEAD
        if "rev-list" in argv
        else "Signed-off-by: Test <test@example.com>",
    )
    runner.dco(HEAD)


@pytest.mark.parametrize("denied_signal", [signal.SIGTERM, signal.SIGKILL])
def test_chain_advances_after_cleanup_denial_for_absent_group(
    harness: Any, monkeypatch: pytest.MonkeyPatch, denied_signal: int
) -> None:
    real_killpg = os.killpg
    probes: list[int] = []

    def killpg(pid: int, sig: int) -> None:
        if sig == denied_signal:
            raise PermissionError(1, "Operation not permitted")
        if sig == 0:
            probes.append(pid)
        real_killpg(pid, sig)

    monkeypatch.setattr(harness.module.os, "killpg", killpg)
    assert harness.runner(harness.args, harness.directory).run() == "converged"
    assert harness.launches == ["codex", "claude", "codex", "claude"]
    assert probes


def test_completed_worker_resumes_after_cleanup_group_disappears(
    harness: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_killpg = os.killpg

    def denied(pid: int, sig: int) -> None:
        raise PermissionError(1, "synthetic cleanup denial")

    monkeypatch.setattr(harness.module.os, "killpg", denied)
    with pytest.raises(harness.module.Blocked, match="process-group cleanup denied"):
        harness.runner(harness.args, harness.directory).run()
    state = harness.module.read(harness.directory / "state.json")
    assert harness.launches == ["codex"]
    assert state["completed"] == []
    assert state["attempts"][0]["exit_status"] == 0
    stale = state["attempts"][0]["process_group"]

    # The resumed chain launches real workers, so only the reaped group is
    # stubbed; probing its recycled pid for real would depend on the host.
    def probe(pid: int, sig: int) -> None:
        if pid == stale:
            assert sig == 0, "recovery must not send another cleanup signal"
            raise ProcessLookupError(3, "synthetic absent group")
        real_killpg(pid, sig)

    monkeypatch.setattr(harness.module.os, "killpg", probe)
    harness.args.resume = True
    resumed = harness.runner(harness.args, harness.directory)
    assert resumed.run() == "converged"
    assert resumed.state["run_id"] == state["run_id"]
    assert harness.launches == ["codex", "claude", "codex", "claude"]
    assert len(resumed.state["attempts"]) == 4


@pytest.mark.parametrize(
    "obstacle,refusal",
    [
        ("live", "process group still exists"),
        ("denied", "cannot inspect the process group"),
        ("result", "evidence changed after cleanup failure"),
        ("log", "evidence changed after cleanup failure"),
        ("late-receipt", "evidence changed after cleanup failure"),
        ("exit", "requires a recorded successful worker exit"),
        ("exit-false", "requires a recorded successful worker exit"),
        ("identity", "requires a recorded successful worker exit"),
        ("duplicate", "cleanup recovery attempt changed"),
        ("group-missing", "process group is unavailable"),
        ("group-bool", "process group is unavailable"),
    ],
)
def test_cleanup_recovery_requires_absence_and_unchanged_completed_evidence(
    harness: Any, monkeypatch: pytest.MonkeyPatch, obstacle: str, refusal: str
) -> None:
    def denied(pid: int, sig: int) -> None:
        raise PermissionError(1, "synthetic cleanup denial")

    monkeypatch.setattr(harness.module.os, "killpg", denied)
    with pytest.raises(harness.module.Blocked, match="process-group cleanup denied"):
        harness.runner(harness.args, harness.directory).run()
    state = harness.module.read(harness.directory / "state.json")
    folder = harness.directory / state["pending"]["folder"]
    if obstacle in ("result", "log"):
        path = folder / ("result.json" if obstacle == "result" else "worker.log")
        path.write_text(path.read_text() + "\n")
    elif obstacle == "late-receipt":
        (folder / "result.json.recovery.json").write_text("{}")
    elif obstacle == "exit":
        state["attempts"][0]["exit_status"] = None
    elif obstacle == "exit-false":
        state["attempts"][0]["exit_status"] = False
    elif obstacle == "identity":
        state["attempts"][0]["engine"] = "claude"
    elif obstacle == "duplicate":
        state["attempts"].append(dict(state["attempts"][0]))
    elif obstacle == "group-missing":
        state["attempts"][0].pop("process_group")
    elif obstacle == "group-bool":
        state["attempts"][0]["process_group"] = True
    harness.module.save(harness.directory / "state.json", state)

    def probe(pid: int, sig: int) -> None:
        assert sig == 0, "recovery must not send another cleanup signal"
        if obstacle == "denied":
            raise PermissionError(1, "synthetic denied probe")
        if obstacle != "live":
            raise ProcessLookupError(3, "synthetic absent group")

    monkeypatch.setattr(harness.module.os, "killpg", probe)
    harness.args.resume = True
    resumed = harness.runner(harness.args, harness.directory)
    with pytest.raises(harness.module.Blocked, match=refusal):
        resumed.run()
    assert harness.launches == ["codex"]
    assert not harness.events
    # The refusal must come from the recovery guard, leaving the sealed attempt
    # exactly as it was rather than from some later stage after a promotion.
    blocked = harness.module.read(harness.directory / "state.json")
    assert blocked["pending"]["phase"] == "cleanup_blocked"
    assert blocked["attempts"][0]["phase"] == "cleanup_blocked"
    assert "cleanup_reconciled" not in blocked["attempts"][0]


def test_cleanup_denial_survives_an_unreadable_completed_output(
    harness: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_digest = harness.module.digest

    def unreadable(path: Path) -> str:
        if path.name == "result.json":
            raise OSError(13, "synthetic unreadable result")
        return str(real_digest(path))

    def denied(pid: int, sig: int) -> None:
        raise PermissionError(1, "synthetic cleanup denial")

    monkeypatch.setattr(harness.module.os, "killpg", denied)
    monkeypatch.setattr(harness.module, "digest", unreadable)
    # An I/O error while sealing must not displace the cleanup denial or leave
    # the attempt half-sealed; only Blocked being caught would let it through.
    with pytest.raises(harness.module.Blocked, match="process-group cleanup denied"):
        harness.runner(harness.args, harness.directory).run()
    state = harness.module.read(harness.directory / "state.json")
    assert state["attempts"][0]["exit_status"] == 0
    assert state["attempts"][0]["phase"] != "cleanup_blocked"
    assert state["pending"]["phase"] != "cleanup_blocked"
    assert "cleanup_result_sha256" not in state["pending"]
    assert harness.launches == ["codex"]


@pytest.mark.parametrize("tamper", [False, True])
def test_cleanup_denial_seals_the_finalization_receipt(
    harness: Any, monkeypatch: pytest.MonkeyPatch, tamper: bool
) -> None:
    real_killpg = os.killpg
    harness.controls.finalization_failure = True

    def denied(pid: int, sig: int) -> None:
        raise PermissionError(1, "synthetic cleanup denial")

    monkeypatch.setattr(harness.module.os, "killpg", denied)
    with pytest.raises(harness.module.Blocked, match="process-group cleanup denied"):
        harness.runner(harness.args, harness.directory).run()
    state = harness.module.read(harness.directory / "state.json")
    pending = state["pending"]
    folder = harness.directory / pending["folder"]
    receipt = folder / "result.json.recovery.json"
    # The seal must bind the receipt observed at the worker's exit, not a
    # sidecar that appears while the group is being reconciled.
    assert pending["phase"] == "cleanup_blocked"
    assert pending["result_recovery_sha256"] == harness.module.digest(receipt)
    if tamper:
        receipt.write_text(receipt.read_text() + "\n")
    stale = state["attempts"][0]["process_group"]

    def probe(pid: int, sig: int) -> None:
        if pid == stale:
            assert sig == 0, "recovery must not send another cleanup signal"
            raise ProcessLookupError(3, "synthetic absent group")
        real_killpg(pid, sig)

    monkeypatch.setattr(harness.module.os, "killpg", probe)
    harness.controls.finalization_failure = False
    harness.args.resume = True
    resumed = harness.runner(harness.args, harness.directory)
    if tamper:
        with pytest.raises(
            harness.module.Blocked, match="evidence changed after cleanup failure"
        ):
            resumed.run()
        assert harness.launches == ["codex"]
        assert not harness.events
        return
    assert resumed.run() == "converged"
    assert resumed.state["run_id"] == state["run_id"]
    assert harness.launches == ["codex", "claude", "codex", "claude"]


@pytest.mark.parametrize("exit_code,missing", [(7, False), (0, True)])
def test_cleanup_denial_does_not_make_an_incomplete_review_resumable(
    harness: Any, monkeypatch: pytest.MonkeyPatch, exit_code: int, missing: bool
) -> None:
    real_killpg = os.killpg
    harness.controls.exit_code = exit_code
    harness.controls.missing = missing

    def denied(pid: int, sig: int) -> None:
        raise PermissionError(1, "synthetic cleanup denial")

    monkeypatch.setattr(harness.module.os, "killpg", denied)
    with pytest.raises(harness.module.Blocked, match="process-group cleanup denied"):
        harness.runner(harness.args, harness.directory).run()
    state = harness.module.read(harness.directory / "state.json")
    assert state["attempts"][0]["exit_status"] == exit_code
    # Unsealable output never half-seals the attempt, and never displaces the
    # cleanup denial the operator has to act on.
    assert state["attempts"][0]["phase"] != "cleanup_blocked"
    assert state["pending"]["phase"] != "cleanup_blocked"
    assert "cleanup_result_sha256" not in state["pending"]
    monkeypatch.setattr(harness.module.os, "killpg", real_killpg)
    harness.controls.exit_code = 0
    harness.controls.missing = False
    harness.args.resume = True
    with pytest.raises(harness.module.Blocked):
        harness.runner(harness.args, harness.directory).run()
    assert harness.launches == ["codex"]
    assert not harness.events


@pytest.mark.parametrize("probe_denied", [False, True])
def test_managed_cleanup_denial_blocks_when_group_absence_is_unproven(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, probe_denied: bool
) -> None:
    module = load("review-chain-runner")

    def killpg(pid: int, sig: int) -> None:
        if sig != 0 or probe_denied:
            raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(module.os, "killpg", killpg)
    with pytest.raises(module.Blocked, match="process-group cleanup denied"):
        module.managed(
            [sys.executable, "-c", "pass"],
            tmp_path / "worker.log",
            dict(os.environ),
            5,
        )


def test_managed_cleanup_denial_does_not_hide_failed_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = load("review-chain-runner")
    real_killpg = os.killpg

    def killpg(pid: int, sig: int) -> None:
        if sig:
            raise PermissionError(1, "Operation not permitted")
        real_killpg(pid, sig)

    monkeypatch.setattr(module.os, "killpg", killpg)
    with pytest.raises(module.Blocked) as caught:
        module.managed(
            [sys.executable, "-c", "raise SystemExit(7)"],
            tmp_path / "worker.log",
            dict(os.environ),
            5,
        )
    # The probe proves the group is gone, so the worker's own failure surfaces.
    assert str(caught.value).endswith(f"exited 7; inspect {tmp_path / 'worker.log'}")
    assert "process-group cleanup denied" not in str(caught.value)


def test_managed_cleanup_denial_keeps_timeout_cause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = load("review-chain-runner")
    real_killpg = os.killpg
    groups: list[int] = []

    def killpg(pid: int, sig: int) -> None:
        groups.append(pid)
        if sig:
            raise PermissionError(1, "Operation not permitted")
        real_killpg(pid, sig)

    monkeypatch.setattr(module.os, "killpg", killpg)
    try:
        with pytest.raises(module.Blocked) as caught:
            module.managed(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                tmp_path / "worker.log",
                dict(os.environ),
                1,
            )
    finally:
        for pid in set(groups):
            try:
                real_killpg(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
    message = str(caught.value)
    assert "exit not confirmed" in message
    assert "process-group cleanup denied" in message
    assert "worker timed out after 1s" in message
    assert "sleep" not in message


def test_managed_timeout_stops_worker(tmp_path: Path) -> None:
    module = load("review-chain-runner")
    with pytest.raises(subprocess.TimeoutExpired):
        module.managed(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            tmp_path / "worker.log",
            dict(os.environ),
            0.1,
        )


@pytest.mark.parametrize("stale", [False, True])
@pytest.mark.parametrize("repair", [False, True])
def test_codex_launcher_pins_boundary_without_changing_model(
    tmp_path: Path, stale: bool, repair: bool,
) -> None:
    import shutil

    launcher = tmp_path / "run-codex-review.py"
    shutil.copyfile(SCRIPTS / launcher.name, launcher)
    for name in (
        "review-launch-state.py",
        "review-profile.py",
        "review-profile.defaults.json",
    ):
        shutil.copyfile(SCRIPTS / name, tmp_path / name)
    (tmp_path / "local-review-handoff.py").write_text("print('{}')\n")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    tool = """import json, os, pathlib, sys
name = pathlib.Path(sys.argv[0]).name
args = sys.argv[1:]
if name == "gh":
    if args[0] == "pr": print(json.dumps(dict(headRefOid="a"*40, headRefName="fix/example", headRepository=dict(nameWithOwner="example/repo"), author=dict(login="actor"))))
    elif args[0] == "repo": print("example/repo")
    else: print("actor")
elif name == "git":
    if args[0] == "rev-parse": print("a"*40)
    elif args[0] == "ls-remote": print(("e" if os.environ["STALE"] == "1" else "a")*40 + "\\trefs/heads/fix/example")
elif name == "timeout":
    pathlib.Path(os.environ["TIMEOUT_CAPTURE"]).write_text(json.dumps(args[:3]))
    os.execvp(args[3], args[3:])
else: pathlib.Path(os.environ["CAPTURE"]).write_text(json.dumps(args))
"""
    for name in ("gh", "git", "timeout", "codex"):
        path = bindir / name
        path.write_text(f"#!{sys.executable}\n" + tool)
        path.chmod(0o700)
    capture = tmp_path / "captured.json"
    timeout_capture = tmp_path / "timeout.json"
    result = subprocess.run(
        [
            sys.executable,
            str(launcher),
            "--repo",
            "example/repo",
            "--pr",
            "1",
            "--base",
            BASE,
            "--head",
            HEAD,
            "--round",
            "1",
        ],
        cwd=tmp_path,
        env={
            **{
                k: v
                for k, v in os.environ.items()
                if not k.startswith(("AGENT_LOOP_", "ACTIVELOOM_"))
            },
            "PATH": str(bindir) + os.pathsep + os.environ["PATH"],
            "CAPTURE": str(capture),
            "TIMEOUT_CAPTURE": str(timeout_capture),
            "STALE": "1" if stale else "0",
            "ACTIVELOOM_REVIEW_MODEL": "inherit",
            "ACTIVELOOM_REVIEW_EFFORT": "high",
            **({"ACTIVELOOM_VALIDATION_FAILURE_LOG": "/private/check-0.log"} if repair else {}),
        },
        capture_output=True,
        text=True,
    )
    if stale:
        assert result.returncode != 0
        assert not capture.exists()
    else:
        assert result.returncode == 0, result.stderr
        assert json.loads(timeout_capture.read_text()) == [
            "--signal=TERM",
            "--kill-after=30s",
            "3600s",
        ]
        argv = json.loads(capture.read_text())
        assert argv[:2] == ["exec", "--ephemeral"]
        assert "--json" in argv
        assert "-m" not in argv and "--ignore-user-config" not in argv
        assert argv[argv.index('model_reasoning_effort="high"') - 1] == "-c"
        assert "one Codex review pass" in argv[-1]
        assert (
            f"review pass on PR #1 in example/repo, round 1, pinned base {BASE}, "
            f"exact head {HEAD}. "
        ) in argv[-1]
        assert "absolute paths" not in argv[-1]
        assert "Do not launch another engine" in argv[-1]
        assert ("one bounded repair attempt" in argv[-1]) is repair


def test_codex_launcher_records_execution_and_forwards_run_id(
    tmp_path: Path,
) -> None:
    import shutil

    launcher = tmp_path / "run-codex-review.py"
    shutil.copyfile(SCRIPTS / launcher.name, launcher)
    for name in (
        "review-launch-state.py",
        "review-profile.py",
        "review-profile.defaults.json",
    ):
        shutil.copyfile(SCRIPTS / name, tmp_path / name)
    handoff = tmp_path / "handoff.json"
    (tmp_path / "local-review-handoff.py").write_text(
        "import json, os, sys\n"
        "open(os.environ['HANDOFF'], 'w').write(json.dumps(sys.argv[1:]))\n"
    )
    bindir = tmp_path / "bin"
    bindir.mkdir()
    tool = """import json, os, pathlib, sys
name = pathlib.Path(sys.argv[0]).name
args = sys.argv[1:]
if name == "gh":
    if args[0] == "pr": print(json.dumps(dict(headRefOid="a"*40, headRefName="fix/example", headRepository=dict(nameWithOwner="example/repo"), author=dict(login="actor"))))
    elif args[0] == "repo": print("example/repo")
    else: print("actor")
elif name == "git":
    if args[0] == "rev-parse": print("a"*40)
    elif args[0] == "ls-remote": print("a"*40 + "\\trefs/heads/fix/example")
elif name == "timeout": os.execvp(args[3], args[3:])
else: pathlib.Path(os.environ["CAPTURE"]).write_text(pathlib.Path(os.environ["ACTIVELOOM_LAUNCH_STATE"]).read_text())
"""
    for name in ("gh", "git", "timeout", "codex"):
        path = bindir / name
        path.write_text(f"#!{sys.executable}\n" + tool)
        path.chmod(0o700)
    capture = tmp_path / "observed-by-reviewer.json"
    result = subprocess.run(
        [
            sys.executable,
            str(launcher),
            *("--repo", "example/repo", "--pr", "1", "--base", BASE),
            *("--head", HEAD, "--round", "1"),
        ],
        cwd=tmp_path,
        env={
            **{
                k: v
                for k, v in os.environ.items()
                if not k.startswith(("AGENT_LOOP_", "ACTIVELOOM_"))
            },
            "PATH": str(bindir) + os.pathsep + os.environ["PATH"],
            "CAPTURE": str(capture),
            "HANDOFF": str(handoff),
            "ACTIVELOOM_LAUNCH_STATE": str(tmp_path / "launch.json"),
            "ACTIVELOOM_ATTEMPT_ID": "attempt-1",
            "ACTIVELOOM_RUN_ID": "f" * 64,
            "ACTIVELOOM_REVIEW_MODEL": "example-model",
            "ACTIVELOOM_REVIEW_EFFORT": "max",
        },
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    # The reviewer process itself must already see execution evidence, so any
    # failure it reports can never be read back as preflight-only.
    observed = json.loads(capture.read_text())
    assert observed["attempt_id"] == "attempt-1"
    assert observed["phase"] == "execution"
    assert observed["review_started"] is None
    argv = json.loads(handoff.read_text())
    assert argv[0] == "authorize-pass"
    # The reviewer launch itself is captured by a sibling test; here the
    # pinned settings must at least resolve without a profile on disk.
    assert argv[argv.index("--run-id") + 1] == "f" * 64


@pytest.mark.parametrize(
    ("launcher", "starts_reviewer"),
    [
        ("run-claude-review.sh", "exec timeout "),
        ("run-agy-review.sh", 'run_agy_managed "$result_file" '),
        ("run-codex-review.py", "os.execv("),
    ],
)
def test_runner_launchers_mark_execution_before_the_reviewer_starts(
    launcher: str, starts_reviewer: str
) -> None:
    lines = [
        line.strip()
        for line in (SCRIPTS / launcher).read_text().splitlines()
        if line.strip()
    ]
    marker = (
        'launch_state("execution")'
        if launcher.endswith(".py")
        else "launch_state execution"
    )
    assert lines.count(marker) == 1
    assert lines[lines.index(marker) + 1].startswith(starts_reviewer)
    authorization = next(i for i, line in enumerate(lines) if "authorize-pass" in line)
    block = "\n".join(lines[authorization : authorization + 18])
    assert (
        "ACTIVELOOM_RUN_ID" in block
        if launcher.endswith(".py")
        else '"${run_id_args[@]}"' in block
    )
    if not launcher.endswith(".py"):
        assert 'run_id_args=(--run-id "$ACTIVELOOM_RUN_ID")' in lines


@pytest.mark.fast
def test_launch_state_helper_copies_are_identical() -> None:
    assert (SCRIPTS / "review-launch-state.py").read_bytes() == (
        ROOT / ".claude/skills/critique/scripts/review-launch-state.py"
    ).read_bytes()


def test_preflight_recovery_keeps_completed_passes_and_budget(
    harness: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness.args.chain = "claude,codex,gemini"
    original = harness.module.managed
    rejected = False

    def managed(
        argv: list[str],
        log: Path,
        env: dict[str, str],
        timeout: int = 3600,
        **_: Any,
    ) -> None:
        nonlocal rejected
        if env.get("AGENT_LOOP_REVIEW_ENGINE") == "gemini" and not rejected:
            rejected = True
            log.write_text("agy relay surface checkout must be clean\n")
            if env.get("ACTIVELOOM_LAUNCH_STATE"):
                harness.module.save(
                    Path(env["ACTIVELOOM_LAUNCH_STATE"]),
                    {
                        "version": 1,
                        "attempt_id": env["ACTIVELOOM_ATTEMPT_ID"],
                        "phase": "preflight",
                        "review_started": False,
                        "failure_reason": "dirty_surface",
                    },
                )
            raise harness.module.ProcessFailure("synthetic dirty surface", 1)
        original(argv, log, env, timeout)

    monkeypatch.setattr(harness.module, "managed", managed)
    with pytest.raises(harness.module.Blocked, match="dirty surface"):
        harness.runner(harness.args, harness.directory).run()
    state = harness.module.read(harness.directory / "state.json")
    assert harness.launches == ["claude", "codex"]
    assert state["pending"]["engine"] == "gemini"
    assert state["pending"]["round"] == 1
    harness.args.resume = True
    harness.args.recover_preflight = True
    resumed = harness.runner(harness.args, harness.directory)
    assert resumed.run() == "converged"
    assert resumed.state["run_id"] == state["run_id"]
    assert resumed.state["config"] == state["config"]
    assert resumed.state["completed"][:2] == state["completed"]
    assert harness.launches == ["claude", "codex", "gemini"]
    assert len(resumed.state["attempts"]) == 4
    assert resumed.state["attempts"][2]["review_started"] is False
    assert resumed.state["attempts"][2]["failure_reason"] == "dirty_surface"


@pytest.mark.parametrize("broken_engine", ["codex", "claude", "gemini"])
def test_all_engines_preflight_before_any_review(
    harness: Any, monkeypatch: pytest.MonkeyPatch, broken_engine: str
) -> None:
    harness.args.chain = "claude,codex,gemini"
    checked: list[str] = []
    monkeypatch.setattr(harness.runner, "prepare_installation", lambda self: None)
    monkeypatch.setattr(harness.runner, "preflight", harness.module.Runner.preflight)

    def managed(
        argv: list[str],
        log: Path,
        env: dict[str, str],
        timeout: int = 3600,
        **_: Any,
    ) -> None:
        assert argv[-1] == "--preflight-only"
        engine = next(
            e
            for e, name in harness.module.LAUNCHERS.items()
            if name == Path(argv[1]).name
        )
        checked.append(engine)
        if engine == broken_engine:
            raise harness.module.Blocked("synthetic missing tool")

    monkeypatch.setattr(harness.module, "managed", managed)
    runner = harness.runner(harness.args, harness.directory)
    with pytest.raises(harness.module.Blocked, match="selected-engine preflight"):
        runner.run()
    assert checked == ["claude", "codex", "gemini"]
    assert runner.state["run_id"] is None
    assert runner.state["attempts"] == []
    assert harness.events == harness.launches == []


@pytest.mark.parametrize("phase", ["execution", "ready", "preflight"])
def test_resume_never_retries_an_unrecorded_exit(
    harness: Any, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    original = harness.module.managed

    def interrupted(
        argv: list[str],
        log: Path,
        env: dict[str, str],
        timeout: int = 3600,
        **_: Any,
    ) -> None:
        if "AGENT_LOOP_REVIEW_ENGINE" not in env:
            original(argv, log, env, timeout)
            return
        harness.module.save(
            Path(env["ACTIVELOOM_LAUNCH_STATE"]),
            {
                "version": 1,
                "attempt_id": env["ACTIVELOOM_ATTEMPT_ID"],
                "phase": phase,
                "review_started": False if phase == "preflight" else None,
            },
        )
        # An uncatchable controller interruption has no returned exit to record.
        raise SystemExit(137)

    monkeypatch.setattr(harness.module, "managed", interrupted)
    with pytest.raises(SystemExit):
        harness.runner(harness.args, harness.directory).run()
    harness.args.resume = harness.args.recover_preflight = True
    monkeypatch.setattr(harness.module, "managed", original)
    with pytest.raises(harness.module.Blocked, match="returned no result"):
        harness.runner(harness.args, harness.directory).run()
    assert not harness.launches


def test_preflight_cleanup_denial_cannot_retry_a_surviving_launcher(
    harness: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    ordinary = harness.module.managed
    real_killpg = os.killpg
    groups: set[int] = set()

    def denied_cleanup(pid: int, sig: int) -> None:
        groups.add(pid)
        if sig:
            raise PermissionError(1, "synthetic denied cleanup")
        real_killpg(pid, sig)

    def stalled_preflight(
        argv: list[str],
        log: Path,
        env: dict[str, str],
        timeout: int = 3600,
        **_: Any,
    ) -> None:
        if "AGENT_LOOP_REVIEW_ENGINE" not in env:
            ordinary(argv, log, env, timeout)
            return
        helper = SCRIPTS / "review-launch-state.py"
        program = (
            f"import runpy,time; runpy.run_path({str(helper)!r})"
            "['record']('preflight','pr_boundary'); time.sleep(30)"
        )
        monkeypatch.setattr(harness.module.os, "killpg", denied_cleanup)
        try:
            harness.real_managed([sys.executable, "-c", program], log, env, 1)
        finally:
            monkeypatch.setattr(harness.module.os, "killpg", real_killpg)

    monkeypatch.setattr(harness.module, "managed", stalled_preflight)
    try:
        runner = harness.runner(harness.args, harness.directory)
        with pytest.raises(
            harness.module.Blocked, match="process-group cleanup denied"
        ):
            runner.run()
        assert groups
        for pid in groups:
            real_killpg(pid, 0)
        marker = harness.directory / runner.state["pending"]["folder"] / "launch.json"
        assert harness.module.read(marker)["phase"] == "preflight"
        attempt = runner.state["attempts"][-1]
        assert attempt["exit_status"] is None
        assert attempt["phase"] == "launching"
        assert attempt["review_started"] is None
        harness.args.resume = harness.args.recover_preflight = True
        monkeypatch.setattr(harness.module, "managed", ordinary)
        with pytest.raises(harness.module.Blocked):
            harness.runner(harness.args, harness.directory).run()
        assert not harness.launches
        for pid in groups:
            real_killpg(pid, 0)
    finally:
        for pid in groups:
            try:
                real_killpg(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            try:
                os.waitpid(pid, 0)
            except ChildProcessError:
                pass


def test_recovery_rejects_previously_misclassified_unknown_preflight_exit(
    harness: Any,
) -> None:
    harness.controls.preflight = True
    with pytest.raises(harness.module.Blocked):
        harness.runner(harness.args, harness.directory).run()
    state = harness.module.read(harness.directory / "state.json")
    # Older recovery controllers could label denied cleanup this way.
    state["attempts"][-1]["exit_status"] = None
    harness.module.save(harness.directory / "state.json", state)
    harness.controls.preflight = False
    harness.args.resume = harness.args.recover_preflight = True
    with pytest.raises(harness.module.Blocked, match="worker exit is unknown"):
        harness.runner(harness.args, harness.directory).run()
    assert not harness.launches


@pytest.mark.parametrize(
    ("phase", "classified"), [("execution", "execution_failed"), ("ready", "launching")]
)
def test_caught_failure_after_preflight_is_never_recoverable(
    harness: Any, monkeypatch: pytest.MonkeyPatch, phase: str, classified: str
) -> None:
    original = harness.module.managed

    def failed(
        argv: list[str],
        log: Path,
        env: dict[str, str],
        timeout: int = 3600,
        **_: Any,
    ) -> None:
        if "AGENT_LOOP_REVIEW_ENGINE" not in env:
            original(argv, log, env, timeout)
            return
        harness.module.save(
            Path(env["ACTIVELOOM_LAUNCH_STATE"]),
            {
                "version": 1,
                "attempt_id": env["ACTIVELOOM_ATTEMPT_ID"],
                "phase": phase,
                "review_started": None,
                "failure_reason": None,
            },
        )
        raise harness.module.ProcessFailure("synthetic reviewer failure", 1)

    monkeypatch.setattr(harness.module, "managed", failed)
    runner = harness.runner(harness.args, harness.directory)
    with pytest.raises(harness.module.Blocked):
        runner.run()
    assert runner.state["pending"]["phase"] == classified
    assert runner.state["attempts"][-1]["review_started"] is not False
    harness.args.resume = harness.args.recover_preflight = True
    monkeypatch.setattr(harness.module, "managed", original)
    with pytest.raises(harness.module.Blocked):
        harness.runner(harness.args, harness.directory).run()
    assert not harness.launches


def test_launch_environment_failure_leaves_the_pass_resumable(
    harness: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = harness.runner(harness.args, harness.directory)

    def broken(engine: str) -> dict[str, str]:
        raise harness.module.Blocked("synthetic environment failure")

    monkeypatch.setattr(runner, "environment", broken)
    with pytest.raises(harness.module.Blocked, match="synthetic environment failure"):
        runner.run()
    assert runner.state.get("attempts", []) == []
    assert runner.state["pending"]["phase"] == "prepared"
    assert not harness.launches


def test_migration_preserves_the_v1_snapshot_and_budget(
    harness: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness.controls.fail_check = True
    with pytest.raises(harness.module.Blocked):
        harness.runner(harness.args, harness.directory).run()
    state_path = harness.directory / "state.json"
    prior = harness.module.read(state_path)
    prior["version"] = 1
    prior.pop("attempts")
    harness.module.save(state_path, prior)
    original = harness.module.command

    def command(argv: list[str]) -> str:
        if argv[:1] == ["git"] and "-C" in argv:
            if "--show-toplevel" in argv:
                return str(ROOT)
            return "" if "status" in argv else HEAD
        return str(original(argv))

    monkeypatch.setattr(harness.module, "command", command)
    harness.args.resume = True
    harness.args.migrate_controller = HEAD
    harness.controls.fail_check = False
    runner = harness.runner(harness.args, harness.directory)
    runner.initialize()
    assert harness.module.read(harness.directory / "state-v1.json") == prior
    for key in (
        "run_id",
        "config",
        "pending",
        "completed",
        "base",
        "head",
        "start_head",
    ):
        assert runner.state[key] == prior[key]
    for name, sha in prior["control_hashes"].items():
        assert harness.module.digest(harness.directory / "control" / name) == sha
    assert runner.run() == "converged"
    assert len(harness.launches) == 4


@pytest.mark.parametrize(
    "corruption", ["log", "log-proof", "controller", "result", "head"]
)
@pytest.mark.parametrize("diagnostic", ["dirty", "moved", "moved-null"])
def test_legacy_reconciliation_rejects_uncertain_evidence(
    harness: Any, monkeypatch: pytest.MonkeyPatch, corruption: str, diagnostic: str
) -> None:
    runner = harness.runner(harness.args, harness.directory)
    runner.initialize()
    pending = {
        "phase": "launching",
        "engine": "gemini",
        "round": 1,
        "before": HEAD,
        "folder": "pass-3",
    }
    folder = harness.directory / "pass-3"
    folder.mkdir()
    (folder / "worker.log").write_text("agy relay surface checkout must be clean\n")
    if diagnostic in ("moved", "moved-null"):
        (folder / "worker.log").write_text(
            "fatal: not a git repository: (null)\n"
            if diagnostic == "moved-null"
            else "fatal: not a git repository: /missing/primary/.git/worktrees/reviewer\n"
        )
        log = harness.directory / "original-controller.log"
        log.write_text(
            f"Starting gemini pass 1 at {HEAD}\n"
            "review-chain blocked: bash exited 128; inspect worker.log; "
            f"checkpoint: {harness.directory}\n"
        )
        harness.args.legacy_controller_log = [str(log), harness.module.digest(log)]
    for name in ("historical.json", "before-threads.json"):
        harness.module.save(folder / name, [])
    backup = harness.directory / "state-v1.json"
    harness.module.save(backup, runner.state)
    runner.state["migrations"] = [
        {
            "prior_state": backup.name,
            "prior_state_sha256": harness.module.digest(backup),
            "prior_control": "control",
            "prior_control_hashes": runner.state["control_hashes"],
        }
    ]
    monkeypatch.setattr(
        harness.module, "LEGACY_PREFLIGHT_HASHES", dict(runner.state["control_hashes"])
    )
    proof = harness.module.digest(folder / "worker.log")
    if corruption == "log":
        (folder / "worker.log").write_text("review interrupted\n")
    elif corruption == "log-proof":
        # The operator hashes the log as found; only its exact bytes can reject it.
        (folder / "worker.log").write_text("review interrupted\n")
        proof = harness.module.digest(folder / "worker.log")
    elif corruption == "controller":
        (runner.control / "run-agy-review.sh").write_text("changed")
    elif corruption == "result":
        (folder / "result.json").write_text("{}")
    else:
        pending["before"] = BASE
    with pytest.raises(harness.module.Blocked):
        runner.reconcile_legacy_preflight(pending, proof)
    assert not runner.state["attempts"]


@pytest.mark.parametrize(
    "corruption",
    [
        "missing",
        "hash",
        "exit",
        "cleanup",
        "engine",
        "round",
        "head",
        "checkpoint",
        "extra-output",
        "review-output",
        "symlink",
        "ordinary-git-error",
    ],
)
@pytest.mark.parametrize("diagnostic", ["reviewer", "null", "gitfile"])
def test_legacy_git_failure_requires_terminal_controller_evidence(
    harness: Any, corruption: str, diagnostic: str
) -> None:
    runner = harness.runner(harness.args, harness.directory)
    pending = {"engine": "gemini", "round": 2, "before": HEAD}
    worker = harness.directory / "worker.log"
    worker.write_text(
        "fatal: not a git repository: (null)\n"
        if diagnostic == "null"
        else "fatal: not a git repository: /missing/primary/.git/worktrees/reviewer\n"
    )
    if diagnostic == "gitfile":
        worker.write_text(
            "fatal: gitfile does not point to a valid repository: /missing/linked/.git\n"
        )
    controller_log = harness.directory / "original-controller.log"
    terminal = (
        f"Starting gemini pass 2 at {HEAD}\n"
        "review-chain blocked: bash exited 128; inspect worker.log; "
        f"checkpoint: {harness.directory}\n"
    )
    changes = {
        "exit": ("bash exited 128", "bash exited 1"),
        "cleanup": ("bash exited 128", "process-group cleanup denied"),
        "engine": ("Starting gemini", "Starting claude"),
        "round": ("pass 2", "pass 3"),
        "head": (HEAD, BASE),
        "checkpoint": (str(harness.directory), str(harness.directory / "other")),
    }
    if corruption in changes:
        terminal = terminal.replace(*changes[corruption])
    if corruption == "extra-output":
        terminal += "Starting another reviewer\n"
    if corruption == "review-output":
        worker.write_text(worker.read_text() + "agy review failed (exit 128)\n")
    if corruption == "ordinary-git-error":
        worker.write_text("fatal: not a git repository: /missing/unrelated.git\n")
    controller_log.write_text(terminal)
    if corruption != "missing":
        harness.args.legacy_controller_log = [
            str(controller_log),
            harness.module.digest(controller_log),
        ]
    if corruption == "hash":
        controller_log.write_text(terminal + "changed\n")
    if corruption == "symlink":
        target = controller_log.with_suffix(".original")
        controller_log.rename(target)
        controller_log.symlink_to(target)
    with pytest.raises(harness.module.Blocked):
        runner.legacy_failure(pending, worker)


@pytest.fixture(params=["/missing/primary/.git/worktrees/reviewer", "(null)", "gitfile"])
def moved_worktree_failure(request: pytest.FixtureRequest) -> bytes:
    """Pin the historical diagnostic recognized by the v1 recovery contract."""
    if request.param == "gitfile":
        return b"fatal: gitfile does not point to a valid repository: /missing/linked/.git\n"
    return f"fatal: not a git repository: {request.param}\n".encode()


def test_moved_worktree_can_be_repaired(tmp_path: Path) -> None:
    primary = tmp_path / "primary"
    linked = tmp_path / "linked"
    moved = tmp_path / "moved"

    def git(*args: str) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(
            [
                "git",
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.invalid",
                "-c",
                "commit.gpgsign=false",
                *args,
            ],
            capture_output=True,
            check=True,
            env={**os.environ, "LC_ALL": "C"},
        )

    git("init", str(primary))
    git("-C", str(primary), "commit", "--allow-empty", "-m", "synthetic surface")
    git("-C", str(primary), "worktree", "add", "--detach", str(linked))
    head = git("-C", str(linked), "rev-parse", "HEAD").stdout
    gitdir = (linked / ".git").read_text().removeprefix("gitdir: ").strip()
    primary.rename(moved)
    broken = subprocess.run(
        ["git", "-C", str(linked), "rev-parse", "--show-toplevel"],
        capture_output=True,
        env={**os.environ, "LC_ALL": "C"},
    )
    assert broken.returncode == 128
    assert broken.stderr in (
        f"fatal: not a git repository: {gitdir}\n".encode(),
        b"fatal: not a git repository: (null)\n",
        f"fatal: gitfile does not point to a valid repository: {linked / '.git'}\n".encode(),
    )
    git("-C", str(moved), "worktree", "repair", str(linked))
    assert git("-C", str(linked), "rev-parse", "HEAD").stdout == head
    assert git("-C", str(linked), "status", "--porcelain").stdout == b""


def test_legacy_moved_worktree_recovery_keeps_completed_passes(
    harness: Any, monkeypatch: pytest.MonkeyPatch, moved_worktree_failure: bytes
) -> None:
    harness.args.chain = "claude,codex,gemini"
    original = harness.runner.launch

    def legacy_failure(self: Any, pending: dict[str, Any]) -> None:
        if pending["engine"] != "gemini":
            original(self, pending)
            return
        pending["phase"] = "launching"
        folder = self.directory / pending["folder"]
        # v1 recorded only these files before executing its launcher.
        (folder / "before-comments.json").unlink()
        pending.pop("before_comments_sha256")
        (folder / "worker.log").write_bytes(moved_worktree_failure)
        self.state["version"] = 1
        self.state.pop("attempts")
        self.persist()
        raise harness.module.Blocked("bash exited 128; inspect worker.log")

    monkeypatch.setattr(harness.runner, "launch", legacy_failure)
    with pytest.raises(harness.module.Blocked, match="bash exited 128"):
        harness.runner(harness.args, harness.directory).run()
    prior = harness.module.read(harness.directory / "state.json")
    assert harness.launches == ["claude", "codex"]
    folder = harness.directory / prior["pending"]["folder"]
    history = (folder / "historical.json").read_bytes()
    threads = (folder / "before-threads.json").read_bytes()
    controller_log = harness.directory / "original-controller.log"
    controller_log.write_text(
        f"Starting gemini pass 1 at {HEAD}\n"
        "review-chain blocked: bash exited 128; inspect worker.log; "
        f"checkpoint: {harness.directory}\n"
    )
    original_command = harness.module.command

    def command(argv: list[str]) -> str:
        if argv[:1] == ["git"] and "-C" in argv:
            if "--show-toplevel" in argv:
                return str(ROOT)
            return "" if "status" in argv else HEAD
        return str(original_command(argv))

    monkeypatch.setattr(harness.module, "command", command)
    monkeypatch.setattr(
        harness.module, "LEGACY_PREFLIGHT_HASHES", prior["control_hashes"]
    )
    monkeypatch.setattr(harness.runner, "launch", original)
    harness.args.resume = harness.args.recover_preflight = True
    harness.args.migrate_controller = HEAD
    harness.args.reconcile_legacy_preflight = harness.module.digest(
        folder / "worker.log"
    )
    harness.args.legacy_controller_log = [
        str(controller_log),
        harness.module.digest(controller_log),
    ]
    resumed = harness.runner(harness.args, harness.directory)
    assert resumed.run() == "converged"
    assert harness.module.read(harness.directory / "state-v1.json") == prior
    for key in ("run_id", "config", "base", "start_head"):
        assert resumed.state[key] == prior[key]
    assert resumed.state["completed"][:2] == prior["completed"]
    assert harness.launches == ["claude", "codex", "gemini"]
    failed, retry = resumed.state["attempts"]
    assert failed["phase"] == "preflight_failed"
    assert failed["exit_status"] == 128
    assert failed["review_started"] is False
    assert failed["failure_reason"] == "surface_provenance"
    assert failed["round"] == retry["round"] == 1
    assert failed["legacy_controller_log_sha256"] == harness.module.digest(
        controller_log
    )
    assert (folder / "worker.log").read_bytes() == moved_worktree_failure
    assert (folder / "historical.json").read_bytes() == history
    assert (folder / "before-threads.json").read_bytes() == threads


@pytest.mark.parametrize("pin_layout", ["file", "legacy-inline"])
def test_managed_gemini_installation_survives_upstream_clone_move(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pin_layout: str
) -> None:
    module = load("review-chain-runner")
    upstream = tmp_path / "upstream"
    subprocess.run(["git", "init", str(upstream)], check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(upstream),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "--allow-empty",
            "-m",
            "synthetic trusted pin",
        ],
        check=True,
        capture_output=True,
    )
    pin = subprocess.check_output(
        ["git", "-C", str(upstream), "rev-parse", "HEAD"], text=True
    ).strip()
    directory = tmp_path / "checkpoint"
    control = directory / "control"
    control.mkdir(parents=True)
    (directory / "installation").mkdir()
    if pin_layout == "file":
        (control / "agy-surface.sha").write_text(f"{pin}\n")
        (control / "run-agy-review.sh").write_text("# pin read from agy-surface.sha\n")
    else:
        # A checkpoint snapshotted before the pin moved out of the launcher.
        (control / "run-agy-review.sh").write_text(f'agy_surface_sha="{pin}"\n')
    runner = module.Runner(SimpleNamespace(repo="example/repo"), directory)
    runner.state = {
        "installation": {"manifest_sha256": "d" * 64},
        "review_settings": {"gemini": {"model": "test-model", "effort": "high"}},
    }
    original = module.command
    fetches = []

    def command(argv: list[str]) -> str:
        if "fetch" in argv:
            fetches.append(list(argv))
            # Serve the trusted bytes from a local synthetic repository. Keep
            # the installed origin canonical, without using the network.
            argv = [str(upstream) if part == "origin" else part for part in argv]
        return str(original(argv))

    monkeypatch.setattr(module, "command", command)
    environment = runner.environment("gemini")
    checkout = directory / "installation/agy"
    assert (checkout / ".git").is_dir()
    assert original(["git", "-C", str(checkout), "remote", "get-url", "origin"]) == (
        "https://github.com/loomantix/activeloom.git"
    )
    upstream.rename(tmp_path / "moved-upstream")
    assert runner.environment("gemini") == environment
    assert original(["git", "-C", str(checkout), "rev-parse", "HEAD"]) == pin
    assert original(["git", "-C", str(checkout), "status", "--porcelain"]) == ""
    assert len(fetches) == 1


def test_installation_repair_preserves_dirty_bytes_and_the_original_pin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = load("review-chain-runner")
    source = tmp_path / "consumer"
    source.mkdir()
    subprocess.run(["git", "init", str(source)], check=True, capture_output=True)
    workflow = source / ".codex/REVIEW_WORKFLOW.md"
    workflow.parent.mkdir()
    workflow.write_text("original review instructions\n")
    for relative in (
        "references/local-review-ledger.md",
        "skills/critique/scripts/review-ledger.js",
        "skills/critique/scripts/review-ledger.version",
        "skills/critique/scripts/review-ledger.integrity",
        "skills/critique/scripts/package.json",
        "skills/deepcritique/SKILL.md",
        "skills/critique/SKILL.md",
        "skills/refactorpass/SKILL.md",
    ):
        path = source / ".codex" / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("synthetic installation input\n")
    subprocess.run(["git", "-C", str(source), "add", "."], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(source),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-m",
            "synthetic review surface",
        ],
        check=True,
        capture_output=True,
    )
    revision = subprocess.check_output(
        ["git", "-C", str(source), "rev-parse", "HEAD"], text=True
    ).strip()
    monkeypatch.chdir(source)
    directory = tmp_path / "checkpoint"
    directory.mkdir()
    runner = module.Runner(
        SimpleNamespace(repo="example/repo", repair_installation=False), directory
    )
    runner.state = {
        "head": revision,
        "installation_revision": revision,
        "config": {"plan": "codex"},
        "review_settings": {
            "codex": {
                "engine": "codex",
                "model": "inherit",
                "effort": "high",
                "source": "user profile",
            }
        },
    }
    runner.prepare_installation()
    installed = directory / "installation/native/.codex/REVIEW_WORKFLOW.md"
    assert installed.read_bytes() == workflow.read_bytes()
    environment = runner.environment("codex")
    for key, value in environment.items():
        if key.startswith("ACTIVELOOM_"):
            monkeypatch.setenv(key, value)
    verifier = load("review-launch-state")
    verifier.verify_installation()
    installed.write_text("local change that must be preserved\n")
    with pytest.raises(ValueError, match="installation changed"):
        verifier.verify_installation()
    workflow.write_text("later consumer changes must not redefine the pin\n")
    runner.state["head"] = HEAD
    runner.args.repair_installation = True
    runner.prepare_installation()
    assert installed.read_text() == "original review instructions\n"
    assert runner.state["installation"]["revision"] == revision
    preserved = directory / runner.state["installation_history"][0]["directory"]
    assert (
        preserved / "native/.codex/REVIEW_WORKFLOW.md"
    ).read_text() == "local change that must be preserved\n"
    for key, value in runner.environment("codex").items():
        if key.startswith("ACTIVELOOM_"):
            monkeypatch.setenv(key, value)
    verifier.verify_installation()


def test_execution_marker_cannot_be_replaced_by_nested_preflight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = load("review-launch-state")
    marker = tmp_path / "launch.json"
    monkeypatch.setenv("ACTIVELOOM_LAUNCH_STATE", str(marker))
    monkeypatch.setenv("ACTIVELOOM_ATTEMPT_ID", "owned-attempt")
    module.record("preflight", "missing_tool")
    module.record("execution")
    execution = marker.read_bytes()
    with pytest.raises(ValueError, match="cannot return to preflight"):
        module.record("preflight", "dirty_surface")
    assert marker.read_bytes() == execution


@pytest.mark.parametrize("cut", ["snapshot", "checkpoint"])
def test_recovery_resumes_after_retry_directory_checkpoint_interruption(
    harness: Any, monkeypatch: pytest.MonkeyPatch, cut: str
) -> None:
    harness.controls.preflight = True
    with pytest.raises(harness.module.Blocked):
        harness.runner(harness.args, harness.directory).run()
    before = harness.module.read(harness.directory / "state.json")
    harness.args.resume = harness.args.recover_preflight = True
    harness.controls.preflight = False
    original = harness.module.save
    original_replace = harness.module.os.replace

    def interrupted(path: Path, value: Any) -> None:
        if (
            cut == "checkpoint"
            and path.name == "state.json"
            and (value.get("pending") or {}).get("phase") == "prepared"
        ):
            raise OSError("injected retry checkpoint interruption")
        original(path, value)

    def interrupted_replace(source: Any, target: Any) -> None:
        if cut == "snapshot" and Path(source).name == "history.pending":
            raise OSError("injected retry snapshot interruption")
        original_replace(source, target)

    monkeypatch.setattr(harness.module, "save", interrupted)
    monkeypatch.setattr(harness.module.os, "replace", interrupted_replace)
    with pytest.raises(OSError, match="injected retry"):
        harness.runner(harness.args, harness.directory).run()
    monkeypatch.setattr(harness.module, "save", original)
    monkeypatch.setattr(harness.module.os, "replace", original_replace)
    resumed = harness.runner(harness.args, harness.directory)
    assert resumed.run() == "converged"
    assert resumed.state["run_id"] == before["run_id"]
    assert resumed.state["config"] == before["config"]
    assert harness.launches == ["codex", "claude", "codex", "claude"]
    assert len(resumed.state["attempts"]) == 5


@pytest.mark.parametrize("cut", ["snapshot", "checkpoint"])
@pytest.mark.parametrize("diagnostic", ["dirty", "moved", "moved-null"])
def test_legacy_reconciliation_resumes_after_evidence_write(
    harness: Any, monkeypatch: pytest.MonkeyPatch, cut: str, diagnostic: str
) -> None:
    runner = harness.runner(harness.args, harness.directory)
    runner.initialize()
    pending = {
        "phase": "launching",
        "engine": "gemini",
        "round": 1,
        "before": HEAD,
        "folder": "pass-3",
    }
    runner.state["pending"] = pending
    folder = harness.directory / "pass-3"
    folder.mkdir()
    (folder / "worker.log").write_text("agy relay surface checkout must be clean\n")
    if diagnostic in ("moved", "moved-null"):
        (folder / "worker.log").write_text(
            "fatal: not a git repository: (null)\n"
            if diagnostic == "moved-null"
            else "fatal: not a git repository: /missing/primary/.git/worktrees/reviewer\n"
        )
        log = harness.directory / "original-controller.log"
        log.write_text(
            f"Starting gemini pass 1 at {HEAD}\n"
            "review-chain blocked: bash exited 128; inspect worker.log; "
            f"checkpoint: {harness.directory}\n"
        )
        harness.args.legacy_controller_log = [str(log), harness.module.digest(log)]
    for name in ("historical.json", "before-threads.json"):
        harness.module.save(folder / name, [])
    backup = harness.directory / "state-v1.json"
    harness.module.save(backup, runner.state)
    runner.state["migrations"] = [
        {
            "prior_state": backup.name,
            "prior_state_sha256": harness.module.digest(backup),
            "prior_control": "control",
            "prior_control_hashes": runner.state["control_hashes"],
        }
    ]
    monkeypatch.setattr(
        harness.module, "LEGACY_PREFLIGHT_HASHES", dict(runner.state["control_hashes"])
    )
    runner.persist()
    original = runner.persist
    original_replace = harness.module.os.replace

    def interrupted() -> None:
        if (
            cut == "checkpoint"
            and runner.state["pending"]["phase"] == "preflight_failed"
        ):
            raise OSError("injected legacy checkpoint interruption")
        original()

    def interrupted_replace(source: Any, target: Any) -> None:
        if cut == "snapshot" and Path(target).name.startswith("legacy-launch-"):
            raise OSError("injected legacy snapshot interruption")
        original_replace(source, target)

    monkeypatch.setattr(runner, "persist", interrupted)
    monkeypatch.setattr(harness.module.os, "replace", interrupted_replace)
    proof = harness.module.digest(folder / "worker.log")
    with pytest.raises(OSError, match="injected legacy"):
        runner.reconcile_legacy_preflight(pending, proof)
    evidence = (folder / "launch.json").read_bytes() if cut == "checkpoint" else None
    monkeypatch.setattr(harness.module.os, "replace", original_replace)
    resumed = harness.runner(harness.args, harness.directory)
    if diagnostic in ("moved", "moved-null"):
        recovery = resumed.recovery_command()
        assert "--legacy-controller-log" in recovery
        assert harness.args.legacy_controller_log[1] in recovery
    resumed.reconcile_legacy_preflight(resumed.state["pending"], proof)
    assert resumed.state["pending"]["phase"] == "preflight_failed"
    assert len(resumed.state["attempts"]) == 1
    if evidence is not None:
        assert (folder / "launch.json").read_bytes() == evidence
    assert harness.module.digest(folder / "worker.log") == proof


def test_prepared_retry_rejects_replacement_run_before_launch(
    harness: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness.controls.preflight = True
    with pytest.raises(harness.module.Blocked):
        harness.runner(harness.args, harness.directory).run()
    harness.args.resume = harness.args.recover_preflight = True
    harness.controls.preflight = False
    runner = harness.runner(harness.args, harness.directory)

    def interrupted(pending: dict[str, Any]) -> None:
        raise OSError("interrupted after preparation")

    monkeypatch.setattr(runner, "launch", interrupted)
    with pytest.raises(OSError, match="after preparation"):
        runner.run()
    resumed = harness.runner(harness.args, harness.directory)
    original = resumed.helper

    def replacement(name: str, *parts: str) -> dict[str, Any]:
        result: dict[str, Any] = original(name, *parts)
        if parts[0] in ("next-pass", "authorize-pass"):
            result["run_id"] = "e" * 64
        return result

    monkeypatch.setattr(resumed, "helper", replacement)
    with pytest.raises(harness.module.Blocked, match="active run changed"):
        resumed.run()
    assert harness.launches == []
    assert harness.events == []


def test_missing_selected_harness_has_recovery_diagnostic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = load("review-chain-runner")
    directory = tmp_path / "checkpoint"
    directory.mkdir()
    runner = module.Runner.__new__(module.Runner)
    runner.directory = directory
    runner.state = {"installation_revision": HEAD, "config": {"plan": "claude"}}
    runner.args = SimpleNamespace(repair_installation=False)

    def unavailable(*args: Any, **kwargs: Any) -> bytes:
        raise subprocess.CalledProcessError(128, ["git", "archive"])

    monkeypatch.setattr(module.subprocess, "check_output", unavailable)
    with pytest.raises(
        module.Blocked, match=r"\.claude.*--resume --repair-installation"
    ):
        runner.prepare_installation()


def test_review_settings_are_pinned_once_and_named_in_the_attestation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shutil

    module = load("review-chain-runner")
    directory = tmp_path / "checkpoint"
    (directory / "control").mkdir(parents=True)
    for name in ("review-profile.py", "review-profile.defaults.json"):
        shutil.copyfile(SCRIPTS / name, directory / "control" / name)
    profile = tmp_path / "review-profile.json"
    defaults = json.loads((SCRIPTS / "review-profile.defaults.json").read_text())
    defaults["engines"]["claude"]["model"] = "opus"
    document = {
        "schema_version": 1,
        "defaults_version": defaults["defaults_version"],
        "confirmed_at": "2026-01-01T00:00:00Z",
        "engines": defaults["engines"],
        "order": defaults["order"],
        "repos": {"example/repo": {"engines": {"claude": {"model": "opus", "effort": "high"}}}},
    }
    profile.write_text(json.dumps(document))
    monkeypatch.setenv("ACTIVELOOM_REVIEW_PROFILE", str(profile))
    # A caller cannot pre-seed the pin through its own environment.
    monkeypatch.setenv("ACTIVELOOM_REVIEW_MODEL", "sonnet")
    monkeypatch.setenv("ACTIVELOOM_REVIEW_EFFORT", "low")
    runner = module.Runner(SimpleNamespace(repo="example/repo"), directory)

    assert runner.settings_line("claude") == (
        "Reviewer settings: not recorded by this run.\n"
    )
    pinned = runner.review_settings("claude")
    assert pinned == {
        "engine": "claude",
        "model": "opus",
        "effort": "high",
        "source": "repository override",
    }
    assert json.loads((directory / "state.json").read_text())["review_settings"] == {
        "claude": pinned
    }

    document["engines"]["claude"]["model"] = "sonnet"
    document["repos"]["example/repo"]["engines"]["claude"]["effort"] = "max"
    profile.write_text(json.dumps(document))
    assert runner.review_settings("claude") == pinned
    assert runner.settings_line("claude") == (
        "Reviewer settings: model opus, effort high (repository override).\n"
    )


def test_missing_review_profile_blocks_before_any_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shutil

    module = load("review-chain-runner")
    directory = tmp_path / "checkpoint"
    (directory / "control").mkdir(parents=True)
    shutil.copyfile(
        SCRIPTS / "review-profile.py", directory / "control/review-profile.py"
    )
    monkeypatch.setenv("ACTIVELOOM_REVIEW_PROFILE", str(tmp_path / "absent.json"))
    runner = module.Runner(SimpleNamespace(repo="example/repo"), directory)
    with pytest.raises(module.Blocked, match="review-setup"):
        runner.review_settings("codex")
    assert not (directory / "state.json").exists()


def test_worker_environment_exports_the_selected_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = load("review-chain-runner")
    directory = tmp_path / "checkpoint"
    directory.mkdir()
    monkeypatch.setenv("ACTIVELOOM_REVIEW_MODEL", "stale-model")
    monkeypatch.setenv("ACTIVELOOM_REVIEW_EFFORT", "low")
    runner = module.Runner(SimpleNamespace(repo="example/repo"), directory)
    runner.state.update(
        installation={"manifest_sha256": "c" * 64},
        review_settings={
            "codex": {
                "engine": "codex",
                "model": "gpt-6-astra",
                "effort": "max",
                "source": "user profile",
                "fallback": {"model": "gpt-5.6-sol", "effort": "medium"},
            },
            "claude": {
                "engine": "claude",
                "model": "opus",
                "effort": "medium",
                "source": "user profile",
            },
        },
    )

    def pinned(engine: str) -> tuple[str | None, str | None]:
        env = runner.environment(engine)
        return env.get("ACTIVELOOM_REVIEW_MODEL"), env.get("ACTIVELOOM_REVIEW_EFFORT")

    assert pinned("codex") == ("gpt-6-astra", "max")
    assert pinned("claude") == ("opus", "medium")
    runner.state["fallback_engines"] = ["codex"]
    assert pinned("codex") == ("gpt-5.6-sol", "medium")
    assert pinned("claude") == ("opus", "medium")


@pytest.fixture
def telemetry_harness(
    harness: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Any:
    """Real engine usage helpers and key minting; GitHub reads and writes faked."""
    module = harness.module
    sessions = tmp_path / "codex-sessions"
    sessions.mkdir()
    monkeypatch.setenv("CODEX_SESSIONS_DIR", str(sessions))
    for name in ("LOOM_REVIEW_TELEMETRY", "LOOM_REVIEW_TELEMETRY_EXTRACT"):
        monkeypatch.delenv(name, raising=False)
    controls = SimpleNamespace(
        comments=[],
        reviewer_emits=False,
        comments_failure=None,
        usage_helper=None,
    )
    emissions: list[dict[str, str]] = []
    enrichments: list[dict[str, str]] = []
    boundaries: list[dict[str, Any]] = []

    def telemetry_script(self: Any, engine: str, name: str) -> Path | None:
        if name == "usage-snapshot.js" and controls.usage_helper is not None:
            return Path(controls.usage_helper)
        root = {"codex": ".codex", "claude": ".claude", "gemini": ".agents"}[engine]
        return ROOT / root / "skills/critique/scripts" / name

    def issue_comments(self: Any) -> list[dict[str, Any]]:
        if controls.comments_failure:
            raise controls.comments_failure
        return list(controls.comments)

    def marker(key: str, status: str) -> dict[str, Any]:
        record = {"idempotencyKey": key, "status": status}
        return {
            "id": 1000 + len(controls.comments),
            "author": "test-actor",
            "body": f"{module.TELEMETRY_MARKER}\n\n```json\n{json.dumps(record)}\n```",
        }

    original_helper = harness.runner.helper

    def helper(self: Any, name: str, *parts: str) -> dict[str, Any]:
        if parts and parts[0] == "telemetry-recorded":
            key = parts[parts.index("--idempotency-key") + 1]
            return {"recorded": any(key in row["body"] for row in controls.comments)}
        if parts and parts[0] == "enrich-telemetry-duration":
            enrichments.append(dict(zip(parts[1::2], parts[2::2], strict=True)))
            return {"emitted": True, "error": None}
        if parts and parts[0] == "emit-telemetry":
            options = dict(zip(parts[1::2], parts[2::2], strict=True))
            options["findings"] = module.read(Path(options["--findings-file"]))
            emissions.append(options)
            controls.comments.append(
                marker(options["--idempotency-key"], options["--status"])
            )
            return {"emitted": True, "error": None}
        return dict(original_helper(self, name, *parts))

    worker_managed = module.managed

    def managed(argv: list[str], log: Path, env: dict[str, str], *a: Any, **k: Any) -> None:
        if "AGENT_LOOP_REVIEW_RESULT_FILE" in env:
            directory = env.get("AGENT_LOOP_TELEMETRY_DIR")
            boundary: dict[str, Any] = {"directory": directory}
            if directory:
                boundary["key"] = module.read(Path(directory) / "pass-key.json")
                start = Path(directory) / "usage-start.json"
                boundary["snapshot"] = start.is_file()
            boundaries.append(boundary)
            if controls.reviewer_emits and directory:
                controls.comments.append(
                    marker(boundary["key"]["idempotencyKey"], "clean")
                )
        worker_managed(argv, log, env, *a, **k)

    monkeypatch.setattr(harness.runner, "telemetry_script", telemetry_script)
    monkeypatch.setattr(harness.runner, "issue_comments", issue_comments)
    monkeypatch.setattr(harness.runner, "helper", helper)
    monkeypatch.setattr(module, "managed", managed)
    return SimpleNamespace(
        harness=harness,
        controls=controls,
        emissions=emissions,
        enrichments=enrichments,
        boundaries=boundaries,
    )


def test_runner_opens_the_boundary_before_launch(telemetry_harness: Any) -> None:
    h = telemetry_harness.harness
    runner = h.runner(h.args, h.directory)
    assert runner.run() == "converged"
    boundaries = telemetry_harness.boundaries
    assert len(boundaries) == 4
    assert all(item["snapshot"] for item in boundaries)
    keys = [item["key"]["idempotencyKey"] for item in boundaries]
    assert len(set(keys)) == 4
    # The snapshot names a log that never exists, so no other session is measured.
    snapshot = h.module.read(
        Path(boundaries[0]["directory"]) / "usage-start.json"
    )
    assert snapshot["sessionLog"].endswith(h.module.EPHEMERAL_SESSION_LOG)
    assert not Path(snapshot["sessionLog"]).exists()


def test_reviewer_that_skips_its_snapshot_still_yields_one_record(
    telemetry_harness: Any,
) -> None:
    h = telemetry_harness.harness
    assert h.runner(h.args, h.directory).run() == "converged"
    emissions = telemetry_harness.emissions
    assert [e["--engine"] for e in emissions] == ["codex", "claude", "codex", "claude"]
    assert [e["--stance"] for e in emissions] == ["adversarial"] * 4
    assert {e["--idempotency-key"] for e in emissions} == {
        b["key"]["idempotencyKey"] for b in telemetry_harness.boundaries
    }
    for emission in emissions:
        assert emission["--status"] == "clean"
        assert emission["--pass-type"] == "review"
        assert emission["--trigger"] == "autonomous"
        assert emission["--token-source"] == "unavailable"
        assert "--tokens-file" not in emission
        assert emission["findings"]["posted"] == 0


def test_runner_never_duplicates_a_reviewer_record(telemetry_harness: Any) -> None:
    h = telemetry_harness.harness
    telemetry_harness.controls.reviewer_emits = True
    assert h.runner(h.args, h.directory).run() == "converged"
    assert telemetry_harness.emissions == []
    assert len(telemetry_harness.enrichments) == 4
    assert all(float(item["--duration-seconds"]) >= 0 for item in telemetry_harness.enrichments)


def test_runner_retries_enrichment_at_the_starting_head(
    telemetry_harness: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A reviewer record may name the head its pass started from."""
    h = telemetry_harness.harness
    telemetry_harness.controls.reviewer_emits = True
    start = "c" * 40
    recorded_helper = h.runner.helper
    fallback = h.runner.fallback_telemetry

    def helper(self: Any, name: str, *parts: str) -> dict[str, Any]:
        outcome = dict(recorded_helper(self, name, *parts))
        if parts and parts[0] == "enrich-telemetry-duration":
            outcome["emitted"] = parts[parts.index("--head") + 1] == start
        return outcome

    def moved(self: Any, pending: dict[str, Any], status: str, head: str) -> str:
        return str(fallback(self, {**pending, "before": start}, status, head))

    monkeypatch.setattr(h.runner, "helper", helper)
    monkeypatch.setattr(h.runner, "fallback_telemetry", moved)
    assert h.runner(h.args, h.directory).run() == "converged"
    assert [item["--head"] for item in telemetry_harness.enrichments] == [HEAD, start] * 4
    assert "duration enrichment unavailable" not in capsys.readouterr().err


@pytest.mark.parametrize("gate", ["LOOM_REVIEW_TELEMETRY_EXTRACT", "LOOM_REVIEW_TELEMETRY"])
def test_runner_does_not_enrich_when_extraction_is_off(
    telemetry_harness: Any, monkeypatch: pytest.MonkeyPatch, gate: str
) -> None:
    monkeypatch.setenv(gate, "off")
    h = telemetry_harness.harness
    telemetry_harness.controls.reviewer_emits = True
    assert h.runner(h.args, h.directory).run() == "converged"
    assert telemetry_harness.emissions == []
    assert telemetry_harness.enrichments == []


@pytest.mark.parametrize("directory", [None, 7, [], {}])
def test_telemetry_directory_rejects_nonstring_checkpoint_path(
    harness: Any, monkeypatch: pytest.MonkeyPatch, directory: Any,
) -> None:
    runner = harness.runner(harness.args, harness.directory)

    def unexpected_read(boundary: Any) -> bool:
        raise AssertionError("malformed path must be rejected before reading evidence")

    monkeypatch.setattr(runner, "telemetry_intact", unexpected_read)
    assert runner.telemetry_directory({"telemetry": {"key": "key", "directory": directory}}) is None


def test_runner_records_duration_without_session_usage(
    telemetry_harness: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An observed worker interval remains measured without persistent usage logs."""
    h = telemetry_harness.harness
    clock = {"now": 100.0}
    original_time = h.module.time
    monkeypatch.setattr(h.module, "time", SimpleNamespace(
        monotonic=lambda: clock["now"],
        time=original_time.time,
        sleep=original_time.sleep,
    ))
    original_managed = h.module.managed

    def timed_worker(argv: Any, log: Any, env: Any, *args: Any, **kwargs: Any) -> None:
        """Advance only the simulated worker interval, without a real sleep."""
        original_managed(argv, log, env, *args, **kwargs)
        if "AGENT_LOOP_REVIEW_RESULT_FILE" in env:
            clock["now"] += 12.375

    monkeypatch.setattr(h.module, "managed", timed_worker)
    assert h.runner(h.args, h.directory).run() == "converged"
    for emission in telemetry_harness.emissions:
        assert emission["--token-source"] == "unavailable"
        assert "--tokens-file" not in emission
        assert float(emission["--duration-seconds"]) == 12.375


def test_runner_does_not_measure_duration_when_extraction_is_off(
    telemetry_harness: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Publishing an unavailable record must still respect the extraction gate."""
    monkeypatch.setenv("LOOM_REVIEW_TELEMETRY_EXTRACT", "off")
    h = telemetry_harness.harness
    runner = h.runner(h.args, h.directory)
    assert runner.run() == "converged"
    assert telemetry_harness.emissions
    assert all("--duration-seconds" not in item for item in telemetry_harness.emissions)
    assert all(item.get("duration_seconds") is None for item in runner.state["attempts"])


@pytest.mark.parametrize("failure", ["blocked", "missing"])
def test_unsettled_result_emits_blocked(telemetry_harness: Any, failure: str) -> None:
    h = telemetry_harness.harness
    if failure == "missing":
        h.controls.missing = True
    else:
        h.controls.outcome = "blocked"
    with pytest.raises(h.module.Blocked):
        h.runner(h.args, h.directory).run()
    assert [e["--status"] for e in telemetry_harness.emissions] == ["blocked"]
    # A resume that blocks again finds the record and emits nothing more.
    h.args.resume = True
    with pytest.raises(h.module.Blocked):
        h.runner(h.args, h.directory).run()
    assert len(telemetry_harness.emissions) == 1


@pytest.mark.parametrize("cleanup_denied", [False, True])
def test_worker_failure_mid_review_emits_blocked(
    telemetry_harness: Any, monkeypatch: pytest.MonkeyPatch, cleanup_denied: bool
) -> None:
    h = telemetry_harness.harness
    h.controls.exit_code = 1

    original = h.module.managed

    def execution(argv: list[str], log: Path, env: dict[str, str], *a: Any, **k: Any) -> None:
        if "ACTIVELOOM_LAUNCH_STATE" in env:
            h.module.save(
                Path(env["ACTIVELOOM_LAUNCH_STATE"]),
                {
                    "version": 1,
                    "attempt_id": env["ACTIVELOOM_ATTEMPT_ID"],
                    "phase": "execution",
                    "review_started": True,
                },
            )
            if cleanup_denied:
                raise h.module.CleanupBlocked("cleanup denied", 4242, None, False)
        original(argv, log, env, *a, **k)

    monkeypatch.setattr(h.module, "managed", execution)
    with pytest.raises(h.module.Blocked):
        h.runner(h.args, h.directory).run()
    state = h.module.read(h.directory / "state.json")
    assert state["pending"]["phase"] == "execution_failed"
    # A denied cleanup may leave the worker alive to publish under this key.
    expected = [] if cleanup_denied else ["blocked"]
    assert [e["--status"] for e in telemetry_harness.emissions] == expected


@pytest.mark.parametrize("wrote_result", [False, True])
def test_unknown_worker_exit_emits_nothing(
    telemetry_harness: Any, monkeypatch: pytest.MonkeyPatch, wrote_result: bool
) -> None:
    h = telemetry_harness.harness
    original = h.module.managed

    def interrupted(
        argv: list[str], log: Path, env: dict[str, str], *a: Any, **k: Any
    ) -> None:
        if "AGENT_LOOP_REVIEW_ENGINE" not in env:
            original(argv, log, env, *a, **k)
            return
        if wrote_result:
            original(argv, log, env, *a, **k)
        raise h.module.ProcessFailure("synthetic runner loss", 1)

    monkeypatch.setattr(h.module, "managed", interrupted)
    with pytest.raises(h.module.Blocked):
        h.runner(h.args, h.directory).run()
    state = h.module.read(h.directory / "state.json")
    assert state["pending"]["phase"] == "launching"
    # The worker may still publish its own record under this key.
    h.args.resume = True
    monkeypatch.setattr(h.module, "managed", original)
    with pytest.raises(h.module.Blocked):
        h.runner(h.args, h.directory).run()
    assert telemetry_harness.emissions == []


@pytest.mark.parametrize("failure", ["comments", "usage-helper"])
def test_telemetry_failure_never_fails_the_pass(
    telemetry_harness: Any, tmp_path: Path, failure: str
) -> None:
    h = telemetry_harness.harness
    if failure == "comments":
        telemetry_harness.controls.comments_failure = RuntimeError("synthetic")
    else:
        broken = tmp_path / "usage-snapshot.js"
        broken.write_text("process.exit(1);\n")
        telemetry_harness.controls.usage_helper = broken
    runner = h.runner(h.args, h.directory)
    assert runner.run() == "converged"
    assert len(runner.state["completed"]) == 4
    assert telemetry_harness.emissions == []


def test_changed_snapshot_is_not_handed_to_the_reviewer(
    telemetry_harness: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = telemetry_harness.harness
    original = h.runner.launch

    def tamper(self: Any, pending: dict[str, Any]) -> None:
        if pending["round"] == 1 and pending["engine"] == "codex":
            start = self.directory / pending["telemetry"]["directory"] / "usage-start.json"
            start.write_text("{}\n")
        original(self, pending)

    monkeypatch.setattr(h.runner, "launch", tamper)
    assert h.runner(h.args, h.directory).run() == "converged"
    assert telemetry_harness.boundaries[0]["directory"] is None
    assert all(b["directory"] for b in telemetry_harness.boundaries[1:])
    # The runner still records the pass, without trusting the changed snapshot.
    assert len(telemetry_harness.emissions) == 4
    assert telemetry_harness.emissions[0]["--token-source"] == "unavailable"


def test_checkpoint_without_a_boundary_still_resumes(
    telemetry_harness: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = telemetry_harness.harness
    original = h.runner.launch

    def interrupted(self: Any, pending: dict[str, Any]) -> None:
        raise h.module.Blocked("synthetic interruption before launch")

    monkeypatch.setattr(h.runner, "launch", interrupted)
    with pytest.raises(h.module.Blocked, match="interruption before launch"):
        h.runner(h.args, h.directory).run()
    # Rewrite the pending pass as a runner without this boundary would have.
    state = h.module.read(h.directory / "state.json")
    assert state["pending"]["phase"] == "prepared"
    del state["pending"]["telemetry"]
    h.module.save(h.directory / "state.json", state)
    monkeypatch.setattr(h.runner, "launch", original)
    h.args.resume = True
    assert h.runner(h.args, h.directory).run() == "converged"
    assert telemetry_harness.boundaries[0]["directory"] is None
    assert len(telemetry_harness.emissions) == 3


def finding_pages(*comments: tuple[int, str]) -> list[dict[str, Any]]:
    nodes = [
        {"databaseId": identifier, "body": body, "author": {"login": "test-actor"}}
        for identifier, body in comments
    ]
    thread = {"comments": {"nodes": nodes, "pageInfo": {"hasNextPage": False}}}
    return [
        {
            "data": {
                "repository": {
                    "pullRequest": {
                        "reviewThreads": {
                            "nodes": [thread],
                            "pageInfo": {"hasNextPage": False},
                        }
                    }
                }
            }
        }
    ]


def finding(fingerprint: str, severity: str, round: int = 1) -> str:
    return (
        f"<!-- local-review:v3 engine=codex round={round} head={HEAD} "
        f"fingerprint={fingerprint} occurrence=1 severity={severity} lens=bugs "
        f"content-sha256={'c' * 64} -->\nBody"
    )


def disposition(fingerprint: str, outcome: str, round: int = 1) -> str:
    return (
        f"<!-- local-review-disposition:v3 engine=codex round={round} head={HEAD} "
        f"fingerprint={fingerprint} occurrence=1 outcome={outcome} "
        f"content-sha256={'c' * 64} -->\nBody"
    )


@pytest.mark.parametrize(
    "historical,comments,expected",
    [
        (
            [],
            [(1, finding("f1", "major")), (2, disposition("f1", "fixed")),
             (3, finding("f2", "nit"))],
            {"posted": 2, "major": {"validFixed": 1}},
        ),
        (
            [],
            [(1, finding("f1", "blocking")), (2, disposition("f1", "dismissed"))],
            {"posted": 1, "blocking": {"invalidDismissed": 1}},
        ),
        (
            # An earlier pass's thread dispositioned now also counts as posted.
            [1],
            [(1, finding("f1", "minor", 1)), (2, disposition("f1", "deferred", 2))],
            {"posted": 1, "minor": {"validDeferred": 1}},
        ),
        (
            [1, 2],
            [(1, finding("f1", "major")), (2, disposition("f1", "fixed")),
             (3, finding("f2", "nit", 2))],
            "chain-induced regressions need a blame trace",
        ),
    ],
)
def test_finding_counts_come_from_this_passs_threads(
    harness: Any,
    tmp_path: Path,
    historical: list[int],
    comments: list[tuple[int, str]],
    expected: Any,
) -> None:
    runner = harness.runner(harness.args, harness.directory)
    runner.state = {"actor": "test-actor"}
    folder = harness.directory / "pass-1"
    folder.mkdir()
    harness.module.save(folder / "historical.json", historical)
    harness.module.save(folder / "before-comments.json", [])
    round = 2 if historical else 1
    pending = {
        "engine": "codex",
        "round": round,
        "folder": "pass-1",
        "historical_sha256": harness.module.digest(folder / "historical.json"),
        "before_comments_sha256": harness.module.digest(folder / "before-comments.json"),
    }
    runner.threads = lambda path: harness.module.save(path, finding_pages(*comments))
    output = tmp_path / "output"
    output.mkdir()
    counted = runner.telemetry_findings(pending, [], output)
    if isinstance(expected, str):
        assert counted == expected
        return
    assert counted["posted"] == expected["posted"]
    assert counted["chainInducedRegressions"] == 0
    for severity, row in counted["bySeverityAndOutcome"].items():
        for bucket, count in row.items():
            assert count == expected.get(severity, {}).get(bucket, 0)


@pytest.mark.parametrize(
    "body",
    [
        "<!-- local-review-refactor:v1 engine=codex head={head} outcome=committed -->",
        "Cleanup lane ran.\n\n<!-- local-review-refactor:v1 engine=codex "
        "head={head} outcome=committed -->",
    ],
)
def test_cleanup_latch_anywhere_in_the_comment_withholds_counts(
    harness: Any, tmp_path: Path, body: str
) -> None:
    runner = harness.runner(harness.args, harness.directory)
    runner.state = {"actor": "test-actor"}
    folder = harness.directory / "pass-1"
    folder.mkdir()
    harness.module.save(folder / "historical.json", [])
    harness.module.save(folder / "before-comments.json", [])
    pending = {
        "engine": "codex",
        "round": 1,
        "folder": "pass-1",
        "historical_sha256": harness.module.digest(folder / "historical.json"),
        "before_comments_sha256": harness.module.digest(folder / "before-comments.json"),
    }
    runner.threads = lambda path: harness.module.save(
        path, finding_pages((1, finding("f1", "minor")))
    )
    rows = [{"id": 7, "author": "test-actor", "body": body.format(head=HEAD)}]
    output = tmp_path / "output"
    output.mkdir()
    counted = runner.telemetry_findings(pending, rows, output)
    assert counted == "cleanup and review findings share this pass"


@pytest.mark.parametrize("invalid", [None, "foreign", "tampered", "missing", "disabled", "unreadable"])
def test_agy_invocation_usage_is_bound_to_the_successful_attempt(
    telemetry_harness: Any, monkeypatch: pytest.MonkeyPatch, invalid: str | None,
) -> None:
    """A completed launcher receipt supplies counts without guessing model identity."""
    h = telemetry_harness.harness
    h.args.chain = "codex,gemini,codex,gemini"
    if invalid == "disabled":
        monkeypatch.setenv("LOOM_REVIEW_TELEMETRY_EXTRACT", "off")
    original = h.module.managed
    original_digest = h.module.digest

    def receipt_digest(path: Path) -> str:
        """Simulate an unreadable receipt without changing review result evidence."""
        if invalid == "unreadable" and path.name == "agy-usage.json":
            raise OSError("synthetic unreadable receipt")
        return str(original_digest(path))

    monkeypatch.setattr(h.module, "digest", receipt_digest)

    def worker(argv: Any, log: Any, env: Any, *args: Any, **kwargs: Any) -> None:
        """Model the real launcher's one numeric-only receipt, after worker return."""
        original(argv, log, env, *args, **kwargs)
        if env.get("AGENT_LOOP_REVIEW_ENGINE") != "gemini":
            return
        assert env["LOOM_REVIEW_TELEMETRY"] == "off"
        if invalid == "disabled":
            assert "ACTIVELOOM_AGY_USAGE_FILE" not in env
            return
        if invalid != "missing":
            h.module.save(Path(env["ACTIVELOOM_AGY_USAGE_FILE"]), {
                "version": 1,
                "attempt_id": "foreign" if invalid == "foreign" else env["ACTIVELOOM_ATTEMPT_ID"],
                "usage": {"input_tokens": 100, "output_tokens": 20, "thinking_tokens": 15,
                          "cache_read_tokens": 40, "total_tokens": 120},
            })

    monkeypatch.setattr(h.module, "managed", worker)
    original_usage = h.runner.agy_usage

    def usage(self: Any, pending: Any, output: Any) -> Any:
        """A changed receipt after capture cannot be accepted during recovery."""
        if invalid == "tampered" and pending["engine"] == "gemini":
            (self.directory / pending["folder"] / "agy-usage.json").write_text("{}")
        return original_usage(self, pending, output)

    monkeypatch.setattr(h.runner, "agy_usage", usage)
    runner = h.runner(h.args, h.directory)
    assert runner.run() == "converged"
    emissions = [e for e in telemetry_harness.emissions if e["--engine"] == "gemini"]
    assert len(emissions) == 2
    for emission in emissions:
        if invalid:
            assert emission["--token-source"] == "unavailable"
            assert "--tokens-file" not in emission
        else:
            assert emission["--token-source"] == "terminal-json"
            assert h.module.read(Path(emission["--tokens-file"])) == [{
                "model": None, "effort": None, "input": 100, "output": 20,
                "cacheRead": 40, "cacheWrite": None, "reasoning": 15,
                "providerBuckets": {"total_tokens": 120},
            }]


def test_agy_usage_aggregates_automatic_retry_receipts(
    telemetry_harness: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Both successful invocations belong to one pass and one aggregate bucket."""
    h = telemetry_harness.harness
    runner = h.runner(h.args, h.directory)
    monkeypatch.setattr(runner, "telemetry_intact", lambda boundary: True)
    attempts = []
    for number, usage in enumerate((
        {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120},
        {"input_tokens": 70, "output_tokens": 10, "total_tokens": 80},
    ), start=1):
        folder = h.directory / f"pass-1/retry-{number}"
        folder.mkdir(parents=True)
        receipt = folder / "agy-usage.json"
        h.module.save(receipt, {"version": 1, "attempt_id": f"attempt-{number}",
                                "usage": usage})
        attempts.append({"attempt_id": f"attempt-{number}",
                         "folder": str(folder.relative_to(h.directory)),
                         "exit_status": 0, "review_started": True,
                         "usage_sha256": h.module.digest(receipt),
                         "duration_seconds": number + 0.5})
    runner.state = {"attempts": attempts}
    pending = {"engine": "gemini", "round": 1,
               "idle_exit_origin": "attempt-1", "attempt_id": "attempt-2",
               "telemetry": {}}
    output = tmp_path / "output"
    output.mkdir()

    tokens = runner.agy_usage(pending, output)

    assert tokens is not None
    assert h.module.read(tokens) == [{
        "model": None, "effort": None, "input": 170, "output": 30,
        "cacheRead": None, "cacheWrite": None, "reasoning": None,
        "providerBuckets": {"total_tokens": 200},
    }]
    assert runner.pass_attempts(pending) == attempts


def test_agy_v3_record_is_recognized_on_resume(telemetry_harness: Any) -> None:
    """An existing aggregate record consumes the same pass key as v1."""
    h = telemetry_harness.harness
    runner = h.runner(h.args, h.directory)
    assert runner.run() == "converged"
    key = telemetry_harness.emissions[0]["--idempotency-key"]
    rows = [{"author": runner.state["actor"], "body":
             '<!-- local-review-telemetry:v3 -->\n\n```json\n' +
             json.dumps({"version": 3, "idempotencyKey": key}) + '\n```'}]
    telemetry_harness.controls.comments = rows
    assert runner.telemetry_recorded(key, [])


@pytest.fixture
def abort_harness(harness: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    harness.controls.missing = True
    harness.controls.exit_code = 124
    runner = harness.runner(harness.args, harness.directory)
    with pytest.raises(harness.module.ProcessFailure):
        runner.run()
    attempt = runner.state['attempts'][-1]
    attempt['phase'] = runner.state['pending']['phase'] = 'execution_failed'
    runner.persist()
    ledger = {'run_id': runner.state['run_id'], 'head': HEAD,
              'end': None, 'passes': [], 'status': 'next', 'started_at': '2026-01-01T00:00:00Z'}
    monkeypatch.setattr(runner, 'recovery_ledger', lambda head: dict(ledger))
    monkeypatch.setattr(runner, 'recovery_workers', lambda: [])
    harness.recovery_runner = runner
    harness.recovery_ledger = ledger
    return harness


def test_abort_stuck_checkpoint_preserves_every_original_file(abort_harness: Any) -> None:
    h = abort_harness
    runner = h.recovery_runner
    before = {str(p.relative_to(h.directory)): p.read_bytes()
              for p in h.directory.rglob('*') if p.is_file()}
    report = runner.diagnose_recovery()
    runner.abort_run(report['evidence_sha256'])
    assert h.recovery_ledger['end'] is None  # fake helper does not mutate ledger
    assert all((h.directory / name).read_bytes() == value for name, value in before.items())
    assert h.module.read(h.directory / 'abort.json')['phase'] == 'aborted'
    assert runner.state['completed'] == []
    assert h.launches == ['codex']


@pytest.mark.parametrize('conflict', ['worker', 'changed_head', 'changed_file'])
def test_abort_refuses_uncertain_or_changed_evidence(
    abort_harness: Any, monkeypatch: pytest.MonkeyPatch, conflict: str
) -> None:
    h = abort_harness
    runner = h.recovery_runner
    report = runner.diagnose_recovery()
    if conflict == 'worker':
        monkeypatch.setattr(runner, 'recovery_workers', lambda: [123])
    elif conflict == 'changed_head':
        monkeypatch.setattr(runner, 'boundary', lambda: 'e' * 40)
    else:
        (h.directory / 'pass-1/worker.log').write_text('changed')
    with pytest.raises(h.module.Blocked):
        runner.abort_run(report['evidence_sha256'])
    assert not (h.directory / 'abort.json').exists()


@pytest.mark.parametrize('reason', [None, 'execution_failed_or_unknown', 'codex_startup_stall'])
@pytest.mark.parametrize('cleanup_completed', [False, True])
def test_abort_unknown_exit_blocks_only_an_unobserved_attempt(
    abort_harness: Any, reason: str | None, cleanup_completed: bool
) -> None:
    h = abort_harness
    runner = h.recovery_runner
    # A timeout, stall or signal leaves no exit code after the group is killed.
    runner.state['attempts'][0].update(exit_status=None, failure_reason=reason,
                                      cleanup_completed=cleanup_completed)
    runner.persist()
    report = runner.diagnose_recovery()
    if not cleanup_completed:
        assert report['blockers'] == ['worker exit is unknown; mutation outcome is uncertain']
        with pytest.raises(h.module.Blocked, match='worker exit is unknown'):
            runner.abort_run(report['evidence_sha256'])
        assert not (h.directory / 'abort.json').exists()
    else:
        assert report['blockers'] == []
        assert runner.abort_run(report['evidence_sha256'])['phase'] == 'aborted'


@pytest.mark.parametrize('phase', ['prepared', 'aborted'])
def test_abort_receipt_publication_survives_process_death(
    abort_harness: Any, tmp_path: Path, phase: str
) -> None:
    h = abort_harness
    runner = h.recovery_runner
    report = runner.diagnose_recovery()
    candidate = tmp_path / 'candidate.json'
    h.module.save(candidate, report)
    program = (
        "import os, pathlib, runpy, sys, types\n"
        "module = runpy.run_path(sys.argv[1])\n"
        "directory = pathlib.Path(sys.argv[2])\n"
        "report = module['read'](pathlib.Path(sys.argv[3]))\n"
        "state = module['read'](directory / 'state.json')\n"
        "runner = module['Runner'](types.SimpleNamespace(**state['config']), directory)\n"
        "runner.boundary = lambda: report['snapshot']['head']\n"
        "runner.verify_control = lambda: None\n"
        "runner.recovery_workers = lambda: []\n"
        "runner.recovery_ledger = lambda _: dict(report['snapshot']['ledger'], end=None)\n"
        "runner.threads = runner.comments = lambda path: module['save'](path, [])\n"
        "runner.helper = lambda *_: {}\n"
        "replace = os.replace\n"
        "def interrupted(source, target):\n"
        "    if target.name == 'abort.json' and module['read'](pathlib.Path(source))['phase'] == sys.argv[4]:\n"
        "        os._exit(87)\n"
        "    replace(source, target)\n"
        "module['os'].replace = interrupted\n"
        "runner.abort_run(report['evidence_sha256'])\n"
    )
    child = subprocess.run([sys.executable, '-c', program, str(SCRIPTS / 'review-chain-runner.py'),
                            str(h.directory), str(candidate), phase], timeout=10, check=False)
    assert child.returncode == 87
    if phase == 'aborted':
        h.recovery_ledger['end'] = {'outcome': 'aborted', 'head': HEAD}
    leftovers = list(h.directory.rglob('.checkpoint-*'))
    assert leftovers
    assert runner.diagnose_recovery()['evidence_sha256'] == report['evidence_sha256']
    assert runner.abort_run(report['evidence_sha256'])['phase'] == 'aborted'
    assert all(path.is_file() for path in leftovers)
    assert all(path.parent == h.directory / '.abort-staging' for path in leftovers)


@pytest.mark.skipif(sys.platform != 'linux', reason='Linux /proc probe')
def test_recovery_process_probe_names_unreadable_processes(
    abort_harness: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = abort_harness
    child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], cwd=h.directory)
    entry = Path('/proc') / str(child.pid)
    original_iterdir, original_read = Path.iterdir, Path.read_bytes
    monkeypatch.setattr(Path, 'iterdir', lambda p: iter([entry]) if p == Path('/proc') else original_iterdir(p))
    def read_bytes(path: Path) -> bytes:
        # A non-dumpable process keeps its directory but hides its environment.
        if path == entry / 'environ':
            raise PermissionError(13, 'Permission denied')
        return original_read(path)
    monkeypatch.setattr(Path, 'read_bytes', read_bytes)
    try:
        name = (entry / 'comm').read_text().strip()
        with pytest.raises(h.module.Blocked, match=rf'unreadable for PID {child.pid} \({re.escape(name)}\); a hidden process is excluded only when it or its session leader predates the run; stop'):
            h.module.Runner.recovery_workers(h.recovery_runner)
    finally:
        child.terminate()
        child.wait(timeout=5)


def hidden_linux_child(h: Any, monkeypatch: pytest.MonkeyPatch, env: dict[str, str] | None = None) -> subprocess.Popen[str]:
    """A live child whose environment and working directory read as non-dumpable."""
    child = subprocess.Popen(
        [sys.executable, '-c', 'import time; print("ready", flush=True); time.sleep(60)'],
        cwd=h.directory, env=env, stdout=subprocess.PIPE, text=True, start_new_session=True,
    )
    assert child.stdout is not None
    assert select.select([child.stdout], [], [], 5)[0], "child did not become ready"
    assert child.stdout.readline() == 'ready\n'
    entry = Path('/proc') / str(child.pid)
    original_iterdir, original_read = Path.iterdir, Path.read_bytes
    monkeypatch.setattr(Path, 'iterdir', lambda p: iter([entry]) if p == Path('/proc') else original_iterdir(p))
    def read_bytes(path: Path) -> bytes:
        if env is None and path == entry / 'environ':
            raise PermissionError(13, 'Permission denied')
        return original_read(path)
    monkeypatch.setattr(Path, 'read_bytes', read_bytes)
    return child


def stop_child(child: subprocess.Popen[str]) -> None:
    child.terminate()
    child.wait(timeout=5)
    if child.stdout is not None:
        child.stdout.close()


@pytest.mark.parametrize('run_offset', [3600, -3600, 61, None])
@pytest.mark.skipif(sys.platform != 'linux', reason='Linux /proc probe')
def test_linux_hidden_process_that_predates_the_run_is_not_a_worker(
    abort_harness: Any, monkeypatch: pytest.MonkeyPatch, run_offset: int | None,
) -> None:
    # The real /proc creation time decides; a run that starts 61 seconds after
    # the process clears the one-minute clock-skew margin.
    h = abort_harness
    child = hidden_linux_child(h, monkeypatch)
    try:
        if run_offset is not None:
            h.recovery_runner.recovery_run_started_at = time.time() + run_offset
        if run_offset is not None and run_offset > 60:
            assert h.module.Runner.recovery_workers(h.recovery_runner) == []
        else:
            with pytest.raises(h.module.Blocked, match=rf'unreadable for PID {child.pid} \('):
                h.module.Runner.recovery_workers(h.recovery_runner)
    finally:
        stop_child(child)


@pytest.mark.skipif(sys.platform != 'linux', reason='Linux /proc probe')
def test_linux_pre_run_age_does_not_override_readable_review_identity(
    abort_harness: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = abort_harness
    env = {k: v for k, v in os.environ.items() if not k.startswith(('AGENT_LOOP_', 'ACTIVELOOM_'))}
    env['ACTIVELOOM_RUN_ID'] = h.recovery_runner.state['run_id']
    child = hidden_linux_child(h, monkeypatch, env)
    try:
        h.recovery_runner.recovery_run_started_at = time.time() + 3600
        assert h.module.Runner.recovery_workers(h.recovery_runner) == [child.pid]
    finally:
        stop_child(child)


@pytest.mark.fast
@pytest.mark.parametrize('lineage', ['old_process', 'old_leader', 'new_leader', 'own_session', 'leader_gone', 'stat_hidden', 'no_run_time'])
@pytest.mark.skipif(sys.platform != 'linux', reason='Linux /proc probe')
def test_linux_hidden_process_lineage_decides_exclusion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lineage: str,
) -> None:
    module = load('review-chain-runner')
    runner = module.Runner.__new__(module.Runner)
    runner.directory = tmp_path / 'checkpoint'
    runner.state = {'run_id': 'r' * 64, 'config': {'worktree': str(tmp_path / 'worktree')}}
    if lineage != 'no_run_time':
        runner.recovery_run_started_at = 200.0
    entry = Path('/proc/20')
    original_iterdir, original_read, original_stat = Path.iterdir, Path.read_bytes, Path.stat
    monkeypatch.setattr(Path, 'iterdir', lambda p: iter([entry]) if p == Path('/proc') else original_iterdir(p))
    monkeypatch.setattr(Path, 'stat', lambda p, **k: SimpleNamespace(st_uid=os.getuid()) if p == entry else original_stat(p, **k))
    original_is_dir = Path.is_dir
    monkeypatch.setattr(Path, 'is_dir', lambda p, **k: True if p == entry else original_is_dir(p, **k))
    def read_bytes(path: Path) -> bytes:
        if path == entry / 'environ':
            raise PermissionError(13, 'Permission denied')
        return original_read(path)
    monkeypatch.setattr(Path, 'read_bytes', read_bytes)
    monkeypatch.setattr(module, 'linux_process_exited', lambda _: False)
    session = 20 if lineage == 'own_session' else 30
    def stat(path: Path) -> tuple[str, int, float]:
        if lineage == 'stat_hidden':
            raise PermissionError(13, 'Permission denied')
        if path == Path('/proc/30') and lineage == 'leader_gone':
            raise FileNotFoundError(path)
        old = {'old_process': entry, 'old_leader': Path('/proc/30')}.get(lineage)
        return 'S', session, 10.0 if path == old else 140.0  # At the margin is not old.
    monkeypatch.setattr(module, 'linux_process_stat', stat)
    if lineage in ('old_process', 'old_leader'):
        assert runner.recovery_workers() == []
    else:
        with pytest.raises(module.Blocked, match=r'unreadable for PID 20 \('):
            runner.recovery_workers()


@pytest.mark.fast
@pytest.mark.parametrize(('state', 'threads', 'expected'), [
    ('Z', 1, True), ('X', 1, True), ('Z', 2, None), ('S', 200, False),
])
def test_linux_process_exit_reads_only_the_leader_stat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str, threads: int, expected: bool | None,
) -> None:
    module = load('review-chain-runner')
    fields = [state, *(['0'] * 16), str(threads), '0', '123']
    (tmp_path / 'stat').write_bytes(b'20 (name) \xff) ' + ' '.join(fields).encode())
    def unexpected_boot_read(*args: Any, **kwargs: Any) -> str:
        pytest.fail("state-only checks must not read system-wide CPU statistics")
    monkeypatch.setattr(Path, 'read_text', unexpected_boot_read)
    assert module.linux_process_exited(tmp_path) is expected


@pytest.mark.skipif(sys.platform != 'linux', reason='Linux /proc probe')
def test_linux_dead_leader_cannot_clear_surviving_threads(
    abort_harness: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = abort_harness
    child = hidden_linux_child(h, monkeypatch, {})
    entry = Path('/proc') / str(child.pid)
    read_bytes = Path.read_bytes
    def read_record(path: Path) -> bytes:
        if path == entry / 'stat':
            fields = read_bytes(path).rsplit(b') ', 1)[1].split()
            fields[0], fields[17] = b'Z', b'2'
            return b'20 (name) ' + b' '.join(fields)
        return read_bytes(path)
    monkeypatch.setattr(Path, 'read_bytes', read_record)
    try:
        with pytest.raises(h.module.Blocked, match=f'unreadable for PID {child.pid}'):
            h.module.Runner.recovery_workers(h.recovery_runner)
    finally:
        stop_child(child)


@pytest.mark.skipif(sys.platform != 'linux', reason='Linux /proc probe')
def test_linux_process_stat_reads_the_kernel_record() -> None:
    module = load('review-chain-runner')
    before = time.time()
    child = subprocess.Popen([sys.executable, '-c', 'import sys; sys.stdin.read()'],
                             stdin=subprocess.PIPE, start_new_session=True)
    try:
        entry = Path('/proc') / str(child.pid)
        state, session, created = module.linux_process_stat(entry)
        assert state in 'RSD' and session == child.pid
        # /proc/stat's boot time has one-second resolution.
        assert before - 2 <= created <= time.time() + 2
        assert module.linux_process_exited(entry) is False
        assert module.linux_process_stat(Path('/proc/self'))[1] == os.getsid(0)
    finally:
        assert child.stdin is not None
        child.stdin.close()
    deadline = time.time() + 5
    while not module.linux_process_exited(entry) and time.time() < deadline:
        time.sleep(0.05)
    # Not yet reaped: a zombie keeps its /proc entry but cannot act.
    assert module.linux_process_exited(entry) is True
    child.wait(timeout=5)


@pytest.mark.skipif(sys.platform != 'linux', reason='Linux /proc probe')
def test_linux_recovery_probe_skips_a_hidden_zombie(
    abort_harness: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = abort_harness
    child = subprocess.Popen([sys.executable, '-c', 'pass'], cwd=h.directory)
    entry = Path('/proc') / str(child.pid)
    deadline = time.time() + 5
    while not h.module.linux_process_exited(entry) and time.time() < deadline:
        time.sleep(0.05)
    original_iterdir, original_read = Path.iterdir, Path.read_bytes
    monkeypatch.setattr(Path, 'iterdir', lambda p: iter([entry]) if p == Path('/proc') else original_iterdir(p))
    def read_bytes(path: Path) -> bytes:
        if path == entry / 'environ':
            raise PermissionError(13, 'Permission denied')
        return original_read(path)
    monkeypatch.setattr(Path, 'read_bytes', read_bytes)
    try:
        assert h.module.Runner.recovery_workers(h.recovery_runner) == []
    finally:
        child.wait(timeout=5)


@pytest.mark.parametrize('platform', ['linux', 'darwin'])
@pytest.mark.parametrize('started_at', ['2026-01-01T00:00:00Z', '2026-01-01T00:00:00', None])
def test_recovery_diagnosis_requires_an_authenticated_run_time(
    abort_harness: Any, monkeypatch: pytest.MonkeyPatch, platform: str, started_at: str | None,
) -> None:
    h = abort_harness
    monkeypatch.setattr(h.module.sys, 'platform', platform)
    h.recovery_ledger['started_at'] = started_at
    if started_at and started_at.endswith('Z'):
        h.recovery_runner.diagnose_recovery()
        assert h.recovery_runner.recovery_run_started_at == 1767225600.0
    else:
        with pytest.raises(h.module.Blocked, match='authenticated run creation time is unavailable'):
            h.recovery_runner.diagnose_recovery()


@pytest.mark.fast
@pytest.mark.parametrize('identity', ['run', 'result', 'cwd', 'unrelated'])
def test_darwin_recovery_probe_matches_worker_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, identity: str
) -> None:
    module = load('review-chain-runner')
    runner = module.Runner.__new__(module.Runner)
    runner.directory = tmp_path / 'checkpoint'
    runner.state = {'run_id': 'r' * 64, 'config': {'worktree': str(tmp_path / 'worktree')}}
    monkeypatch.setattr(module.sys, 'platform', 'darwin')
    monkeypatch.setattr(module.os, 'getpid', lambda: 10)
    monkeypatch.setattr(module.os, 'getppid', lambda: 9)
    monkeypatch.setattr(module.os, 'getuid', lambda: 501)
    monkeypatch.setattr(module, 'command', lambda _: '1 0 0 S\n9 1 501 S\n10 9 501 S\n20 1 501 S\n30 1 502 S')
    env = {b'PATH': b'/usr/bin'}
    if identity == 'run':
        env[b'ACTIVELOOM_RUN_ID'] = runner.state['run_id'].encode()
    elif identity == 'result':
        env[b'AGENT_LOOP_REVIEW_RESULT_FILE'] = os.fsencode(runner.directory / 'pass-1/result.json')
    seen = []
    def environment(pid: int) -> dict[bytes, bytes]:
        seen.append(pid)
        return env
    monkeypatch.setattr(module, 'darwin_process_environment', environment)
    cwd = tmp_path / ('worktree/child' if identity == 'cwd' else 'worktree-other')
    monkeypatch.setattr(module, 'darwin_process_cwd', lambda _: cwd)
    assert runner.recovery_workers() == ([] if identity == 'unrelated' else [20])
    assert seen == ([] if identity == 'cwd' else [20])


@pytest.mark.fast
@pytest.mark.parametrize('failure', ['environment', 'cwd', 'timeout'])
@pytest.mark.parametrize('process_state', ['live', 'exited', 'denied'])
def test_darwin_recovery_probe_does_not_ignore_unreadable_live_processes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str, process_state: str
) -> None:
    module = load('review-chain-runner')
    runner = module.Runner.__new__(module.Runner)
    runner.directory = tmp_path
    runner.state = {'run_id': 'r' * 64, 'config': {'worktree': str(tmp_path / 'worktree')}}
    monkeypatch.setattr(module.os, 'getpid', lambda: 10)
    monkeypatch.setattr(module.os, 'getppid', lambda: 1)
    monkeypatch.setattr(module.os, 'getuid', lambda: 501)
    monkeypatch.setattr(module, 'command', lambda _: '1 0 0 S\n10 1 501 S\n20 1 501 S')
    monkeypatch.setattr(module, 'darwin_process_environment', lambda _: {b'PATH': b'/usr/bin'})
    monkeypatch.setattr(module, 'darwin_process_cwd', lambda _: tmp_path)
    def unreadable(pid: int) -> Any:
        if failure == 'timeout':
            raise subprocess.TimeoutExpired('lsof', 10)
        raise PermissionError('private process data must not appear in errors')
    monkeypatch.setattr(module, 'darwin_process_environment' if failure == 'environment' else 'darwin_process_cwd', unreadable)
    def probe(pid: int, sig: int) -> None:
        assert (pid, sig) == (20, 0)
        if process_state == 'exited':
            raise ProcessLookupError()
        if process_state == 'denied':
            raise PermissionError()
    monkeypatch.setattr(module.os, 'kill', probe)
    monkeypatch.setattr(module, 'darwin_process_executable', lambda _: Path('/opt/tool/reviewer'))
    reason = 'environment hidden' if failure == 'environment' else 'working directory unreadable'
    if process_state == 'exited':
        assert runner.darwin_recovery_workers() == []
    else:
        with pytest.raises(module.Blocked, match=rf'^process evidence is unreadable for PID 20 \(reviewer: {reason}\); a hidden'):
            runner.darwin_recovery_workers()


@pytest.mark.fast
@pytest.mark.parametrize('rows', ['invalid', '20 1 501'])
def test_darwin_recovery_probe_refuses_missing_ancestry(
    monkeypatch: pytest.MonkeyPatch, rows: str
) -> None:
    module = load('review-chain-runner')
    runner = module.Runner.__new__(module.Runner)
    monkeypatch.setattr(module.os, 'getpid', lambda: 10)
    monkeypatch.setattr(module.os, 'getppid', lambda: 9)
    monkeypatch.setattr(module, 'command', lambda _: rows)
    with pytest.raises(module.Blocked, match='cannot identify recovery process owners and ancestors'):
        runner.darwin_recovery_workers()


@pytest.mark.fast
@pytest.mark.parametrize('protected', [False, True, None])
@pytest.mark.parametrize('parent', [1, 9])
@pytest.mark.parametrize('in_worktree', [False, True])
def test_darwin_hidden_environment_requires_protected_service_outside_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, protected: bool | None,
    parent: int, in_worktree: bool,
) -> None:
    module = load('review-chain-runner')
    runner = module.Runner.__new__(module.Runner)
    runner.directory = tmp_path / 'checkpoint'
    runner.state = {'run_id': 'r' * 64, 'config': {'worktree': str(tmp_path / 'worktree')}}
    monkeypatch.setattr(module.os, 'getpid', lambda: 10)
    monkeypatch.setattr(module.os, 'getppid', lambda: 1)
    monkeypatch.setattr(module.os, 'getuid', lambda: 501)
    monkeypatch.setattr(module, 'command', lambda _: f'1 0 0 S\n10 1 501 S\n20 {parent} 501 S')
    monkeypatch.setattr(module, 'darwin_process_cwd', lambda _: tmp_path / ('worktree' if in_worktree else 'outside'))
    def environment(pid: int) -> dict[bytes, bytes]:
        raise OSError('hidden environment')
    def service(pid: int) -> bool:
        if protected is None:
            raise OSError('hidden signature')
        return protected
    monkeypatch.setattr(module, 'darwin_process_environment', environment)
    monkeypatch.setattr(module, 'darwin_protected_service', service)
    monkeypatch.setattr(module.os, 'kill', lambda *_: None)
    if in_worktree:
        assert runner.darwin_recovery_workers() == [20]
    elif protected and parent == 1:
        assert runner.darwin_recovery_workers() == []
    else:
        with pytest.raises(module.Blocked, match='process evidence is unreadable for PID 20'):
            runner.darwin_recovery_workers()


@pytest.mark.fast
def test_darwin_protected_service_with_readable_review_identity_is_not_exempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = load('review-chain-runner')
    runner = module.Runner.__new__(module.Runner)
    runner.directory = tmp_path / 'checkpoint'
    runner.state = {'run_id': 'r' * 64, 'config': {'worktree': str(tmp_path / 'worktree')}}
    monkeypatch.setattr(module.os, 'getpid', lambda: 10)
    monkeypatch.setattr(module.os, 'getppid', lambda: 1)
    monkeypatch.setattr(module.os, 'getuid', lambda: 501)
    monkeypatch.setattr(module, 'command', lambda _: '1 0 0 S\n10 1 501 S\n20 1 501 S')
    monkeypatch.setattr(module, 'darwin_process_cwd', lambda _: tmp_path / 'outside')
    monkeypatch.setattr(module, 'darwin_process_environment', lambda _: {b'ACTIVELOOM_RUN_ID': b'r' * 64})
    monkeypatch.setattr(module, 'darwin_protected_service', lambda _: True)
    assert runner.darwin_recovery_workers() == [20]


@pytest.mark.fast
@pytest.mark.parametrize('protected', [False, True, None])
@pytest.mark.parametrize('parent', [1, 8, 9, 10, 30])
@pytest.mark.parametrize('in_worktree', [False, True])
def test_darwin_session_helper_requires_ancestor_parent_and_protected_binary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, protected: bool | None,
    parent: int, in_worktree: bool,
) -> None:
    module = load('review-chain-runner')
    runner = module.Runner.__new__(module.Runner)
    runner.directory = tmp_path / 'checkpoint'
    runner.state = {'run_id': 'r' * 64, 'config': {'worktree': str(tmp_path / 'worktree')}}
    monkeypatch.setattr(module.os, 'getpid', lambda: 10)
    monkeypatch.setattr(module.os, 'getppid', lambda: 9)
    monkeypatch.setattr(module.os, 'getuid', lambda: 501)
    # 8 -> 9 -> 10 is the probe's ancestry; 30 is an unrelated runner.
    monkeypatch.setattr(
        module, 'command',
        lambda _: f'1 0 0 S\n8 1 501 S\n9 8 501 S\n10 9 501 S\n30 1 501 S\n20 {parent} 501 S',
    )
    monkeypatch.setattr(module, 'darwin_process_cwd', lambda pid: tmp_path / (
        'worktree' if in_worktree and pid == 20 else 'outside'
    ))
    def environment(pid: int) -> dict[bytes, bytes]:
        if pid == 20:
            raise OSError('hidden environment')
        return {b'PATH': b'/usr/bin'}
    def system_binary(pid: int) -> bool:
        if protected is None:
            raise OSError('hidden signature')
        return protected
    monkeypatch.setattr(module, 'darwin_process_environment', environment)
    monkeypatch.setattr(module, 'darwin_protected_service', lambda _: False)
    monkeypatch.setattr(module, 'darwin_session_helper', system_binary)
    monkeypatch.setattr(module.os, 'kill', lambda *_: None)
    if in_worktree:
        assert runner.darwin_recovery_workers() == [20]
    elif protected and parent in (8, 9, 10):
        assert runner.darwin_recovery_workers() == []
    else:
        with pytest.raises(module.Blocked, match='process evidence is unreadable for PID 20'):
            runner.darwin_recovery_workers()


@pytest.mark.fast
def test_darwin_session_helper_with_readable_review_identity_is_not_exempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = load('review-chain-runner')
    runner = module.Runner.__new__(module.Runner)
    runner.directory = tmp_path / 'checkpoint'
    runner.state = {'run_id': 'r' * 64, 'config': {'worktree': str(tmp_path / 'worktree')}}
    monkeypatch.setattr(module.os, 'getpid', lambda: 10)
    monkeypatch.setattr(module.os, 'getppid', lambda: 9)
    monkeypatch.setattr(module.os, 'getuid', lambda: 501)
    monkeypatch.setattr(module, 'command', lambda _: '1 0 0 S\n9 1 501 S\n10 9 501 S\n20 9 501 S')
    monkeypatch.setattr(module, 'darwin_process_cwd', lambda _: tmp_path / 'outside')
    monkeypatch.setattr(module, 'darwin_process_environment', lambda _: {b'ACTIVELOOM_RUN_ID': b'r' * 64})
    monkeypatch.setattr(module, 'darwin_session_helper', lambda _: True)
    assert runner.darwin_recovery_workers() == [20]


@pytest.mark.fast
@pytest.mark.parametrize('flags', [0x06000801, 0x06000800, 0x02000801, 0x16000801, 0])
@pytest.mark.parametrize('path', [
    '/usr/bin/caffeinate', '/bin/zsh', '/bin/sh', '/usr/libexec/service', '/opt/homebrew/bin/caffeinate',
    '/tmp/usr/bin/caffeinate', '/Users/me/bin/caffeinate',
])
def test_darwin_session_helper_requires_kernel_flags_and_caffeinate_path(
    monkeypatch: pytest.MonkeyPatch, flags: int, path: str,
) -> None:
    module = load('review-chain-runner')
    class Probe:
        def __init__(self, kind: str) -> None:
            self.kind = kind
        def __call__(self, *args: Any) -> int:
            if self.kind == 'path':
                args[1].value = os.fsencode(path)
                return len(path)
            args[2]._obj.value = flags
            return 0
    library = SimpleNamespace(proc_pidpath=Probe('path'), csops=Probe('status'))
    monkeypatch.setattr(module.ctypes, 'CDLL', lambda _: library)
    monkeypatch.setattr(module.Path, 'resolve', lambda self, strict=False: self)
    assert module.darwin_session_helper(20) == (flags == 0x06000801 and path == '/usr/bin/caffeinate')


@pytest.mark.skipif(sys.platform != 'darwin', reason='macOS process APIs')
def test_darwin_live_caffeinate_is_a_session_helper_and_shell_is_not() -> None:
    module = load('review-chain-runner')
    child = subprocess.Popen(['/usr/bin/caffeinate', '-i', '-t', '30'])
    shell = subprocess.Popen(['/bin/zsh', '-c', 'sleep 30; true'])
    try:
        time.sleep(0.2)
        for pid in (child.pid, shell.pid):
            with pytest.raises(OSError):
                module.darwin_process_environment(pid)
        assert module.darwin_session_helper(child.pid)
        assert not module.darwin_protected_service(child.pid)
        assert not module.darwin_session_helper(shell.pid)
    finally:
        for process in (child, shell):
            process.terminate()
            process.wait(timeout=5)


@pytest.mark.fast
@pytest.mark.parametrize('lineage', ['old_process', 'old_session', 'new_session', 'unknown'])
@pytest.mark.parametrize('in_worktree', [False, True])
def test_darwin_hidden_environment_checks_process_and_session_creation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lineage: str, in_worktree: bool,
) -> None:
    module = load('review-chain-runner')
    runner = module.Runner.__new__(module.Runner)
    runner.directory = tmp_path / 'checkpoint'
    runner.state = {'run_id': 'r' * 64, 'config': {'worktree': str(tmp_path / 'worktree')}}
    runner.recovery_run_started_at = 200.0
    monkeypatch.setattr(module.os, 'getpid', lambda: 10)
    monkeypatch.setattr(module.os, 'getppid', lambda: 1)
    monkeypatch.setattr(module.os, 'getuid', lambda: 501)
    monkeypatch.setattr(module.os, 'getsid', lambda _: 2)
    monkeypatch.setattr(module.os, 'kill', lambda *_: None)
    monkeypatch.setattr(module, 'command', lambda _: '1 0 0 S\n10 1 501 S\n20 1 501 S')
    monkeypatch.setattr(module, 'darwin_process_cwd', lambda _: tmp_path / ('worktree' if in_worktree else 'outside'))
    def environment(pid: int) -> dict[bytes, bytes]:
        raise OSError('hidden environment')
    def creation(pid: int) -> float:
        if lineage == 'unknown':
            raise OSError('hidden creation time')
        if (lineage == 'old_process' and pid == 20) or (lineage == 'old_session' and pid == 2):
            return 10.0
        return 140.0  # Exactly at the clock-skew margin is not exempt.
    monkeypatch.setattr(module, 'darwin_process_environment', environment)
    monkeypatch.setattr(module, 'darwin_process_started_at', creation)
    monkeypatch.setattr(module, 'darwin_protected_service', lambda _: False)
    if in_worktree:
        assert runner.darwin_recovery_workers() == [20]
    elif lineage in ('old_process', 'old_session'):
        assert runner.darwin_recovery_workers() == []
    else:
        with pytest.raises(module.Blocked, match='process evidence is unreadable for PID 20'):
            runner.darwin_recovery_workers()


PROTECTED_SERVICES = (
    '/usr/libexec/service',
    '/System/Library/ExtensionKit/Extensions/ImageThumbnailExtension.appex/Contents/MacOS/ImageThumbnailExtension',
    '/System/Applications/Weather.app/Contents/PlugIns/WeatherWidget.appex/Contents/MacOS/WeatherWidget',
    '/System/Volumes/Preboot/Cryptexes/OS/System/Library/PrivateFrameworks/SafariPlatformSupport.framework/Versions/A/XPCServices/com.apple.SafariPlatformSupport.Helper.xpc/Contents/MacOS/com.apple.SafariPlatformSupport.Helper',
)


@pytest.mark.fast
@pytest.mark.parametrize('flags', [0x06000801, 0x06000800, 0x02000801, 0x16000801, 0])
@pytest.mark.parametrize('path', [
    *PROTECTED_SERVICES, '/usr/bin/python3', '/tmp/usr/libexec/service',
    '/System/Applications/Utilities/Terminal.app/Contents/MacOS/Terminal',
    '/Applications/Tool.app/Contents/PlugIns/Widget.appex/Contents/MacOS/Widget',
    '/tmp/System/Applications/Weather.app/Contents/PlugIns/WeatherWidget.appex/Contents/MacOS/WeatherWidget',
    '/tmp/System/Volumes/Preboot/Cryptexes/OS/usr/libexec/service',
    '/tmp/System/Library/ExtensionKit/Extensions/Image.appex/Contents/MacOS/Image',
    '/System/Library/ExtensionKit/Extensions-extra/Image.appex/Contents/MacOS/Image',
    '/System/Library/ExtensionKit/Extensions/Image.app/Contents/MacOS/Image',
    '/System/Library/ExtensionKit/Extensions/Image.appex/Other/MacOS/Image',
    '/System/Library/ExtensionKit/Extensions/Image.appex/Contents/Resources/Image',
    '/System/Library/ExtensionKit/Extensions/Image.appex/Contents/MacOS/nested/Image',
    '/System/Volumes/Preboot/Cryptexes/OS-extra/usr/libexec/service',
    '/System/Volumes/Preboot/Cryptexes/OS/usr/bin/python3',
    '/System/Volumes/Preboot/Cryptexes/OS/System/Applications/Utilities/Terminal.app/Contents/MacOS/Terminal',
])
def test_darwin_service_exemption_requires_kernel_flags_and_system_path(
    monkeypatch: pytest.MonkeyPatch, flags: int, path: str,
) -> None:
    module = load('review-chain-runner')
    class Probe:
        def __init__(self, kind: str) -> None:
            self.kind = kind
        def __call__(self, *args: Any) -> int:
            if self.kind == 'path':
                args[1].value = os.fsencode(path)
                return len(path)
            args[2]._obj.value = flags
            return 0
    library = SimpleNamespace(proc_pidpath=Probe('path'), csops=Probe('status'))
    monkeypatch.setattr(module.ctypes, 'CDLL', lambda _: library)
    monkeypatch.setattr(module.Path, 'resolve', lambda self, strict=False: self)
    assert module.darwin_protected_service(20) == (flags == 0x06000801 and path in PROTECTED_SERVICES)


@pytest.mark.fast
@pytest.mark.parametrize('lineage', ['old_parent', 'old_grandparent', 'new_to_launchd', 'missing', 'unknown', 'cycle'])
@pytest.mark.parametrize('in_worktree', [False, True])
def test_darwin_hidden_environment_accepts_a_pre_run_ancestor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lineage: str, in_worktree: bool,
) -> None:
    module = load('review-chain-runner')
    runner = module.Runner.__new__(module.Runner)
    runner.directory = tmp_path / 'checkpoint'
    runner.state = {'run_id': 'r' * 64, 'config': {'worktree': str(tmp_path / 'worktree')}}
    runner.recovery_run_started_at = 200.0
    monkeypatch.setattr(module.os, 'getpid', lambda: 10)
    monkeypatch.setattr(module.os, 'getppid', lambda: 1)
    monkeypatch.setattr(module.os, 'getuid', lambda: 501)
    monkeypatch.setattr(module.os, 'getsid', lambda pid: pid)
    monkeypatch.setattr(module.os, 'kill', lambda *_: None)
    # A shell (20) under a helper (21) under a multiplexer (22) from another session.
    rows = {
        'old_parent': '21 1 501 S\n22 1 501 S', 'old_grandparent': '21 22 501 S\n22 1 501 S',
        'new_to_launchd': '21 22 501 S\n22 1 501 S', 'missing': '21 99 501 S\n22 1 501 S',
        'unknown': '21 22 501 S\n22 1 501 S', 'cycle': '21 22 501 S\n22 21 501 S',
    }[lineage]
    monkeypatch.setattr(module, 'command', lambda _: f'1 0 0 S\n10 1 501 S\n20 21 501 S\n{rows}')
    monkeypatch.setattr(module, 'darwin_process_cwd', lambda pid: tmp_path / (
        'worktree' if in_worktree and pid == 20 else 'outside'
    ))
    def environment(pid: int) -> dict[bytes, bytes]:
        if pid == 20:
            raise OSError('hidden environment')
        return {b'PATH': b'/usr/bin'}
    def creation(pid: int) -> float:
        if lineage == 'unknown' and pid == 22:
            raise OSError('hidden creation time')
        old = {'old_parent': 21, 'old_grandparent': 22}.get(lineage)
        return 10.0 if pid == old else 140.0  # At the margin is not old.
    monkeypatch.setattr(module, 'darwin_process_environment', environment)
    monkeypatch.setattr(module, 'darwin_process_started_at', creation)
    monkeypatch.setattr(module, 'darwin_process_executable', lambda _: Path('/bin/zsh'))
    monkeypatch.setattr(module, 'darwin_protected_service', lambda _: False)
    monkeypatch.setattr(module, 'darwin_session_helper', lambda _: False)
    if in_worktree:
        assert runner.darwin_recovery_workers() == [20]
    elif lineage in ('old_parent', 'old_grandparent'):
        assert runner.darwin_recovery_workers() == []
    else:
        with pytest.raises(module.Blocked, match=r'unreadable for PID 20 \(zsh: environment hidden\);'):
            runner.darwin_recovery_workers()


@pytest.mark.fast
def test_darwin_pre_run_ancestor_does_not_override_readable_review_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = load('review-chain-runner')
    runner = module.Runner.__new__(module.Runner)
    runner.directory = tmp_path / 'checkpoint'
    runner.state = {'run_id': 'r' * 64, 'config': {'worktree': str(tmp_path / 'worktree')}}
    runner.recovery_run_started_at = 200.0
    monkeypatch.setattr(module.os, 'getpid', lambda: 10)
    monkeypatch.setattr(module.os, 'getppid', lambda: 1)
    monkeypatch.setattr(module.os, 'getuid', lambda: 501)
    monkeypatch.setattr(module, 'command', lambda _: '1 0 0 S\n10 1 501 S\n21 1 501 S\n20 21 501 S')
    monkeypatch.setattr(module, 'darwin_process_cwd', lambda _: tmp_path / 'outside')
    monkeypatch.setattr(module, 'darwin_process_started_at', lambda _: 10.0)
    monkeypatch.setattr(module, 'darwin_process_environment', lambda pid: (
        {b'ACTIVELOOM_RUN_ID': b'r' * 64} if pid == 20 else {b'PATH': b'/usr/bin'}
    ))
    assert runner.darwin_recovery_workers() == [20]


@pytest.mark.fast
def test_darwin_zombie_cannot_be_a_surviving_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    module = load('review-chain-runner')
    runner = module.Runner.__new__(module.Runner)
    monkeypatch.setattr(module.os, 'getpid', lambda: 10)
    monkeypatch.setattr(module.os, 'getppid', lambda: 1)
    monkeypatch.setattr(module.os, 'getuid', lambda: 501)
    monkeypatch.setattr(module, 'command', lambda _: '1 0 0 S\n10 1 501 S\n20 1 501 Z')
    assert runner.darwin_recovery_workers() == []


@pytest.mark.fast
@pytest.mark.parametrize('output', [b'p20\0\nfcwd\0n/one\0', b'p21\0\nfcwd\0n/one\0',
    b'p20\0\nfcwd\0', b'p20\0\nfcwd\0n/one\0n/two\0'])
def test_darwin_cwd_probe_requires_one_path_for_the_requested_pid(
    monkeypatch: pytest.MonkeyPatch, output: bytes
) -> None:
    module = load('review-chain-runner')
    monkeypatch.setattr(module.subprocess, 'run', lambda *a, **kw: SimpleNamespace(returncode=0, stdout=output))
    if output.startswith(b'p20') and output.count(b'\0n/') == 1:
        assert module.darwin_process_cwd(20) == Path('/one').resolve()
    else:
        with pytest.raises(OSError, match='working directory incomplete'):
            module.darwin_process_cwd(20)


@pytest.mark.fast
def test_darwin_environment_parser_skips_argv_and_preserves_values() -> None:
    module = load('review-chain-runner')
    data = (2).to_bytes(4, sys.byteorder, signed=True) + (
        b'/bin/tool\0\0tool\0ACTIVELOOM_RUN_ID=not-an-environment-variable\0'
        b'PATH=/usr/bin\0ACTIVELOOM_RUN_ID=actual\0VALUE=a=b\nc\0\0'
        b'ACTIVELOOM_RUN_ID=apple-vector\0'
    )
    assert module.darwin_parse_environment(data) == {
        b'PATH': b'/usr/bin', b'ACTIVELOOM_RUN_ID': b'actual', b'VALUE': b'a=b\nc',
    }


@pytest.mark.fast
@pytest.mark.parametrize('data', [b'', b'\x00' * 8,
    (1).to_bytes(4, sys.byteorder, signed=True) + b'/bin/tool\0tool\0\0',
    (1).to_bytes(4, sys.byteorder, signed=True) + b'/bin/tool\0tool\0\0executable_path=/bin/tool\0',
    (2).to_bytes(4, sys.byteorder, signed=True) + b'/bin/tool\0tool\0'])
def test_darwin_environment_parser_refuses_incomplete_or_hidden_data(data: bytes) -> None:
    module = load('review-chain-runner')
    with pytest.raises(OSError):
        module.darwin_parse_environment(data)


@pytest.mark.skipif(sys.platform != 'darwin', reason='macOS process APIs')
@pytest.mark.parametrize('identity', ['run', 'result', 'cwd'])
def test_darwin_recovery_probe_finds_live_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, identity: str
) -> None:
    module = load('review-chain-runner')
    runner = module.Runner.__new__(module.Runner)
    runner.directory = tmp_path / 'checkpoint'
    runner.state = {'run_id': 'r' * 64, 'config': {'worktree': str(tmp_path / 'worktree')}}
    worktree = tmp_path / 'worktree'
    worktree.mkdir()
    env = {'PATH': '/usr/bin'}
    if identity == 'run':
        env['ACTIVELOOM_RUN_ID'] = runner.state['run_id']
    elif identity == 'result':
        env['AGENT_LOOP_REVIEW_RESULT_FILE'] = str(runner.directory / 'pass-1/result.json')
    child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'],
                             env=env, cwd=worktree if identity == 'cwd' else tmp_path)
    try:
        rows = module.command(['/bin/ps', '-axo', 'pid=,ppid=,uid=,stat='])
        processes = {int(row.split()[0]): row for row in rows.splitlines()}
        selected = {child.pid, os.getpid()}
        parent = os.getppid()
        while parent > 0 and parent not in selected:
            selected.add(parent)
            parent = int(processes[parent].split()[1])
        monkeypatch.setattr(module, 'command', lambda _: '\n'.join(processes[pid] for pid in selected))
        observed = module.darwin_process_environment(child.pid)
        assert all(observed[os.fsencode(k)] == os.fsencode(v) for k, v in env.items())
        assert b'executable_path' not in observed
        assert module.darwin_process_cwd(child.pid) == (worktree if identity == 'cwd' else tmp_path).resolve()
        assert runner.recovery_workers() == [child.pid]
    finally:
        child.terminate()
        child.wait(timeout=5)
    assert runner.recovery_workers() == []


@pytest.mark.skipif(sys.platform != 'darwin', reason='macOS process APIs')
def test_darwin_new_hidden_worker_in_its_own_session_still_blocks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = load('review-chain-runner')
    runner = module.Runner.__new__(module.Runner)
    runner.directory = tmp_path / 'checkpoint'
    runner.state = {'run_id': 'r' * 64, 'config': {'worktree': str(tmp_path / 'worktree')}}
    runner.recovery_run_started_at = time.time()
    child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'],
                             env={}, cwd=tmp_path, start_new_session=True)
    try:
        rows = module.command(['/bin/ps', '-axo', 'pid=,ppid=,uid=,stat='])
        processes = {int(row.split()[0]): row for row in rows.splitlines()}
        selected = {child.pid, os.getpid()}
        parent = os.getppid()
        while parent > 0 and parent not in selected:
            selected.add(parent)
            parent = int(processes[parent].split()[1])
        # The runner lock proves the runner exited, which reparents its workers.
        pid, _, rest = processes[child.pid].split(None, 2)
        processes[child.pid] = f'{pid} 1 {rest}'
        monkeypatch.setattr(module, 'command', lambda _: '\n'.join(processes[pid] for pid in selected))
        assert os.getsid(child.pid) == child.pid
        def hidden_environment(pid: int) -> dict[bytes, bytes]:
            raise OSError('environment unavailable')
        monkeypatch.setattr(module, 'darwin_process_environment', hidden_environment)
        with pytest.raises(module.Blocked, match=f'process evidence is unreadable for PID {child.pid}'):
            runner.recovery_workers()
    finally:
        child.terminate()
        child.wait(timeout=5)
    assert runner.recovery_workers() == []


def test_completed_abort_survives_a_later_commit(
    abort_harness: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = abort_harness
    runner = h.recovery_runner
    report = runner.diagnose_recovery()
    runner.abort_run(report['evidence_sha256'])
    h.recovery_ledger['end'] = {'outcome': 'aborted', 'head': HEAD}
    monkeypatch.setattr(runner, 'boundary', lambda: 'e' * 40)
    assert runner.abort_run(report['evidence_sha256'])['phase'] == 'aborted'
    # The marker must still name the head the receipt recorded.
    h.recovery_ledger['end'] = {'outcome': 'aborted', 'head': 'e' * 40}
    with pytest.raises(h.module.Blocked, match='authenticated terminal evidence'):
        runner.abort_run(report['evidence_sha256'])


@pytest.mark.parametrize('lost_response', [False, True])
@pytest.mark.parametrize('visible_summary', [False, True])
def test_abort_replays_interrupted_remote_write(
    abort_harness: Any, monkeypatch: pytest.MonkeyPatch, lost_response: bool,
    visible_summary: bool,
) -> None:
    h = abort_harness
    runner = h.recovery_runner
    rows: list[dict[str, Any]] = []
    original_command = h.module.command
    def command(argv: list[str], **kwargs: Any) -> str:
        # Ledger reads go through the helper's `local-gh -- api <endpoint>`.
        gh = argv[argv.index('--') + 1:] if 'local-gh' in argv else argv[1:]
        if gh[:1] == ['api'] and gh[1].endswith('/comments'):
            return json.dumps([rows])
        return str(original_command(argv, **kwargs))
    monkeypatch.setattr(h.module, 'command', command)
    monkeypatch.setattr(runner, 'comments', lambda path: h.module.Runner.comments(runner, path))
    report = runner.diagnose_recovery()
    helper = runner.helper
    calls = []
    def fail_after_post(name: str, *parts: str) -> dict[str, Any]:
        if parts[0] == 'finish-run':
            calls.append(parts)
            h.recovery_ledger['end'] = {'outcome': 'aborted', 'head': HEAD}
            if not rows:
                rows.append({'id': 101, 'user': {'login': runner.state['actor']},
                             'body': f"<!-- local-review-run-end:v1 id={runner.state['run_id']} outcome=aborted head={HEAD} -->"})
                if visible_summary:
                    rows[-1]['body'] += f"\n\nReview aborted at `{HEAD[:12]}`. This run does not establish convergence."
            if lost_response and len(calls) == 1:
                raise h.module.Blocked('response lost')
        return dict(helper(name, *parts))
    monkeypatch.setattr(runner, 'helper', fail_after_post)
    if lost_response:
        with pytest.raises(h.module.Blocked, match='response lost'):
            runner.abort_run(report['evidence_sha256'])
        assert h.module.read(h.directory / 'abort.json')['phase'] == 'prepared'
        # Another actor's marker is evidence, not our lost reply.
        rows[0]['user']['login'] = 'different-actor'
        h.recovery_ledger['end'] = None
        with pytest.raises(h.module.Blocked, match='evidence changed'):
            runner.abort_run(report['evidence_sha256'])
        rows[0]['user']['login'] = runner.state['actor']
        h.recovery_ledger['end'] = {'outcome': 'aborted', 'head': HEAD}
    runner.abort_run(report['evidence_sha256'])
    assert runner.diagnose_recovery()['evidence_sha256'] == report['evidence_sha256']
    runner.abort_run(report['evidence_sha256'])
    assert len(calls) == 1
    assert calls[0] == ('finish-run', '--repo', h.args.repo, '--pr', str(h.args.pr), '--head', HEAD,
                        '--run-id', runner.state['run_id'], '--outcome', 'aborted')
    assert h.module.read(h.directory / 'abort.json')['phase'] == 'aborted'
    # Later PR conversation must not strand a completed abort.
    rows.append({'id': 102, 'user': {'login': 'someone-else'}, 'body': 'What happened here?'})
    assert runner.diagnose_recovery()['evidence_sha256'] != report['evidence_sha256']
    assert runner.abort_run(report['evidence_sha256'])['phase'] == 'aborted'
    assert len(calls) == 1
    (h.directory / 'pass-1/worker.log').write_text('changed')
    with pytest.raises(h.module.Blocked, match='authenticated terminal evidence'):
        runner.abort_run(report['evidence_sha256'])


@pytest.mark.parametrize('terminal', [False, True])
@pytest.mark.parametrize('changed_files', [False, True])
def test_prepared_abort_after_evidence_drift(
    abort_harness: Any, monkeypatch: pytest.MonkeyPatch,
    terminal: bool, changed_files: bool,
) -> None:
    h = abort_harness
    runner = h.recovery_runner
    original = runner.diagnose_recovery()
    receipt = {'version': 1, 'phase': 'prepared',
               'evidence_sha256': original['evidence_sha256'], 'snapshot': original['snapshot']}
    h.module.save(h.directory / 'abort.json', receipt)
    if terminal:
        h.recovery_ledger['end'] = {'outcome': 'aborted', 'head': HEAD}
    monkeypatch.setattr(runner, 'boundary', lambda: 'e' * 40)
    if changed_files:
        (h.directory / 'pass-1/worker.log').write_text('changed')
    fresh = runner.diagnose_recovery()
    evidence = original['evidence_sha256'] if terminal else fresh['evidence_sha256']
    if changed_files:
        with pytest.raises(h.module.Blocked, match='conflicts'):
            runner.abort_run(evidence)
        assert h.module.read(h.directory / 'abort.json') == receipt
        return
    if not terminal:
        with pytest.raises(h.module.Blocked, match='evidence changed'):
            runner.abort_run(original['evidence_sha256'])
    result = runner.abort_run(evidence)
    assert result['phase'] == 'aborted'
    assert result['snapshot']['head'] == (HEAD if terminal else 'e' * 40)
    if not terminal:
        history = h.directory / '.abort-staging' / ('intent-' + original['evidence_sha256'] + '.json')
        assert h.module.read(history) == receipt
        h.recovery_ledger['end'] = {'outcome': 'aborted', 'head': 'e' * 40}
    assert runner.abort_run(evidence) == result


def test_prepared_abort_reauthorization_replays_interrupted_write(
    abort_harness: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = abort_harness
    runner = h.recovery_runner
    original = runner.diagnose_recovery()
    receipt = {'version': 1, 'phase': 'prepared',
               'evidence_sha256': original['evidence_sha256'], 'snapshot': original['snapshot']}
    h.module.save(h.directory / 'abort.json', receipt)
    monkeypatch.setattr(runner, 'boundary', lambda: 'e' * 40)
    fresh = runner.diagnose_recovery()
    save = h.module.save
    def interrupted(path: Path, value: Any, **kwargs: Any) -> None:
        if path == h.directory / 'abort.json':
            raise h.module.Blocked('interrupted receipt replacement')
        save(path, value, **kwargs)
    monkeypatch.setattr(h.module, 'save', interrupted)
    with pytest.raises(h.module.Blocked, match='interrupted receipt replacement'):
        runner.abort_run(fresh['evidence_sha256'])
    assert h.module.read(h.directory / 'abort.json') == receipt
    monkeypatch.setattr(h.module, 'save', save)
    assert runner.abort_run(fresh['evidence_sha256'])['phase'] == 'aborted'
    history = h.directory / '.abort-staging' / ('intent-' + original['evidence_sha256'] + '.json')
    assert h.module.read(history) == receipt


@pytest.mark.parametrize('case', ['wrong-digest', 'no-marker', 'malformed', 'history-conflict'])
def test_abort_receipt_refuses_unauthorized_completion(
    abort_harness: Any, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    h = abort_harness
    runner = h.recovery_runner
    original = runner.diagnose_recovery()
    evidence = original['evidence_sha256']
    receipt = {'version': 1, 'phase': 'aborted' if case == 'no-marker' else 'prepared',
               'evidence_sha256': evidence, 'snapshot': original['snapshot']}
    if case == 'malformed':
        receipt['evidence_sha256'] = 'f' * 64
    h.module.save(h.directory / 'abort.json', receipt)
    if case == 'wrong-digest':
        # The marker exists, so only the digest the receipt records may complete it.
        h.recovery_ledger['end'] = {'outcome': 'aborted', 'head': HEAD}
        evidence = 'f' * 64
    if case == 'history-conflict':
        staging = h.directory / '.abort-staging'
        staging.mkdir()
        (staging / f'intent-{evidence}.json').write_text('{"phase": "other"}')
        monkeypatch.setattr(runner, 'boundary', lambda: 'e' * 40)
        evidence = runner.diagnose_recovery()['evidence_sha256']
    posted: list[tuple[str, ...]] = []
    monkeypatch.setattr(runner, 'helper', lambda name, *parts: posted.append(parts))
    message = {'wrong-digest': 'different evidence digest', 'no-marker': 'authenticated terminal evidence',
               'malformed': 'malformed', 'history-conflict': 'intent history conflicts'}[case]
    with pytest.raises(h.module.Blocked, match=message):
        runner.abort_run(evidence)
    assert posted == []
    assert h.module.read(h.directory / 'abort.json') == receipt


@pytest.mark.parametrize('identity', ['run', 'cwd'])
@pytest.mark.skipif(sys.platform != 'linux', reason='Linux /proc probe')
def test_recovery_process_probe_finds_live_child(
    abort_harness: Any, monkeypatch: pytest.MonkeyPatch, identity: str
) -> None:
    h = abort_harness
    env = {k: v for k, v in os.environ.items() if not k.startswith(('AGENT_LOOP_', 'ACTIVELOOM_'))}
    if identity == 'run':
        env['ACTIVELOOM_RUN_ID'] = h.recovery_runner.state['run_id']
    cwd = Path(h.recovery_runner.state['config']['worktree']) if identity == 'cwd' else h.directory
    child = subprocess.Popen(
        [sys.executable, '-c', 'import time; print("ready", flush=True); time.sleep(60)'],
        env=env, cwd=cwd, stdout=subprocess.PIPE, text=True,
    )
    original_iterdir = Path.iterdir
    monkeypatch.setattr(Path, 'iterdir', lambda p: iter([Path('/proc') / str(child.pid)]) if p == Path('/proc') else original_iterdir(p))
    try:
        # Popen can return while exec is still installing /proc's environment.
        assert child.stdout is not None
        assert select.select([child.stdout], [], [], 5)[0], "child did not become ready"
        assert child.stdout.readline() == 'ready\n'
        # A reviewer process can predate the run; exec retains its start time.
        assert child.pid in h.module.Runner.recovery_workers(h.recovery_runner)
    finally:
        child.terminate()
        child.wait(timeout=5)
        if child.stdout is not None:
            child.stdout.close()


@pytest.mark.parametrize('denied', [False, True])
def test_abort_refuses_surviving_or_unreadable_group(
    abort_harness: Any, monkeypatch: pytest.MonkeyPatch, denied: bool
) -> None:
    h = abort_harness
    runner = h.recovery_runner
    runner.state['attempts'][0]['process_group'] = 123
    runner.persist()
    def probe(group: int, sig: int) -> None:
        assert (group, sig) == (123, 0)
        if denied:
            raise PermissionError()
    monkeypatch.setattr(h.module.os, 'killpg', probe)
    report = runner.diagnose_recovery()
    assert report['blockers']
    with pytest.raises(h.module.Blocked):
        runner.abort_run(report['evidence_sha256'])


def test_abort_conflicting_terminal_refuses_mutation(abort_harness: Any) -> None:
    h = abort_harness
    runner = h.recovery_runner
    report = runner.diagnose_recovery()
    h.recovery_ledger['end'] = {'outcome': 'converged', 'head': HEAD}
    with pytest.raises(h.module.Blocked, match='different outcome'):
        runner.abort_run(report['evidence_sha256'])
    assert not (h.directory / 'abort.json').exists()
    # An aborted marker with no receipt was not posted by this recovery.
    h.recovery_ledger['end'] = {'outcome': 'aborted', 'head': HEAD}
    with pytest.raises(h.module.Blocked, match='ended outside this recovery'):
        runner.abort_run(report['evidence_sha256'])
    assert not (h.directory / 'abort.json').exists()
    assert h.launches == ['codex']


def test_abort_preserves_later_standalone_passes_without_adoption(abort_harness: Any) -> None:
    h = abort_harness
    h.recovery_ledger['passes'] = [{'engine': 'codex', 'round': 1,
                                  'head': 'e' * 40, 'classification': 'material'}]
    runner = h.recovery_runner
    report = runner.diagnose_recovery()
    assert report['snapshot']['ledger']['passes']
    runner.abort_run(report['evidence_sha256'])
    assert runner.state['completed'] == []
    assert runner.state['pending']['phase'] == 'execution_failed'
    assert not (h.directory / 'pass-1/result.json').exists()


def test_abort_then_archive_preserves_full_directory(abort_harness: Any) -> None:
    h = abort_harness
    runner = h.recovery_runner
    report = runner.diagnose_recovery()
    runner.abort_run(report['evidence_sha256'])
    h.recovery_ledger['end'] = {'outcome': 'aborted', 'head': HEAD}
    runner.abort_run(report['evidence_sha256'])
    before = {str(p.relative_to(h.directory)): p.read_bytes()
              for p in h.directory.rglob('*') if p.is_file()}
    assert h.module.archive_terminal_checkpoint(h.directory, aborted=True)
    archive = h.directory.with_name(h.directory.name + '-run-' + runner.state['run_id'])
    assert all((archive / name).read_bytes() == value for name, value in before.items())
    assert list(h.directory.iterdir()) == []
    assert not h.module.archive_terminal_checkpoint(h.directory)


def test_abort_intent_blocks_ordinary_resume(
    abort_harness: Any, capsys: pytest.CaptureFixture[str],
) -> None:
    h = abort_harness
    runner = h.recovery_runner
    report = runner.diagnose_recovery()
    runner.abort_run(report['evidence_sha256'])
    h.args.resume = True
    with pytest.raises(h.module.Blocked, match='abort recovery exists.*--restart-aborted'):
        runner.run()
    # The refusal must not be followed by a resume command that cannot succeed.
    assert h.module.run_with_checkpoint(runner, h.directory) == 2
    assert '--resume' not in capsys.readouterr().err
    assert h.launches == ['codex']


def test_recovery_diagnosis_does_not_modify_artifacts(abort_harness: Any) -> None:
    h = abort_harness
    before = h.recovery_runner.recovery_files()
    one = h.recovery_runner.diagnose_recovery()
    two = h.recovery_runner.diagnose_recovery()
    assert one == two
    assert h.recovery_runner.recovery_files() == before


@pytest.mark.parametrize('conflict', [None, 'digest', 'run'])
def test_recovery_reads_authenticated_run_with_original_parser(
    abort_harness: Any, monkeypatch: pytest.MonkeyPatch, conflict: str | None,
    tmp_path: Path,
) -> None:
    h = abort_harness
    runner = h.recovery_runner
    controller = load('local-review-handoff')
    content = '<!-- local-review-plan:v1 mode=chain engines=codex,claude,codex,claude -->\n\nSynthetic authorization.'
    run_id = controller._run_digest(tier='deep', max_rounds=4, base=BASE,
                                    start_head=HEAD, supersedes=None, content=content)
    runner.state['run_id'] = run_id
    runner.persist()
    marker = (f'<!-- local-review-run:v1 id={run_id} tier=deep max-rounds=4 '
              f'base={BASE} start-head={HEAD} supersedes=none content-sha256={run_id} -->\n{content}')
    rows = [{'id': 1, 'body': marker, 'user': {'login': 'test-actor'},
             'created_at': '2026-01-01T00:00:00Z'}]
    if conflict == 'digest':
        rows[0]['body'] = marker.replace('Synthetic authorization.', 'Tampered authorization.')
    if conflict == 'run':
        # The checkpoint's run is not the latest authenticated run.
        runner.state['run_id'] = 'f' * 64
        runner.persist()
    remote = ControllerRemote(controller, monkeypatch, tmp_path / 'remote', actor='test-actor')
    remote.rows = rows
    remote.sync()
    original_command = h.module.command
    real_command = load('review-chain-runner').command
    monkeypatch.setattr(h.module, 'command', lambda argv: real_command(argv)
                        if argv[0] == 'node' else original_command(argv))
    original_helper = runner.helper
    monkeypatch.setattr(runner, 'helper', lambda name, *parts:
                        h.module.Runner.helper(runner, name, *parts)
                        if parts[0] == 'lifecycle-state' else original_helper(name, *parts))
    before = runner.recovery_files()
    pins = dict(runner.state['control_hashes'])
    if conflict == 'digest':
        # Preserve the original parser assertion, then require the earlier
        # lifecycle gate to reject the same tampered evidence too.
        with pytest.raises(RuntimeError, match='digest'):
            controller._run_records(rows)
        with pytest.raises(h.module.Blocked):
            h.module.Runner.recovery_ledger(runner, HEAD)
    elif conflict == 'run':
        with pytest.raises(h.module.Blocked, match='PR-wide lifecycle no longer authorizes this pinned run'):
            h.module.Runner.recovery_ledger(runner, HEAD)
    else:
        actual = h.module.Runner.recovery_ledger(runner, HEAD)
        assert actual['run_id'] == run_id
        assert actual['status'] == 'next'
        assert actual['started_at'] == '2026-01-01T00:00:00Z'
    assert runner.recovery_files() == before
    assert runner.state['control_hashes'] == pins


def test_restart_aborted_repeat_resumes_same_successor(
    abort_harness: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    h = abort_harness
    common = tmp_path / 'common'
    directory = common / 'activeloom-review/example-repo-1'
    directory.mkdir(parents=True)
    old = h.recovery_runner
    old.abort_run(old.diagnose_recovery()['evidence_sha256'])
    old_id = old.state['run_id']
    archive = directory.with_name(directory.name + '-run-' + old_id)
    shutil.copytree(h.directory, archive)
    h.controls.missing = False
    h.controls.exit_code = 0
    original_command = h.module.command
    monkeypatch.setattr(h.module, 'command', lambda argv: str(common)
                        if argv == ['git', 'rev-parse', '--git-common-dir'] else original_command(argv))
    starts: list[tuple[str, ...]] = []
    class Recording(h.runner):  # type: ignore[misc, name-defined]
        def helper(self, name: str, *parts: str) -> dict[str, Any]:
            if parts[0] == 'start-run':
                starts.append(parts)
            return dict(super().helper(name, *parts))
    monkeypatch.setattr(h.module, 'Runner', Recording)
    h.args.chain = "codex,gemini"
    arguments = ['--repo', h.args.repo, '--pr', '1', '--base', BASE, '--tier', 'deep',
                 '--trigger', '3', '--author', 'codex', '--chain', h.args.chain,
                 '--check', h.args.check[0], '--authorization-file', h.args.authorization_file,
                 '--restart', '--restart-aborted', old_id]
    assert h.module.main(arguments) == 0
    # The controller's single-successor guard needs the aborted parent.
    assert len(starts) == 1 and '--restart' in starts[0]
    assert starts[0][starts[0].index('--restart-from-run') + 1] == old_id
    first = h.module.read(directory / 'state.json')
    launches = list(h.launches)
    def refuse_launch(env: dict[str, str], *, active_run: bool) -> None:
        pytest.fail("reporting the terminal successor requires no launch permission")
    monkeypatch.setattr(h.module, "agy_gate", refuse_launch)
    assert h.module.main(arguments) == 0
    assert h.module.read(directory / 'state.json') == first
    assert h.launches == launches
    runner = h.runner(h.args, directory)
    resume = runner.recovery_command()
    assert '--restart-aborted ' + old_id in resume


@pytest.mark.parametrize('damage', ['missing-state', 'changed-log', 'changed-receipt', 'wrong-run', 'symlink', 'symlink-archive'])
@pytest.mark.parametrize('replay', [False, True])
def test_restart_refuses_damaged_aborted_archive(
    abort_harness: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, damage: str, replay: bool
) -> None:
    h = abort_harness
    old = h.recovery_runner
    old.abort_run(old.diagnose_recovery()['evidence_sha256'])
    common = tmp_path / 'common'
    directory = common / 'activeloom-review/example-repo-1'
    directory.mkdir(parents=True)
    old_id = old.state['run_id']
    archive = directory.with_name(directory.name + '-run-' + old_id)
    shutil.copytree(h.directory, archive)
    if damage == 'missing-state':
        (archive / 'state.json').unlink()
    elif damage == 'changed-log':
        (archive / 'pass-1/worker.log').write_text('altered')
    elif damage == 'changed-receipt':
        h.module.save(archive / 'abort.json', {'phase': 'aborted'})
    elif damage == 'wrong-run':
        receipt = h.module.read(archive / 'abort.json')
        receipt['snapshot']['run_id'] = 'f' * 64
        receipt['evidence_sha256'] = h.module.json_digest(receipt['snapshot'])
        h.module.save(archive / 'abort.json', receipt)
    elif damage == 'symlink':
        (archive / 'state.json').unlink()
        (archive / 'state.json').symlink_to(h.directory / 'state.json')
    else:
        archive.rename(archive.with_name('saved'))
        archive.symlink_to(archive.with_name('saved'), target_is_directory=True)
    if replay:
        h.module.save(directory / 'state.json', {'config': {'restart_aborted': old_id}})
    state_before = (directory / 'state.json').read_bytes() if replay else None
    before = list(h.launches)
    original_command = h.module.command
    monkeypatch.setattr(h.module, 'command', lambda argv: str(common)
                        if argv == ['git', 'rev-parse', '--git-common-dir'] else original_command(argv))
    monkeypatch.setattr(h.module, 'Runner', h.runner)
    arguments = ['--repo', h.args.repo, '--pr', '1', '--base', BASE, '--tier', 'deep',
                 '--trigger', '3', '--author', 'codex', '--chain', h.args.chain,
                 '--check', h.args.check[0], '--authorization-file', h.args.authorization_file,
                 '--restart', '--restart-aborted', old_id]
    assert h.module.main(arguments) == 2
    assert h.launches == before
    if replay:
        assert (directory / 'state.json').read_bytes() == state_before
    else:
        assert not (directory / 'state.json').exists()


@pytest.mark.parametrize("failure_stage", ["lifecycle", "controller"])
def test_recovery_cli_reports_blocked_instead_of_traceback(
    abort_harness: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    capsys: pytest.CaptureFixture[str], failure_stage: str,
) -> None:
    h = abort_harness
    runner = h.recovery_runner
    run_id = runner.state['run_id']
    original_command = h.module.command
    common = tmp_path / 'missing-common'
    monkeypatch.setattr(h.module, 'command', lambda argv: str(common)
                        if argv == ['git', 'rev-parse', '--git-common-dir'] else original_command(argv))
    # The equals form reaches recovery, and a PR without a checkpoint says so.
    assert h.module.main(['--repo', h.args.repo, '--pr', '1', f'--abort-run={run_id}',
                          '--evidence-sha256', 'a' * 64]) == 2
    assert 'no review checkpoint exists' in capsys.readouterr().err
    parser = load('local-review-handoff')
    content = '<!-- local-review-plan:v1 mode=chain engines=codex,claude,codex,claude -->\n\nSynthetic authorization.'
    identifier = parser._run_digest(tier='deep', max_rounds=4, base=BASE,
                                    start_head=HEAD, supersedes=None, content=content)
    runner.state['run_id'] = identifier
    runner.persist()
    remote = ControllerRemote(parser, monkeypatch, tmp_path / 'remote', actor='test-actor')
    remote.rows = [{'id': 1, 'body': f'<!-- local-review-run:v1 id={identifier} tier=deep max-rounds=4 base={BASE} start-head={HEAD} supersedes=none content-sha256={identifier} -->\n{content}'}]
    remote.sync()
    real_command = load('review-chain-runner').command
    current_command = h.module.command
    monkeypatch.setattr(h.module, 'command', lambda argv: real_command(argv)
                        if argv[0] == 'node' else current_command(argv))
    original_helper = runner.helper
    def lifecycle_helper(name: str, *parts: str) -> dict[str, Any]:
        if parts[0] != 'lifecycle-state':
            result: dict[str, Any] = original_helper(name, *parts)
            return result
        if failure_stage == 'lifecycle':
            raise RuntimeError('GitHub operation failed: secret detail')
        result = h.module.Runner.helper(runner, name, *parts)
        return result
    monkeypatch.setattr(runner, 'helper', lifecycle_helper)
    controller = runner.control / 'local-review-handoff.py'
    def gh_failure(repo: str, pr: int) -> None:
        raise RuntimeError('GitHub operation failed: secret detail')
    def load_failing(source: Any, *args: Any) -> Any:
        return compile('_issue_comments = failing', str(controller), 'exec')
    monkeypatch.setattr(h.module, 'compile', load_failing, raising=False)
    module_type = h.module.ModuleType
    def seeded(name: str) -> Any:
        module = module_type(name)
        module.failing = gh_failure
        return module
    monkeypatch.setattr(h.module, 'ModuleType', seeded)
    before = runner.recovery_files()
    pins = dict(runner.state['control_hashes'])
    with pytest.raises(h.module.Blocked, match='GitHub operation failed$') as error:
        h.module.Runner.recovery_ledger(runner, HEAD)
    assert 'secret detail' not in str(error.value)
    assert runner.recovery_files() == before
    assert runner.state['control_hashes'] == pins


def test_recovery_cli_binds_abort_to_the_diagnosed_run(
    abort_harness: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    h = abort_harness
    run_id = h.recovery_runner.state['run_id']
    common = h.directory.parent / 'common'
    directory = common / 'activeloom-review/example-repo-1'
    directory.parent.mkdir(parents=True)
    h.directory.rename(directory)
    for lock in (directory.parent / (directory.name + '.lock'), directory / 'runner.lock'):
        lock.touch()
    original_command = h.module.command
    monkeypatch.setattr(h.module, 'command', lambda argv: str(common)
                        if argv == ['git', 'rev-parse', '--git-common-dir'] else original_command(argv))
    posted: list[tuple[str, ...]] = []
    workers: list[int] = []
    class Recording(h.runner):  # type: ignore[misc, name-defined]
        def helper(self, name: str, *parts: str) -> dict[str, Any]:
            posted.append(parts)
            return dict(super().helper(name, *parts))
        def recovery_ledger(self, head: str) -> dict[str, Any]:
            return dict(h.recovery_ledger)
        def recovery_workers(self) -> list[int]:
            return workers
    monkeypatch.setattr(h.module, 'Runner', Recording)
    scope = ['--repo', h.args.repo, '--pr', str(h.args.pr)]
    assert h.module.main([*scope, '--diagnose']) == 0
    report = json.loads(capsys.readouterr().out)
    assert report['run_id'] == run_id and report['blockers'] == []
    other = 'f' * 64 if run_id != 'f' * 64 else 'e' * 64
    assert h.module.main([*scope, '--abort-run', other,
                          '--evidence-sha256', report['evidence_sha256']]) == 2
    assert 'names a different run' in capsys.readouterr().err
    assert posted == [] and not (directory / 'abort.json').exists()
    # Recovery does not run while another runner holds the PR.
    with (directory / 'runner.lock').open() as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        assert h.module.main([*scope, '--abort-run', run_id,
                              '--evidence-sha256', report['evidence_sha256']]) == 2
    assert 'another runner owns this PR' in capsys.readouterr().err
    assert posted == [] and not (directory / 'abort.json').exists()
    # A listed blocker is a report with exit 2, not a clean diagnosis.
    workers.append(4242)
    assert h.module.main([*scope, '--diagnose']) == 2
    blocked = json.loads(capsys.readouterr().out)
    assert blocked['workers'] == [4242] and blocked['blockers']


@pytest.mark.parametrize('changed', [False, True])
def test_restart_archives_a_completed_abort_and_starts_one_successor(
    abort_harness: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    changed: bool,
) -> None:
    h = abort_harness
    runner = h.recovery_runner
    runner.abort_run(runner.diagnose_recovery()['evidence_sha256'])
    h.recovery_ledger['end'] = {'outcome': 'aborted', 'head': HEAD}
    old_id = runner.state['run_id']
    common = h.directory.parent / 'common'
    directory = common / 'activeloom-review/example-repo-1'
    directory.parent.mkdir(parents=True)
    h.directory.rename(directory)
    before = {str(p.relative_to(directory)): p.read_bytes()
              for p in directory.rglob('*') if p.is_file()}
    h.controls.missing = False
    h.controls.exit_code = 0
    original_command = h.module.command
    monkeypatch.setattr(h.module, 'command', lambda argv: str(common)
                        if argv == ['git', 'rev-parse', '--git-common-dir'] else original_command(argv))
    posted: list[tuple[str, ...]] = []
    class Recording(h.runner):  # type: ignore[misc, name-defined]
        def helper(self, name: str, *parts: str) -> dict[str, Any]:
            posted.append(parts)
            return dict(super().helper(name, *parts))
        def recovery_ledger(self, head: str) -> dict[str, Any]:
            return dict(h.recovery_ledger)
        def recovery_workers(self) -> list[int]:
            return []
    monkeypatch.setattr(h.module, 'Runner', Recording)
    arguments = ['--repo', h.args.repo, '--pr', str(h.args.pr), '--base', BASE, '--tier', 'deep',
                 '--trigger', '3', '--author', 'codex', '--chain', h.args.chain,
                 '--check', h.args.check[0], '--authorization-file', h.args.authorization_file,
                 '--restart', '--restart-aborted', old_id]
    archive = directory.with_name(directory.name + '-run-' + old_id)
    if changed:
        (directory / 'pass-1/worker.log').write_text('changed')
        assert h.module.main(arguments) == 2
        assert 'authenticated terminal evidence' in capsys.readouterr().err
        assert not archive.exists() and (directory / 'abort.json').exists()
        assert posted == []
        return
    # An aborted checkpoint is archived only for a restart that names its run.
    other = 'f' * 64 if old_id != 'f' * 64 else 'e' * 64
    for unnamed in (arguments[:-2], [*arguments[:-1], other]):
        assert h.module.main(unnamed) == 2
        assert 'requires --restart-aborted' in capsys.readouterr().err
        assert not archive.exists() and posted == []
    assert h.module.main(arguments) == 0
    assert 'NEW review budget' in capsys.readouterr().err
    # The lock taken for this restart is the only file the archive gains.
    assert {str(p.relative_to(archive)): p.read_bytes() for p in archive.rglob('*')
            if p.is_file() and p.name != 'runner.lock'} == before
    # Restart verifies the completed abort; it never ends the run a second time.
    assert not any(parts[0] == 'finish-run' and 'aborted' in parts for parts in posted)
    starts = [parts for parts in posted if parts[0] == 'start-run']
    assert len(starts) == 1
    assert starts[0][starts[0].index('--restart-from-run') + 1] == old_id
    assert h.module.read(directory / 'state.json')['config']['restart_aborted'] == old_id


def test_restart_refuses_an_abort_that_is_only_prepared(
    abort_harness: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    h = abort_harness
    runner = h.recovery_runner
    report = runner.diagnose_recovery()
    h.module.save(h.directory / 'abort.json', {
        'version': 1, 'phase': 'prepared', 'evidence_sha256': report['evidence_sha256'],
        'snapshot': report['snapshot']})
    common = h.directory.parent / 'common'
    directory = common / 'activeloom-review/example-repo-1'
    directory.parent.mkdir(parents=True)
    h.directory.rename(directory)
    original_command = h.module.command
    monkeypatch.setattr(h.module, 'command', lambda argv: str(common)
                        if argv == ['git', 'rev-parse', '--git-common-dir'] else original_command(argv))
    posted: list[tuple[str, ...]] = []
    class Recording(h.runner):  # type: ignore[misc, name-defined]
        def helper(self, name: str, *parts: str) -> dict[str, Any]:
            posted.append(parts)
            return dict(super().helper(name, *parts))
    monkeypatch.setattr(h.module, 'Runner', Recording)
    arguments = ['--repo', h.args.repo, '--pr', str(h.args.pr), '--base', BASE, '--tier', 'deep',
                 '--trigger', '3', '--author', 'codex', '--chain', h.args.chain,
                 '--check', h.args.check[0], '--authorization-file', h.args.authorization_file,
                 '--restart', '--restart-aborted', runner.state['run_id']]
    assert h.module.main(arguments) == 2
    assert 'abort is not complete' in capsys.readouterr().err
    assert not any(parts[0] == 'finish-run' for parts in posted)
    assert h.module.read(directory / 'abort.json')['phase'] == 'prepared'
    assert (directory / 'state.json').exists()


def test_store_delivery_failure_retains_local_recovery_without_failing_review(
    telemetry_harness: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = telemetry_harness.harness
    original = h.runner.helper
    recovery = {"idempotencyKey": "synthetic-pass-key", "version": 1}

    def helper(self: Any, name: str, *parts: str) -> dict[str, Any]:
        if parts and parts[0] == "emit-telemetry":
            return {"emitted": False, "error": "store unavailable", "recoveryRecord": recovery}
        return dict(original(self, name, *parts))

    monkeypatch.setattr(h.runner, "helper", helper)
    assert h.runner(h.args, h.directory).run() == "converged"
    saved = list(h.directory.rglob("metrics-recovery.json"))
    assert saved
    assert all(h.module.read(path) == recovery for path in saved)


def test_control_copy_pins_the_rendered_metrics_destination(
    harness: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = harness.runner(harness.args, harness.directory)
    runner.initialize()
    assert "review-telemetry.json" not in runner.state["control_hashes"]
    assert not (harness.directory / "control" / "review-telemetry.json").exists()

    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for name in harness.module.CONTROL_FILES:
        shutil.copyfile(SCRIPTS / name, scripts / name)
    rendered = '{"LOOM_REVIEW_TELEMETRY_STORE": "issue"}\n'
    (scripts / "review-telemetry.json").write_text(rendered)
    monkeypatch.setattr(
        harness.module, "__file__", str(scripts / "review-chain-runner.py")
    )
    directory = tmp_path / "configured"
    directory.mkdir()
    runner = harness.runner(harness.args, directory)
    runner.initialize()
    pinned = directory / "control" / "review-telemetry.json"
    assert pinned.read_text() == rendered
    assert runner.state["control_hashes"]["review-telemetry.json"] == (
        harness.module.digest(pinned)
    )
    pinned.write_text('{"LOOM_REVIEW_TELEMETRY_STORE": "pr"}\n')
    with pytest.raises(harness.module.Blocked, match="pinned controller"):
        runner.verify_control()


def test_recovered_pass_consumes_budget_without_convergence(harness: Any) -> None:
    spec = importlib.util.spec_from_file_location("recovery_controller", SCRIPTS / "local-review-handoff.py")
    assert spec and spec.loader
    controller = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(controller)
    run = dict(comment_id=1, run_id="d" * 64, base=BASE, sequence=["codex", "claude"], max_rounds=2, plan_mode="cycle")
    rows: list[dict[str, Any]] = [{"id": 2, "body": f"<!-- local-review-pass:v3 engine=codex round=1 base={BASE} head={HEAD} result-sha256={'e' * 64} -->\nClean."}]
    body = controller._recovery_body(run["run_id"], "claude", 1, BASE, HEAD, HEAD, "f" * 64, "Failed pass consumed; review again.")
    rows.append({"id": 3, "body": body})
    decision = controller._sequence_decision(rows, run, HEAD)
    assert (decision["status"], decision["engine"], decision["round"]) == ("next", "codex", 2)
    assert decision["passes"][-1]["classification"] == "blocked"
    rows.append({"id": 4, "body": f"<!-- local-review-pass:v3 engine=codex round=2 base={BASE} head={HEAD} result-sha256={'a' * 64} -->\nClean again."})
    assert controller._sequence_decision(rows, run, HEAD)["status"] == "next"
    rows.append({"id": 5, "body": f"<!-- local-review-pass:v3 engine=claude round=2 base={BASE} head={HEAD} result-sha256={'b' * 64} -->\nFresh review."})
    assert controller._sequence_decision(rows, run, HEAD)["status"] == "converged"
    rows[1]["body"] += "tampered"
    with pytest.raises(controller.HandoffError, match="recovery"):
        controller._sequence_decision(rows, run, HEAD)


@pytest.mark.parametrize("interrupted", [False, True])
def test_runner_recovers_inherited_slip_then_requires_fresh_reviews(
    harness: Any, monkeypatch: pytest.MonkeyPatch, interrupted: bool,
) -> None:
    h = harness
    original = h.runner.helper
    original_managed = h.module.managed
    recovered = False
    commands: list[tuple[str, dict[str, str]]] = []
    spec = importlib.util.spec_from_file_location("blocked_controller", SCRIPTS / "local-review-handoff.py")
    assert spec and spec.loader
    controller = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(controller)

    def managed(argv: list[str], log: Path, env: dict[str, str], *args: Any, **kwargs: Any) -> None:
        if env.get("AGENT_LOOP_REVIEW_ENGINE") == "claude" and not recovered:
            h.controls.outcome = "blocked"
        else:
            h.controls.outcome = "clean"
        original_managed(argv, log, env, *args, **kwargs)

    def helper(self: Any, name: str, *parts: str) -> dict[str, Any]:
        nonlocal recovered, interrupted
        options = dict(zip(parts[1::2], parts[2::2], strict=True))
        if parts[0] == "check-blocked-round":
            commands.append((parts[0], options))
            return dict(recoverable=True, slips=["synthetic inherited ordering slip"])
        if parts[0] == "recover-pass":
            commands.append((parts[0], options))
            body = controller._recovery_body(
                self.state["run_id"], options["--engine"], int(options["--round"]),
                BASE, HEAD, HEAD, "e" * 64, "A failed pass, not an attestation.\n",
            )
            if not any(e["body"] == body for e in h.events):
                h.events.append(dict(id=len(h.events) + 2, body=body))
            recovered = True
            if interrupted:
                interrupted = False
                raise h.module.Blocked("interrupted after posting recovery")
            return dict(verified=True)
        return dict(original(self, name, *parts))

    monkeypatch.setattr(h.module, "managed", managed)
    monkeypatch.setattr(h.runner, "helper", helper)
    runner = h.runner(h.args, h.directory)
    if interrupted:
        with pytest.raises(h.module.Blocked, match="after posting recovery"):
            runner.run()
        h.args.resume = True
        runner = h.runner(h.args, h.directory)
    assert runner.run() == "converged"
    assert h.launches == ["codex", "claude", "codex", "claude"]
    assert [p["classification"] for p in runner.state["completed"]] == ["clean", "blocked", "clean", "clean"]
    assert h.module.read(h.directory / "pass-2/result.json")["status"] == "blocked"
    assert (h.directory / "pass-2/blocked-recovery.json").is_file()
    assert commands[0][1]["--before"] == BASE
    assert commands[1][1]["--before"] == HEAD
    assert len([e for e in h.events if "local-review-recovery:" in e["body"]]) == 1


def test_v2_migration_preserves_attempts_and_pins(harness: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    h = harness
    h.controls.outcome = "blocked"
    with pytest.raises(h.module.Blocked):
        h.runner(h.args, h.directory).run()
    prior = h.module.read(h.directory / "state.json")
    original = h.module.command

    def command(argv: list[str]) -> str:
        if argv[:1] == ["git"] and "-C" in argv:
            if "--show-toplevel" in argv:
                return str(ROOT)
            return "" if "status" in argv else HEAD
        return str(original(argv))

    monkeypatch.setattr(h.module, "command", command)
    h.args.resume = True
    h.args.migrate_controller = HEAD
    runner = h.runner(h.args, h.directory)
    runner.initialize()
    assert h.module.read(h.directory / f"state-v2-{HEAD}.json") == prior
    for key in ("attempts", "pending", "completed", "run_id", "review_settings", "installation_revision"):
        assert runner.state.get(key) == prior.get(key)


@pytest.mark.parametrize("mutation", [None, "result", "worker-exit", "external-head"])
def test_migration_verifies_unfinalized_changed_candidate(
    harness: Any, monkeypatch: pytest.MonkeyPatch, mutation: str | None,
) -> None:
    h = harness
    h.controls.fail_check = True
    wrapped = h.module.managed

    def managed(argv: list[str], log: Path, env: dict[str, str], *args: Any, **kwargs: Any) -> None:
        wrapped(argv, log, env, *args, **kwargs)
        if "AGENT_LOOP_REVIEW_RESULT_FILE" in env:
            path = Path(env["AGENT_LOOP_REVIEW_RESULT_FILE"])
            result = h.module.read(path)
            h.controls.head = "c" * 40
            result.update(status="changed", afterSha=h.controls.head,
                          classification="material", findingFingerprints=["original-finding"])
            h.module.save(path, result)

    monkeypatch.setattr(h.module, "managed", managed)
    with pytest.raises(h.module.Blocked, match="gate failure"):
        h.runner(h.args, h.directory).run()
    prior = h.module.read(h.directory / "state.json")
    if mutation == "result":
        (h.directory / "pass-1/result.json").write_text("{}")
    elif mutation == "worker-exit":
        prior["attempts"][-1]["exit_status"] = None
        h.module.save(h.directory / "state.json", prior)
    elif mutation == "external-head":
        h.controls.head = "e" * 40
    original = h.module.command

    def command(argv: list[str]) -> str:
        if argv[:1] == ["git"] and "-C" in argv:
            if "--show-toplevel" in argv:
                return str(ROOT)
            return "" if "status" in argv else HEAD
        return str(original(argv))

    monkeypatch.setattr(h.module, "command", command)
    h.args.resume = True
    h.args.migrate_controller = HEAD
    runner = h.runner(h.args, h.directory)
    if mutation:
        with pytest.raises((h.module.Blocked, subprocess.CalledProcessError)):
            runner.initialize()
        assert not (h.directory / f"state-v2-{HEAD}.json").exists()
    else:
        runner.initialize()
        assert h.module.read(h.directory / f"state-v2-{HEAD}.json") == prior
        for key in ("head", "attempts", "pending", "completed", "run_id", "review_settings"):
            assert runner.state.get(key) == prior.get(key)


@pytest.mark.parametrize("tamper", [None, "gates", "head", "result", "manifest_sha256", "environment_sha256"])
def test_resume_preserves_receipt_across_gate_order_change(
    harness: Any, monkeypatch: pytest.MonkeyPatch, tamper: str | None
) -> None:
    h = harness
    contract = validation_contract(h.module)
    contract["contract"]["gates"]["backend"]["environment"] = {}
    contract["contract"]["gates"]["aaa_baseline"] = {
        "paths": [],
        "always": True,
        "commands": [[sys.executable, "-c", "pass"]],
        "environment": {"BASELINE": "1"},
    }
    h.args.check = None
    monkeypatch.setattr(h.runner, "validation_contract", lambda self, base: contract)
    monkeypatch.setattr(
        h.runner, "changed_paths", lambda self, base, head: ["apps/backend/api.py"]
    )
    original_helper = h.runner.helper

    def interrupted_helper(self: Any, name: str, *parts: str) -> dict[str, Any]:
        if name == "ledger" and parts[0] == "attest":
            raise h.module.Blocked("interrupted before attestation")
        return dict(original_helper(self, name, *parts))

    monkeypatch.setattr(h.runner, "helper", interrupted_helper)
    with pytest.raises(h.module.Blocked, match="interrupted before attestation"):
        h.runner(h.args, h.directory).run()
    receipt = h.directory / "pass-1" / "validated.json"
    saved = h.module.read(receipt)
    assert saved["gates"] == ["aaa_baseline", "backend"]
    # A receipt written before selection was sorted keeps declaration order.
    saved["gates"] = ["backend", "aaa_baseline"]
    saved["environment_sha256"] = h.module.json_digest(
        [
            {**contract["base_environment"], **contract["contract"]["gates"][name]["environment"]}
            for name in saved["gates"]
        ]
    )
    if tamper:
        saved[tamper] = (
            ["aaa_baseline", "backend", "backend"] if tamper == "gates" else "changed"
        )
    h.module.save(receipt, saved)
    monkeypatch.setattr(h.runner, "helper", original_helper)
    original_receipt = receipt.read_bytes()
    h.args.resume = True
    resumed = h.runner(h.args, h.directory)
    if tamper:
        with pytest.raises(h.module.Blocked, match="saved validation"):
            resumed.run()
    else:
        assert resumed.run() == "converged"
        assert len(h.launches) == 4
    assert receipt.read_bytes() == original_receipt


def test_citation_keeps_original_gate_order_receipt(harness: Any) -> None:
    h = harness
    runner = h.runner(h.args, h.directory)
    folder = h.directory / "pass-1"
    folder.mkdir(parents=True)
    saved = {"head": HEAD, "result": "original", "gates": ["z", "a"], "environment_sha256": "env"}
    receipt = folder / "validated.json"
    h.module.save(receipt, saved)
    original = receipt.read_bytes()
    citation = runner.gate_citation("pass-1", HEAD)
    expected = {**saved, "result": "next-pass", "gates": ["a", "z"]}
    assert runner.verify_gate_citation(citation, expected) == "pass-1"
    assert receipt.read_bytes() == original
    with pytest.raises(h.module.Blocked, match="does not cover"):
        runner.verify_gate_citation(citation, {**expected, "environment_sha256": "changed"})


def test_thread_snapshot_carries_comment_creation_times(
    harness: Any, tmp_path: Path
) -> None:
    """attest reads this snapshot; run scoping needs each comment's createdAt."""
    runner = harness.runner(harness.args, harness.directory)
    queries: list[str] = []

    def fake_gh(args: list[str]) -> str:
        queries.extend(a for a in args if a.startswith("query="))
        empty = {"nodes": [], "pageInfo": {"hasNextPage": False, "endCursor": None}}
        page = {"data": {"repository": {"pullRequest": {"reviewThreads": empty}}}}
        return json.dumps([page])

    runner.ledger_gh = fake_gh
    snapshot = tmp_path / "threads.json"
    assert harness.module.Runner.threads(runner, snapshot) == []
    assert len(queries) == 1
    assert re.search(r"comments\([^)]*\)\{nodes\{[^}]*\bcreatedAt\b", queries[0])



# The agy policy gate (policy turned on in a temporary helper copy).


class AgyRunner:
    """Drive main() through the harness with an active-policy profile helper."""

    def __init__(self, harness: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.h, self.monkeypatch = harness, monkeypatch
        module = harness.module
        self.common = tmp_path / "git"
        self.directory = self.common / "activeloom-review" / "example-repo-1"
        original_command = module.command

        def command(argv: list[str]) -> str:
            if argv == ["git", "rev-parse", "--git-common-dir"]:
                return str(self.common)
            return str(original_command(argv))

        monkeypatch.setattr(module, "command", command)
        monkeypatch.setattr(module, "Runner", harness.runner)
        self.helper = write_active_helper(tmp_path / "active")
        monkeypatch.setattr(module, "AGY_PROFILE_HELPER", self.helper)
        self.home = tmp_path / "home"
        self.home.mkdir()
        monkeypatch.setenv("HOME", str(self.home))
        for name in ("AGY_ADC_AUTH", "GEMINI_API_KEY", "XDG_CONFIG_HOME"):
            monkeypatch.delenv(name, raising=False)
        # Launchers never see ACTIVELOOM_*, so the runner reads the default path.
        self.profile = self.home / ".config/activeloom/review-profile.json"
        self.profile.parent.mkdir(parents=True)
        defaults = json.loads((SCRIPTS / "review-profile.defaults.json").read_text())
        self.document = {
            "schema_version": 6,
            "defaults_version": defaults["defaults_version"],
            "confirmed_at": "2026-01-01T00:00:00Z",
            "engines": defaults["engines"],
            "order": defaults["order"],
        }

    def store(self, agy: dict[str, Any] | None) -> None:
        self.profile.write_text(json.dumps(with_policy(self.document, agy)))

    def setup(self, setup: Setup) -> None:
        env: dict[str, str] = {}
        setup(self.home, env)
        for name, value in env.items():
            self.monkeypatch.setenv(name, value)

    def arguments(self, chain: str = "claude,gemini", *extra: str) -> list[str]:
        self.h.args.chain = chain  # The fake ledger plans from the harness's arguments.
        return [
            "--repo", "example/repo", "--pr", "1", "--base", BASE,
            "--tier", "deep", "--trigger", "3", "--author", "codex",
            "--chain", chain, "--check", self.h.args.check[0],
            "--authorization-file", self.h.args.authorization_file, *extra,
        ]


@pytest.fixture
def agy_runner(harness: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AgyRunner:
    return AgyRunner(harness, tmp_path, monkeypatch)


@pytest.mark.parametrize(("case", "agy", "setup", "notice_version"), BLOCKED_CASES, ids=BLOCKED_IDS)
def test_policy_blocks_a_gemini_run_before_any_state(
    agy_runner: AgyRunner,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    agy: dict[str, Any] | None,
    setup: Setup,
    notice_version: int,
) -> None:
    r = agy_runner
    if notice_version != 1:
        r.helper = write_active_helper(tmp_path / "newer", notice_version=notice_version)
        monkeypatch.setattr(r.h.module, "AGY_PROFILE_HELPER", r.helper)
    r.store(agy)
    r.setup(setup)

    with pytest.raises(r.h.module.Blocked, match="agy launch blocked:") as blocked:
        r.h.module.main(r.arguments())

    assert "Nothing was started." in str(blocked.value)
    assert FAKE_API_KEY not in str(blocked.value)
    assert not r.common.exists(), case
    assert r.h.launches == []


@pytest.mark.parametrize("plan", ["antigravity,claude", "gemini"])
def test_policy_gate_recognizes_every_gemini_spelling(agy_runner: AgyRunner, plan: str) -> None:
    agy_runner.store({"plan": "adc", "orchestration": "manual"})
    with pytest.raises(agy_runner.h.module.Blocked, match="hreview"):
        agy_runner.h.module.main(agy_runner.arguments(plan))
    assert not agy_runner.common.exists()


def test_policy_does_not_gate_a_run_without_gemini(agy_runner: AgyRunner) -> None:
    agy_runner.store({"plan": "adc", "orchestration": "manual"})
    assert agy_runner.h.module.main(agy_runner.arguments("codex,claude")) == 0
    assert agy_runner.h.launches == ["codex", "claude"]


def test_policy_allows_a_gemini_run_on_a_matching_route(agy_runner: AgyRunner) -> None:
    agy_runner.store(ALLOWED_POLICY)
    agy_runner.setup(allow)
    assert agy_runner.h.module.main(agy_runner.arguments()) == 0
    assert agy_runner.h.launches == ["claude", "gemini"]


def test_policy_off_keeps_a_gemini_run_unchanged(
    agy_runner: AgyRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(agy_runner.h.module, "AGY_PROFILE_HELPER", SCRIPTS / "review-profile.py")
    agy_runner.store(None)
    assert agy_runner.h.module.main(agy_runner.arguments()) == 0
    assert agy_runner.h.launches == ["claude", "gemini"]


def test_policy_gate_blocks_without_its_helper(
    agy_runner: AgyRunner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    agy_runner.store(ALLOWED_POLICY)
    agy_runner.setup(allow)
    monkeypatch.setattr(agy_runner.h.module, "AGY_PROFILE_HELPER", tmp_path / "absent.py")
    with pytest.raises(agy_runner.h.module.Blocked, match="helper is missing"):
        agy_runner.h.module.main(agy_runner.arguments())
    assert not agy_runner.common.exists()


def test_policy_change_mid_run_keeps_the_owed_gemini_pass(
    agy_runner: AgyRunner, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    r = agy_runner
    module = r.h.module
    r.store(ALLOWED_POLICY)
    r.setup(allow)
    pinned_managed = module.managed

    def managed(argv: list[str], log: Path, env: dict[str, str], *args: Any, **kwargs: Any) -> None:
        pinned_managed(argv, log, env, *args, **kwargs)
        if env.get("AGENT_LOOP_REVIEW_ENGINE") == "claude":
            r.store({"plan": "adc", "orchestration": "manual"})

    monkeypatch.setattr(module, "managed", managed)
    assert module.main(r.arguments()) == 2
    message = capsys.readouterr().err
    assert "agy launch blocked:" in message
    assert "the same pinned Gemini pass" in message
    state = module.read(r.directory / "state.json")
    assert r.h.launches == ["claude"]
    assert [a["engine"] for a in state["attempts"]] == ["claude"]
    assert state["pending"]["engine"] == "gemini"
    assert state["pending"]["phase"] == "prepared"
    roster = (r.directory / "roster.txt").read_bytes()
    checkpoint = (r.directory / "state.json").read_bytes()

    # A resumed run is checked before its lock, and its checkpoint stays as it was.
    with pytest.raises(module.Blocked, match="This run keeps its roster and state"):
        module.main(r.arguments("claude,gemini", "--resume"))
    assert (r.directory / "state.json").read_bytes() == checkpoint
    assert (r.directory / "roster.txt").read_bytes() == roster

    # The pinned settings never stood in for permission; with it back, the same pass runs.
    r.store(ALLOWED_POLICY)
    assert module.main(r.arguments("claude,gemini", "--resume")) == 0
    assert r.h.launches == ["claude", "gemini"]
    assert module.read(r.directory / "state.json")["run_id"] == state["run_id"]


def test_policy_unanswered_mid_run_waits_for_setup(
    agy_runner: AgyRunner, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    r = agy_runner
    r.store(ALLOWED_POLICY)
    r.setup(allow)
    pinned_managed = r.h.module.managed

    def managed(argv: list[str], log: Path, env: dict[str, str], *args: Any, **kwargs: Any) -> None:
        pinned_managed(argv, log, env, *args, **kwargs)
        r.store(None)

    monkeypatch.setattr(r.h.module, "managed", managed)
    assert r.h.module.main(r.arguments()) == 2
    message = capsys.readouterr().err
    assert "complete setup, then resume with the same command" in message
    assert r.h.launches == ["claude"]


def test_policy_does_not_gate_reporting_a_finished_run(agy_runner: AgyRunner) -> None:
    r = agy_runner
    r.store(ALLOWED_POLICY)
    r.setup(allow)
    assert r.h.module.main(r.arguments()) == 0
    r.store({"plan": "adc", "orchestration": "manual"})
    # Reporting a terminal result starts nothing; a restart is a new run and is gated.
    assert r.h.module.main(r.arguments("claude,gemini", "--resume")) == 0
    with pytest.raises(r.h.module.Blocked, match="Nothing was started."):
        r.h.module.main(r.arguments("claude,gemini", "--restart"))
    assert r.h.launches == ["claude", "gemini"]


def test_legacy_preflight_hashes_still_name_the_v1_pair() -> None:
    """Only the inspected v1 pair is reconcilable; launcher changes never re-pin it."""
    module = load("review-chain-runner")
    assert module.LEGACY_PREFLIGHT_HASHES == {
        "review-chain-runner.py": "708b421366df3d04e59dabccbf1e6a9e8358b8f5b7c281f72e39b1d834d370cf",
        "run-agy-review.sh": "114657daa10c196915d351c7ebc4e8df767bf4fa92b3edbe0a577b095667cd5a",
    }
    for name, legacy in module.LEGACY_PREFLIGHT_HASHES.items():
        assert module.digest(SCRIPTS / name) != legacy
