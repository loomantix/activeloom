"""Contract for `waiting.py reconcile`, cleared records, the v2 ledger and `list` source context (#768)."""

from __future__ import annotations

import json
import re
import textwrap
import time
from pathlib import Path
from typing import Any

import pytest

from tests.test_horch_waiting import HEAD, MERGE, REPO, WS_ID, Env, out, wt

OTHER = "b" * 40
HORCH = {"pane_id": "w9:p1", "name": "demo-horch", "workspace_id": WS_ID}
QUESTION = ["--kind", "question", "--reason", "session-question", "--target-type", "workspace",
            "--source", "pr7-herder", "--pane", "w9:p3"]
RESULT_KEYS = {"resolved", "open", "superseded", "activity", "unverifiable", "manual", "cleared", "next_cursor",
               "badge", "count"}


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Env:
    return Env(tmp_path, monkeypatch)


def agent(seq: int, status: str = "blocked", name: str = "pr7-herder", **extra: Any) -> dict[str, Any]:
    return {"pane_id": "w9:p3", "name": name, "workspace_id": WS_ID, "state_change_seq": seq,
            "agent_status": status, **extra}


def pr(state: str = "OPEN", head: str = HEAD, **extra: Any) -> dict[str, Any]:
    return {"state": state, "title": "T", "headRefOid": head, "isDraft": True, "mergeable": "CONFLICTING",
            "mergeStateStatus": "DIRTY", **extra}


class Helpers:
    """Fake `herd-config.py` ($C) and `local-review-handoff.py` ($H): each replies from a JSON table by subcommand."""

    def __init__(self, tmp: Path):
        self.table = tmp / "helpers.json"
        self.log = tmp / "helpers.log"
        self.table.write_text("{}")
        self.config = tmp / "herd-config.py"
        self.handoff = tmp / "local-review-handoff.py"
        for path in (self.config, self.handoff):
            path.write_text(textwrap.dedent(f"""
                import json, sys
                with open({str(self.log)!r}, "a") as log:
                    log.write({path.name!r} + " " + " ".join(sys.argv[1:]) + "\\n")
                reply = json.load(open({str(self.table)!r})).get({path.name!r} + ":" + sys.argv[1])
                if reply is None:
                    sys.exit(9)
                print(json.dumps(reply[1]))
                sys.exit(reply[0])
                """))

    def set(self, **replies: tuple[int, Any]) -> None:
        """Keys like `handoff_run_state` or `config_check_restart`."""
        table = {}
        for key, reply in replies.items():
            script, command = key.split("_", 1)
            name = self.config.name if script == "config" else self.handoff.name
            table[f"{name}:{command.replace('_', '-')}"] = list(reply)
        self.table.write_text(json.dumps(table))

    def args(self) -> list[str]:
        return ["--herd-config", str(self.config), "--handoff", str(self.handoff)]

    def calls(self) -> list[str]:
        return self.log.read_text().splitlines() if self.log.exists() else []


@pytest.fixture
def helpers(tmp_path: Path) -> Helpers:
    return Helpers(tmp_path)


def run_state(run_id: str | None = "run-2", state: str = "active", **extra: Any) -> tuple[int, Any]:
    return 0, {"run_id": run_id, "state": state, "transition_required": False, "scope_decision_required": False,
               **extra}


def reconcile(env: Env, *extra: str, code: int = 0) -> dict[str, Any]:
    done = env.writer("reconcile", *extra)
    assert done.returncode == code, done.stdout + done.stderr
    result: dict[str, Any] = json.loads(done.stdout)
    return result


def ledger(env: Env) -> dict[str, Any]:
    data: dict[str, Any] = json.loads((env.state() / "waiting.json").read_text())
    return data


def outcome(result: dict[str, Any], identifier: str) -> tuple[str, str]:
    for key in ("resolved", "open", "superseded", "activity", "unverifiable", "manual"):
        for entry in result[key]:
            if entry["id"] == identifier:
                return key, entry["code"]
    raise AssertionError(f"{identifier} not reported")


def raise_pr(env: Env, reason: str, *extra: str, target: int = 7, head: str | None = HEAD) -> str:
    kind = wt.REASONS[reason][0]
    args = ["--kind", kind, "--reason", reason, "--target-type", "pr", "--target", str(target)]
    if head:
        args += ["--head", head]
    identifier: str = out(env.raise_item(*args, *extra))["id"]
    return identifier


# --- the settle table -------------------------------------------------------------


def test_every_reason_has_a_settle_rule_and_only_two_are_manual() -> None:
    assert set(wt.SETTLE) == set(wt.REASONS)
    manual = set()
    for reason, rule in wt.SETTLE.items():
        match = wt.CHECK_RULE_RE.fullmatch(rule)
        assert match, (reason, rule)
        if match.group(1):
            assert match.group(1) in wt.CHECKS, reason
        if match.group(2):
            assert match.group(2) in wt.MANUAL_CODES, reason
            manual.add(reason)
    assert manual == {"manual-deploy", "post-ship-failed"}
    assert {reason for reason, rule in wt.SETTLE.items() if rule == wt.TRANSITION} == {"scope-needed"}
    assert set(wt.CHECKS) == {rule.split(":", 1)[1] for rule in wt.SETTLE.values() if rule.startswith("check:")}


def test_reconcile_output_keys_are_pinned(env: Env, helpers: Helpers) -> None:
    """Display text (titles, tab labels) never reaches reconcile output: a new key fails here first."""
    env.set_agents([HORCH, agent(5)])
    env.raise_item(*QUESTION)
    merged = raise_pr(env, "merge-ready")
    idle = raise_pr(env, "human-glance", target=8)
    env.raise_item("--kind", "question", "--reason", "scope-needed", "--target-type", "workspace")
    env.set_agents([HORCH, agent(6, "idle")])
    env.gh_reply.write_text(json.dumps({"p7": pr("MERGED"), "p8": pr(head=OTHER)}))
    result = reconcile(env, *helpers.args())
    assert set(result) == RESULT_KEYS
    assert [set(entry) for entry in result["resolved"]] == [{"id", "code", "reopened"}]
    assert [set(entry) for entry in result["activity"]] == [{"id", "code", "revision", "observed_seq"}]
    for key in ("open", "superseded", "unverifiable", "manual"):
        assert all(set(entry) == {"id", "code"} for entry in result[key]), key
        assert all(entry["code"] in wt.OUTCOME_CODES[key] for entry in result[key]), key
    assert set(result["cleared"][0]) == wt.CLEARED_FIELDS
    assert result["resolved"][0]["id"] == merged and outcome(result, idle) == ("superseded", "head-moved")
    assert "title" not in json.dumps(result) and "tab_label" not in json.dumps(result)


# --- questions --------------------------------------------------------------------


def test_raise_records_the_source_pane_seq_and_keeps_the_baseline(env: Env) -> None:
    env.set_agents([HORCH, agent(5)])
    env.raise_item(*QUESTION)
    assert ledger(env)["items"][0]["state_change_seq"] == 5
    env.set_agents([HORCH, agent(9)])
    env.raise_item(*QUESTION)
    assert ledger(env)["items"][0]["state_change_seq"] == 5
    env.set_agents([HORCH, agent(9, pane_id="w9:p4")])
    env.raise_item(*QUESTION[:-1], "w9:p4")
    assert ledger(env)["items"][0]["state_change_seq"] == 9


def test_raise_without_readable_herdr_stores_no_baseline_until_a_later_raise(env: Env) -> None:
    env.set_agents(None)
    identifier = out(env.raise_item(*QUESTION))["id"]
    assert ledger(env)["items"][0]["state_change_seq"] is None
    env.set_agents([HORCH, agent(9, "working")])
    assert outcome(reconcile(env), identifier) == ("unverifiable", "no-baseline")
    env.set_agents([HORCH, agent(4)])
    env.raise_item(*QUESTION)
    assert ledger(env)["items"][0]["state_change_seq"] == 4


@pytest.mark.parametrize(("agents", "expected"), [
    ([HORCH, agent(5)], ("open", "waiting")),
    ([HORCH, agent(6, "blocked")], ("open", "waiting")),
    ([HORCH, agent(6, "working")], ("resolved", "working-again")),
    ([HORCH, agent(6, "idle")], ("activity", "pane-activity")),
    ([HORCH, agent(6, "done")], ("activity", "pane-activity")),
    ([HORCH], ("resolved", "source-lost")),
    # horch renames a `user-<k>` session once identified: a live pane ID is never a lost source.
    ([HORCH, agent(6, "working", name="someone-else")], ("unverifiable", "source-mismatch")),
    (None, ("unverifiable", "herdr-unavailable")),
])
def test_question_settles_only_on_work_or_a_lost_source(env: Env, agents: Any, expected: tuple[str, str]) -> None:
    env.set_agents([HORCH, agent(5)])
    identifier = out(env.raise_item(*QUESTION))["id"]
    env.set_agents(agents)
    result = reconcile(env)
    assert outcome(result, identifier) == expected
    remaining = [item["id"] for item in ledger(env)["items"]]
    assert remaining == ([] if expected[0] == "resolved" else [identifier])
    if expected[0] == "activity":
        assert result["activity"][0]["observed_seq"] == 6
        assert result["activity"][0]["revision"] == ledger(env)["items"][0]["revision"]


# --- head drift, closure, cleared records -----------------------------------------


def test_head_move_supersedes_but_ready_and_merge_win(env: Env) -> None:
    glance = raise_pr(env, "human-glance")
    ship = raise_pr(env, "ship-blocked")
    merged = raise_pr(env, "merge-ready", target=8)
    env.gh_reply.write_text(json.dumps({"p7": pr(head=OTHER), "p8": pr("MERGED", head=OTHER)}))
    result = reconcile(env)
    assert outcome(result, glance) == ("superseded", "head-moved")
    assert outcome(result, ship) == ("superseded", "head-moved")
    assert outcome(result, merged) == ("resolved", "target-closed")
    env.gh_reply.write_text(json.dumps({"p7": pr(head=OTHER, isDraft=False)}))
    assert outcome(reconcile(env), glance) == ("resolved", "pr-ready")
    assert [item["id"] for item in ledger(env)["items"]] == [ship]


@pytest.mark.parametrize(("node", "expected"), [
    (pr(mergeable="UNKNOWN"), ("open", "waiting")),
    (pr(mergeable="MERGEABLE"), ("resolved", "mergeable")),
    (pr(mergeable="MERGEABLE", head=OTHER), ("superseded", "head-moved")),
])
def test_merge_conflict_needs_explicit_mergeable_at_the_recorded_head(env: Env, node: dict[str, Any],
                                                                       expected: tuple[str, str]) -> None:
    identifier = raise_pr(env, "merge-conflict")
    env.gh_reply.write_text(json.dumps({"p7": node}))
    assert outcome(reconcile(env), identifier) == expected


def test_survivors_and_transitions_are_never_cleared(env: Env) -> None:
    deploy = raise_pr(env, "manual-deploy")
    failed = raise_pr(env, "post-ship-failed")
    scope = out(env.raise_item("--kind", "question", "--reason", "scope-needed", "--target-type", "workspace"))["id"]
    promote = out(env.raise_item("--kind", "promotion", "--reason", "promotion-approval",
                                 "--target-type", "workspace"))["id"]
    env.gh_reply.write_text(json.dumps({"p7": pr("MERGED")}))
    result = reconcile(env)
    assert {entry["id"]: entry["code"] for entry in result["manual"]} == {
        deploy: "no-resurface", failed: "no-resurface", scope: "transition", promote: "transition"}
    assert len(ledger(env)["items"]) == 4


def test_automatic_clear_leaves_a_record_and_a_reopen_restores_it_for_good(env: Env) -> None:
    identifier = raise_pr(env, "merge-ready")
    data = ledger(env)
    data["items"][0]["since"] = data["items"][0]["seen"] = "2026-01-01T00:00:00Z"
    (env.state() / "waiting.json").write_text(json.dumps(data))
    env.gh_reply.write_text(json.dumps({"p7": pr("MERGED")}))
    result = reconcile(env)
    assert result["count"] == 0
    record = result["cleared"][0]
    assert {key: record[key] for key in ("id", "reason", "target_type", "target", "since", "code", "reported")} == {
        "id": identifier, "reason": "merge-ready", "target_type": "pr", "target": 7,
        "since": "2026-01-01T00:00:00Z", "code": "target-closed", "reported": False}
    inbox = env.listed()
    assert inbox["cleared"][0]["id"] == identifier
    assert "CLEARED AUTOMATICALLY" in env.run("list").stdout

    reopened = out(env.raise_item(*MERGE, "--reopen"))
    assert reopened["status"] == "reopened"
    item = ledger(env)["items"][0]
    assert item["reopened"] is True and item["since"] == "2026-01-01T00:00:00Z"
    assert ledger(env)["cleared"] == []
    result = reconcile(env)
    assert outcome(result, identifier) == ("manual", "reopened") and result["count"] == 1
    assert env.listed()["items"][0]["reopened"] is True


def test_a_wait_that_recurs_after_an_automatic_clear_stays_automatic(env: Env) -> None:
    identifier = raise_pr(env, "merge-ready")
    data = ledger(env)
    data["items"][0]["since"] = data["items"][0]["seen"] = "2026-01-01T00:00:00Z"
    (env.state() / "waiting.json").write_text(json.dumps(data))
    env.gh_reply.write_text(json.dumps({"p7": pr("MERGED")}))
    assert reconcile(env)["count"] == 0
    again = out(env.raise_item(*MERGE))
    assert again == {**again, "id": identifier, "status": "raised"}
    item = ledger(env)["items"][0]
    assert item["reopened"] is False and item["since"] != "2026-01-01T00:00:00Z"
    assert ledger(env)["cleared"] == []
    assert outcome(reconcile(env), identifier) == ("resolved", "target-closed")
    env.raise_item(*MERGE)
    assert out(env.raise_item(*MERGE, "--reopen"))["status"] == "updated"
    assert ledger(env)["items"][0]["reopened"] is True


def test_list_alone_supplies_the_coordinates_to_reopen_a_wait(env: Env) -> None:
    identifier = raise_pr(env, "merge-ready", "--run-id", "run-1", "--occurrence", "second",
                          "--source", "pr7-herder", "--pane", "w9:p3")
    env.gh_reply.write_text(json.dumps({"p7": pr("MERGED")}))
    assert reconcile(env)["count"] == 0
    record = env.listed()["cleared"][0]
    reopened = out(env.raise_item("--kind", record["kind"], "--reason", record["reason"],
                                  "--target-type", record["target_type"], "--target", str(record["target"]),
                                  "--head", record["head"], "--run-id", record["run_id"],
                                  "--occurrence", record["occurrence"], "--source", record["source"],
                                  "--pane", record["pane_id"], "--reopen"))
    assert reopened["status"] == "reopened" and reopened["id"] == identifier
    assert outcome(reconcile(env), identifier) == ("manual", "reopened")


def test_cleared_records_need_ack_and_72_hours_since_clear_and_cap_at_100(env: Env) -> None:
    env.raise_item(*MERGE)
    data = ledger(env)
    stamp = time.strftime(wt.TS_FORMAT, time.gmtime(time.time() - 73 * 3600))
    fresh = time.strftime(wt.TS_FORMAT, time.gmtime())

    def record(index: int, at: str) -> dict[str, Any]:
        fields = {key: data["items"][0][key] for key in wt.REOPEN_FIELDS}
        fields.update(target=100 + index, since=at)
        fields["id"] = wt.item_id(dict(fields, repo=data["repo"], workspace=data["workspace"]))
        return dict(fields, cleared_at=at, code="target-closed", reported=False)

    data["cleared"] = [record(1, stamp), record(2, stamp), record(3, fresh)]
    (env.state() / "waiting.json").write_text(json.dumps(data))
    expired, pending, recent = [entry["id"] for entry in data["cleared"]]
    acked = out(env.writer("ack-cleared", "--id", expired, "--id", recent, "--id", "f" * 32))
    assert acked["acknowledged"] == sorted([expired, recent]) and acked["absent"] == ["f" * 32]
    env.writer("badge")
    assert [entry["id"] for entry in ledger(env)["cleared"]] == [pending, recent]
    data = ledger(env)
    data["cleared"] = [record(index, stamp) for index in range(100)]
    (env.state() / "waiting.json").write_text(json.dumps(data))
    extra = out(env.raise_item(*MERGE, "--occurrence", "extra"))["id"]
    first = ledger(env)["items"][0]["id"]
    env.gh_reply.write_text(json.dumps({"p7": pr("MERGED")}))
    cleared = {entry["id"] for entry in reconcile(env)["cleared"]}
    assert len(cleared) == 100 and {first, extra} <= cleared
    assert sorted(entry["id"] for entry in data["cleared"])[2:] == sorted(cleared - {first, extra})


# --- checks that read helpers -----------------------------------------------------


def test_restart_approval_needs_both_helpers(env: Env, helpers: Helpers) -> None:
    identifier = raise_pr(env, "restart-approval", "--run-id", "run-1")
    env.gh_reply.write_text(json.dumps({"p7": pr()}))
    helpers.set(config_check_restart=(0, {"scope_decision": None}))
    assert outcome(reconcile(env, "--herd-config", str(helpers.config)), identifier) == (
        "unverifiable", "helper-missing")
    helpers.set(config_check_restart=(0, {}), handoff_run_state=run_state("run-1", "ended",
                                                                          scope_decision_required=True),
                config_policy=policy(["scope-decision"]))
    assert outcome(reconcile(env, *helpers.args()), identifier) == ("open", "waiting")
    helpers.set(config_check_restart=(4, None), handoff_run_state=run_state("run-1", "ended"))
    assert outcome(reconcile(env, *helpers.args()), identifier) == ("open", "waiting")
    helpers.set(config_check_restart=(1, None), handoff_run_state=run_state("run-1", "ended"))
    assert outcome(reconcile(env, *helpers.args()), identifier) == ("unverifiable", "helper-failed")
    helpers.set(config_check_restart=(0, {}), handoff_run_state=run_state("run-1", "ended",
                                                                          transition_required=True))
    assert outcome(reconcile(env, *helpers.args()), identifier) == ("open", "waiting")
    helpers.set(config_check_restart=(0, {"scope_decision": "keep"}),
                handoff_run_state=run_state("run-1", "ended", scope_decision_required=True))
    assert outcome(reconcile(env, *helpers.args()), identifier) == ("resolved", "restart-approved")


def policy(stops: list[str] | None, installed: bool = True) -> tuple[int, Any]:
    """`herd-config.py policy`: `configured` and `stops` appear only when the installed policy reads."""
    report: dict[str, Any] = {"installed": installed, "stops": stops or []}
    if installed and stops is not None:
        report["configured"] = {"autonomy": {"stops": stops}}
    return 0, report


@pytest.mark.parametrize(("reply", "expected"), [
    (policy([], installed=False), ("resolved", "restart-approved")),
    (policy(["restart-after-exhausted"]), ("resolved", "restart-approved")),
    (policy(["scope-decision"]), ("open", "waiting")),
    (policy(None), ("open", "waiting")),
    ((1, None), ("unverifiable", "helper-failed")),
])
def test_restart_approval_needs_a_scope_keep_only_when_the_policy_reserves_it(
        env: Env, helpers: Helpers, reply: tuple[int, Any], expected: tuple[str, str]) -> None:
    """`approve-restart` leaves the scope out unless `scope-decision` is a stop: the herder assesses it (#794)."""
    identifier = raise_pr(env, "restart-approval", "--run-id", "run-1")
    env.gh_reply.write_text(json.dumps({"p7": pr()}))
    helpers.set(config_check_restart=(0, {"scope_decision": None}), config_policy=reply,
                handoff_run_state=run_state("run-1", "ended", scope_decision_required=True))
    assert outcome(reconcile(env, *helpers.args()), identifier) == expected


def test_new_run_settles_chain_waits_only_without_a_transition(env: Env, helpers: Helpers) -> None:
    blocked = raise_pr(env, "chain-blocked", "--run-id", "run-1")
    no_run = raise_pr(env, "chain-exhausted")
    env.gh_reply.write_text(json.dumps({"p7": pr()}))
    helpers.set(handoff_run_state=run_state("run-2", transition_required=True))
    result = reconcile(env, *helpers.args())
    assert outcome(result, blocked) == ("open", "waiting")
    assert outcome(result, no_run) == ("unverifiable", "no-run-id")
    helpers.set(handoff_run_state=run_state("run-1", "ended"))
    assert outcome(reconcile(env, *helpers.args()), blocked) == ("open", "waiting")
    helpers.set(handoff_run_state=run_state("run-2", "ended"))
    assert outcome(reconcile(env, *helpers.args()), blocked) == ("resolved", "new-run")


def test_scope_decision_settles_on_a_new_active_run_or_a_recorded_split(env: Env, helpers: Helpers) -> None:
    identifier = raise_pr(env, "scope-decision", "--run-id", "run-1")
    env.gh_reply.write_text(json.dumps({"p7": pr()}))
    helpers.set(handoff_run_state=run_state("run-2", "ended"), config_split_status=(5, None))
    assert outcome(reconcile(env, *helpers.args()), identifier) == ("open", "waiting")
    helpers.set(handoff_run_state=run_state("run-1", "ended"), config_split_status=(0, {"accounted": False}))
    assert outcome(reconcile(env, *helpers.args()), identifier) == ("resolved", "split-recorded")
    other = raise_pr(env, "scope-decision", "--run-id", "run-1", target=8)
    env.gh_reply.write_text(json.dumps({"p8": pr()}))
    helpers.set(handoff_run_state=run_state("run-2", "active"))
    assert outcome(reconcile(env, *helpers.args()), other) == ("resolved", "new-run")
    assert f"split-status --repo {REPO} --pr 7 --head {HEAD}" in "\n".join(helpers.calls())


def test_transition_agy_and_user_pass_checks(env: Env, helpers: Helpers) -> None:
    transition = raise_pr(env, "transition-approval", "--run-id", "run-1")
    agy = out(env.raise_item("--kind", "review", "--reason", "agy-gate", "--target-type", "workspace"))["id"]
    env.set_agents([HORCH, agent(5)])
    user_pass = raise_pr(env, "user-pass", "--run-id", "run-1", "--source", "pr7-herder", "--pane", "w9:p3")
    env.gh_reply.write_text(json.dumps({"p7": pr()}))
    helpers.set(handoff_run_state=run_state("run-1", transition_required=True), config_user_args=(6, None))
    result = reconcile(env, *helpers.args())
    assert [outcome(result, i)[0] for i in (transition, agy, user_pass)] == ["open", "open", "open"]
    # The herder's own background wait wakes it while the pass is still the user's: a pane read, never a clear.
    env.set_agents([HORCH, agent(6, "working")])
    helpers.set(handoff_run_state=run_state("run-1", "active", transition_required=True), config_user_args=(6, None))
    assert outcome(reconcile(env, *helpers.args()), user_pass) == ("activity", "pane-activity")
    assert user_pass in [item["id"] for item in ledger(env)["items"]]
    helpers.set(handoff_run_state=run_state("run-1", "ended"), config_user_args=(0, []))
    result = reconcile(env, *helpers.args())
    assert outcome(result, transition) == ("resolved", "transition-cleared")
    assert outcome(result, agy) == ("resolved", "agy-permitted")
    assert outcome(result, user_pass) == ("resolved", "run-ended")


def test_helper_paths_must_be_absolute(env: Env) -> None:
    env.raise_item(*MERGE)
    done = env.writer("reconcile", "--herd-config", "herd-config.py")
    assert done.returncode == 2 and "absolute" in out(done)["reason"]


# --- checks that read GitHub or local files ----------------------------------------


def rollup(*nodes: dict[str, Any], more: bool = False, oid: str = HEAD) -> dict[str, Any]:
    return {"nodes": [{"commit": {"oid": oid, "statusCheckRollup": {
        "contexts": {"pageInfo": {"hasNextPage": more}, "nodes": list(nodes)}}}}]}


def check(conclusion: str | None, required: bool = True, status: str = "COMPLETED") -> dict[str, Any]:
    return {"__typename": "CheckRun", "status": status, "conclusion": conclusion, "isRequired": required}


@pytest.mark.parametrize(("policy", "commits", "merge_state", "runs", "expected"), [
    (None, rollup(check("SUCCESS")), "CLEAN", [], ("unverifiable", "no-ci-policy")),
    ("required", rollup(check("SUCCESS")), "BLOCKED", [], ("resolved", "checks-passed")),
    ("required", rollup(check("FAILURE")), "CLEAN", [], ("open", "waiting")),
    ("required", rollup(check(None, status="IN_PROGRESS")), "CLEAN", [], ("open", "waiting")),
    ("required", rollup(check("SKIPPED")), "BLOCKED", [], ("open", "waiting")),
    ("required", rollup(check("SKIPPED")), "CLEAN", [], ("resolved", "checks-passed")),
    ("required", rollup(check("SUCCESS", required=False)), "CLEAN", [], ("unverifiable", "incomplete-evidence")),
    ("required", rollup(check("SUCCESS"), more=True), "CLEAN", [], ("unverifiable", "incomplete-evidence")),
    ("all-runs", rollup(), "CLEAN", [{"name": "ci", "status": "completed", "conclusion": "success"}],
     ("resolved", "checks-passed")),
    ("all-runs", rollup(), "CLEAN", [], ("unverifiable", "incomplete-evidence")),
    ("all-runs", rollup(), "CLEAN", [{"name": "ci", "status": "completed", "conclusion": "failure"}],
     ("open", "waiting")),
    ("all-runs", rollup(), "CLEAN", None, ("unverifiable", "incomplete-evidence")),
])
def test_ci_failed_applies_the_ship_gate_at_the_recorded_head(
        env: Env, policy: str | None, commits: dict[str, Any], merge_state: str, runs: Any,
        expected: tuple[str, str]) -> None:
    identifier = raise_pr(env, "ci-failed")
    env.gh_reply.write_text(json.dumps({"p7": pr(commits=commits, mergeStateStatus=merge_state)}))
    env.runs.write_text(json.dumps(runs) + "\n")
    extra = ["--ci-policy", policy] if policy else []
    assert outcome(reconcile(env, *extra), identifier) == expected


def test_ci_failed_never_settles_away_from_the_recorded_head(env: Env) -> None:
    identifier = raise_pr(env, "ci-failed")
    env.gh_reply.write_text(json.dumps({"p7": pr(head=OTHER, commits=rollup(check("SUCCESS"), oid=OTHER),
                                                 mergeStateStatus="CLEAN")}))
    assert outcome(reconcile(env, "--ci-policy", "required"), identifier) == ("superseded", "head-moved")


def test_graphql_reads_only_what_the_items_need(env: Env) -> None:
    raise_pr(env, "merge-ready")
    env.gh_reply.write_text(json.dumps({"p7": pr()}))
    reconcile(env)
    query = (env.tmp / "gh.log").read_text()
    assert "comments" not in query and "statusCheckRollup" not in query
    raise_pr(env, "dependency-gaps")
    reconcile(env)
    assert "comments(last: 100)" in (env.tmp / "gh.log").read_text()


def test_dependency_gaps_settle_on_a_newer_clear_verdict_at_the_head(env: Env) -> None:
    identifier = raise_pr(env, "dependency-gaps")
    since = ledger(env)["items"][0]["since"]
    old = "2020-01-01T00:00:00Z"

    def comment(head: str, verdict: str, at: str, mine: bool = True, edited: str | None = None,
                prefix: str = "") -> dict[str, Any]:
        return {"body": f"{prefix}<!-- dependency-analysis:v1 head={head} verdict={verdict} -->\nnotes",
                "createdAt": at, "viewerDidAuthor": mine, "lastEditedAt": edited}

    stale_clear = comment(HEAD, "clear", "2099-01-01T00:00:00Z")
    env.gh_reply.write_text(json.dumps({"p7": pr(head=OTHER, comments={"nodes": [stale_clear]})}))
    assert outcome(reconcile(env), identifier) == ("superseded", "head-moved")
    assert env.listed("--refresh")["hidden_resolved"] == 0
    for comments, expected in [
        ([comment(HEAD, "clear", old)], "open"),
        ([comment(OTHER, "clear", since)], "open"),
        ([comment(HEAD, "clear", since), comment(HEAD, "gaps", "2099-01-01T00:00:00Z")], "open"),
        ([comment(HEAD, "gaps", since), comment(HEAD, "clear", "2099-01-01T00:00:00Z", mine=False)], "open"),
        ([comment(HEAD, "gaps", since), comment(HEAD, "clear", "2099-01-01T00:00:00Z", edited=since)], "open"),
        ([comment(HEAD, "gaps", since), comment(HEAD, "clear", "2099-01-01T00:00:00Z", prefix="> ")], "open"),
        ([comment(HEAD, "clear", "2099-01-01T00:00:00Z"), comment(OTHER, "clear", "2099-01-02T00:00:00Z")], "open"),
        ([comment(HEAD, "gaps", since), comment(HEAD, "clear", "2099-01-01T00:00:00Z"),
          comment(HEAD, "gaps", "2099-01-02T00:00:00Z", mine=False)], "resolved"),
    ]:
        env.gh_reply.write_text(json.dumps({"p7": pr(comments={"nodes": comments})}))
        assert outcome(reconcile(env), identifier)[0] == expected


def test_build_failed_settles_when_a_closing_pr_opens_after_the_wait(env: Env) -> None:
    identifier = out(env.raise_item("--kind", "block", "--reason", "build-failed", "--target-type", "issue",
                                    "--target", "4"))["id"]

    def issue(*stamps: str, more: bool = False, mine: bool = True, fork: bool = False) -> dict[str, Any]:
        nodes = [{"createdAt": s, "viewerDidAuthor": mine, "isCrossRepository": fork} for s in stamps]
        return {"i4": {"state": "OPEN", "title": "T", "labels": {"nodes": [], "pageInfo": {"hasNextPage": False}},
                       "closedByPullRequestsReferences": {"nodes": nodes, "pageInfo": {"hasNextPage": more}}}}

    env.gh_reply.write_text(json.dumps(issue("2020-01-01T00:00:00Z")))
    assert outcome(reconcile(env), identifier) == ("open", "waiting")
    env.gh_reply.write_text(json.dumps(issue(more=True)))
    assert outcome(reconcile(env), identifier) == ("unverifiable", "incomplete-evidence")
    env.gh_reply.write_text(json.dumps(issue("2099-01-01T00:00:00Z", mine=False)))
    assert outcome(reconcile(env), identifier) == ("open", "waiting")
    env.gh_reply.write_text(json.dumps(issue("2099-01-01T00:00:00Z", fork=True)))
    assert outcome(reconcile(env), identifier) == ("open", "waiting")
    env.gh_reply.write_text(json.dumps(issue("2099-01-01T00:00:00Z")))
    assert outcome(reconcile(env), identifier) == ("resolved", "pr-opened")


def test_waiver_settles_on_a_newer_approval_for_the_rule_at_the_head(env: Env, tmp_path: Path,
                                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    identifier = raise_pr(env, "waiver-pending", "--occurrence", "no-secrets")
    since = ledger(env)["items"][0]["since"]
    env.gh_reply.write_text(json.dumps({"p7": pr()}))
    assert outcome(reconcile(env), identifier) == ("unverifiable", "incomplete-evidence")
    approvals = tmp_path / "config/activeloom/invariant-approvals" / REPO.replace("/", "__")
    approvals.mkdir(parents=True)

    def approval(name: str, rule: str = "no-secrets", head: str = HEAD, at: str = since) -> None:
        (approvals / name).write_text(json.dumps({"rule_id": rule, "approved_at": at,
                                                  "approved_for": {"target": "main", "merge_base": OTHER,
                                                                   "head": head}}))

    approval("1.json", rule="other-rule")
    assert outcome(reconcile(env), identifier) == ("open", "waiting")
    approval("2.json", at="2020-01-01T00:00:00Z")
    assert outcome(reconcile(env), identifier) == ("open", "waiting")
    approval("4.json", head=OTHER)  # the same rule approved for another PR's head
    assert outcome(reconcile(env), identifier) == ("open", "waiting")
    (approvals / "5.json").write_text(json.dumps({"rule_id": "no-secrets"}))  # no binding: never evidence
    assert outcome(reconcile(env), identifier) == ("open", "waiting")
    (approvals / "3.json").write_text("{broken")
    assert outcome(reconcile(env), identifier) == ("unverifiable", "incomplete-evidence")
    approval("3.json")
    env.gh_reply.write_text(json.dumps({"p7": pr(head=OTHER)}))
    assert outcome(reconcile(env), identifier) == ("superseded", "head-moved")
    env.gh_reply.write_text(json.dumps({"p7": pr()}))
    assert outcome(reconcile(env), identifier) == ("resolved", "waiver-approved")
    headless = out(env.raise_item("--kind", "review", "--reason", "waiver-pending", "--target-type", "pr",
                                  "--target", "7", "--occurrence", "no-secrets"))["id"]
    assert outcome(reconcile(env), headless) == ("unverifiable", "no-head")


def test_one_missing_target_fails_only_its_own_items(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    merged = raise_pr(env, "merge-ready")
    gone = raise_pr(env, "merge-ready", target=8)
    calls: list[bool] = []

    def gh(args: list[str], timeout: float, *, partial: bool = False) -> str | None:
        calls.append(partial)
        return json.dumps({"data": {"repository": {"p7": pr("MERGED"), "p8": None}}, "errors": errors})

    monkeypatch.setattr(wt, "_run_gh", gh)
    errors: list[dict[str, Any]] = [{"type": "FORBIDDEN", "path": ["repository", "p8"]}]
    result = reconcile(env)
    assert outcome(result, merged) == outcome(result, gone) == ("unverifiable", "gh-unavailable")
    errors = [{"type": "NOT_FOUND", "path": ["repository", "p8"], "message": "Could not resolve"}]
    result = reconcile(env)
    assert outcome(result, merged) == ("resolved", "target-closed")
    assert outcome(result, gone) == ("unverifiable", "gh-unavailable")
    assert calls and all(calls)


def test_failed_github_read_keeps_every_pr_item(env: Env) -> None:
    identifier = raise_pr(env, "merge-ready")
    env.gh_reply.write_text("null")
    result = reconcile(env)
    assert outcome(result, identifier) == ("unverifiable", "gh-unavailable") and result["count"] == 1


# --- writes, races, ownership -----------------------------------------------------


def test_no_op_leaves_the_ledger_untouched(env: Env) -> None:
    raise_pr(env, "merge-ready")
    path = env.state() / "waiting.json"
    before, mtime = path.read_bytes(), path.stat().st_mtime_ns
    env.gh_reply.write_text(json.dumps({"p7": pr()}))
    assert reconcile(env)["resolved"] == []
    assert path.read_bytes() == before and path.stat().st_mtime_ns == mtime


def test_reconcile_writes_nothing_but_resolutions(env: Env) -> None:
    keep = raise_pr(env, "merge-ready", target=8)
    raise_pr(env, "merge-ready")
    before = ledger(env)
    env.gh_reply.write_text(json.dumps({"p7": pr("MERGED"), "p8": pr()}))
    reconcile(env)
    after = ledger(env)
    assert after["items"] == [item for item in before["items"] if item["id"] == keep]
    assert {key: value for key, value in after.items() if key not in ("items", "cleared", "updated")} == {
        key: value for key, value in before.items() if key not in ("items", "cleared", "updated")}
    assert [record["code"] for record in after["cleared"]] == ["target-closed"]


def test_a_re_raise_during_the_pass_wins(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    identifier = raise_pr(env, "merge-ready")
    env.gh_reply.write_text(json.dumps({"p7": pr("MERGED")}))
    real = wt.evaluate

    def racing(item: dict[str, Any], ev: Any) -> Any:
        env.raise_item(*MERGE)  # a fresh revision lands between the read and the locked write
        return real(item, ev)

    monkeypatch.setattr(wt, "evaluate", racing)
    result = reconcile(env)
    assert outcome(result, identifier) == ("unverifiable", "item-changed")
    assert [item["id"] for item in ledger(env)["items"]] == [identifier]
    assert ledger(env)["cleared"] == []


def test_ownership_loss_aborts_with_exit_3(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    raise_pr(env, "merge-ready")
    env.gh_reply.write_text(json.dumps({"p7": pr("MERGED")}))
    assert env.writer("reconcile", owner=["--owner-pane", "w9:p8", "--owner-agent", "other"]).returncode == 3
    real = wt.evaluate

    def takeover(item: dict[str, Any], ev: Any) -> Any:
        data = ledger(env)
        data["owner"] = {"pane_id": "w9:p8", "agent": "other", "session": None}
        (env.state() / "waiting.json").write_text(json.dumps(data))
        return real(item, ev)

    monkeypatch.setattr(wt, "evaluate", takeover)
    done = env.writer("reconcile")
    assert done.returncode == 3 and out(done)["status"] == "refused"
    assert len(ledger(env)["items"]) == 1


# --- budget and fairness ----------------------------------------------------------


class Clock:
    def __init__(self) -> None:
        self.mono = 0.0
        self.wall = 1_800_000_000.0

    def monotonic(self) -> float:
        return self.mono

    def time(self) -> float:
        return self.wall

    def sleep(self, seconds: float) -> None:
        self.mono += seconds


def test_budget_expiry_is_partial_success_and_the_cursor_resumes_in_id_order(
        env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    ids = sorted(raise_pr(env, "merge-ready", target=n) for n in range(1, 6))
    env.gh_reply.write_text(json.dumps({f"p{n}": pr() for n in range(1, 6)}))
    clock = Clock()
    real = wt.evaluate
    seen: list[str] = []

    def slow(item: dict[str, Any], ev: Any) -> Any:
        seen.append(item["id"])
        clock.mono += 10
        return real(item, ev)

    monkeypatch.setattr(wt, "evaluate", slow)
    monkeypatch.setattr(wt, "time", clock)
    result = reconcile(env, "--budget-seconds", "25", "--cursor", ids[1])
    assert seen == ids[1:4]
    assert result["next_cursor"] == ids[4]
    assert {entry["id"] for entry in result["unverifiable"]} == {ids[4], ids[0]}
    assert all(entry["code"] == "budget-exceeded" for entry in result["unverifiable"])
    seen.clear()
    reconcile(env, "--budget-seconds", "25", "--cursor", result["next_cursor"])
    assert seen == [ids[4], ids[0], ids[1]]


def test_without_a_cursor_the_start_rotates_each_minute(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    ids = sorted(raise_pr(env, "merge-ready", target=n) for n in range(1, 4))
    env.gh_reply.write_text(json.dumps({f"p{n}": pr() for n in range(1, 4)}))
    clock = Clock()
    monkeypatch.setattr(wt, "time", clock)
    starts = []
    for minute in range(3):
        clock.wall = 60.0 * minute
        result = reconcile(env, "--budget-seconds", "0")
        starts.append(result["next_cursor"])
    assert starts == ids


def test_watchdog_reaches_every_wait_with_a_one_check_budget(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    ids = sorted(raise_pr(env, "merge-ready", target=n) for n in range(1, 6))
    env.gh_reply.write_text(json.dumps({f"p{n}": pr() for n in range(1, 6)}))
    clock = Clock()
    real = wt.evaluate
    seen: list[str] = []

    def slow(item: dict[str, Any], ev: Any) -> Any:
        seen.append(item["id"])
        clock.mono += 30
        return real(item, ev)

    monkeypatch.setattr(wt, "evaluate", slow)
    monkeypatch.setattr(wt, "time", clock)
    for _ in ids:
        result = reconcile(env)
        assert len(result["unverifiable"]) == len(ids) - 1
        clock.wall += 300  # horch watchdog interval
    assert sorted(seen) == ids


# --- v1 migration -----------------------------------------------------------------


def legacy(env: Env, count: int = 1) -> Path:
    state = env.state()
    state.mkdir(parents=True, mode=0o700)
    items = []
    for index in range(count):
        identity = {"repo": REPO, "workspace": "demo", "target_type": "pr", "target": index + 1,
                    "reason": "merge-ready", "head": HEAD, "run_id": None, "occurrence": None}
        items.append({"id": wt.item_id(identity), "kind": "merge", "reason": "merge-ready", "target_type": "pr",
                      "target": index + 1, "head": HEAD, "run_id": "run-" + "x" * 100, "occurrence": None,
                      "source": "agent-" + "y" * 50, "pane_id": "w9:p" + "z" * 50, "hold_label": None,
                      "since": "2026-01-01T00:00:00Z", "seen": "2026-01-01T00:00:00Z"})
        items[-1]["id"] = wt.item_id({**identity, "run_id": items[-1]["run_id"]})
    path = state / "waiting.json"
    path.write_text(json.dumps({"schema": "horch-waiting:v1", "host": "somehost", "repo": REPO, "workspace": "demo",
                                "workspace_id": WS_ID, "owner": {"pane_id": "w9:p1", "agent": "demo-horch",
                                                                 "session": None},
                                "updated": "2026-01-01T00:00:00Z", "items": items}, sort_keys=True, indent=1))
    return path


def test_v1_ledger_reads_and_migrates_on_an_authorized_write(env: Env) -> None:
    path = legacy(env)
    identifier = json.loads(path.read_text())["items"][0]["id"]
    assert env.listed()["items"][0]["id"] == identifier
    assert "horch-waiting:v1" in path.read_text()
    env.raise_item("--kind", "question", "--reason", "scope-needed", "--target-type", "workspace")
    data = ledger(env)
    assert data["schema"] == "horch-waiting:v2" and data["cleared"] == []
    migrated = next(item for item in data["items"] if item["id"] == identifier)
    assert migrated["since"] == "2026-01-01T00:00:00Z" and migrated["reopened"] is False
    assert re.fullmatch(r"[0-9a-f]{32}", migrated["revision"])


def test_a_full_v1_ledger_fits_after_migration(env: Env) -> None:
    path = legacy(env, wt.MAX_ITEMS)
    assert path.stat().st_size > 256 * 1024 * 0.6
    assert env.writer("badge").returncode == 0
    assert ledger(env)["schema"] == "horch-waiting:v2" and len(ledger(env)["items"]) == wt.MAX_ITEMS


def test_unknown_schema_is_refused(env: Env) -> None:
    path = legacy(env)
    path.write_text(path.read_text().replace("horch-waiting:v1", "horch-waiting:v3"))
    assert env.raise_item(*MERGE).returncode == 2
    assert env.listed()["degraded_workspaces"][0]["reason"] == "ledger fields differ from the contract"


# --- list source context ----------------------------------------------------------


def test_list_shows_source_and_a_sanitized_live_tab_label_only_for_a_verified_pane(env: Env) -> None:
    env.set_agents([HORCH, agent(5, tab_id="w9:t3", terminal_title="model summary of the chat")])
    env.tabs.write_text(json.dumps([{"tab_id": "w9:t3", "label": "7 \u26a0\x1b[2J"}]))
    env.raise_item(*QUESTION)
    row = env.listed()["items"][0]
    assert (row["source"], row["pane_id"], row["tab_label"]) == ("pr7-herder", "w9:p3", "7 \u26a0 [2J")
    text = env.run("list").stdout
    assert "in pr7-herder (w9:p3)  tab: 7" in text and "model summary" not in text
    assert "model summary" not in json.dumps(env.listed())
    assert "label" not in (env.state() / "waiting.json").read_text().replace("hold_label", "")
    env.set_agents([HORCH, agent(5, name="someone-else", tab_id="w9:t3")])
    assert env.listed()["items"][0]["tab_label"] is None


def test_refresh_hides_verified_settled_items_without_writing(env: Env) -> None:
    env.set_agents([HORCH, agent(5)])
    question = out(env.raise_item(*QUESTION))["id"]
    glance = raise_pr(env, "human-glance")
    restart = raise_pr(env, "restart-approval", "--run-id", "run-1")
    env.set_agents([HORCH])
    env.gh_reply.write_text(json.dumps({"p7": pr(isDraft=False)}))
    path = env.state() / "waiting.json"
    before = path.read_bytes()
    inbox = env.listed("--refresh")
    assert inbox["hidden_resolved"] == 2 and [row["id"] for row in inbox["items"]] == [restart]
    assert inbox["items"][0]["reconcile"] == {"outcome": "unverifiable", "code": "helper-missing"}
    assert inbox["items"][0]["status"] == "verified"
    assert path.read_bytes() == before
    assert {question, glance}.isdisjoint(row["id"] for row in inbox["items"])
    assert env.listed()["items"][0]["reconcile"] is None


def test_list_ignores_another_hosts_panes(env: Env) -> None:
    env.set_agents([HORCH, agent(5, tab_id="w9:t3")])
    env.raise_item(*QUESTION)
    data = ledger(env)
    data["host"] = "elsewhere"
    (env.state() / "waiting.json").write_text(json.dumps(data))
    env.set_agents([HORCH])
    inbox = env.listed("--refresh")
    assert inbox["hidden_resolved"] == 0 and inbox["items"][0]["tab_label"] is None


# --- waits a closed target or a renamed pane does not settle (#794) -----------------


def test_session_and_gate_waits_outlive_a_closed_target(env: Env, helpers: Helpers) -> None:
    env.set_agents([HORCH, agent(5)])
    source = ["--source", "pr7-herder", "--pane", "w9:p3"]
    session = raise_pr(env, "session-question", *source)
    build = raise_pr(env, "build-question", *source)
    skill = raise_pr(env, "missing-skill", *source)
    gate = out(env.raise_item("--kind", "review", "--reason", "agy-gate", "--target-type", "issue",
                              "--target", "5"))["id"]
    merged = raise_pr(env, "merge-ready")
    env.gh_reply.write_text(json.dumps({"p7": pr("MERGED"), "i5": {"state": "CLOSED", "title": "T"}}))
    helpers.set(config_user_args=(6, None))
    result = reconcile(env, *helpers.args())
    assert [outcome(result, i) for i in (session, build, skill, gate)] == [("open", "waiting")] * 4
    assert outcome(result, merged) == ("resolved", "target-closed")
    env.set_agents([HORCH, agent(6, "working")])
    helpers.set(config_user_args=(0, []))
    result = reconcile(env, *helpers.args())
    assert [outcome(result, i)[1] for i in (session, build, skill)] == ["working-again"] * 3
    assert outcome(result, gate) == ("resolved", "agy-permitted")


@pytest.mark.parametrize(("kind", "reason"), [
    ("question", "session-question"), ("question", "build-question"), ("block", "missing-skill")])
def test_a_question_without_a_session_still_settles_on_closure(env: Env, kind: str, reason: str) -> None:
    identifier = out(env.raise_item("--kind", kind, "--reason", reason, "--target-type", "pr", "--target", "7"))["id"]
    env.gh_reply.write_text(json.dumps({"p7": pr()}))
    assert outcome(reconcile(env), identifier) == ("unverifiable", "no-source")
    env.gh_reply.write_text(json.dumps({"p7": pr("MERGED")}))
    assert outcome(reconcile(env), identifier) == ("resolved", "target-closed")


def test_artifact_approval_keeps_a_renamed_source(env: Env) -> None:
    env.set_agents([HORCH, agent(5)])
    identifier = out(env.raise_item("--kind", "production", "--reason", "artifact-approval", "--target-type",
                                    "workspace", "--source", "pr7-herder", "--pane", "w9:p3"))["id"]
    assert outcome(reconcile(env), identifier) == ("manual", "transition")
    env.set_agents([HORCH, agent(6, name="user-1")])
    assert outcome(reconcile(env), identifier) == ("unverifiable", "source-mismatch")
    env.set_agents([HORCH])
    assert outcome(reconcile(env), identifier) == ("resolved", "source-lost")


class Signoff:
    """Fake hgrill `signoff.py`: replies `[exit code, stdout JSON]` from a file and logs its argv."""

    def __init__(self, tmp: Path):
        self.reply, self.log, self.script = tmp / "signoff.json", tmp / "signoff.log", tmp / "signoff.py"
        self.script.write_text(textwrap.dedent(f"""
            import json, sys
            with open({str(self.log)!r}, "a") as log:
                log.write(json.dumps(sys.argv[1:]) + "\\n")
            code, reply = json.load(open({str(self.reply)!r}))
            if code == 0:
                print(json.dumps(reply))
            else:
                print(json.dumps({{"error": "signoff failed"}}), file=sys.stderr)
            sys.exit(code)
            """))

    def set(self, code: int, state: str | None, hold: bool = False) -> None:
        reply = None if state is None else {"issues": [{"repo": REPO, "issue": 4, "state": state, "hold": hold}]}
        self.reply.write_text(json.dumps([code, reply]))


@pytest.mark.parametrize(("code", "state", "expected"), [
    (0, "held", ("open", "waiting")),
    (0, "half-recorded", ("open", "signoff-half-recorded")),
    (0, "unrecognised", ("unverifiable", "signoff-unrecognised")),
    (0, "a-later-state", ("unverifiable", "incomplete-evidence")),
    (1, None, ("unverifiable", "helper-failed")),
    (2, None, ("unverifiable", "helper-failed")),
    (0, "accepted", ("resolved", "hold-label-removed")),
    (0, "waiting", ("resolved", "hold-label-removed")),
])
def test_signoff_settles_only_when_the_callout_agrees(env: Env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                      code: int, state: str | None, expected: tuple[str, str]) -> None:
    fake = Signoff(tmp_path)
    monkeypatch.setattr(wt, "SIGNOFF", fake.script)
    identifier = out(env.raise_item("--kind", "signoff", "--reason", "grill-signoff", "--target-type", "issue",
                                    "--target", "4", "--hold-label", "agent: hold"))["id"]
    env.gh_reply.write_text(json.dumps({"i4": {"state": "OPEN", "title": "T", "labels": {
        "nodes": [{"name": "agent: hold"}], "pageInfo": {"hasNextPage": False}}}}))
    fake.set(0, "accepted")
    # The hold read here is still on, so nothing the helper says settles the wait.
    assert outcome(reconcile(env), identifier) == ("open", "waiting")
    env.gh_reply.write_text(json.dumps({"i4": {"state": "OPEN", "title": "T", "labels": {
        "nodes": [], "pageInfo": {"hasNextPage": False}}}}))
    fake.set(code, state)
    assert outcome(reconcile(env), identifier) == expected
    assert json.loads(fake.log.read_text().splitlines()[-1]) == [
        "state", "4", "--repo", REPO, "--hold-label", "agent: hold"]


@pytest.mark.parametrize(("code", "state", "expected"), [
    (0, "held", ("open", "waiting")),
    (0, "none", ("open", "waiting")),
    (0, "half-recorded", ("open", "signoff-half-recorded")),
    (0, "unrecognised", ("unverifiable", "signoff-unrecognised")),
    (0, "waiting", ("open", "waiting")),
    (1, None, ("open", "waiting")),
])
def test_signoff_with_the_hold_on_reports_a_needed_repair_and_stays(
    env: Env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int, state: str | None, expected: tuple[str, str],
) -> None:
    fake = Signoff(tmp_path)
    monkeypatch.setattr(wt, "SIGNOFF", fake.script)
    identifier = out(env.raise_item("--kind", "signoff", "--reason", "grill-signoff", "--target-type", "issue",
                                    "--target", "4", "--hold-label", "agent: hold"))["id"]
    env.gh_reply.write_text(json.dumps({"i4": {"state": "OPEN", "title": "T", "labels": {
        "nodes": [{"name": "agent: hold"}], "pageInfo": {"hasNextPage": False}}}}))
    fake.set(code, state, hold=True)
    assert outcome(reconcile(env), identifier) == expected
    assert json.loads(fake.log.read_text().splitlines()[-1]) == [
        "state", "4", "--repo", REPO, "--hold-label", "agent: hold"]
    monkeypatch.setattr(wt, "SIGNOFF", tmp_path / "absent.py")
    assert outcome(reconcile(env), identifier) == ("open", "waiting")


def test_signoff_without_block_uses_the_latest_hold(env: Env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = Signoff(tmp_path)
    monkeypatch.setattr(wt, "SIGNOFF", fake.script)
    identifier = out(env.raise_item("--kind", "signoff", "--reason", "grill-signoff", "--target-type", "issue",
                                    "--target", "4", "--hold-label", "agent: hold"))["id"]
    env.gh_reply.write_text(json.dumps({"i4": {"state": "OPEN", "labels": {
        "nodes": [], "pageInfo": {"hasNextPage": False}}}}))
    fake.set(0, "none", hold=True)
    assert outcome(reconcile(env), identifier) == ("open", "waiting")
    fake.set(0, "none", hold=False)
    assert outcome(reconcile(env), identifier) == ("resolved", "hold-label-removed")


@pytest.mark.parametrize("labels", [
    {"nodes": [], "pageInfo": {"hasNextPage": True}},
    {"nodes": []},
    {"nodes": [None], "pageInfo": {"hasNextPage": False}},
])
def test_signoff_with_unread_labels_never_reaches_the_helper(env: Env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                             labels: dict[str, Any]) -> None:
    fake = Signoff(tmp_path)
    monkeypatch.setattr(wt, "SIGNOFF", fake.script)
    fake.set(0, "accepted")
    identifier = out(env.raise_item("--kind", "signoff", "--reason", "grill-signoff", "--target-type", "issue",
                                    "--target", "4", "--hold-label", "agent: hold"))["id"]
    env.gh_reply.write_text(json.dumps({"i4": {"state": "OPEN", "title": "T", "labels": labels}}))
    assert outcome(reconcile(env), identifier) == ("unverifiable", "incomplete-evidence")
    assert not fake.log.exists()


def test_signoff_without_its_helper_stays(env: Env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(wt, "SIGNOFF", tmp_path / "absent.py")
    identifier = out(env.raise_item("--kind", "signoff", "--reason", "grill-signoff", "--target-type", "issue",
                                    "--target", "4", "--hold-label", "agent: hold"))["id"]
    env.gh_reply.write_text(json.dumps({"i4": {"state": "CLOSED", "title": "T", "labels": {
        "nodes": [], "pageInfo": {"hasNextPage": False}}}}))
    assert outcome(reconcile(env), identifier) == ("unverifiable", "helper-missing")
