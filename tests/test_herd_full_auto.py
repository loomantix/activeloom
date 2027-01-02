"""Full-auto restarts and scope splits in horch, hreview and hloop (#580).

Offline: the split record helper in herd-config.py and the rendered skill contracts.
Policy authentication and the GitHub inventory are stubbed; sudo is never invoked.
"""

from __future__ import annotations

import importlib.util
import fcntl
import json
import os
import re
import shutil
import stat
import subprocess
import threading
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any, Callable

import pytest

ROOT = Path(__file__).resolve().parents[1]
REPO, PR, HEAD = "acme/widgets", 42, "a" * 40
RUN, DIGEST = "c" * 64, "d" * 64
BASE = "main"
ROOTS = (".claude", ".codex", ".agents")
pytestmark = pytest.mark.usefixtures("offline_github")


def load() -> ModuleType:
    path = ROOT / "prompts/skills/hreview/scripts/herd-config.py"
    spec = importlib.util.spec_from_file_location("herd_config_full_auto", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


herd = load()
REAL_LIVE_PR_SCOPE = herd._live_pr_scope
REAL_VERIFY_REPLACEMENT = getattr(herd, "_verify_replacement_pr", None)
REAL_UNRECORDED_LINEAGE = getattr(herd, "_refuse_unrecorded_lineage", None)


def report_unsafe_mode(monkeypatch: pytest.MonkeyPatch, path: Path | str) -> None:
    """Make the helper's lstat/fstat of one private file report a group-writable mode.

    The file on disk stays 0o600, so no test creates a permissive file; every other
    path or descriptor is answered by the real call.
    """
    target = Path(path)
    real = target.lstat()
    unsafe = SimpleNamespace(st_mode=stat.S_IFREG | real.st_mode & 0o700 | stat.S_IWGRP, st_uid=os.getuid())
    real_lstat, real_fstat = Path.lstat, os.fstat

    def lstat(self: Path) -> Any:
        return unsafe if self == target else real_lstat(self)

    def fstat(descriptor: int) -> Any:
        info = real_fstat(descriptor)
        return unsafe if (info.st_dev, info.st_ino) == (real.st_dev, real.st_ino) else info

    monkeypatch.setattr(Path, "lstat", lstat)
    monkeypatch.setattr(herd.os, "fstat", fstat)


@pytest.fixture(autouse=True)
def config_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    return tmp_path / "config"


LIVE: dict[int, tuple[str, list[str]]] = {}


@pytest.fixture(autouse=True)
def live_pr(monkeypatch: pytest.MonkeyPatch) -> dict[int, tuple[str, list[str]]]:
    """The GitHub view of each PR that split-plan checks a new plan against."""
    LIVE.clear()
    LIVE[PR] = (HEAD, sorted(plan()["paths"]))

    def scope(repo: str, pr: int) -> tuple[str, list[str], str]:
        if pr not in LIVE:
            raise herd.SplitError(f"cannot read {repo}#{pr} from GitHub")
        return (*LIVE[pr], BASE)

    monkeypatch.setattr(herd, "_live_pr_scope", scope)
    return LIVE


VERIFIED: list[tuple[str, int, str]] = []


@pytest.fixture(autouse=True)
def github_split_checks(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, int, str]]:
    """An ended original run and replacement PRs GitHub would accept, unless a test says otherwise."""
    VERIFIED.clear()
    monkeypatch.setattr(herd, "_restart_inventory", lambda *a: {"state": "ended", "budget_used": 0})
    monkeypatch.setattr(herd, "_verify_replacement_pr", lambda *a, **k: VERIFIED.append(a), raising=False)
    monkeypatch.setattr(herd, "_refuse_unrecorded_lineage", lambda *a: None, raising=False)
    monkeypatch.setattr(herd, "_policy_report", lambda: {"protected": False, "mode": "manual", "restart_budget": 2})
    return VERIFIED


def plan(**overrides: Any) -> dict[str, Any]:
    value: dict[str, Any] = {
        "paths": ["src/a.py", "src/b.py", "tests/test_a.py", "tests/test_b.py"],
        "partitions": [
            {"id": "alpha", "paths": ["src/a.py", "tests/test_a.py"]},
            {"id": "beta", "paths": ["src/b.py", "tests/test_b.py"]},
        ],
    }
    value.update(overrides)
    return value


# --- split records -----------------------------------------------------------------


def test_plan_is_private_and_accounts_for_every_original_path(config_home: Path) -> None:
    result = herd.split_plan(REPO, PR, HEAD, plan(), "user")
    path = Path(result["path"])
    assert path == config_home / "activeloom/herd-splits/acme__widgets/pr-42.json"
    assert path.stat().st_mode & 0o777 == 0o600
    assert result["resumed"] is False
    assert result["needs_branch"] == result["needs_pr"] == ["alpha", "beta"]
    assert result["accounted"] is False and result["superseded"] is None
    stored = json.loads(path.read_text())
    assert [p["id"] for p in stored["partitions"]] == ["alpha", "beta"]
    assert stored["head"] == HEAD


@pytest.mark.parametrize(
    "partitions, message",
    [
        ([{"id": "alpha", "paths": ["src/a.py", "tests/test_a.py"]}], "at least two partitions"),
        (
            [{"id": "alpha", "paths": ["src/a.py", "tests/test_a.py"]}, {"id": "beta", "paths": ["src/b.py"]}],
            "not accounted for: tests/test_b.py",
        ),
        (
            [
                {"id": "alpha", "paths": ["src/a.py", "tests/test_a.py", "src/b.py"]},
                {"id": "beta", "paths": ["src/b.py", "tests/test_b.py"]},
            ],
            "already in partition 'alpha'",
        ),
        (
            [
                {"id": "alpha", "paths": ["src/a.py", "tests/test_a.py", "src/c.py"]},
                {"id": "beta", "paths": ["src/b.py", "tests/test_b.py"]},
            ],
            "not in the original PR",
        ),
        (
            [
                {"id": "alpha", "paths": ["src/a.py", "tests/test_a.py"]},
                {"id": "alpha", "paths": ["src/b.py", "tests/test_b.py"]},
            ],
            "duplicate partition id",
        ),
        (
            [
                {"id": "Alpha One", "paths": ["src/a.py", "tests/test_a.py"]},
                {"id": "beta", "paths": ["src/b.py", "tests/test_b.py"]},
            ],
            "short lowercase slug",
        ),
    ],
)
def test_plan_that_loses_or_invents_scope_writes_nothing(partitions: list[Any], message: str) -> None:
    with pytest.raises(herd.SplitError, match=message):
        herd.split_plan(REPO, PR, HEAD, plan(partitions=partitions), "user")
    assert not herd._split_target(REPO, PR).exists()


def test_interrupted_split_resumes_without_duplicate_prs() -> None:
    herd.split_plan(REPO, PR, HEAD, plan(), "user")
    herd.split_record(REPO, PR, HEAD, "alpha", "feat/alpha-42", None)
    herd.split_record(REPO, PR, HEAD, "alpha", None, 50)
    herd.split_record(REPO, PR, HEAD, "beta", "feat/beta-42", None)
    # The orchestrator restarts here: an identical replan resumes the same record.
    resumed = herd.split_plan(REPO, PR, HEAD, plan(), "user")
    assert resumed["resumed"] is True
    assert resumed["needs_branch"] == [] and resumed["needs_pr"] == ["beta"]
    # Repeating a step already recorded is idempotent; a different value is refused.
    herd.split_record(REPO, PR, HEAD, "alpha", "feat/alpha-42", 50)
    with pytest.raises(herd.SplitError, match="never duplicate"):
        herd.split_record(REPO, PR, HEAD, "alpha", None, 51)
    with pytest.raises(herd.SplitError, match="never duplicate"):
        herd.split_record(REPO, PR, HEAD, "beta", "feat/beta-again", None)
    with pytest.raises(herd.SplitError, match="another partition"):
        herd.split_record(REPO, PR, HEAD, "beta", None, 50)
    assert herd.split_status(REPO, PR, HEAD)["partitions"][1]["replacement_pr"] is None


def test_a_different_plan_for_the_same_pr_is_refused() -> None:
    path = Path(herd.split_plan(REPO, PR, HEAD, plan(), "user")["path"])
    before = path.read_bytes()
    with pytest.raises(herd.SplitError, match="original head changed") as moved:
        herd.split_plan(REPO, PR, "b" * 40, plan(), "user")
    assert moved.value.reason == "head-changed"
    other = plan(partitions=[
        {"id": "alpha", "paths": ["src/a.py"]},
        {"id": "beta", "paths": ["src/b.py", "tests/test_a.py", "tests/test_b.py"]},
    ])
    with pytest.raises(herd.SplitError, match="resume the recorded plan") as different:
        herd.split_plan(REPO, PR, HEAD, other, "user")
    assert different.value.reason == "refused"
    assert path.read_bytes() == before


def test_a_new_plan_must_match_the_live_pr(live_pr: dict[int, tuple[str, list[str]]]) -> None:
    live_pr[PR] = (HEAD, sorted([*plan()["paths"], "src/c.py"]))
    with pytest.raises(herd.SplitError, match=r"missing \['src/c.py'\]") as dropped:
        herd.split_plan(REPO, PR, HEAD, plan(), "user")
    assert dropped.value.reason == "scope-mismatch"
    live_pr[PR] = ("b" * 40, sorted(plan()["paths"]))
    with pytest.raises(herd.SplitError, match="on GitHub") as moved:
        herd.split_plan(REPO, PR, HEAD, plan(), "user")
    assert moved.value.reason == "scope-mismatch"
    del live_pr[PR]
    with pytest.raises(herd.SplitError, match="from GitHub"):
        herd.split_plan(REPO, PR, HEAD, plan(), "user")
    assert not herd._split_target(REPO, PR).exists()


def test_split_head_must_be_an_exact_sha() -> None:
    with pytest.raises(herd.UsageError):
        herd.split_plan(REPO, PR, HEAD + "\n", plan(), "user")
    assert not herd._split_target(REPO, PR).exists()


def test_refusals_carry_the_reason_the_skills_route_on() -> None:
    with pytest.raises(herd.SplitError) as missing:
        herd.split_status(REPO, PR, HEAD)
    assert missing.value.reason == "no-record"
    herd.split_plan(REPO, PR, HEAD, plan(), "user")
    herd.split_record(REPO, PR, HEAD, "alpha", "feat/alpha-42", 50)
    with pytest.raises(herd.SplitError) as recorded:
        herd.split_record(REPO, PR, HEAD, "alpha", "feat/other", None)
    assert recorded.value.reason == "recorded"
    with pytest.raises(herd.SplitError) as replacement:
        herd.split_plan(REPO, 50, "b" * 40, plan(), "user")
    assert replacement.value.reason == "replacement"


def test_malformed_sibling_record_is_a_refusal_not_a_traceback(config_home: Path) -> None:
    directory = config_home / "activeloom/herd-splits/acme__widgets"
    directory.mkdir(parents=True, mode=0o700)
    sibling = directory / "pr-9.json"
    sibling.write_text(json.dumps({"version": 1}))
    sibling.chmod(0o600)
    with pytest.raises(herd.SplitError, match="malformed split record"):
        herd.split_plan(REPO, PR, HEAD, plan(), "user")
    assert not herd._split_target(REPO, PR).exists()


def _complete_record(**overrides: Any) -> dict[str, Any]:
    record: dict[str, Any] = {
        "version": 1, "repo": REPO, "pr": 9, "head": "e" * 40, "base": BASE, "budget_used": 1,
        "created": "2026-01-01T00:00:00Z",
        "paths": ["x.py", "y.py"], "superseded": None,
        "partitions": [{"id": "x", "paths": ["x.py"], "branch": None, "replacement_pr": None},
                       {"id": "y", "paths": ["y.py"], "branch": None, "replacement_pr": None}],
    }
    record.update(overrides)
    return record


@pytest.mark.parametrize("missing", ["superseded", "base", "budget_used", "branch", "replacement_pr"])
def test_a_sibling_record_missing_a_key_is_a_refusal_not_a_traceback(
        config_home: Path, capsys: pytest.CaptureFixture[str], tmp_path: Path, missing: str) -> None:
    record = _complete_record()
    if missing in ("superseded", "base", "budget_used"):
        del record[missing]
    else:
        for part in record["partitions"]:
            del part[missing]
    directory = config_home / "activeloom/herd-splits/acme__widgets"
    directory.mkdir(parents=True, mode=0o700)
    sibling = directory / "pr-9.json"
    sibling.write_text(json.dumps(record))
    sibling.chmod(0o600)
    plan_file = tmp_path / "plan.json"
    plan_file.write_text(json.dumps(plan()))
    base = ["--repo", REPO, "--pr", str(PR), "--head", HEAD]
    assert herd.main(["split-plan", *base, "--plan-file", str(plan_file), "--chosen-by", "user"]) == 5
    assert "split refused [refused]:" in capsys.readouterr().err
    assert not herd._split_target(REPO, PR).exists()
    sibling.write_text(json.dumps(_complete_record()))
    assert herd.split_plan(REPO, PR, HEAD, plan(), "user")["resumed"] is False, "the complete record is valid"


def test_unsafe_split_lock_is_a_split_refusal(config_home: Path, capsys: pytest.CaptureFixture[str],
                                              tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    herd.split_plan(REPO, PR, HEAD, plan(), "user")
    lock = herd._split_target(REPO, PR).with_suffix(".lock")
    report_unsafe_mode(monkeypatch, lock)
    base = ["--repo", REPO, "--pr", str(PR), "--head", HEAD]
    assert herd.main(["split-record", *base, "--partition", "alpha", "--branch", "feat/a"]) == 5
    assert "unsafe lock" in capsys.readouterr().err


def test_a_split_pr_never_gets_a_policy_restart(authority: Any) -> None:
    authority[1]["budget_used"] = 0
    herd.split_plan(REPO, PR, HEAD, plan(), "user")
    with pytest.raises(herd.ApprovalError, match="scope split record"):
        herd.record_policy_restart(REPO, PR, HEAD, "keep")
    assert not herd._approval_target(REPO, PR, HEAD).exists()


def test_a_split_after_minting_still_blocks_the_policy_restart(authority: Any,
                                                              monkeypatch: pytest.MonkeyPatch) -> None:
    authority[1]["budget_used"] = 0
    record = herd.record_policy_restart(REPO, PR, HEAD, "keep")
    # split-plan now refuses here itself; the gate stays the second line for a record written regardless.
    monkeypatch.setattr(herd, "_require_no_restart", lambda *a: {"state": "ended", "budget_used": 0})
    herd.split_plan(REPO, PR, HEAD, plan(), "user")
    with pytest.raises(herd.ApprovalError, match="scope split record"):
        herd.restart_transaction(REPO, PR, HEAD, record["id"], "f" * 64, lambda r, reserve: reserve("e" * 64))
    assert json.loads(herd._approval_target(REPO, PR, HEAD).read_text()).get("intent") is None


def test_a_dangling_split_link_blocks_the_policy_restart(authority: Any) -> None:
    authority[1]["budget_used"] = 0
    target = herd._split_target(REPO, PR)
    target.parent.mkdir(parents=True, mode=0o700)
    target.symlink_to(target.parent / "missing.json")
    with pytest.raises(herd.ApprovalError, match="scope split record"):
        herd.record_policy_restart(REPO, PR, HEAD, "keep")


def test_a_record_naming_another_pr_is_never_no_record(config_home: Path) -> None:
    herd.split_plan(REPO, PR, HEAD, plan(), "user")
    target = herd._split_target(REPO, PR)
    record = json.loads(target.read_text())
    copy = target.with_name("pr-43.json")
    copy.write_text(json.dumps(record))
    copy.chmod(0o600)
    with pytest.raises(herd.SplitError, match="not acme/widgets#43") as mismatch:
        herd.split_status(REPO, 43, HEAD)
    assert mismatch.value.reason == "refused"


def test_replacement_pr_needs_its_branch_first() -> None:
    herd.split_plan(REPO, PR, HEAD, plan(), "user")
    with pytest.raises(herd.SplitError, match="branch before"):
        herd.split_record(REPO, PR, HEAD, "alpha", None, 50)
    with pytest.raises(herd.UsageError):
        herd.split_record(REPO, PR, HEAD, "alpha", "feat/a", PR)


def test_a_replacement_partition_is_never_split_again() -> None:
    herd.split_plan(REPO, PR, HEAD, plan(), "user")
    herd.split_record(REPO, PR, HEAD, "alpha", "feat/alpha-42", 50)
    with pytest.raises(herd.SplitError, match="never split it again"):
        herd.split_plan(REPO, 50, "b" * 40, plan(), "user")
    assert not herd._split_target(REPO, 50).exists()


def test_original_is_superseded_only_after_all_scope_is_accounted() -> None:
    herd.split_plan(REPO, PR, HEAD, plan(), "user")
    herd.split_record(REPO, PR, HEAD, "alpha", "feat/alpha-42", 50)
    with pytest.raises(herd.SplitError, match="partitions beta have no replacement PR"):
        herd.split_supersede(REPO, PR, HEAD)
    assert herd.split_status(REPO, PR, HEAD)["superseded"] is None
    herd.split_record(REPO, PR, HEAD, "beta", "feat/beta-42", 51)
    done = herd.split_supersede(REPO, PR, HEAD)
    assert done["accounted"] is True and done["superseded"]
    assert herd.split_supersede(REPO, PR, HEAD)["superseded"] == done["superseded"]
    with pytest.raises(herd.SplitError, match="already marked superseded"):
        herd.split_record(REPO, PR, HEAD, "beta", "feat/beta-42", 52)


def test_supersede_refuses_when_the_live_original_head_moved(live_pr: dict[int, tuple[str, list[str]]]) -> None:
    result = herd.split_plan(REPO, PR, HEAD, plan(), "user")
    herd.split_record(REPO, PR, HEAD, "alpha", "feat/alpha-42", 50)
    herd.split_record(REPO, PR, HEAD, "beta", "feat/beta-42", 51)
    before = Path(result["path"]).read_bytes()
    pushed = "b" * 40
    live_pr[PR] = (pushed, live_pr[PR][1])
    VERIFIED.clear()
    with pytest.raises(herd.SplitError) as moved:
        herd.split_supersede(REPO, PR, HEAD)
    assert moved.value.reason == "head-changed"
    assert f"recorded head {HEAD}, observed head {pushed}" in str(moved.value)
    assert Path(result["path"]).read_bytes() == before
    assert VERIFIED == [], "no replacement is rechecked once the original's head has moved"


def test_unsafe_split_record_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    result = herd.split_plan(REPO, PR, HEAD, plan(), "user")
    report_unsafe_mode(monkeypatch, result["path"])
    with pytest.raises(herd.SplitError, match="owned and writable only"):
        herd.split_status(REPO, PR, HEAD)


@pytest.mark.parametrize("operation", ["status", "record", "supersede"])
def test_original_head_drift_refuses_recovery_without_changing_the_plan(operation: str) -> None:
    result = herd.split_plan(REPO, PR, HEAD, plan(), "user")
    herd.split_record(REPO, PR, HEAD, "alpha", "feat/alpha-42", 50)
    herd.split_record(REPO, PR, HEAD, "beta", "feat/beta-42", 51)
    path = Path(result["path"])
    before = path.read_bytes()
    changed_head = "b" * 40
    with pytest.raises(herd.SplitError, match="original head changed"):
        if operation == "record":
            herd.split_record(REPO, PR, changed_head, "alpha", "feat/alpha-42", 50)
        elif operation == "supersede":
            herd.split_supersede(REPO, PR, changed_head)
        else:
            herd.split_status(REPO, PR, changed_head)
    assert path.read_bytes() == before
    assert herd.split_status(REPO, PR, HEAD)["superseded"] is None


def test_cli_reports_refusals_with_exit_5(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    plan_file = tmp_path / "plan.json"
    plan_file.write_text(json.dumps(plan()))
    base = ["--repo", REPO, "--pr", str(PR), "--head", HEAD]
    assert herd.main(["split-status", *base]) == 5
    assert "split refused [no-record]: no split record" in capsys.readouterr().err
    assert herd.main(["split-plan", *base, "--plan-file", str(plan_file), "--chosen-by", "user"]) == 0
    assert json.loads(capsys.readouterr().out)["needs_pr"] == ["alpha", "beta"]
    assert herd.main(["split-record", *base, "--partition", "alpha", "--branch", "feat/a", "--replacement-pr", "50"]) == 0
    capsys.readouterr()
    assert herd.main(["split-supersede", *base]) == 5
    assert "not accounted for" in capsys.readouterr().err
    for command in ("split-status", "split-record", "split-supersede"):
        extra = ["--partition", "alpha", "--branch", "feat/a"] if command == "split-record" else []
        assert herd.main([command, "--repo", REPO, "--pr", str(PR), "--head", "b" * 40, *extra]) == 5
        err = capsys.readouterr().err
        assert "split refused [head-changed]: original head changed" in err
        assert f"(record {herd._split_target(REPO, PR)}, recorded head {HEAD}, observed head {'b' * 40})" in err


# --- policy restart guards -----------------------------------------------------------


@pytest.fixture
def authority(monkeypatch: pytest.MonkeyPatch) -> tuple[dict[str, Any], dict[str, Any]]:
    settings = {"protected": True, "mode": "full", "launch_blocked": False,
                "reason": "fixture", "policy_sha256": DIGEST, "stops": [], "restart_budget": 2}
    inventory = {"state": "ended", "latest": {"run_id": RUN}, "end": {"outcome": "converged", "head": HEAD},
                 "budget_used": 2}
    monkeypatch.setattr(herd, "_policy_report", lambda: settings)
    monkeypatch.setattr(herd, "_restart_inventory", lambda *a: inventory)
    return settings, inventory


def test_spent_budget_names_the_count_and_both_ways_forward(authority: Any) -> None:
    with pytest.raises(herd.ApprovalError) as refused:
        herd.record_policy_restart(REPO, PR, HEAD, "keep")
    message = str(refused.value)
    assert f"{REPO}#{PR}: 2/2 used" in message
    assert "approve-restart" in message and "horch" in message and "restart_budget" in message
    assert not herd._approval_target(REPO, PR, HEAD).exists()


def test_split_never_records_a_restart_for_the_original(authority: Any) -> None:
    authority[1]["budget_used"] = 0
    with pytest.raises(herd.UsageError, match="split must finish"):
        herd.record_policy_restart(REPO, PR, HEAD, "split")
    assert not herd._approval_target(REPO, PR, HEAD).exists()


# --- policy stops are enforced in code, not only in prompts (#637) -------------------


@pytest.mark.parametrize("change, message", [
    ({"protected": False, "reason": "policy unreadable"}, "policy unreadable"),
    ({"mode": "manual", "reason": "mode is manual"}, "mode is manual"),
    ({"launch_blocked": True, "reason": "containment preflight failed"}, "containment preflight failed"),
    ({"stops": ["restart"]}, "restart stop"),
    ({"stops": ["scope-decision"]}, "scope-decision stop"),
    ({"stops": None}, "fixture"),
    ({"restart_budget": None}, "restart budget unreadable"),
])
def test_a_policy_split_applies_every_automatic_restart_guard(authority: Any, change: dict[str, Any],
                                                              message: str) -> None:
    authority[1]["budget_used"] = 0
    authority[0].update(change)
    with pytest.raises(herd.SplitError, match=message) as refused:
        herd.split_plan(REPO, PR, HEAD, plan(), "policy")
    assert refused.value.reason == "policy-denied"
    assert not herd._split_target(REPO, PR).exists()


def test_a_policy_split_fails_closed_when_the_policy_report_is_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(herd, "_policy_report", lambda: {})
    with pytest.raises(herd.SplitError, match="policy unavailable") as refused:
        herd.split_plan(REPO, PR, HEAD, plan(), "policy")
    assert refused.value.reason == "policy-denied"
    assert not herd._split_target(REPO, PR).exists()


@pytest.mark.parametrize("end, stops, message", [
    ({"outcome": "exhausted", "head": HEAD}, [], "exhausted head is unchanged"),
    ({"outcome": "exhausted", "head": "b" * 40}, ["restart-after-exhausted"], "restart-after-exhausted stop"),
    ({"outcome": "exhausted", "head": "b" * 40, "uncovered_lenses": ["security-reviewer"]}, [],
     "uncovered declined lenses"),
    (None, [], "authenticated ended run"),
])
def test_a_policy_split_after_an_exhausted_run_follows_the_restart_rules(
        authority: Any, end: dict[str, Any] | None, stops: list[str], message: str) -> None:
    authority[1].update(budget_used=0, end=end)
    authority[0]["stops"] = stops
    with pytest.raises(herd.SplitError, match=message) as refused:
        herd.split_plan(REPO, PR, HEAD, plan(), "policy")
    assert refused.value.reason == "policy-denied"
    assert not herd._split_target(REPO, PR).exists()


def test_a_policy_split_after_an_exhausted_run_at_a_new_head_is_charged(authority: Any) -> None:
    authority[1].update(budget_used=0, end={"outcome": "exhausted", "head": "b" * 40})
    record = herd.split_plan(REPO, PR, HEAD, plan(), "policy")
    assert record["budget_used"] == 1 and record["chosen_by"] == "policy"


@pytest.mark.parametrize("change", [{"budget_used": 2}, {"stops": ["restart", "scope-decision"]},
                                    {"launch_blocked": True}])
def test_a_split_the_user_chose_needs_no_guard_and_draws_no_budget(authority: Any, change: dict[str, Any]) -> None:
    authority[1]["budget_used"] = change.get("budget_used", 0)
    authority[0].update({key: value for key, value in change.items() if key != "budget_used"})
    record = herd.split_plan(REPO, PR, HEAD, plan(), "user")
    assert record["chosen_by"] == "user"
    assert record["budget_used"] == authority[1]["budget_used"], "a user split charges no automatic restart"
    assert herd.split_status(REPO, PR, HEAD)["budget_used"] == authority[1]["budget_used"]


def test_split_plan_needs_a_declared_authority(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    plan_file = tmp_path / "plan.json"
    plan_file.write_text(json.dumps(plan()))
    base = ["--repo", REPO, "--pr", str(PR), "--head", HEAD, "--plan-file", str(plan_file)]
    with pytest.raises(SystemExit) as usage:
        herd.main(["split-plan", *base])
    assert usage.value.code == 2
    assert "--chosen-by" in capsys.readouterr().err
    with pytest.raises(herd.UsageError):
        herd.split_plan(REPO, PR, HEAD, plan(), "orchestrator")
    assert herd.main(["split-plan", *base, "--chosen-by", "policy"]) == 5
    assert "split refused [policy-denied]:" in capsys.readouterr().err
    assert not herd._split_target(REPO, PR).exists()


def test_a_record_written_before_chosen_by_still_reads(config_home: Path) -> None:
    directory = config_home / "activeloom/herd-splits/acme__widgets"
    directory.mkdir(parents=True, mode=0o700)
    legacy = directory / "pr-9.json"
    legacy.write_text(json.dumps(_complete_record()))
    legacy.chmod(0o600)
    assert herd.split_status(REPO, 9, "e" * 40)["budget_used"] == 1
    legacy.write_text(json.dumps(_complete_record(chosen_by="someone")))
    with pytest.raises(herd.SplitError, match="malformed"):
        herd.split_status(REPO, 9, "e" * 40)


@pytest.mark.parametrize("authority_fields", [{}, {"chosen_by": "policy"}])
def test_a_charged_split_cannot_record_zero_usage(authority_fields: dict[str, str]) -> None:
    assert not herd._valid_split_record(_complete_record(budget_used=0, **authority_fields))


def test_a_keep_restart_is_refused_under_the_scope_decision_stop(authority: Any) -> None:
    authority[1]["budget_used"] = 0
    authority[0]["stops"] = ["scope-decision"]
    with pytest.raises(herd.ApprovalError, match="scope-decision stop"):
        herd.record_policy_restart(REPO, PR, HEAD, "keep")
    assert not herd._approval_target(REPO, PR, HEAD).exists()
    # No scope decision to make: the stop does not apply.
    assert herd.record_policy_restart(REPO, PR, HEAD)["scope_decision"] is None


def test_a_keep_record_is_refused_at_claim_under_the_scope_decision_stop(authority: Any) -> None:
    authority[1]["budget_used"] = 0
    record = herd.record_policy_restart(REPO, PR, HEAD, "keep")
    authority[0]["stops"] = ["scope-decision"]
    with pytest.raises(herd.ApprovalError, match="scope-decision stop"):
        herd.restart_transaction(REPO, PR, HEAD, record["id"], "f" * 64, lambda r, reserve: reserve("e" * 64))
    assert json.loads(herd._approval_target(REPO, PR, HEAD).read_text()).get("intent") is None


def marker(original: int, partition: str) -> str:
    """The split marker a replacement PR's body carries, spelled independently of the helper."""
    return f"<!-- activeloom-split: original={original} partition={partition} -->"


def _lineage_github(monkeypatch: pytest.MonkeyPatch, pulls: dict[int, Any]) -> list[list[str]]:
    assert REAL_UNRECORDED_LINEAGE is not None
    monkeypatch.setattr(herd, "_refuse_unrecorded_lineage", REAL_UNRECORDED_LINEAGE)

    def answer(args: list[str]) -> Any:
        number = int(args[1].rsplit("/", 1)[1])
        if number not in pulls:
            raise herd._review_controller().HandoffError("not found")
        return pulls[number]

    return fake_github(monkeypatch, answer)


def test_a_replacement_marker_without_a_local_record_fails_closed(authority: Any,
                                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    marked = replacement(body=f"Refs #{PR}\n\n{marker(PR, 'alpha')}\n")
    _lineage_github(monkeypatch, {50: marked})
    with pytest.raises(herd.SplitError, match="split marker for partition 'alpha' of #42") as origin:
        herd.split_origin(REPO, 50)
    assert origin.value.reason == "lineage-unrecorded"
    authority[1]["budget_used"] = 0
    with pytest.raises(herd.ApprovalError, match="cannot read split lineage"):
        herd.record_policy_restart(REPO, 50, HEAD)
    assert not herd._approval_target(REPO, 50, HEAD).exists()
    assert herd.policy_report(REPO, [50])["budgets"][f"{REPO}#50"]["status"] == "unavailable"
    LIVE[50] = (HEAD, sorted(plan()["paths"]))
    with pytest.raises(herd.SplitError) as again:
        herd.split_plan(REPO, 50, HEAD, plan(), "user")
    assert again.value.reason == "lineage-unrecorded"
    assert not herd._split_target(REPO, 50).exists()


def test_a_recorded_branch_without_its_replacement_pr_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    herd.split_plan(REPO, PR, HEAD, plan(), "user")
    herd.split_record(REPO, PR, HEAD, "alpha", "feat/alpha-42", None)
    _lineage_github(monkeypatch, {50: replacement(body="no marker")})
    with pytest.raises(herd.SplitError, match="branch 'feat/alpha-42', recorded for partition 'alpha'") as origin:
        herd.split_origin(REPO, 50)
    assert origin.value.reason == "lineage-unrecorded"


def test_an_ordinary_pr_is_no_record_and_an_unreadable_one_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    _lineage_github(monkeypatch, {50: replacement(body=None, head={"ref": "feat/unrelated", "repo": None})})
    with pytest.raises(herd.SplitError) as ordinary:
        herd.split_origin(REPO, 50)
    assert ordinary.value.reason == "no-record"
    with pytest.raises(herd.SplitError, match="cannot read") as unreadable:
        herd.split_origin(REPO, 51)
    assert unreadable.value.reason == "refused"


@pytest.mark.parametrize("pull", [{}, {"body": []}, {"body": None, "head": ["invalid"]}])
def test_incomplete_lineage_evidence_is_refused(monkeypatch: pytest.MonkeyPatch, pull: dict[str, Any]) -> None:
    _lineage_github(monkeypatch, {50: replacement(**pull)})
    with pytest.raises(herd.SplitError, match="incomplete PR") as incomplete:
        herd.split_origin(REPO, 50)
    assert incomplete.value.reason == "refused"


def test_partition_branch_names_are_repository_scoped(monkeypatch: pytest.MonkeyPatch) -> None:
    herd.split_plan(REPO, PR, HEAD, plan(), "user")
    branch = "feat/alpha-42"
    herd.split_record(REPO, PR, HEAD, "alpha", branch, None)
    pull = replacement(body=None, head={"ref": branch, "repo": {"full_name": "fork/widgets"}})
    _lineage_github(monkeypatch, {50: pull})
    with pytest.raises(herd.SplitError) as fork:
        herd.split_origin(REPO, 50)
    assert fork.value.reason == "no-record"
    pull["head"]["repo"] = None
    with pytest.raises(herd.SplitError, match="cannot confirm the repository") as unknown:
        herd.split_origin(REPO, 50)
    assert unknown.value.reason == "refused"


@pytest.mark.parametrize("body", [None, "Refs #42", marker(PR, "beta"), marker(43, "alpha"),
                                  marker(PR, "alpha") + "\n" + marker(PR, "beta")])
def test_a_new_replacement_must_carry_exactly_its_split_marker(monkeypatch: pytest.MonkeyPatch,
                                                               body: str | None) -> None:
    assert REAL_VERIFY_REPLACEMENT is not None
    fake_github(monkeypatch, lambda args: replacement(body=body))
    with pytest.raises(herd.SplitError, match="exactly this split marker"):
        REAL_VERIFY_REPLACEMENT(REPO, 50, "feat/alpha-42", BASE, marker=marker(PR, "alpha"))
    fake_github(monkeypatch, lambda args: replacement(body=f"Refs #42\n{marker(PR, 'alpha')}"))
    REAL_VERIFY_REPLACEMENT(REPO, 50, "feat/alpha-42", BASE, marker=marker(PR, "alpha"))


def test_only_a_marker_on_its_own_line_is_lineage(monkeypatch: pytest.MonkeyPatch) -> None:
    quoted = f"Docs for splits: `{marker(12, 'api')}` goes on its own line.\n\nRefs #12"
    _lineage_github(monkeypatch, {50: replacement(body=quoted, head={"ref": "feat/docs", "repo": {"full_name": REPO}})})
    with pytest.raises(herd.SplitError) as ordinary:
        herd.split_origin(REPO, 50)
    assert ordinary.value.reason == "no-record"
    _lineage_github(monkeypatch, {50: replacement(body=f"Refs #12\r\n  {marker(12, 'api')}\r\n")})
    with pytest.raises(herd.SplitError, match="remove the marker line") as marked:
        herd.split_origin(REPO, 50)
    assert marked.value.reason == "lineage-unrecorded"


def test_a_user_restart_lock_reads_no_github_lineage(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: Any) -> None:
        raise herd.SplitError("GitHub unreachable")

    monkeypatch.setattr(herd, "_refuse_unrecorded_lineage", refuse)
    with herd._split_budget_lock(REPO, 50):
        pass
    with pytest.raises(herd.SplitError, match="GitHub unreachable"):
        herd.split_origin(REPO, 50)


def test_split_record_checks_the_marker_for_its_partition(monkeypatch: pytest.MonkeyPatch) -> None:
    herd.split_plan(REPO, PR, HEAD, plan(), "user")
    checked: list[Any] = []
    monkeypatch.setattr(herd, "_verify_replacement_pr", lambda *a, **k: checked.append((a, k)))
    herd.split_record(REPO, PR, HEAD, "beta", "feat/beta-42", 51)
    assert checked == [((REPO, 51, "feat/beta-42", BASE), {"marker": marker(PR, "beta")})]


# --- rendered skill contracts ---------------------------------------------------------


def skill(root: str, name: str) -> str:
    return (ROOT / root / "skills" / name / "SKILL.md").read_text()


@pytest.mark.parametrize("root", ROOTS)
def test_hreview_policy_restart_follows_user_routes_and_guards_first(root: str) -> None:
    ended = skill(root, "hreview").split("- **Ended**", 1)[1].split("10. Carried findings", 1)[0]
    order = ["`--restart` typed by the user", "check-restart", "**Policy restart**", "**Otherwise**"]
    assert [ended.index(item) for item in order] == sorted(ended.index(item) for item in order)
    policy = ended.split("**Policy restart**", 1)[1].split("**Otherwise**", 1)[0]
    for guard in ("`protected` true", "`mode` `full`", "`launch_blocked` false", "`network.mode: open`",
                  "`restart` is not in `stops`", "`status: verified`", "`restart-after-exhausted`",
                  "head other than the exhausted one", "failed guard"):
        assert guard in policy, guard
    # Scope checkpoint: assessed, never a default keep, and a stop is honoured.
    assert "apply the Scope assessment below" in policy
    assessment = ended.split("**Scope assessment**", 1)[1]
    assert "With `scope-decision` in the `stops`" in assessment
    assert "cause" in assessment and "coupling" in assessment and "separability" in assessment
    assert "Never pick `keep` without the assessment" in assessment
    assert "never split again" in assessment
    # Outside a policy restart a split is the user's; a keep is the herder's.
    assert "--scope-decision keep --scope-decided-by herder" in assessment
    assert "On any other path the scope is the user's" in assessment
    # Split never starts a run on the original; standalone hreview hands off to horch.
    split = policy.split("**`split`:**", 1)[1].split("3. **`keep`", 1)[0]
    assert "do not call `record-policy-restart` or `start-run` on this PR" in split
    assert "split-plan --repo $repo --pr <n> --head <head> --plan-file <file>" in split
    assert "Never start build sessions from this tab" in split
    assert "SPLIT PLANNED" in policy and "horch" in policy.split("SPLIT PLANNED", 1)[1]
    # Keep: the herder mints, then claims through the restart transaction; no Deep for restarting.
    keep = policy.split("3. **`keep`", 1)[1]
    assert keep.index("record-policy-restart") < keep.index("proceed as for a recorded approval")
    assert "never Deep trigger 6 by itself" in keep
    spent = policy.split("AUTOMATIC RESTART BUDGET SPENT", 1)[1]
    assert "<used>/<limit>" in spent and "approve-restart --repo <repo> --pr <n>" in spent
    assert "--restart-budget" in spent and "horch" in spent
    assert "autonomy policy restart <id>" in ended


@pytest.mark.parametrize("root", ROOTS)
def test_hreview_refuses_stale_relays(root: str) -> None:
    text = skill(root, "hreview")
    assert "refuse a stale or mismatched relay" in text
    assert "A relay never carries a restart" in text
    assert "apart from the restart and scope decisions step 9's Policy restart makes" in text


@pytest.mark.parametrize("root", ROOTS)
def test_horch_policy_restart_split_and_relay(root: str) -> None:
    text = skill(root, "horch")
    chain = text.split("**Review chain**", 1)[1].split("**Build**", 1)[0]
    order = ["**Recorded approval:**", "**Policy restart**", "**None**"]
    assert [chain.index(item) for item in order] == sorted(chain.index(item) for item in order)
    policy = chain.split("**Policy restart**", 1)[1].split("**None**", 1)[0]
    assert "record-policy-restart --repo $repo --pr <n> --head <head>" in policy
    assert "never default to `keep`" in policy
    assert "`state.md`" in policy and "<used>/<limit>" in policy
    assert "start no herder on this PR" in policy
    split = chain.split("**Scope split**", 2)[2]
    assert "Never call `start-run` on the original PR" in split
    assert "never rewrite its branch or history" in split
    for command in ("split-status", "split-plan", "split-record", "split-supersede"):
        assert command in split, command
    assert "pass it as `--head <head>`" in split
    assert "recheck before each dispatch" in split.lower()
    assert "stop and alert for scope reconciliation" in split
    assert "record's immutable `head`" in split
    assert "Never open a second PR for a partition" in split
    assert "its own first run" in split
    assert "Never mark it superseded earlier" in split
    assert "never split it again" in split
    full = text.split("## Full auto", 1)[1].split("## Holding", 1)[0]
    assert "`protected` true, `mode` `full` and `launch_blocked` false" in full
    assert "Never run its setter" in full and "--restart-budget <k>" in full
    for kept in ("ownership proof", "drift", "assignment", "locks", "exclusions", "round caps", "human-glance"):
        assert kept in full, kept
    relay = text.split("**Relaying an owner decision.**", 1)[1]
    for field in ("receiver", "target issue or PR", "head SHA or plan", "expiry or single use"):
        assert field in relay, field
    assert "stale or mismatched relay is refused" in relay
    assert "disclosed trusted-session convention" in relay
    assert "A relay is never a restart approval" in relay
    assert "send it `--restart`" in text


@pytest.mark.parametrize("root", ROOTS)
def test_build_questions_route_without_widening_scope(root: str) -> None:
    horch, hloop = skill(root, "horch"), skill(root, "hloop")
    question = horch.split("**`BUILD-QUESTION`**", 1)[1].split("\n", 1)[0]
    assert "already authorized grill chains" in question and "never adds the issue to an allowlist" in question
    assert "grill chains are already authorized for that issue" in hloop
    assert "budgeted policy restart" in hloop and "**Scope split**" in hloop


@pytest.mark.parametrize(
    "path",
    [
        ".claude/REVIEW_WORKFLOW.md",
        ".codex/REVIEW_WORKFLOW.md",
        ".agents/REVIEW_WORKFLOW.md",
        "packages/review-ledger/protocol/local-review-ledger.md",
    ],
)
def test_canonical_restart_authorization_names_the_policy_route(path: str) -> None:
    text = " ".join((ROOT / path).read_text().split())
    assert "policy-sourced restart record" in text
    assert "restart approval the user recorded" in text


@pytest.mark.parametrize("root", ROOTS)
def test_split_record_is_read_before_any_scope_or_restart_decision(root: str) -> None:
    horch = skill(root, "horch")
    policy = horch.split("**Review chain**", 1)[1].split("**Policy restart**", 1)[1].split("**None**", 1)[0]
    assert policy.index("split-status") < policy.index("record-policy-restart")
    assert policy.index("split-status") < policy.index("assess cause")
    assert "Only a refusal with reason `[no-record]` continues here" in policy
    assert "never restart it or decide its scope again" in policy
    hreview = skill(root, "hreview")
    ended = hreview.split("**Policy restart**", 1)[1].split("**Otherwise**", 1)[0]
    assert ended.index("split-status") < ended.index("1. **Scope checkpoint**")
    assert "Only a refusal with reason `[no-record]` continues here" in ended
    assert "refuses a PR with a split record" in ended


@pytest.mark.parametrize("root", ROOTS)
def test_split_dispatch_and_resume_never_overlap(root: str) -> None:
    split = skill(root, "horch").split("**Scope split**", 2)[2].split("**Build**", 1)[0]
    dispatch = split.split("2. **Dispatch**", 1)[1].split("3. **Resume**", 1)[0]
    assert "`needs_branch` only" in dispatch and "`needs_pr`" not in dispatch
    assert "give that exact name in the build prompt" in dispatch
    resume = split.split("3. **Resume**", 1)[1].split("4. **Review**", 1)[0]
    assert "never through Dispatch" in resume and "resume the build on that same branch" in resume
    for reason in ("[no-record]", "[head-changed]", "[replacement]", "[recorded]", "[scope-mismatch]",
                   "[restart-pending]"):
        assert reason in split, reason
    assert "treat every other exit 5 as a block" in split
    assert "only the user removes or replaces that record" in split
    assert "--paginate repos/$repo/pulls/<n>/files" in split and "previous_filename" in split
    assert "a split the user chose goes back to the user" in split
    step = skill(root, "hreview").split("**Policy restart**", 1)[1].split("Log the record `id`", 1)[0]
    assert "split-handoff" not in step and "previous_filename" in step
    assert "names the record path and its recorded head" in step


@pytest.mark.parametrize("root", ROOTS)
def test_full_auto_and_relays_stay_inside_owner_authority(root: str) -> None:
    horch = skill(root, "horch")
    full = horch.split("## Full auto", 1)[1].split("## Holding", 1)[0]
    assert "the user stated as resolved in their own words" in full
    assert "neither is any GitHub comment" in full
    assert "never remove a hold or review-gate label" in full
    relay = horch.split("**Relaying an owner decision.**", 1)[1].split("\n", 1)[0]
    hreview = skill(root, "hreview").split("Everything else is the herder's call.", 1)[1].split("\n", 1)[0]
    for text in (relay, hreview):
        assert "finding-disposition or gate decision" in text
        assert "peer messages confer none" in text
    step = skill(root, "hreview").split("**A restart approval the user recorded:**", 1)[1].split("\n", 1)[0]
    assert "write a user-approval record" in step and "The only record an agent creates is a policy-sourced one" in step


def test_live_pr_scope_reads_head_and_every_changed_file(monkeypatch: pytest.MonkeyPatch) -> None:
    controller = herd._review_controller()
    pulls = {"state": "open", "head": {"sha": HEAD, "repo": {"full_name": REPO}},
             "base": {"ref": BASE, "repo": {"full_name": REPO}}, "changed_files": 3}
    pages = [[{"filename": "b.py"}, {"filename": "a.py"}], [{"filename": "c.py"}]]
    calls: list[list[str]] = []

    def json_output(args: list[str]) -> Any:
        calls.append(args)
        return pages if "--paginate" in args else pulls

    monkeypatch.setattr(controller, "_json_output", json_output)
    monkeypatch.setattr(herd, "_review_controller", lambda: controller)
    assert REAL_LIVE_PR_SCOPE(REPO, PR) == (HEAD, ["a.py", "b.py", "c.py"], BASE)
    assert calls[1][-1] == f"repos/{REPO}/pulls/{PR}/files?per_page=100"
    pages[1].append({"filename": "d.py", "status": "renamed", "previous_filename": "old/d.py"})
    pulls["changed_files"] = 4
    assert REAL_LIVE_PR_SCOPE(REPO, PR) == (HEAD, ["a.py", "b.py", "c.py", "d.py", "old/d.py"], BASE)
    for broken in ({**pulls, "changed_files": 5}, {**pulls, "state": "closed"}, {**pulls, "head": {}},
                   {**pulls, "base": {"repo": {"full_name": REPO}}}):
        pulls.clear()
        pulls.update(broken)
        with pytest.raises(herd.SplitError, match="incomplete or closed"):
            REAL_LIVE_PR_SCOPE(REPO, PR)


# --- split races and GitHub checks -------------------------------------------------


def test_a_pending_policy_restart_blocks_a_new_split(authority: Any) -> None:
    authority[1]["budget_used"] = 0
    herd.record_policy_restart(REPO, PR, HEAD, "keep")
    with pytest.raises(herd.SplitError, match="pending restart") as pending:
        herd.split_plan(REPO, PR, HEAD, plan(), "user")
    assert pending.value.reason == "restart-pending"
    assert not herd._split_target(REPO, PR).exists()


def test_a_reserved_restart_blocks_a_new_split_even_after_expiry(authority: Any) -> None:
    authority[1]["budget_used"] = 0
    herd.record_policy_restart(REPO, PR, HEAD, "keep")
    target = herd._approval_target(REPO, PR, HEAD)
    record = json.loads(target.read_text())
    record["intent"] = {"fingerprint": "f" * 64, "run_id": "e" * 64}
    record["created"] = herd._iso(herd._now() - herd.timedelta(hours=1))
    record["expires"] = herd._iso(herd._now() - herd.timedelta(minutes=1))
    herd._write_approval(target, record)
    with pytest.raises(herd.SplitError) as pending:
        herd.split_plan(REPO, PR, HEAD, plan(), "user")
    assert pending.value.reason == "restart-pending"


def test_an_inert_restart_record_does_not_block_a_split(authority: Any) -> None:
    authority[1]["budget_used"] = 0
    herd.record_policy_restart(REPO, PR, HEAD, "keep")
    target = herd._approval_target(REPO, PR, HEAD)
    record = json.loads(target.read_text())
    record["created"] = herd._iso(herd._now() - herd.timedelta(hours=5))
    record["expires"] = herd._iso(herd._now() - herd.timedelta(hours=1))
    herd._write_approval(target, record)
    assert herd.split_plan(REPO, PR, HEAD, plan(), "user")["resumed"] is False


@pytest.mark.parametrize("damage", ["unsafe", "garbage", "dangling-link"])
def test_an_unreadable_restart_record_blocks_a_split(damage: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                     request: pytest.FixtureRequest) -> None:
    target = herd._approval_target(REPO, PR, HEAD)
    herd._private_dir(target.parent)
    if damage == "dangling-link":
        target.symlink_to(tmp_path / "missing.json")
    elif damage == "unsafe":
        # An otherwise inert record, so only the reported mode makes it unreadable.
        request.getfixturevalue("authority")[1]["budget_used"] = 0
        herd.record_policy_restart(REPO, PR, HEAD, "keep")
        record = json.loads(target.read_text())
        record["created"] = herd._iso(herd._now() - herd.timedelta(hours=5))
        record["expires"] = herd._iso(herd._now() - herd.timedelta(hours=1))
        herd._write_approval(target, record)
        report_unsafe_mode(monkeypatch, target)
    else:
        target.write_text("not json")
        target.chmod(0o600)
    with pytest.raises(herd.SplitError, match="unreadable restart record") as refused:
        herd.split_plan(REPO, PR, HEAD, plan(), "user")
    assert refused.value.reason == "refused"
    assert not herd._split_target(REPO, PR).exists()


def test_an_unreadable_run_inventory_blocks_a_split(monkeypatch: pytest.MonkeyPatch) -> None:
    def unreadable(*args: Any) -> Any:
        raise herd.ApprovalError("GitHub read failed")

    monkeypatch.setattr(herd, "_restart_inventory", unreadable)
    with pytest.raises(herd.SplitError, match="cannot confirm .* run ended") as refused:
        herd.split_plan(REPO, PR, HEAD, plan(), "user")
    assert refused.value.reason == "refused"
    assert not herd._split_target(REPO, PR).exists()


@pytest.mark.parametrize("state", ["active", "none"])
def test_a_split_needs_the_original_run_to_have_ended(state: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(herd, "_restart_inventory", lambda *a: {"state": state, "budget_used": 0})
    with pytest.raises(herd.SplitError, match="not ended") as live:
        herd.split_plan(REPO, PR, HEAD, plan(), "user")
    assert live.value.reason == "restart-pending"
    assert not herd._split_target(REPO, PR).exists()


def test_split_plan_waits_for_the_restart_lock(config_home: Path) -> None:
    lock_path = herd._approval_target(REPO, PR, HEAD).with_suffix(".lock")
    herd._private_dir(lock_path.parent)
    done: list[Any] = []
    with open(os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600), "a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        worker = threading.Thread(target=lambda: done.append(herd.split_plan(REPO, PR, HEAD, plan(), "user")))
        worker.start()
        worker.join(0.5)
        assert worker.is_alive() and not herd._split_target(REPO, PR).exists()
        fcntl.flock(held, fcntl.LOCK_UN)
    worker.join(5)
    assert done and done[0]["resumed"] is False


def test_split_record_verifies_a_new_replacement_pr_on_its_branch(github_split_checks: Any) -> None:
    herd.split_plan(REPO, PR, HEAD, plan(), "user")
    herd.split_record(REPO, PR, HEAD, "alpha", "feat/alpha-42", None)
    herd.split_record(REPO, PR, HEAD, "alpha", None, 50)
    herd.split_record(REPO, PR, HEAD, "alpha", "feat/alpha-42", 50)
    assert github_split_checks == [(REPO, 50, "feat/alpha-42", BASE)]


def test_a_replacement_pr_named_by_another_split_is_refused(live_pr: Any) -> None:
    live_pr[43] = live_pr[PR]
    herd.split_plan(REPO, PR, HEAD, plan(), "user")
    herd.split_plan(REPO, 43, HEAD, plan(), "user")
    herd.split_record(REPO, PR, HEAD, "alpha", "feat/alpha-42", 50)
    for number in (50, PR):
        with pytest.raises(herd.SplitError, match="already recorded in the split of #42") as taken:
            herd.split_record(REPO, 43, HEAD, "alpha", "feat/alpha-43", number)
        assert taken.value.reason == "refused"
    assert herd.split_status(REPO, 43, HEAD)["partitions"][0]["replacement_pr"] is None


def fake_github(monkeypatch: pytest.MonkeyPatch, answer: Callable[[list[str]], Any]) -> list[list[str]]:
    controller = herd._review_controller()
    calls: list[list[str]] = []

    def json_output(args: list[str]) -> Any:
        calls.append(args)
        return answer(args)

    monkeypatch.setattr(controller, "_json_output", json_output)
    monkeypatch.setattr(herd, "_review_controller", lambda: controller)
    monkeypatch.setattr(herd.time, "sleep", lambda seconds: None)
    return calls


def replacement(**overrides: Any) -> dict[str, Any]:
    value = {"number": 50, "state": "open", "draft": True, "changed_files": 2,
             "head": {"ref": "feat/alpha-42", "repo": {"full_name": REPO}},
             "base": {"ref": BASE, "repo": {"full_name": REPO}}}
    value.update(overrides)
    return value


@pytest.mark.parametrize("pull, message", [
    (replacement(state="closed"), "not an open draft"),
    (replacement(draft=False), "not an open draft"),
    (replacement(number=51), "no PR"),
    (replacement(head={"ref": "feat/alpha-42", "repo": {"full_name": "someone/widgets"}}), "head outside"),
    (replacement(head={"ref": "feat/alpha-42", "repo": None}), "head outside"),
    (replacement(head={"ref": "feat/other", "repo": {"full_name": REPO}}), "partition's branch"),
    (replacement(base={"ref": "feat/original-42", "repo": {"full_name": REPO}}), "original's base branch"),
    (replacement(base={"repo": {"full_name": REPO}}), "original's base branch"),
])
def test_an_unverifiable_replacement_pr_is_refused(monkeypatch: pytest.MonkeyPatch, pull: dict[str, Any],
                                                   message: str) -> None:
    assert REAL_VERIFY_REPLACEMENT is not None
    calls = fake_github(monkeypatch, lambda args: pull)
    with pytest.raises(herd.SplitError, match=message) as refused:
        REAL_VERIFY_REPLACEMENT(REPO, 50, "feat/alpha-42", BASE)
    assert refused.value.reason == "refused"
    assert calls == [["api", f"repos/{REPO}/pulls/50"]]


def test_a_transient_github_failure_is_retried_before_refusing(monkeypatch: pytest.MonkeyPatch) -> None:
    assert REAL_VERIFY_REPLACEMENT is not None
    failures = [2]

    def flaky(args: list[str]) -> Any:
        if failures[0]:
            failures[0] -= 1
            raise herd._review_controller().HandoffError("timeout")
        return replacement()

    calls = fake_github(monkeypatch, flaky)
    REAL_VERIFY_REPLACEMENT(REPO, 50, "feat/alpha-42", BASE)
    assert len(calls) == 3
    failures[0] = 99
    with pytest.raises(herd.SplitError, match="cannot read"):
        REAL_VERIFY_REPLACEMENT(REPO, 50, "feat/alpha-42", BASE)


def test_a_refused_replacement_pr_leaves_the_record_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    herd.split_plan(REPO, PR, HEAD, plan(), "user")
    herd.split_record(REPO, PR, HEAD, "alpha", "feat/alpha-42", None)
    target = herd._split_target(REPO, PR)
    before = target.read_bytes()

    def refuse(*args: Any, **kwargs: Any) -> None:
        raise herd.SplitError("replacement is not an open draft PR")

    monkeypatch.setattr(herd, "_verify_replacement_pr", refuse)
    for partition, branch in (("alpha", None), ("beta", "feat/beta-42")):
        with pytest.raises(herd.SplitError, match="not an open draft") as refused:
            herd.split_record(REPO, PR, HEAD, partition, branch, 50)
        assert refused.value.reason == "refused"
        assert target.read_bytes() == before
    status = herd.split_status(REPO, PR, HEAD)
    assert status["needs_pr"] == ["alpha", "beta"] and status["needs_branch"] == ["beta"]


@pytest.mark.parametrize("pull, accepted", [
    (replacement(number=51, head={"ref": "feat/beta-42", "repo": {"full_name": REPO}}), True),
    (replacement(number=51, draft=False, head={"ref": "feat/beta-42", "repo": {"full_name": REPO}}), True),
    (replacement(number=51, state="closed", merged=True, head={"ref": "feat/beta-42", "repo": {"full_name": REPO}}),
     True),
    (replacement(number=51, state="closed", merged=False, head={"ref": "feat/beta-42", "repo": {"full_name": REPO}}),
     False),
    (replacement(number=51, head={"ref": "feat/other", "repo": {"full_name": REPO}}), False),
    (replacement(number=51, state="closed", merged=True, head={"ref": "feat/beta-42", "repo": {"full_name": REPO}},
                 base={"ref": "feat/alpha-42", "repo": {"full_name": REPO}}), False),
])
def test_supersede_rechecks_every_replacement_on_github(monkeypatch: pytest.MonkeyPatch, pull: dict[str, Any],
                                                        accepted: bool) -> None:
    herd.split_plan(REPO, PR, HEAD, plan(), "user")
    herd.split_record(REPO, PR, HEAD, "alpha", "feat/alpha-42", 50)
    herd.split_record(REPO, PR, HEAD, "beta", "feat/beta-42", 51)
    assert REAL_VERIFY_REPLACEMENT is not None
    monkeypatch.setattr(herd, "_verify_replacement_pr", REAL_VERIFY_REPLACEMENT)
    files = {"50": [[{"filename": "src/a.py"}, {"filename": "tests/test_a.py"}]],
             "51": [[{"filename": "src/b.py"}, {"filename": "tests/test_b.py"}]]}

    def answer(args: list[str]) -> Any:
        number = args[-1].split("/pulls/")[1].split("/")[0]
        if "--paginate" in args:
            return files[number]
        return replacement() if number == "50" else pull

    calls = fake_github(monkeypatch, answer)
    if accepted:
        assert herd.split_supersede(REPO, PR, HEAD)["superseded"]
    else:
        with pytest.raises(herd.SplitError) as refused:
            herd.split_supersede(REPO, PR, HEAD)
        assert refused.value.reason == "refused"
        assert herd.split_status(REPO, PR, HEAD)["superseded"] is None
    assert calls[:3] == [["api", f"repos/{REPO}/pulls/50"],
                         ["api", "--paginate", "--slurp", f"repos/{REPO}/pulls/50/files?per_page=100"],
                         ["api", f"repos/{REPO}/pulls/51"]]


def live_pull(head_repo: Any) -> dict[str, Any]:
    return {"state": "open", "head": {"sha": HEAD, "repo": head_repo},
            "base": {"ref": BASE, "repo": {"full_name": REPO}}, "changed_files": 1}


@pytest.mark.parametrize("head_repo", [{"full_name": "someone/widgets"}, None])
def test_a_fork_head_is_never_split(monkeypatch: pytest.MonkeyPatch, head_repo: Any) -> None:
    fake_github(monkeypatch, lambda args: [[{"filename": "a.py"}]] if "--paginate" in args else live_pull(head_repo))
    with pytest.raises(herd.SplitError, match="fork") as fork:
        REAL_LIVE_PR_SCOPE(REPO, PR)
    assert fork.value.reason == "refused"


COPIED_ROWS = [
    {"filename": "new.py", "status": "renamed", "previous_filename": "old.py"},
    {"filename": "copy.py", "status": "copied", "previous_filename": "source.py"},
    {"filename": "plain.py", "status": "modified"},
]


def test_a_copied_file_source_is_not_part_of_the_split_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    pull = {**live_pull({"full_name": REPO}), "changed_files": 3}
    fake_github(monkeypatch, lambda args: [COPIED_ROWS] if "--paginate" in args else pull)
    assert REAL_LIVE_PR_SCOPE(REPO, PR) == (HEAD, ["copy.py", "new.py", "old.py", "plain.py"], BASE)


@pytest.mark.skipif(shutil.which("jq") is None, reason="jq not installed")
@pytest.mark.parametrize("root", ROOTS)
@pytest.mark.parametrize("name", ["horch", "hreview"])
def test_the_skills_plan_paths_match_what_split_plan_checks(root: str, name: str) -> None:
    filters = re.findall(r"pulls/<n>/files --jq '([^']+)'", skill(root, name))
    assert filters
    for expression in filters:
        printed = subprocess.run(["jq", "-r", expression], input=json.dumps(COPIED_ROWS), text=True,
                                 capture_output=True, check=True).stdout.split()
        assert sorted(set(printed)) == ["copy.py", "new.py", "old.py", "plain.py"]


# --- a split is bounded by the original's budget and scope ------------------------------


def test_split_records_the_original_base_and_charges_its_budget(authority: Any) -> None:
    authority[1]["budget_used"] = 1
    record = herd.split_plan(REPO, PR, HEAD, plan(), "policy")
    assert record["base"] == BASE and record["budget_used"] == 2


def test_a_spent_budget_refuses_a_split_under_full_auto(authority: Any) -> None:
    authority[1]["budget_used"] = 2
    with pytest.raises(herd.SplitError, match="2/2 used") as spent:
        herd.split_plan(REPO, PR, HEAD, plan(), "policy")
    assert spent.value.reason == "budget-spent"
    assert not herd._split_target(REPO, PR).exists()


def _split_with_replacements(authority: Any, monkeypatch: pytest.MonkeyPatch, used: dict[int, int]) -> None:
    authority[1]["budget_used"] = 0
    herd.split_plan(REPO, PR, HEAD, plan(), "policy")
    herd.split_record(REPO, PR, HEAD, "alpha", "feat/alpha-42", 50)
    herd.split_record(REPO, PR, HEAD, "beta", "feat/beta-42", 51)
    inventory = authority[1]
    monkeypatch.setattr(herd, "_restart_inventory", lambda repo, pr, *a: {**inventory, "budget_used": used[pr]})


def test_replacements_draw_on_the_original_budget_together(authority: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    used = {PR: 0, 50: 0, 51: 1}
    _split_with_replacements(authority, monkeypatch, used)
    # The split charged 1 and #51 used 1: the shared budget of 2 is spent for #50 as well.
    with pytest.raises(herd.ApprovalError, match=r"2/2 used \(shared with the split of #42\)"):
        herd.record_policy_restart(REPO, 50, HEAD)
    assert not herd._approval_target(REPO, 50, HEAD).exists()
    assert herd.policy_report(REPO, [50])["budgets"][f"{REPO}#50"] == {
        "used": 2, "limit": 2, "status": "verified", "shared_with_split_of": PR}


def test_a_replacement_restart_keeps_its_own_ordinal_within_the_shared_budget(
        authority: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    _split_with_replacements(authority, monkeypatch, {PR: 0, 50: 0, 51: 0})
    record = herd.record_policy_restart(REPO, 50, HEAD)
    assert record["budget_used"] == 1


def test_an_unreadable_split_lineage_never_gives_a_replacement_a_fresh_budget(
        authority: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    _split_with_replacements(authority, monkeypatch, {PR: 0, 50: 0, 51: 0})
    original = herd._split_target(REPO, PR)
    original.write_text(json.dumps({"version": 1}))
    with pytest.raises(herd.ApprovalError, match=f"cannot read split lineage for {REPO}#50"):
        herd.record_policy_restart(REPO, 50, HEAD)
    assert not herd._approval_target(REPO, 50, HEAD).exists()
    budget = herd.policy_report(REPO, [50])["budgets"][f"{REPO}#50"]
    assert budget["used"] is None and budget["status"] == "unavailable"
    assert "split lineage" in budget["reason"]


def test_sibling_restart_transactions_cannot_spend_the_last_slot_together(
        authority: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    used = {PR: 0, 50: 0, 51: 0}
    _split_with_replacements(authority, monkeypatch, used)
    approvals = {pr: herd.record_policy_restart(REPO, pr, HEAD) for pr in (50, 51)}
    reserved, release, attempting, second_started = (threading.Event() for _ in range(4))
    errors: list[Exception] = []

    def start(pr: int) -> None:
        try:
            def publish(record: Any, reserve: Any) -> None:
                if pr == 51:
                    second_started.set()
                reserve(str(pr % 10) * 64)
                if pr == 50:
                    reserved.set()
                    assert release.wait(5)
                used[pr] += 1

            if pr == 51:
                attempting.set()
            herd.restart_transaction(REPO, pr, HEAD, approvals[pr]["id"], "e" * 64, publish)
        except Exception as exc:
            errors.append(exc)

    first, second = (threading.Thread(target=start, args=(pr,)) for pr in (50, 51))
    first.start()
    try:
        assert reserved.wait(5)
        second.start()
        assert attempting.wait(5)
        assert not second_started.wait(0.2)
    finally:
        release.set()
        first.join(5)
        if second.ident is not None:
            second.join(5)
    assert not first.is_alive() and not second.is_alive()
    assert used == {PR: 0, 50: 1, 51: 0}
    assert len(errors) == 1 and isinstance(errors[0], herd.ApprovalError)
    assert "2/2 used" in str(errors[0])
    assert "intent" not in json.loads(herd._approval_target(REPO, 51, HEAD).read_text())


@pytest.mark.parametrize("expired", [False, True])
def test_uncertain_sibling_publication_keeps_its_budget_reserved(
        authority: Any, monkeypatch: pytest.MonkeyPatch, expired: bool) -> None:
    used = {PR: 0, 50: 0, 51: 0}
    _split_with_replacements(authority, monkeypatch, used)
    first, second = (herd.record_policy_restart(REPO, pr, HEAD) for pr in (50, 51))

    def uncertain(record: Any, reserve: Any) -> None:
        reserve("e" * 64)
        raise OSError("publication response lost")

    with pytest.raises(OSError, match="response lost"):
        herd.restart_transaction(REPO, 50, HEAD, first["id"], "f" * 64, uncertain)
    target = herd._approval_target(REPO, 50, HEAD)
    record = json.loads(target.read_text())
    if expired:
        record.update(created="2020-01-01T00:00:00Z", expires="2020-01-01T04:00:00Z")
        herd._write_approval(target, record)
    before = herd._approval_target(REPO, 51, HEAD).read_bytes()
    with pytest.raises(herd.ApprovalError, match="2/2 used"):
        herd.restart_transaction(REPO, 51, HEAD, second["id"], "f" * 64,
                                 lambda record, reserve: reserve("e" * 64))
    assert herd._approval_target(REPO, 51, HEAD).read_bytes() == before
    assert herd.policy_report(REPO, [51])["budgets"][f"{REPO}#51"]["used"] == 2
    # Once publication is visible, the saved reservation must not count twice.
    used[50] = 1
    assert herd.policy_report(REPO, [51])["budgets"][f"{REPO}#51"]["used"] == 2


def test_a_replacement_names_its_original_and_partition() -> None:
    herd.split_plan(REPO, PR, HEAD, plan(), "user")
    herd.split_record(REPO, PR, HEAD, "beta", "feat/beta-42", 51)
    origin = herd.split_origin(REPO, 51)
    assert origin == {"original_pr": PR, "original_head": HEAD, "base": BASE, "partition": "beta",
                      "paths": ["src/b.py", "tests/test_b.py"], "budget_used": 0}
    with pytest.raises(herd.SplitError) as none:
        herd.split_origin(REPO, 50)
    assert none.value.reason == "no-record"


@pytest.mark.parametrize("rows, missing", [
    ([{"filename": "src/a.py"}], "missing ['tests/test_a.py']"),
    ([{"filename": "src/a.py"}, {"filename": "tests/test_a.py"}, {"filename": "src/b.py"}],
     "other partitions' paths ['src/b.py']"),
    ([{"filename": "src/a.py", "status": "renamed", "previous_filename": "tests/test_b.py"},
      {"filename": "tests/test_a.py"}], "other partitions' paths ['tests/test_b.py']"),
])
def test_supersede_needs_each_replacement_to_carry_its_partition_alone(
        monkeypatch: pytest.MonkeyPatch, rows: list[dict[str, Any]], missing: str) -> None:
    herd.split_plan(REPO, PR, HEAD, plan(), "user")
    herd.split_record(REPO, PR, HEAD, "alpha", "feat/alpha-42", 50)
    herd.split_record(REPO, PR, HEAD, "beta", "feat/beta-42", 51)
    assert REAL_VERIFY_REPLACEMENT is not None
    monkeypatch.setattr(herd, "_verify_replacement_pr", REAL_VERIFY_REPLACEMENT)
    pull = replacement(changed_files=len(rows))
    fake_github(monkeypatch, lambda args: [rows] if "--paginate" in args else pull)
    with pytest.raises(herd.SplitError, match=re.escape(missing)) as short:
        herd.split_supersede(REPO, PR, HEAD)
    assert short.value.reason == "scope-mismatch"
    assert herd.split_status(REPO, PR, HEAD)["superseded"] is None


def test_supersede_allows_a_replacement_review_fix_outside_its_partition(monkeypatch: pytest.MonkeyPatch) -> None:
    herd.split_plan(REPO, PR, HEAD, plan(), "user")
    herd.split_record(REPO, PR, HEAD, "alpha", "feat/alpha-42", 50)
    herd.split_record(REPO, PR, HEAD, "beta", "feat/beta-42", 51)
    assert REAL_VERIFY_REPLACEMENT is not None
    monkeypatch.setattr(herd, "_verify_replacement_pr", REAL_VERIFY_REPLACEMENT)
    monkeypatch.setattr(herd, "_live_pr_scope", lambda repo, pr: (HEAD, plan()["paths"], BASE))
    files = {50: ["src/a.py", "tests/test_a.py", "tests/test_a_review.py"],
             51: ["src/b.py", "tests/test_b.py", "src/helpers.py"]}
    numbers: list[int] = []

    def github(args: list[str]) -> Any:
        number = int(next(arg for arg in args if "/pulls/" in arg).split("/pulls/")[1].split("/")[0].split("?")[0])
        if "--paginate" in args:
            return [[{"filename": name} for name in files[number]]]
        numbers.append(number)
        branch = "feat/alpha-42" if number == 50 else "feat/beta-42"
        return replacement(number=number, changed_files=3, head={"ref": branch, "repo": {"full_name": REPO}})

    fake_github(monkeypatch, github)
    assert herd.split_supersede(REPO, PR, HEAD)["superseded"] is not None
    assert numbers == [50, 51]


@pytest.mark.parametrize("root", ROOTS)
def test_a_split_is_charged_and_replacements_carry_the_original_findings(root: str) -> None:
    horch = skill(root, "horch").split("**Scope split**", 1)[1].split("**Build**", 1)[0]
    assert "charged as one automatic restart of the original" in horch
    assert "`[budget-spent]`" in horch and "alert as for a spent budget" in horch
    assert "--chosen-by policy`" in horch and "a split the user recorded is charged nothing" in horch
    assert "horch never passes `--chosen-by user`" in horch and "--chosen-by policy|user" not in horch
    assert "`[policy-denied]`" in horch and "the `scope-decision` stop included" in horch
    assert "<!-- activeloom-split: original=<n> partition=<id> -->" in horch
    assert "carrying that partition's split marker" in horch
    assert "shared with its sibling replacements" in horch and "`shared_with_split_of`" in horch
    assert "carries the original's unresolved findings" in horch
    hreview = skill(root, "hreview")
    policy_split = hreview.split("2. **`split`:**", 1)[1].split("3. **`keep`", 1)[0]
    assert "`[budget-spent]`" in policy_split and "--chosen-by policy" in policy_split
    assert "`[policy-denied]` is a failed guard" in policy_split
    keep = hreview.split("3. **`keep`", 1)[1].split("Log the record", 1)[0]
    assert "with `--scope-decision keep`, the `scope-decision` stop" in keep
    carried = hreview.split("10. Carried findings", 1)[1].split("11. Roster", 1)[0]
    for item in ("split-origin --repo $repo --pr <n>", "`[no-record]`", "`original_pr`", "reviewThreads",
                 "unresolved thread whose path is in the reported `paths`", "is a block"):
        assert item in carried
    assert "<with carried findings: This PR carries partition" in hreview.split("3. **Prompt.**", 1)[1]


@pytest.mark.parametrize("root", ROOTS)
def test_split_replacements_keep_the_original_base_and_exact_partition(root: str) -> None:
    horch = skill(root, "horch").split("**Scope split**", 1)[1].split("**Build**", 1)[0]
    assert "cuts that branch from the record's `base`" in horch and "against that `base`" in horch
    account = horch.split("5. **Account:**", 1)[1]
    assert "`[scope-mismatch]` on a replacement that is still open: dispatch one bounded repair" in account
    assert "retry once" in account and "a wrong base" in account and "supersede nothing" in account
