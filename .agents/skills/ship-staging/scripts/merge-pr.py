#!/usr/bin/env python3
"""Merge a PR at its approved head, directly or through the base branch's merge queue.

- `plan` reads how the base branch merges: `queue`, or `direct` with a method.
  It changes nothing, and works on a draft.
- `merge` performs that merge once, by the approved route and method only: it
  stops with `plan-changed` when the base branch now requires another. A queued
  PR is not merged.
- Both refuse a plan outside `ship.merge_methods` in the base branch's
  `.activeloom-herd.json`, or other than the caller's `--require-route` and
  `--require-method`. `merge` reports that as `plan-refused`.
- `status` reads a queued PR once; `wait` repeats it until the PR settles.

Every command prints one JSON object. `state` is `merged`, `queued` or `stopped`,
and `in_queue` says whether a stopped PR can still merge.
Exit codes: 0 merged (or a plan), 1 unreadable or unconfirmed, 2 usage,
3 still queued, 4 stopped.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote

EXIT = {"merged": 0, "queued": 3, "stopped": 4}
DEFAULT_TIMEOUT = 3600
SETTLE_SECONDS = 10
CONFIRM_READS = 5
MAX_READ_FAILURES = 5
READ_ERRORS = (ValueError, OSError, subprocess.TimeoutExpired)
CONFIG_FILE = ".activeloom-herd.json"
METHODS = ("merge", "squash", "rebase")
# The keys herd-config.py accepts in `ship`. A misspelled `merge_methods` must
# refuse, not read as "no restriction".
SHIP_KEYS = {"on_ship", "label", "checks", "post_ship_checks", "merge_methods"}

QUERY = """
query($owner: String!, $name: String!, $pr: Int!) {
  repository(owner: $owner, name: $name) {
    mergeCommitAllowed
    squashMergeAllowed
    pullRequest(number: $pr) {
      id state isDraft headRefOid baseRefName mergeable mergeStateStatus
      isMergeQueueEnabled isInMergeQueue
      mergeCommit { oid }
      mergeQueue { configuration { mergeMethod } }
      mergeQueueEntry { state enqueuedAt }
      baseRef { refUpdateRule { requiresLinearHistory } }
      timelineItems(last: 1, itemTypes: [ADDED_TO_MERGE_QUEUE_EVENT, REMOVED_FROM_MERGE_QUEUE_EVENT]) {
        nodes {
          __typename
          ... on AddedToMergeQueueEvent { createdAt }
          ... on RemovedFromMergeQueueEvent { createdAt reason }
        }
      }
    }
  }
}
"""
CONFIG_QUERY = """
query($owner: String!, $name: String!, $ref: String!, $file: String!) {
  repository(owner: $owner, name: $name) {
    ref(qualifiedName: $ref) { target { oid } }
    object(expression: $file) { __typename ... on Blob { text isTruncated } }
  }
}
"""
ENQUEUE = """
mutation($id: ID!, $head: GitObjectID!) {
  enqueuePullRequest(input: {pullRequestId: $id, expectedHeadOid: $head}) {
    mergeQueueEntry { state enqueuedAt }
  }
}
"""


class PlanRefused(ValueError):
    """The plan is not one the repository or the caller permits; nothing was changed."""


def gh(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["gh", *args], capture_output=True, text=True, timeout=120, check=False,
    )


def attempt(*args: str) -> str | None:
    """Run a state-changing command; return its error, which never proves it had no effect."""
    try:
        result = gh(*args)
    except subprocess.TimeoutExpired:
        return "the command timed out"
    if result.returncode:
        return result.stderr.strip() or f"gh exited {result.returncode}"
    return None


def read(repo: str, pr: int) -> dict[str, Any]:
    """The PR's fields plus the repository's allowed methods."""
    owner, _, name = repo.partition("/")
    result = gh(
        "api", "graphql", "-f", f"query={QUERY}",
        "-f", f"owner={owner}", "-f", f"name={name}", "-F", f"pr={pr}",
    )
    if result.returncode:
        raise ValueError("Could not read the PR's merge state")
    try:
        repository = json.loads(result.stdout)["data"]["repository"]
        data = dict(repository["pullRequest"])
        for key in ("mergeCommitAllowed", "squashMergeAllowed"):
            data[key] = repository[key]
        for key in ("id", "state", "headRefOid", "baseRefName", "mergeable"):
            if not isinstance(data[key], str) or not data[key]:
                raise ValueError(key)
        for key in ("isDraft", "isMergeQueueEnabled", "isInMergeQueue", "mergeCommitAllowed", "squashMergeAllowed"):
            if not isinstance(data[key], bool):
                raise ValueError(key)
        if data["state"] == "MERGED" and not data["mergeCommit"]["oid"]:
            raise ValueError("mergeCommit")
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError("Invalid merge state response") from error
    return data


def branch_rules(repo: str, branch: str) -> list[dict[str, Any]] | None:
    """Rulesets on the branch, or None when unreadable (some plans do not expose them)."""
    result = gh("api", "--paginate", "--slurp", f"repos/{repo}/rules/branches/{quote(branch, safe='')}")
    if result.returncode:
        return None
    try:
        pages = json.loads(result.stdout)
        return [rule for page in pages for rule in page if isinstance(rule, dict)]
    except (TypeError, ValueError):
        return None


def allowed_methods(repo: str, branch: str) -> list[str] | None:
    """`ship.merge_methods` as committed on the base branch, or None when the repository sets none.

    Read from GitHub, not a checkout or the PR head, so a PR cannot loosen it.
    Only a file or key confirmed absent means no restriction.
    """
    owner, _, name = repo.partition("/")
    ref = f"refs/heads/{branch}"
    result = gh(
        "api", "graphql", "-f", f"query={CONFIG_QUERY}", "-f", f"owner={owner}", "-f", f"name={name}",
        "-f", f"ref={ref}", "-f", f"file={ref}:{CONFIG_FILE}",
    )
    where = f"{CONFIG_FILE} on {branch}"
    if result.returncode:
        raise PlanRefused(f"Could not read {where}")
    try:
        response = json.loads(result.stdout)
        repository = response["data"]["repository"]
        if response.get("errors") or not repository["ref"]["target"]["oid"]:
            raise ValueError("ref")
        blob = repository["object"]
        if blob is None:
            return None
        if blob["__typename"] != "Blob" or blob["isTruncated"] is not False:
            raise ValueError("truncated")
        # Count every `merge_methods`: one that is misplaced, or hidden by a
        # repeated key, must refuse rather than read as "no restriction".
        seen: list[str] = []

        def pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
            seen.extend(key for key, _ in items if key == "merge_methods")
            return dict(items)

        config = json.loads(blob["text"], object_pairs_hook=pairs)
        ship = config.get("ship", {})
        unknown = sorted(set(ship) - SHIP_KEYS)
        methods = ship.get("merge_methods")
    except (AttributeError, KeyError, TypeError, ValueError) as error:
        raise PlanRefused(f"Could not read {where}") from error
    if unknown:
        raise PlanRefused(f"{where}: ship: unknown key {unknown[0]!r}")
    if len(seen) != ("merge_methods" in ship):
        raise PlanRefused(f"{where}: merge_methods must appear once, inside ship")
    if "merge_methods" not in ship:
        return None
    if not isinstance(methods, list) or not methods or any(method not in METHODS for method in methods):
        raise PlanRefused(f"{where}: ship.merge_methods must list one or more of {', '.join(METHODS)}")
    if len(set(methods)) != len(methods):
        raise PlanRefused(f"{where}: ship.merge_methods entries must be unique")
    return methods


def permitted_plan(
    repo: str, data: dict[str, Any], require_route: str | None = None, require_method: str | None = None,
) -> tuple[dict[str, Any], bool]:
    """Return the approved plan and whether a direct merge must avoid CLI queue fallback."""
    if require_route == "direct" and (data["state"] == "MERGED" or data["isInMergeQueue"]):
        raise PlanRefused("PR was queued or merged outside this ship")
    chosen = _branch_plan(repo, data)
    route, method = chosen["route"], chosen["method"]
    if route != (require_route or route) or method != (require_method or method):
        raise PlanRefused(
            f"The plan is {route}/{method}, but the caller requires "
            f"{require_route or 'any route'}/{require_method or 'any method'}"
        )
    allowed = allowed_methods(repo, data["baseRefName"])
    if allowed is not None and method not in allowed:
        raise PlanRefused(
            f"The plan is {route}/{method}, but {CONFIG_FILE} allows only {', '.join(allowed)}"
        )
    return chosen, bool(allowed or require_route or require_method)


def plan(
    repo: str, data: dict[str, Any], require_route: str | None = None, require_method: str | None = None,
) -> dict[str, Any]:
    return permitted_plan(repo, data, require_route, require_method)[0]


def _branch_plan(repo: str, data: dict[str, Any]) -> dict[str, Any]:
    """The route the base branch requires. Merge commits win whenever they are allowed."""
    if data["isMergeQueueEnabled"]:
        queue = data.get("mergeQueue")
        configuration = queue.get("configuration") if isinstance(queue, dict) else None
        method = configuration.get("mergeMethod") if isinstance(configuration, dict) else None
        if method not in ("MERGE", "SQUASH", "REBASE"):
            raise ValueError("Could not verify the merge queue method")
        return {"route": "queue", "method": method.lower()}
    allowed = set()
    if data["mergeCommitAllowed"]:
        allowed.add("merge")
    if data["squashMergeAllowed"]:
        allowed.add("squash")
    if ((data.get("baseRef") or {}).get("refUpdateRule") or {}).get("requiresLinearHistory"):
        allowed.discard("merge")
    # GitHub enforces the rules at merge time, so an unreadable list can only
    # lead to a refused merge, never to a forbidden one.
    for rule in branch_rules(repo, data["baseRefName"]) or []:
        if rule.get("type") == "required_linear_history":
            allowed.discard("merge")
        if rule.get("type") == "pull_request":
            methods = (rule.get("parameters") or {}).get("allowed_merge_methods")
            if isinstance(methods, list) and methods:
                allowed &= set(methods)
    for method in ("merge", "squash"):
        if method in allowed:
            return {"route": "direct", "method": method}
    raise ValueError("The base branch allows neither merge commits nor squash merges")


def queued_seconds(data: dict[str, Any], now: datetime) -> float | None:
    """Time since the PR entered the queue, from GitHub's own timestamps."""
    entered = (data.get("mergeQueueEntry") or {}).get("enqueuedAt")
    if not entered:
        event = last_event(data)
        entered = event.get("createdAt") if event.get("__typename") == "AddedToMergeQueueEvent" else None
    if not entered:
        return None
    return (now - datetime.fromisoformat(entered.replace("Z", "+00:00"))).total_seconds()


def last_event(data: dict[str, Any]) -> dict[str, Any]:
    nodes = (data.get("timelineItems") or {}).get("nodes") or []
    return nodes[-1] if nodes and isinstance(nodes[-1], dict) else {}


def classify(data: dict[str, Any], head: str, timeout: float, now: datetime | None = None) -> dict[str, Any]:
    in_queue = data["isInMergeQueue"]
    base = {"head": data["headRefOid"], "base_ref": data["baseRefName"], "in_queue": in_queue}

    def stopped(reason: str, detail: str | None = None) -> dict[str, Any]:
        return {"state": "stopped", "reason": reason, "detail": detail, **base}

    if data["state"] == "MERGED":
        return {
            "state": "merged", "merge_commit": data["mergeCommit"]["oid"],
            "approved_head": data["headRefOid"] == head, **base,
        }
    if data["state"] != "OPEN":
        return stopped("closed")
    if data["headRefOid"] != head:
        return stopped("head-changed")
    entry_state = (data.get("mergeQueueEntry") or {}).get("state")
    event = last_event(data)
    if in_queue:
        if entry_state == "UNMERGEABLE":
            return stopped("unmergeable")
    elif data["mergeable"] == "CONFLICTING":
        return stopped("conflict", event.get("reason"))
    elif event.get("__typename") != "AddedToMergeQueueEvent":
        return stopped("removed" if event else "not-queued", event.get("reason"))
    # Out of the queue with no removal event: GitHub is still settling the merge.
    elapsed = queued_seconds(data, now or datetime.now(timezone.utc))
    if elapsed is not None and elapsed > timeout:
        # No removal event, so the PR can still merge.
        return {**stopped("timeout", f"queued for {int(elapsed)} seconds"), "in_queue": True}
    return {"state": "queued", "entry_state": entry_state, **base}


def status(repo: str, pr: int, head: str, timeout: float) -> dict[str, Any]:
    result = classify(read(repo, pr), head, timeout)
    if result["state"] == "stopped" and not result["in_queue"] and result["reason"] not in ("closed", "head-changed"):
        # Leaving the queue and becoming MERGED are separate updates; a single
        # read between them looks like a removal.
        time.sleep(SETTLE_SECONDS)
        result = classify(read(repo, pr), head, timeout)
    return result


def wait(repo: str, pr: int, head: str, timeout: float, interval: float) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    failures = 0
    while True:
        try:
            result = status(repo, pr, head, timeout)
            failures = 0
            if result["state"] != "queued":
                return result
            if time.monotonic() >= deadline:
                return {**result, "state": "stopped", "reason": "timeout", "detail": None, "in_queue": True}
        except READ_ERRORS:
            failures += 1
            if failures >= MAX_READ_FAILURES:
                raise
        time.sleep(max(0.0, min(interval, deadline - time.monotonic())) or 1)


DELETE_HEAD = """
mutation($repo: ID!, $ref: GitRefname!, $head: GitObjectID!) {
  updateRefs(input: {repositoryId: $repo, refUpdates: [{
    name: $ref, beforeOid: $head, afterOid: "0000000000000000000000000000000000000000"
  }]}) { clientMutationId }
}
"""


def local_cleanup(ref: str, head: str) -> str:
    """Never switch worktrees or run a second merge to remove a local ref."""
    try:
        listing = subprocess.run(
            ["git", "for-each-ref", "--format=%(refname) %(objectname) %(worktreepath)", ref],
            capture_output=True, text=True, timeout=30, check=True,
        )
        if not listing.stdout:
            return ""
        if listing.stdout.rstrip("\n") != f"{ref} {head} ":
            return "; local branch kept: checked out or moved"
        subprocess.run(
            ["git", "update-ref", "--no-deref", "-d", ref, head],
            capture_output=True, text=True, timeout=30, check=True,
        )
    except (*READ_ERRORS, subprocess.CalledProcessError) as error:
        cause = getattr(error, "stderr", None)
        return f"; local branch kept: {cause.strip() if isinstance(cause, str) and cause.strip() else repr(error)}"
    return ""


# Branches other work depends on, whatever GitHub protects.
LONG_LIVED = {"main", "master", "trunk", "develop", "dev", "staging", "production", "prod", "release"}


def long_lived(repo: str, base: str, ref: str) -> bool:
    """Whether the name or the base branch's configuration makes `ref` a branch to keep."""
    if ref.lower() in LONG_LIVED or ref.lower().startswith(("release/", "releases/")):
        return True
    owner, _, name = repo.partition("/")
    full = f"refs/heads/{base}"
    result = gh(
        "api", "graphql", "-f", f"query={CONFIG_QUERY}", "-f", f"owner={owner}", "-f", f"name={name}",
        "-f", f"ref={full}", "-f", f"file={full}:{CONFIG_FILE}",
    )
    if result.returncode:
        raise ValueError(f"could not read {CONFIG_FILE}")
    response = json.loads(result.stdout)
    repository = response["data"]["repository"]
    if response.get("errors") or not repository["ref"]["target"]["oid"]:
        raise ValueError(f"could not read {CONFIG_FILE}")
    blob = repository["object"]
    if blob is None:
        return False
    if blob["__typename"] != "Blob" or blob["isTruncated"] is not False:
        raise ValueError(f"could not read {CONFIG_FILE}")
    config = json.loads(blob["text"])
    return ref in (config.get("integration_branch"), config.get("promotion", {}).get("production_branch"))


def delete_branch(repo: str, pr: int, head: str, base: str) -> str:
    """Clean up an unshared, merged head. Cleanup failure preserves the merge outcome."""
    try:
        result = gh("api", f"repos/{repo}/pulls/{pr}")
        if result.returncode:
            return "kept: unreadable PR"
        pull = json.loads(result.stdout)
        ref, target = pull["head"]["ref"], pull["base"]["repo"]
        if (pull["head"]["repo"] or {}).get("full_name") != target["full_name"]:
            return "kept: the branch is in another repository"
        if (target["full_name"].lower() != repo.lower() or pull["base"]["ref"] != base
                or pull["merged"] is not True or pull["head"]["sha"] != head):
            return "kept: merge identity changed"
        if not ref or not target["default_branch"] or ref in (target["default_branch"], base) or long_lived(repo, base, ref):
            return "kept: it is a long-lived branch"
        for field, value in (("base", ref), ("head", f"{repo.split('/')[0]}:{ref}")):
            uses = gh("api", f"repos/{repo}/pulls?state=open&per_page=1&{field}={quote(value, safe='')}")
            if uses.returncode or json.loads(uses.stdout) != []:
                return "kept: shared branch or unreadable open PRs"
        result = gh("api", f"repos/{repo}/branches/{quote(ref, safe='')}")
        branch = json.loads(result.stdout)
        if result.returncode:
            if str(branch.get("status")) != "404":
                return "kept: unreadable"
            return "already deleted" + local_cleanup(f"refs/heads/{ref}", head)
        if branch["name"] != ref or branch["protected"] is not False or branch["commit"]["sha"] != head:
            return "kept: it is protected or moved after the merge"
        full_ref = f"refs/heads/{ref}"
        error = attempt(
            "api", "graphql", "-f", f"query={DELETE_HEAD}", "-f", f"repo={target['node_id']}",
            "-f", f"ref={full_ref}", "-f", f"head={head}",
        )
        return f"kept: {error}" if error else "deleted" + local_cleanup(full_ref, head)
    except (*READ_ERRORS, AttributeError, KeyError, TypeError) as error:
        return f"kept: {error!r}"


def merge(
    repo: str, pr: int, head: str, base: str, timeout: float, *, route: str, method: str,
    require_route: str | None = None, require_method: str | None = None,
) -> dict[str, Any]:
    """`route` and `method` are the approved plan; a different fresh plan stops the merge."""
    def outcome(data: dict[str, Any], permitted: dict[str, Any] | None = None) -> dict[str, Any]:
        result = classify(data, head, timeout)
        if result["state"] == "queued":
            if require_route == "direct":
                # Someone else queued it, or the queue became required during the merge.
                detail = "the PR is in the merge queue, but the caller requires a direct merge"
                return {**result, "state": "stopped", "reason": "plan-refused", "detail": detail, "in_queue": True}
            try:
                # Our own enqueue was permitted just before it; ask again only
                # when the queue's plan is no longer that one.
                if permitted is None or _branch_plan(repo, data) != permitted:
                    permitted_plan(repo, data, require_route, require_method)
            except READ_ERRORS as error:
                return {**result, "state": "stopped", "reason": "plan-refused", "detail": str(error), "in_queue": True}
        return result

    data = read(repo, pr)
    if data["state"] == "MERGED" and require_route == "direct":
        # Exit 1 keeps the recorded intent for manual reconciliation.
        raise PlanRefused("PR already merged outside this ship; cannot confirm a direct merge")
    if data["state"] == "MERGED" or data["isInMergeQueue"]:
        return outcome(data)
    if data["state"] != "OPEN" or data["isDraft"] or data["baseRefName"] != base:
        raise ValueError(f"PR must be open, ready and based on {base}")
    if data["headRefOid"] != head:
        raise ValueError("PR head changed; refresh the ship preflight")

    def stopped(reason: str, detail: str) -> dict[str, Any]:
        return {
            "state": "stopped", "reason": reason, "detail": detail,
            "head": data["headRefOid"], "base_ref": data["baseRefName"], "in_queue": False,
        }

    try:
        chosen, constrained = permitted_plan(repo, data, require_route, require_method)
    except PlanRefused as error:
        return stopped("plan-refused", str(error))
    if chosen != {"route": route, "method": method}:
        return stopped("plan-changed", f"approved {route}/{method}, now {chosen['route']}/{chosen['method']}")
    if chosen["route"] == "queue":
        # `gh pr merge` can enable auto-merge here instead of queueing; the
        # mutation only queues, and GitHub checks the head atomically.
        error = attempt(
            "api", "graphql", "-f", f"query={ENQUEUE}", "-f", f"id={data['id']}", "-f", f"head={head}",
        )
    elif constrained and data.get("mergeStateStatus") not in ("CLEAN", "HAS_HOOKS"):
        # The endpoint below applies the token's bypass rights; gh would refuse.
        return stopped("not-mergeable", f"merge state is {data.get('mergeStateStatus')}")
    elif constrained:
        # gh pr merge can switch to enqueue or auto-merge after a rules change.
        error = attempt(
            "api", "--method", "PUT", f"repos/{repo}/pulls/{pr}/merge",
            "-f", f"sha={head}", "-f", f"merge_method={method}",
        )
    else:
        # Leave both refs alone until the approved merge is confirmed.
        error = attempt(
            "pr", "merge", str(pr), "--repo", repo, f"--{chosen['method']}", "--match-head-commit", head,
        )
    # The server may have merged even if the request timed out.
    for read_number in range(CONFIRM_READS):
        if read_number:
            time.sleep(2)
        try:
            data = read(repo, pr)
        except READ_ERRORS:
            continue
        if data["state"] != "OPEN" or data["isInMergeQueue"] or data["headRefOid"] != head:
            if data["state"] == "MERGED" and require_route == "direct" and error:
                raise PlanRefused("PR merged after a failed direct request; reconcile the merge")
            result = {**chosen, **outcome(data, chosen)}
            if chosen["route"] == "direct" and result.get("approved_head"):
                result["branch_cleanup"] = (
                    f"kept: the merge request was not confirmed: {error}" if error else delete_branch(repo, pr, head, base)
                )
            return result
    if error:
        raise ValueError(f"Could not confirm the merge after gh failed: {error}")
    raise ValueError("Could not confirm the merge; read the PR's state before trying again")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("plan", "merge", "status", "wait"):
        command = commands.add_parser(name)
        command.add_argument("--repo", required=True)
        command.add_argument("--pr", required=True, type=int)
        if name in ("plan", "merge"):
            command.add_argument("--require-route", choices=("direct", "queue"), help="refuse any other route")
            command.add_argument("--require-method", choices=METHODS, help="refuse any other method")
        if name == "plan":
            command.add_argument("--base")
            command.add_argument("--head")
            continue
        command.add_argument("--head", required=True)
        command.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, help="seconds allowed in the queue")
        if name == "merge":
            command.add_argument("--base", required=True)
            command.add_argument("--route", required=True, choices=("direct", "queue"), help="the approved plan's route")
            command.add_argument("--method", required=True, help="the approved plan's method")
        if name == "wait":
            command.add_argument("--interval", type=float, default=30)
    args = parser.parse_args()
    try:
        if args.command == "plan":
            data = read(args.repo, args.pr)
            if args.base and data["baseRefName"] != args.base:
                raise PlanRefused("PR base changed")
            if args.head and data["headRefOid"] != args.head:
                raise PlanRefused("PR head changed")
            if args.head and data["state"] == "CLOSED":
                raise PlanRefused("PR is closed")
            print(json.dumps(plan(args.repo, data, args.require_route, args.require_method)))
            return 0
        if args.command == "merge":
            result = merge(
                args.repo, args.pr, args.head, args.base, args.timeout, route=args.route, method=args.method,
                require_route=args.require_route, require_method=args.require_method,
            )
        elif args.command == "status":
            result = status(args.repo, args.pr, args.head, args.timeout)
        else:
            result = wait(args.repo, args.pr, args.head, args.timeout, args.interval)
    except READ_ERRORS as error:
        print(f"Merge helper: {error}", file=sys.stderr)
        return 1
    print(json.dumps(result))
    return EXIT[result["state"]]


if __name__ == "__main__":
    raise SystemExit(main())
