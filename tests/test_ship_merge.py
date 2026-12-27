"""Synthetic GitHub responses exercise the direct and queued merge paths without network access."""

from __future__ import annotations

import importlib.util
import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
RELATIVE = "skills/ship-staging/scripts/merge-pr.py"
REPO = "example/project"
HEAD = "a" * 40
MERGE = "c" * 40
LINEAR = {"type": "required_linear_history"}
DIRECT = {"route": "direct", "method": "merge"}
QUEUE = {"route": "queue", "method": "squash"}


def ago(seconds: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


def pull(**changes: Any) -> dict[str, Any]:
    return {
        "id": "PR_1", "state": "OPEN", "isDraft": False, "headRefOid": HEAD, "baseRefName": "staging",
        "mergeable": "MERGEABLE", "isMergeQueueEnabled": False, "isInMergeQueue": False,
        "mergeCommit": None, "mergeQueue": None, "mergeQueueEntry": None,
        "baseRef": {"refUpdateRule": None}, "timelineItems": {"nodes": []},
        "mergeCommitAllowed": True, "squashMergeAllowed": True, **changes,
    }


def queue(**changes: Any) -> dict[str, Any]:
    return pull(**{
        "isMergeQueueEnabled": True, "mergeQueue": {"configuration": {"mergeMethod": "SQUASH"}}, **changes,
    })


def queued(seconds: int = 60, state: str = "AWAITING_CHECKS", **changes: Any) -> dict[str, Any]:
    return queue(isInMergeQueue=True, mergeQueueEntry={"state": state, "enqueuedAt": ago(seconds)}, **changes)


def removed(**changes: Any) -> dict[str, Any]:
    event = {"__typename": "RemovedFromMergeQueueEvent", "createdAt": ago(5), "reason": "failed checks"}
    return queue(timelineItems={"nodes": [event]}, **changes)


MERGED = {"state": "MERGED", "mergeCommit": {"oid": MERGE}}


class GitHub:
    """Serves PR states in order, repeating the last, and records state-changing calls."""

    def __init__(self, *states: dict[str, Any] | None) -> None:
        self.states = list(states)
        self.rules: list[dict[str, Any]] | None = []
        self.action = subprocess.CompletedProcess(["gh"], 0, "{}", "")
        self.actions: list[tuple[str, ...]] = []

    def __call__(self, *args: str) -> subprocess.CompletedProcess[str]:
        if any("/rules/branches/" in arg for arg in args):
            if self.rules is None:
                return subprocess.CompletedProcess(["gh"], 1, "", "HTTP 403")
            return subprocess.CompletedProcess(["gh"], 0, json.dumps([self.rules]), "")
        if any(arg.startswith("query=\nquery") for arg in args):
            state = self.states.pop(0) if len(self.states) > 1 else self.states[0]
            if state is None:
                return subprocess.CompletedProcess(["gh"], 1, "", "HTTP 502")
            repository = {key: state[key] for key in ("mergeCommitAllowed", "squashMergeAllowed")}
            body = {"data": {"repository": {**repository, "pullRequest": state}}}
            return subprocess.CompletedProcess(["gh"], 0, json.dumps(body), "")
        self.actions.append(args)
        return self.action


@pytest.fixture
def helper(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    spec = importlib.util.spec_from_file_location("ship_merge", ROOT / ".codex" / RELATIVE)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module.time, "sleep", lambda _seconds: None)
    return module


def serve(monkeypatch: pytest.MonkeyPatch, helper: ModuleType, *states: dict[str, Any] | None) -> GitHub:
    github = GitHub(*states)
    monkeypatch.setattr(helper, "gh", github)
    return github


@pytest.mark.parametrize(("changes", "rules", "method"), [
    ({}, [], "merge"),
    ({}, None, "merge"),
    ({"mergeCommitAllowed": False}, [], "squash"),
    ({"baseRef": {"refUpdateRule": {"requiresLinearHistory": True}}}, [], "squash"),
    ({}, [LINEAR], "squash"),
    ({}, [{"type": "pull_request", "parameters": {"allowed_merge_methods": ["squash"]}}], "squash"),
    ({}, [{"type": "pull_request", "parameters": {"allowed_merge_methods": ["merge", "squash"]}}], "merge"),
])
def test_direct_merge_uses_the_allowed_method(
    helper: ModuleType, monkeypatch: pytest.MonkeyPatch,
    changes: dict[str, Any], rules: list[dict[str, Any]] | None, method: str,
) -> None:
    github = serve(monkeypatch, helper, pull(**changes), pull(**changes, **MERGED))
    github.rules = rules
    result = helper.merge(REPO, 42, HEAD, "staging", 3600, route="direct", method=method)
    assert result["state"] == "merged"
    assert result["merge_commit"] == MERGE
    assert github.actions == [("pr", "merge", "42", f"--{method}", "--delete-branch", "--match-head-commit", HEAD)]


@pytest.mark.parametrize(("before", "after", "rules", "detail"), [
    (pull(), pull(), [LINEAR], "approved direct/merge, now direct/squash"),
    (pull(), queue(), [], "approved direct/merge, now queue/squash"),
    (queue(), pull(), [], "approved queue/squash, now direct/merge"),
    (queue(), queue(mergeQueue={"configuration": {"mergeMethod": "MERGE"}}), [],
     "approved queue/squash, now queue/merge"),
])
def test_merge_refuses_a_plan_that_changed_after_approval(
    helper: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    before: dict[str, Any], after: dict[str, Any], rules: list[dict[str, Any]], detail: str,
) -> None:
    github = serve(monkeypatch, helper, before, after)
    monkeypatch.setattr("sys.argv", ["merge-pr.py", "plan", "--repo", REPO, "--pr", "42"])
    assert helper.main() == 0
    approved = json.loads(capsys.readouterr().out)
    github.rules = rules
    monkeypatch.setattr("sys.argv", [
        "merge-pr.py", "merge", "--repo", REPO, "--pr", "42", "--head", HEAD, "--base", "staging",
        "--route", approved["route"], "--method", approved["method"],
    ])
    assert helper.main() == 4
    result = json.loads(capsys.readouterr().out)
    assert (result["state"], result["reason"], result["detail"]) == ("stopped", "plan-changed", detail)
    assert result["in_queue"] is False
    assert not github.actions


def test_missing_queue_method_cannot_authorize_enqueue(helper: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    incomplete = queue(mergeQueue=None)
    github = serve(monkeypatch, helper, incomplete, queued())
    with pytest.raises(ValueError, match="queue method"):
        helper.plan(REPO, incomplete)
    with pytest.raises(ValueError, match="queue method"):
        helper.merge(REPO, 42, HEAD, "staging", 3600, route="queue", method="unknown")
    assert not github.actions


@pytest.mark.parametrize("missing", ["--route", "--method"])
def test_merge_requires_the_approved_plan(
    helper: ModuleType, monkeypatch: pytest.MonkeyPatch, missing: str,
) -> None:
    github = serve(monkeypatch, helper, pull())
    argv = ["merge-pr.py", "merge", "--repo", REPO, "--pr", "42", "--head", HEAD, "--base", "staging"]
    for flag, value in (("--route", "direct"), ("--method", "merge")):
        if flag != missing:
            argv += [flag, value]
    monkeypatch.setattr("sys.argv", argv)
    with pytest.raises(SystemExit) as error:
        helper.main()
    assert error.value.code == 2
    assert not github.actions


@pytest.mark.parametrize("harness", [".codex", ".agents"])
def test_skill_passes_the_approved_plan_to_the_merge(harness: str) -> None:
    text = (ROOT / harness / "skills/ship-staging/SKILL.md").read_text(encoding="utf-8")
    planned = text.index('"$MERGE_HELPER" plan ')
    merged = text.index('"$MERGE_HELPER" merge ')
    assert planned < text.index("MERGE_ROUTE=$(jq") < text.index("MERGE_METHOD=$(jq") < merged
    command = text[merged:text.index("|| rc=$?", merged)]
    assert '--route "$MERGE_ROUTE" --method "$MERGE_METHOD"' in command


def test_rebase_only_branch_refuses(helper: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    github = serve(monkeypatch, helper, pull(squashMergeAllowed=False))
    github.rules = [LINEAR]
    with pytest.raises(ValueError, match="neither"):
        helper.merge(REPO, 42, HEAD, "staging", 3600, **DIRECT)
    assert not github.actions


def test_queue_required_enqueues_at_the_approved_head(helper: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    github = serve(monkeypatch, helper, queue(), queued())
    result = helper.merge(REPO, 42, HEAD, "staging", 3600, route="queue", method="squash")
    assert (result["state"], result["route"], result["method"]) == ("queued", "queue", "squash")
    assert "merge_commit" not in result
    [action] = github.actions
    assert "enqueuePullRequest" in " ".join(action) and "expectedHeadOid" in " ".join(action)
    assert f"head={HEAD}" in action
    assert not {"--admin", "--auto"} & set(action)


@pytest.mark.parametrize(("state", "expected"), [(queued(), "queued"), (queue(**MERGED), "merged")])
def test_merge_never_repeats_a_queued_or_landed_merge(
    helper: ModuleType, monkeypatch: pytest.MonkeyPatch, state: dict[str, Any], expected: str,
) -> None:
    github = serve(monkeypatch, helper, state)
    assert helper.merge(REPO, 42, HEAD, "staging", 3600, **DIRECT)["state"] == expected
    assert not github.actions


@pytest.mark.parametrize("changes", [
    {"headRefOid": "b" * 40}, {"isDraft": True}, {"state": "CLOSED"}, {"baseRefName": "main"},
])
def test_merge_refuses_a_changed_pr(
    helper: ModuleType, monkeypatch: pytest.MonkeyPatch, changes: dict[str, Any],
) -> None:
    github = serve(monkeypatch, helper, pull(**changes))
    with pytest.raises(ValueError):
        helper.merge(REPO, 42, HEAD, "staging", 3600, **DIRECT)
    assert not github.actions


def test_failed_command_that_merged_is_merged(helper: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    github = serve(monkeypatch, helper, pull(), pull(**MERGED))
    github.action = subprocess.CompletedProcess(["gh"], 1, "", "could not delete local branch")
    assert helper.merge(REPO, 42, HEAD, "staging", 3600, **DIRECT)["state"] == "merged"


def test_failed_command_with_uncertain_outcome_stays_unconfirmed(
    helper: ModuleType, monkeypatch: pytest.MonkeyPatch,
) -> None:
    github = serve(monkeypatch, helper, queue())
    github.action = subprocess.CompletedProcess(["gh"], 1, "", "head sha mismatch")
    with pytest.raises(ValueError, match="Could not confirm"):
        helper.merge(REPO, 42, HEAD, "staging", 3600, **QUEUE)
    assert len(github.actions) == 1


@pytest.mark.parametrize(("later", "expected"), [(queued(), "queued"), (queue(**MERGED), "merged")])
def test_failed_command_observes_delayed_server_transition(
    helper: ModuleType, monkeypatch: pytest.MonkeyPatch, later: dict[str, Any], expected: str,
) -> None:
    github = serve(monkeypatch, helper, queue(), queue(), queue(), later)
    github.action = subprocess.CompletedProcess(["gh"], 1, "", "request timed out")
    assert helper.merge(REPO, 42, HEAD, "staging", 3600, **QUEUE)["state"] == expected
    assert len(github.actions) == 1


def test_unconfirmed_merge_is_not_reported_as_shipped(helper: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    serve(monkeypatch, helper, pull())
    with pytest.raises(ValueError, match="Could not confirm"):
        helper.merge(REPO, 42, HEAD, "staging", 3600, **DIRECT)


@pytest.mark.parametrize(("state", "reason", "in_queue"), [
    (removed(), "removed", False),
    (removed(mergeable="CONFLICTING"), "conflict", False),
    (queued(state="UNMERGEABLE"), "unmergeable", True),
    (queued(headRefOid="b" * 40), "head-changed", True),
    (removed(headRefOid="b" * 40), "head-changed", False),
    (queued(seconds=7200), "timeout", True),
    (queue(timelineItems={"nodes": [{"__typename": "AddedToMergeQueueEvent", "createdAt": ago(7200)}]}), "timeout", True),
    (queue(state="CLOSED"), "closed", False),
    (queue(), "not-queued", False),
])
def test_queue_exits_stop_with_a_reason(
    helper: ModuleType, monkeypatch: pytest.MonkeyPatch, state: dict[str, Any], reason: str, in_queue: bool,
) -> None:
    github = serve(monkeypatch, helper, state)
    result = helper.status(REPO, 42, HEAD, 3600)
    assert (result["state"], result["reason"], result["in_queue"]) == ("stopped", reason, in_queue)
    assert not github.actions


def test_merge_seen_between_updates_is_not_a_removal(helper: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    serve(monkeypatch, helper, removed(), queue(**MERGED))
    assert helper.status(REPO, 42, HEAD, 3600)["state"] == "merged"


def test_merge_of_another_head_is_flagged(helper: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    serve(monkeypatch, helper, queue(**MERGED, headRefOid="b" * 40))
    result = helper.status(REPO, 42, HEAD, 3600)
    assert result["state"] == "merged" and result["approved_head"] is False


def test_merged_status_preserves_the_target_branch(helper: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    serve(monkeypatch, helper, queue(**MERGED, baseRefName="main"))
    result = helper.status(REPO, 42, HEAD, 3600)
    assert result["state"] == "merged" and result["base_ref"] == "main"


def test_wait_survives_a_failed_read_and_returns_the_merge(
    helper: ModuleType, monkeypatch: pytest.MonkeyPatch,
) -> None:
    serve(monkeypatch, helper, queued(), None, queued(), queue(**MERGED))
    assert helper.wait(REPO, 42, HEAD, 3600, 30)["merge_commit"] == MERGE


def test_wait_gives_up_on_repeated_read_failures(helper: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    serve(monkeypatch, helper, None)
    with pytest.raises(ValueError):
        helper.wait(REPO, 42, HEAD, 3600, 30)


@pytest.mark.parametrize(("state", "code"), [(queue(**MERGED), 0), (None, 1), (queued(), 3), (removed(), 4)])
def test_exit_codes(
    helper: ModuleType, monkeypatch: pytest.MonkeyPatch, state: dict[str, Any] | None, code: int,
) -> None:
    serve(monkeypatch, helper, state)
    monkeypatch.setattr("sys.argv", ["merge-pr.py", "status", "--repo", REPO, "--pr", "42", "--head", HEAD])
    assert helper.main() == code


def test_helper_ships_to_both_harnesses() -> None:
    assert (ROOT / ".codex" / RELATIVE).read_bytes() == (ROOT / ".agents" / RELATIVE).read_bytes()
    manifest = yaml.safe_load((ROOT / "scripts/sync-targets.yml").read_text())
    for engine, harness in (("codex", ".codex"), ("gemini", ".agents")):
        targets = manifest["harnesses"][engine]["targets"]
        assert any(target["destination"] == f"{harness}/{RELATIVE}" for target in targets)
