"""Synthetic GitHub responses exercise the direct and queued merge paths without network access."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import textwrap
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
        "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN", "isMergeQueueEnabled": False, "isInMergeQueue": False,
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


def ship_config(methods: Any) -> str:
    return json.dumps({"schema_version": 1, "ship": {"merge_methods": methods}})


MERGED = {"state": "MERGED", "mergeCommit": {"oid": MERGE}}
def cleanup(helper: ModuleType) -> list[tuple[str, ...]]:
    return [("api", "graphql", "-f", f"query={helper.DELETE_HEAD}", "-f", "repo=R_1",
             "-f", "ref=refs/heads/fix/one", "-f", f"head={HEAD}")]


class GitHub:
    """Serves PR states in order, repeating the last, and records state-changing calls."""

    def __init__(self, *states: dict[str, Any] | None) -> None:
        self.states = list(states)
        self.rules: list[dict[str, Any]] | None = []
        self.config: str | None = None
        self.config_reply: subprocess.CompletedProcess[str] | None = None
        self.config_reads: list[tuple[str, ...]] = []
        self.action = subprocess.CompletedProcess(["gh"], 0, "{}", "")
        self.actions: list[tuple[str, ...]] = []
        self.pull: dict[str, Any] = {
            "merged": True,
            "head": {"ref": "fix/one", "sha": HEAD, "repo": {"full_name": REPO}},
            "base": {"ref": "staging", "repo": {"full_name": REPO, "default_branch": "main", "node_id": "R_1"}},
        }
        self.branch: dict[str, Any] = {"name": "fix/one", "protected": False, "commit": {"sha": HEAD}}
        self.shared = ""
        self.local: list[tuple[str, str]] = []

    def __call__(self, *args: str) -> subprocess.CompletedProcess[str]:
        if any("/rules/branches/" in arg for arg in args):
            if self.rules is None:
                return subprocess.CompletedProcess(["gh"], 1, "", "HTTP 403")
            return subprocess.CompletedProcess(["gh"], 0, json.dumps([self.rules]), "")
        if any(arg.startswith("file=") for arg in args):
            self.config_reads.append(args)
            blob = None if self.config is None else {"__typename": "Blob", "text": self.config, "isTruncated": False}
            body = {"data": {"repository": {"ref": {"target": {"oid": "d" * 40}}, "object": blob}}}
            return self.config_reply or subprocess.CompletedProcess(["gh"], 0, json.dumps(body), "")
        if any(arg.startswith("query=\nquery") for arg in args):
            state = self.states.pop(0) if len(self.states) > 1 else self.states[0]
            if state is None:
                return subprocess.CompletedProcess(["gh"], 1, "", "HTTP 502")
            repository = {key: state[key] for key in ("mergeCommitAllowed", "squashMergeAllowed")}
            body = {"data": {"repository": {**repository, "pullRequest": state}}}
            return subprocess.CompletedProcess(["gh"], 0, json.dumps(body), "")
        if args == ("api", f"repos/{REPO}/pulls/42"):
            return subprocess.CompletedProcess(["gh"], 0, json.dumps(self.pull), "")
        if args[1].startswith(f"repos/{REPO}/pulls?state=open&per_page=1&"):
            return subprocess.CompletedProcess(["gh"], 0, "[{}]" if self.shared and self.shared in args[1] else "[]", "")
        if args == ("api", f"repos/{REPO}/branches/fix%2Fone"):
            return subprocess.CompletedProcess(["gh"], "commit" not in self.branch, json.dumps(self.branch), "")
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

    def local_cleanup(ref: str, head: str) -> str:
        github.local.append((ref, head))
        return ""

    monkeypatch.setattr(helper, "local_cleanup", local_cleanup)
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
    assert github.actions == [
        ("pr", "merge", "42", "--repo", REPO, f"--{method}", "--match-head-commit", HEAD), *cleanup(helper),
    ]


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


def run(monkeypatch: pytest.MonkeyPatch, helper: ModuleType, command: str, *args: str) -> int:
    argv = ["merge-pr.py", command, "--repo", REPO, "--pr", "42", *args]
    if command == "merge":
        argv += ["--head", HEAD, "--base", "staging"]
    monkeypatch.setattr("sys.argv", argv)
    code = helper.main()
    assert isinstance(code, int)
    return code


@pytest.mark.parametrize(("state", "rules", "approved"), [
    (pull(), [LINEAR], ("direct", "squash")),
    (queue(), [], ("queue", "squash")),
    (queue(mergeQueue={"configuration": {"mergeMethod": "REBASE"}}), [], ("queue", "rebase")),
])
def test_an_unchanged_plan_outside_the_allowed_methods_is_refused(
    helper: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    state: dict[str, Any], rules: list[dict[str, Any]], approved: tuple[str, str],
) -> None:
    github = serve(monkeypatch, helper, state)
    github.rules = rules
    github.config = ship_config(["merge"])
    assert run(monkeypatch, helper, "plan") == 1
    captured = capsys.readouterr()
    assert not captured.out and "allows only merge" in captured.err
    assert run(monkeypatch, helper, "merge", "--route", approved[0], "--method", approved[1]) == 4
    result = json.loads(capsys.readouterr().out)
    assert (result["reason"], result["in_queue"]) == ("plan-refused", False)
    assert not github.actions


@pytest.mark.parametrize(("after", "rules"), [(pull(), [LINEAR]), (queue(), [])])
def test_a_plan_that_changes_to_a_forbidden_method_is_refused(
    helper: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    after: dict[str, Any], rules: list[dict[str, Any]],
) -> None:
    github = serve(monkeypatch, helper, pull(), after)
    github.config = ship_config(["merge"])
    assert run(monkeypatch, helper, "plan") == 0
    assert json.loads(capsys.readouterr().out) == DIRECT
    github.rules = rules
    assert run(monkeypatch, helper, "merge", "--route", "direct", "--method", "merge") == 4
    assert json.loads(capsys.readouterr().out)["reason"] == "plan-refused"
    assert not github.actions


@pytest.mark.parametrize(("state", "config"), [
    (pull(), None),
    (queue(), None),
    (queue(), json.dumps({"schema_version": 1})),
    (queue(), json.dumps({"schema_version": 1, "ship": {"on_ship": "none"}})),
    (pull(), ship_config(["merge"])),
    (queue(), ship_config(["merge", "squash"])),
])
def test_an_unset_or_matching_setting_changes_nothing(
    helper: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    state: dict[str, Any], config: str | None,
) -> None:
    github = serve(monkeypatch, helper, state)
    github.config = config
    assert run(monkeypatch, helper, "plan") == 0
    assert json.loads(capsys.readouterr().out) == (QUEUE if state["isMergeQueueEnabled"] else DIRECT)
    [read] = github.config_reads
    assert "file=refs/heads/staging:.activeloom-herd.json" in read


def reply(repository: Any, code: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(["gh"], code, json.dumps({"data": {"repository": repository}}), "HTTP 502")


REF = {"target": {"oid": "d" * 40}}


@pytest.mark.parametrize("broken", [
    reply({"ref": REF, "object": None}, 1),
    reply(None),
    reply({"ref": None, "object": None}),
    reply({"ref": REF, "object": {"__typename": "Tree"}}),
    reply({"ref": REF, "object": {"__typename": "Blob", "text": ship_config(["merge"]), "isTruncated": True}}),
    subprocess.CompletedProcess(["gh"], 0, "not JSON", ""),
    '{"merge_methods": ["merge"]}', '{"shipping": {"merge_methods": ["merge"]}}',
    '{"ship": {"merge_methods": ["merge"]}, "ship": {}}',
    '{"ship": {"merge_methods": ["merge"], "merge_methods": ["merge", "squash"]}}',
    "not JSON", "[]", '{"ship": []}', '{"ship": null}', '{"ship": {"merge_method": "merge"}}',
    *(ship_config(value) for value in (None, [], "merge", ["merge", "merge"], ["fast-forward"], ["merge", 1], [["merge"]])),
])
def test_an_unreadable_or_invalid_setting_refuses(
    helper: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    broken: str | subprocess.CompletedProcess[str],
) -> None:
    github = serve(monkeypatch, helper, pull())
    if isinstance(broken, str):
        github.config = broken
    else:
        github.config_reply = broken
    assert run(monkeypatch, helper, "plan") == 1
    assert not capsys.readouterr().out
    assert run(monkeypatch, helper, "merge", "--route", "direct", "--method", "merge") == 4
    assert json.loads(capsys.readouterr().out)["reason"] == "plan-refused"
    assert not github.actions


REQUIRED = ("--require-route", "direct", "--require-method", "merge")


@pytest.mark.parametrize(("state", "rules"), [
    (queue(), []),
    (queue(mergeQueue={"configuration": {"mergeMethod": "MERGE"}}), []),
    (pull(), [LINEAR]),
])
def test_a_route_that_changed_before_the_first_plan_fails_the_callers_requirement(
    helper: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    state: dict[str, Any], rules: list[dict[str, Any]],
) -> None:
    """The orchestrator saw direct/merge; both of the ship's own plans then agree on something else."""
    github = serve(monkeypatch, helper, pull(), state)
    assert run(monkeypatch, helper, "plan") == 0
    assert json.loads(capsys.readouterr().out) == DIRECT
    github.rules = rules
    assert run(monkeypatch, helper, "plan", *REQUIRED) == 1
    captured = capsys.readouterr()
    assert not captured.out and "requires direct/merge" in captured.err
    now = helper.plan(REPO, state)
    assert run(monkeypatch, helper, "merge", "--route", now["route"], "--method", now["method"], *REQUIRED) == 4
    assert json.loads(capsys.readouterr().out)["reason"] == "plan-refused"
    assert not github.actions


@pytest.mark.parametrize("states", [(queued(),), (pull(), queued())])
def test_a_queued_pr_does_not_satisfy_a_direct_requirement(
    helper: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    states: tuple[dict[str, Any], ...],
) -> None:
    serve(monkeypatch, helper, *states)
    assert run(monkeypatch, helper, "merge", "--route", "direct", "--method", "merge", *REQUIRED) == 4
    result = json.loads(capsys.readouterr().out)
    assert (result["reason"], result["in_queue"]) == ("plan-refused", True)


@pytest.mark.parametrize(("config", "extra"), [
    (ship_config(["merge"]), ()),
    (None, ("--require-method", "merge")),
    ("not JSON", ()),
])
def test_a_queued_pr_violating_policy_or_required_method_is_refused(
    helper: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    config: str | None, extra: tuple[str, ...],
) -> None:
    github = serve(monkeypatch, helper, queued())
    github.config = config
    assert run(monkeypatch, helper, "merge", "--route", "queue", "--method", "squash", *extra) == 4
    result = json.loads(capsys.readouterr().out)
    assert (result["reason"], result["in_queue"]) == ("plan-refused", True)
    assert not github.actions


def test_a_met_requirement_merges(helper: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    github = serve(monkeypatch, helper, pull(), pull(**MERGED))
    assert run(monkeypatch, helper, "merge", "--route", "direct", "--method", "merge", *REQUIRED) == 0
    assert github.actions == [
        ("api", "--method", "PUT", f"repos/{REPO}/pulls/42/merge", "-f", f"sha={HEAD}", "-f", "merge_method=merge"),
        *cleanup(helper),
    ]


@pytest.mark.parametrize(("pull_change", "branch", "expected", "actions"), [
    ({}, {}, "deleted", 1),
    ({"merged": False}, {}, "kept:", 0),
    ({}, {"name": "renamed"}, "kept:", 0),
    ({}, {"protected": None}, "kept:", 0),
    ({}, {"commit": {"sha": "b" * 40}}, "kept: it is protected or moved after the merge", 0),
    ({}, {"protected": True}, "kept: it is protected or moved after the merge", 0),
    ({"head": {"ref": "fix/one", "repo": {"full_name": "someone/fork"}}}, {}, "kept: the branch is in another repository", 0),
    ({"head": {"ref": "fix/one", "repo": None}}, {}, "kept: the branch is in another repository", 0),
    ({"head": {"ref": "main", "repo": {"full_name": REPO}, "sha": HEAD}}, {}, "kept: it is a long-lived branch", 0),
    ({"head": None}, {}, "kept: ", 0),
    ({"head": {"ref": "fix/one", "repo": {"full_name": REPO}, "sha": "b" * 40}}, {}, "kept: merge identity changed", 0),
    ({"base": {"ref": "other", "repo": {"full_name": REPO, "default_branch": "main", "node_id": "R_1"}}}, {},
     "kept: merge identity changed", 0),
    ({"head": {"ref": "fix/one", "repo": {"full_name": "example/moved"}, "sha": HEAD},
      "base": {"ref": "staging", "repo": {"full_name": "example/moved", "default_branch": "main", "node_id": "R_1"}}}, {},
     "kept: merge identity changed", 0),
])
@pytest.mark.parametrize("config", [None, ship_config(["merge"])])
def test_a_direct_merge_deletes_only_its_own_unchanged_branch(
    helper: ModuleType, monkeypatch: pytest.MonkeyPatch,
    pull_change: dict[str, Any], branch: dict[str, Any], expected: str, actions: int, config: str | None,
) -> None:
    github = serve(monkeypatch, helper, pull(), pull(**MERGED))
    github.config = config
    github.pull.update(pull_change)
    github.branch.update(branch)
    result = helper.merge(REPO, 42, HEAD, "staging", 3600, **DIRECT)
    assert (result["state"], result["merge_commit"]) == ("merged", MERGE)
    assert result["branch_cleanup"].startswith(expected)
    assert github.actions[1:] == (cleanup(helper) if actions else [])
    assert github.local == ([("refs/heads/fix/one", HEAD)] if actions else [])
    assert "beforeOid: $head" in helper.DELETE_HEAD
    assert 'afterOid: "' + "0" * 40 + '"' in helper.DELETE_HEAD


@pytest.mark.parametrize("shared", ["&base=fix%2Fone", "&head=example%3Afix%2Fone"])
@pytest.mark.parametrize("config", [None, ship_config(["merge"])])
def test_keep_a_branch_used_by_another_pr(
    helper: ModuleType, monkeypatch: pytest.MonkeyPatch, shared: str, config: str | None,
) -> None:
    github = serve(monkeypatch, helper, pull(), pull(**MERGED))
    github.config = config
    github.shared = shared
    result = helper.merge(REPO, 42, HEAD, "staging", 3600, **DIRECT)
    assert result["branch_cleanup"].startswith("kept: shared")
    assert len(github.actions) == 1


@pytest.mark.parametrize(("ref", "config"), [
    *((name, None) for name in (
        "main", "master", "trunk", "develop", "dev", "production", "prod", "release", "Release/2.0", "releases/2",
    )),
    # The default branch, whatever its name.
    ("next", None),
    ("live", '{"promotion": {"production_branch": "live"}}'), ("trains", '{"integration_branch": "trains"}'),
])
def test_an_unprotected_long_lived_head_is_kept(
    helper: ModuleType, monkeypatch: pytest.MonkeyPatch, ref: str, config: str | None,
) -> None:
    github = serve(monkeypatch, helper, pull(), pull(**MERGED))
    github.config = config
    github.pull["head"]["ref"] = ref
    github.pull["base"]["repo"]["default_branch"] = "next" if ref == "next" else "staging"
    result = helper.merge(REPO, 42, HEAD, "staging", 3600, **DIRECT, require_route="direct")
    assert result["branch_cleanup"] == "kept: it is a long-lived branch"
    assert len(github.actions) == 1 and not github.local
    assert all("ref=refs/heads/staging" in read for read in github.config_reads)


@pytest.mark.parametrize("payload", [
    {"data": {"repository": {"ref": REF, "object": None}}, "errors": [{"message": "transient"}]},
    {"data": {"repository": {"ref": None, "object": None}}},
    {"data": {"repository": {"ref": REF, "object": {"__typename": "Blob", "text": "{}", "isTruncated": True}}}},
])
def test_long_lived_keeps_branch_on_partial_or_truncated_config_reply(
    helper: ModuleType, monkeypatch: pytest.MonkeyPatch, payload: dict[str, Any],
) -> None:
    github = serve(monkeypatch, helper, pull(), pull(**MERGED))
    reply = subprocess.CompletedProcess(["gh"], 0, json.dumps(payload), "")

    def gh(*args: str) -> subprocess.CompletedProcess[str]:
        if github.actions and any(arg.startswith("file=") for arg in args):
            return reply
        return github(*args)

    monkeypatch.setattr(helper, "gh", gh)
    result = helper.merge(REPO, 42, HEAD, "staging", 3600, **DIRECT, require_route="direct")
    assert result["branch_cleanup"].startswith("kept: ")
    assert len(github.actions) == 1 and not github.local


@pytest.mark.parametrize("config", [None, ship_config(["merge"])])
def test_cleanup_needs_the_approved_head_and_a_confirmed_request(
    helper: ModuleType, monkeypatch: pytest.MonkeyPatch, config: str | None,
) -> None:
    github = serve(monkeypatch, helper, pull(), pull(**{**MERGED, "headRefOid": "b" * 40}))
    github.config = config
    assert "branch_cleanup" not in helper.merge(REPO, 42, HEAD, "staging", 3600, **DIRECT)
    github = serve(monkeypatch, helper, pull(), pull(**MERGED))
    github.config = config
    github.action = subprocess.CompletedProcess(["gh"], 1, "", "HTTP 502")
    result = helper.merge(REPO, 42, HEAD, "staging", 3600, **DIRECT)
    assert (result["state"], result["branch_cleanup"]) == ("merged", "kept: the merge request was not confirmed: HTTP 502")
    assert len(github.actions) == 1 and not github.local


@pytest.mark.parametrize(("branch", "expected"), [
    ({"status": "500"}, "kept: unreadable"), ({"status": "404"}, "already deleted"),
])
def test_only_a_missing_branch_counts_as_deleted(
    helper: ModuleType, monkeypatch: pytest.MonkeyPatch, branch: dict[str, Any], expected: str,
) -> None:
    github = serve(monkeypatch, helper, pull(), pull(**MERGED))
    github.config = ship_config(["merge"])
    github.branch = branch
    assert helper.merge(REPO, 42, HEAD, "staging", 3600, **DIRECT)["branch_cleanup"] == expected
    assert bool(github.local) == (expected == "already deleted")


def test_cleanup_failures_are_reported(
    helper: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    assert helper.local_cleanup("refs/heads/fix/one", HEAD).startswith("; local branch kept: ")

    def slow(*args: str) -> None:
        raise subprocess.TimeoutExpired(["gh"], 120)

    monkeypatch.setattr(helper, "gh", slow)
    assert helper.delete_branch(REPO, 42, HEAD, "staging").startswith("kept: TimeoutExpired")


@pytest.mark.parametrize(("tip", "checkout"), [(HEAD, ""), (HEAD, "/project"), ("b" * 40, "")])
def test_local_cleanup_checks_worktrees_and_tip(
    helper: ModuleType, monkeypatch: pytest.MonkeyPatch, tip: str, checkout: str,
) -> None:
    calls = []
    ref = "refs/heads/fix/one"

    def git(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, f"{ref} {tip} {checkout}\n", "")

    monkeypatch.setattr(helper.subprocess, "run", git)
    result = helper.local_cleanup(ref, HEAD)
    if checkout or tip != HEAD:
        assert "kept" in result and len(calls) == 1
    else:
        assert not result and calls[1:] == [["git", "update-ref", "--no-deref", "-d", ref, HEAD]]


def test_local_cleanup_in_a_real_repository(
    helper: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    def git(*args: str) -> str:
        identity = ("-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false")
        return subprocess.run(
            ["git", *identity, *args], cwd=tmp_path, check=True, capture_output=True, text=True,
        ).stdout.strip()

    git("init", "-q", "-b", "main")
    git("commit", "-q", "--allow-empty", "-m", "one")
    head = git("rev-parse", "HEAD")
    git("branch", "fix/one")
    git("worktree", "add", "-q", str(tmp_path / "linked"), "fix/one")
    monkeypatch.chdir(tmp_path)
    ref = "refs/heads/fix/one"
    assert "checked out" in helper.local_cleanup(ref, head)
    git("worktree", "remove", str(tmp_path / "linked"))
    lock = tmp_path / ".git" / f"{ref}.lock"
    lock.touch()
    assert "lock" in helper.local_cleanup(ref, head) and git("rev-parse", ref) == head
    lock.unlink()
    assert helper.local_cleanup(ref, head) == ""
    assert not git("for-each-ref", ref)


def test_a_failed_branch_cleanup_keeps_the_merge(helper: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    github = serve(monkeypatch, helper, pull(), pull(**MERGED))
    github.config = ship_config(["merge"])

    def gh(*args: str) -> subprocess.CompletedProcess[str]:
        if "query=" + helper.DELETE_HEAD in args:
            return subprocess.CompletedProcess(["gh"], 1, "", "HTTP 403")
        return github(*args)

    monkeypatch.setattr(helper, "gh", gh)
    result = helper.merge(REPO, 42, HEAD, "staging", 3600, **DIRECT)
    assert (result["state"], result["branch_cleanup"]) == ("merged", "kept: HTTP 403")
    github.branch = {"status": "404", "message": "Branch not found"}
    monkeypatch.setattr(helper, "gh", github)
    github.states = [pull(), pull(**MERGED)]
    assert helper.merge(REPO, 42, HEAD, "staging", 3600, **DIRECT)["branch_cleanup"] == "already deleted"


def test_policy_constrained_merge_cannot_fall_back_to_queue(helper: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    github = serve(monkeypatch, helper, pull(), queue())
    github.config = ship_config(["merge"])
    github.action = subprocess.CompletedProcess(["gh"], 1, "", "queue required")
    with pytest.raises(ValueError, match="queue required"):
        helper.merge(REPO, 42, HEAD, "staging", 3600, **DIRECT)
    assert len(github.actions) == 1
    assert github.actions[0][:3] == ("api", "--method", "PUT")
    with pytest.raises(helper.PlanRefused, match="allows only merge"):
        helper.plan(REPO, queue())


@pytest.mark.parametrize("state", [pull(baseRefName="other"), pull(headRefOid="new"), pull(state="CLOSED")])
def test_pinned_plan_refuses_drift(helper: ModuleType, monkeypatch: pytest.MonkeyPatch, state: dict[str, Any]) -> None:
    github = serve(monkeypatch, helper, state)
    assert run(monkeypatch, helper, "plan", "--head", HEAD, "--base", "staging") == 1
    assert not github.actions


@pytest.mark.parametrize("state", [queued(), queue(**MERGED)])
def test_a_settled_pr_can_still_be_planned_unless_a_direct_merge_is_required(
    helper: ModuleType, monkeypatch: pytest.MonkeyPatch, state: dict[str, Any],
) -> None:
    github = serve(monkeypatch, helper, state)
    pinned = ("--head", HEAD, "--base", "staging")
    assert run(monkeypatch, helper, "plan", *pinned) == 0
    assert run(monkeypatch, helper, "plan", *pinned, "--require-route", "direct") == 1
    assert run(monkeypatch, helper, "plan", "--require-route", "direct") == 1
    with pytest.raises(helper.PlanRefused):
        helper.plan(REPO, state, require_route="direct")
    assert not github.actions


@pytest.mark.parametrize("external_first", [True, False])
def test_external_merge_cannot_confirm_a_direct_request(
    helper: ModuleType, monkeypatch: pytest.MonkeyPatch, external_first: bool,
) -> None:
    states = [queue(**MERGED)] if external_first else [pull(), queue(**MERGED)]
    github = serve(monkeypatch, helper, *states)
    github.action = subprocess.CompletedProcess(["gh"], 1, "", "already merged")
    assert run(monkeypatch, helper, "merge", "--route", "direct", "--method", "merge", *REQUIRED) == 1
    assert len(github.actions) == (0 if external_first else 1)


@pytest.mark.parametrize("status", ["BLOCKED", "BEHIND", "UNSTABLE", "UNKNOWN", None])
def test_a_constrained_direct_merge_stops_unless_the_merge_state_is_clean(
    helper: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], status: str | None,
) -> None:
    github = serve(monkeypatch, helper, pull(mergeStateStatus=status))
    github.config = ship_config(["merge"])
    assert run(monkeypatch, helper, "merge", "--route", "direct", "--method", "merge") == 4
    assert json.loads(capsys.readouterr().out)["reason"] == "not-mergeable"
    assert not github.actions


@pytest.mark.parametrize("status", ["BLOCKED", "BEHIND", "UNSTABLE", "UNKNOWN", None])
def test_without_a_constraint_gh_decides_on_the_merge_state(
    helper: ModuleType, monkeypatch: pytest.MonkeyPatch, status: str | None,
) -> None:
    github = serve(monkeypatch, helper, pull(mergeStateStatus=status), pull(**MERGED))
    assert run(monkeypatch, helper, "merge", "--route", "direct", "--method", "merge") == 0
    action, *actions = github.actions
    assert action[:2] == ("pr", "merge")
    assert "--delete-branch" not in action and actions == cleanup(helper)


def test_a_required_method_alone_uses_the_direct_request(helper: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    github = serve(monkeypatch, helper, pull(), pull(**MERGED))
    assert run(monkeypatch, helper, "merge", *("--route", "direct", "--method", "merge"), "--require-method", "merge") == 0
    action, *actions = github.actions
    assert actions == cleanup(helper)
    assert action[:3] == ("api", "--method", "PUT")


def test_a_required_direct_plan_refuses_a_pr_merged_without_a_queue(
    helper: ModuleType, monkeypatch: pytest.MonkeyPatch,
) -> None:
    serve(monkeypatch, helper, pull(**MERGED))
    with pytest.raises(helper.PlanRefused, match="outside this ship"):
        helper.plan(REPO, pull(**MERGED), require_route="direct")


def test_a_failed_setting_read_after_our_enqueue_still_reports_queued(
    helper: ModuleType, monkeypatch: pytest.MonkeyPatch,
) -> None:
    github = serve(monkeypatch, helper, queue(), queued())

    def gh(*args: str) -> subprocess.CompletedProcess[str]:
        if github.actions:
            github.config_reply = subprocess.CompletedProcess(["gh"], 1, "", "HTTP 502")
        return github(*args)

    monkeypatch.setattr(helper, "gh", gh)
    assert run(monkeypatch, helper, "merge", "--route", "queue", "--method", "squash") == 3


def test_a_queue_that_changed_method_after_our_enqueue_is_checked_again(
    helper: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    changed = queued(mergeQueue={"configuration": {"mergeMethod": "MERGE"}})
    github = serve(monkeypatch, helper, queue(), changed)
    github.config = ship_config(["squash"])
    assert run(monkeypatch, helper, "merge", "--route", "queue", "--method", "squash") == 4
    assert json.loads(capsys.readouterr().out)["reason"] == "plan-refused"


def test_a_setting_read_that_times_out_on_a_queued_pr_is_refused(
    helper: ModuleType, monkeypatch: pytest.MonkeyPatch,
) -> None:
    github = serve(monkeypatch, helper, queued())

    def gh(*args: str) -> subprocess.CompletedProcess[str]:
        if any(arg.startswith("file=") for arg in args):
            raise subprocess.TimeoutExpired("gh", 120)
        return github(*args)

    monkeypatch.setattr(helper, "gh", gh)
    assert run(monkeypatch, helper, "merge", "--route", "queue", "--method", "squash") == 4


@pytest.mark.parametrize("harness", [".codex", ".agents"])
@pytest.mark.parametrize(("options", "code", "kept"), [
    ("--yes", 0, ""),
    ("--yes --require-route direct --no-wait", 0, "--require-route direct"),
    ("--require-route=direct --require-method=merge", 0, "--require-route=direct --require-method=merge"),
    ("--require-rout direct", 1, ""), ("--require-route", 1, ""),
])
def test_the_skill_never_drops_a_required_plan(harness: str, options: str, code: int, kept: str) -> None:
    text = (ROOT / harness / "skills/ship-staging/SKILL.md").read_text(encoding="utf-8")
    parse = re.search(r"```bash\n(.*?)```", text, re.DOTALL)
    assert parse
    script = f"set -- 42 {options}\n{parse[1]}\necho \"${{REQUIRED_PLAN[*]}}\""
    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=False)
    assert (result.returncode, result.stdout.strip()) == (code, kept)
    assert subprocess.run(["bash", "-c", parse[1]], capture_output=True, check=False).returncode == 1
    guard = re.search(r"declare -p REQUIRED_PLAN .*", text)
    assert guard and text.count(guard[0]) == 2
    assert subprocess.run(["bash", "-c", guard[0]], capture_output=True, check=False).returncode == 1
    assert subprocess.run(["bash", "-c", f"REQUIRED_PLAN=(); {guard[0]}"], check=False).returncode == 0


def test_the_helper_knows_the_ship_keys_herd_config_accepts(helper: ModuleType) -> None:
    schema = json.loads((ROOT / "prompts/skills/hreview/scripts/herd-config.schema.json").read_text())
    ship = schema["properties"]["ship"]["properties"]
    assert helper.SHIP_KEYS == set(ship)
    assert list(helper.METHODS) == ship["merge_methods"]["items"]["enum"]


FAKE_GH = """#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
with open(os.environ["GH_LOG"], "a") as log:
    log.write(" ".join(args[:2]) + "\\n")
if args[:2] == ["pr", "view"]:
    print(os.environ["GH_VIEW"])
elif any(arg.startswith("file=") for arg in args):
    print(os.environ["GH_CONFIG"])
elif args[:2] == ["api", "graphql"]:
    print(os.environ["GH_STATE"])
elif args[0] == "api":
    print("[[]]")
else:
    sys.exit(1)
"""


@pytest.mark.parametrize("harness", [".codex", ".agents"])
@pytest.mark.parametrize(("config", "required", "draft", "readied"), [
    (None, "", True, True), (None, "", False, False),
    (None, f"--require-head {HEAD}", True, True),
    (None, "--require-head=" + "b" * 40, True, False),
    (ship_config(["merge"]), "", True, False), (None, " ".join(REQUIRED), True, False),
])
def test_the_skill_refuses_a_forbidden_plan_before_it_changes_a_draft(
    tmp_path: Path, harness: str, config: str | None, required: str, draft: bool, readied: bool,
) -> None:
    text = (ROOT / harness / "skills/ship-staging/SKILL.md").read_text(encoding="utf-8")
    step = text[text.index("\n3. Fetch PR state"):text.index("\n4. Refuse")]
    block = re.search(r"```bash\n(.*?)```", step, re.DOTALL)
    assert block
    gh = tmp_path / "gh"
    gh.write_text(FAKE_GH, encoding="utf-8")
    gh.chmod(0o755)
    state = queue(isDraft=draft)
    allowed = {key: state[key] for key in ("mergeCommitAllowed", "squashMergeAllowed")}
    blob = None if config is None else {"__typename": "Blob", "text": config, "isTruncated": False}
    log = tmp_path / "log"
    parse = re.search(r"```bash\n(.*?)```", text, re.DOTALL)
    assert parse
    prelude = f"CURRENT_REPO={REPO}\nMERGE_HELPER={ROOT / harness / RELATIVE}\nset -- 42 --yes {required}\n{parse[1]}"
    result = subprocess.run(
        ["bash", "-c", prelude + textwrap.dedent(block[1]).replace("<pr>", "42")],
        capture_output=True, text=True, check=False, cwd=tmp_path,
        env={
            **os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}", "GH_LOG": str(log),
            "GH_VIEW": json.dumps(state),
            "GH_STATE": json.dumps({"data": {"repository": {**allowed, "pullRequest": state}}}),
            "GH_CONFIG": json.dumps({"data": {"repository": {"ref": REF, "object": blob}}}),
        },
    )
    # The fake refuses `pr ready`, so every case stops there at the latest.
    assert result.returncode == 1
    assert ("pr ready" in log.read_text().splitlines()) is readied, result.stderr


@pytest.mark.parametrize("harness", [".codex", ".agents"])
@pytest.mark.parametrize("fresh", [None, QUEUE, {"route": "direct", "method": "squash"}, DIRECT])
def test_record_requires_a_fresh_matching_plan(harness: str, fresh: dict[str, str] | None) -> None:
    text = (ROOT / harness / "skills/ship-staging/SKILL.md").read_text(encoding="utf-8")
    step = text[text.index("CURRENT_PLAN=$("):text.index("   NOTIFICATION_ID=$(jq")]
    prelude = """
    REQUIRED_PLAN=(--require-route direct --require-method merge)
    MERGE_ROUTE=direct MERGE_METHOD=merge
    python3() {
      if [[ $2 == record ]]; then echo recorded >&2; return 1; fi
      [[ $2 == plan && $* == *'--require-route direct --require-method merge' && $FRESH ]] || return 1
      echo "$FRESH"
    }
    """
    result = subprocess.run(
        ["bash", "-c", prelude + step.replace("<pr>", "42")],
        env={**os.environ, "FRESH": json.dumps(fresh) if fresh else ""},
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 1
    assert ("recorded" in result.stderr) == (fresh == DIRECT), result.stderr


@pytest.mark.parametrize("harness", [".codex", ".agents"])
def test_skill_passes_the_approved_plan_to_the_merge(harness: str) -> None:
    text = (ROOT / harness / "skills/ship-staging/SKILL.md").read_text(encoding="utf-8")
    planned = text.index('"$MERGE_HELPER" plan ')
    merged = text.index('"$MERGE_HELPER" merge ')
    assert planned < text.index("MERGE_ROUTE=$(jq") < text.index("MERGE_METHOD=$(jq") < merged
    command = text[merged:text.index("|| rc=$?", merged)]
    assert '--route "$MERGE_ROUTE" --method "$MERGE_METHOD" "${REQUIRED_PLAN[@]}"' in command
    recheck = text.index('"$MERGE_HELPER" plan ', planned + 1)
    record = text.index('"$OUTBOX" record ')
    assert planned < text.index("gh pr ready <pr>") < recheck < record < merged
    assert '"${REQUIRED_PLAN[@]}"' in text[recheck:record]


@pytest.mark.parametrize("harness", [".claude", ".codex", ".agents"])
def test_horch_requires_a_direct_merge_commit_for_a_zero_file_ship(harness: str) -> None:
    text = (ROOT / harness / "skills/horch/SKILL.md").read_text(encoding="utf-8")
    assert f"`{' '.join(REQUIRED)}`" in text
    assert "`--require-head <head>`" in text
    gate = text[text.index("**zero-file alternative:**"):text.index("a draft may be marked ready")]
    assert 'merge-pr.py plan' in gate and " ".join(REQUIRED) in gate
    loop = (ROOT / harness / "skills/hloop/SKILL.md").read_text(encoding="utf-8")
    assert loop.index("merge-pr.py plan") < loop.index("gh pr ready <pr>")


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
