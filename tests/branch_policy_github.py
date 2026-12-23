"""Synthetic GitHub for the unsupported branch-rules tests.

`respond` answers one `gh` command line from a plain state dictionary. Tests call
it in-process, or run this file as the `gh` executable with the state on disk.
"""

from __future__ import annotations

import copy
import json
import os
import sys
from pathlib import Path
from typing import Any

REPO = "example/repository"
HEAD = "c" * 40
PARENT = "d" * 40
TARGET = "e" * 40
OTHER = "f" * 40
PLAN_LIMIT = {
    "message": "Upgrade to GitHub Pro or make this repository public to enable this feature.",
    "documentation_url": "https://docs.github.com/rest/repos/rules#get-rules-for-a-branch",
    "status": "403",
}
OK_HEADERS = {
    "Content-Type": "application/json; charset=utf-8",
    "X-Ratelimit-Remaining": "4931",
}


def commit(sha: str, verified: bool) -> dict[str, Any]:
    reason = "valid" if verified else "unsigned"
    return {
        "sha": sha,
        "parents": [{}],
        "commit": {
            "message": "chore: synthetic",
            "verification": {"verified": verified, "reason": reason},
        },
    }


def unsupported_state() -> dict[str, Any]:
    """A private personal repository whose plan has no branch rules."""
    branch = {"name": "main", "commit": {"sha": TARGET}, "protected": False}
    return {
        "rules": {"status": 403, "headers": dict(OK_HEADERS), "body": dict(PLAN_LIMIT)},
        "repo": {
            "full_name": REPO,
            "url": f"https://api.github.com/repos/{REPO}",
            "private": True,
            "visibility": "private",
            "owner": {"login": "example", "type": "User"},
        },
        "branch": {**copy.deepcopy(branch), "protection": {"enabled": False}},
        "unprotected": [
            [{"name": "dev", "commit": {"sha": OTHER}, "protected": False}],
            [branch],
        ],
        "graphql": {
            "data": {
                "repository": {
                    "nameWithOwner": REPO,
                    "visibility": "PRIVATE",
                    "owner": {"__typename": "User"},
                    "rulesets": {"totalCount": 0},
                    "ref": {
                        "name": "main",
                        "target": {"oid": TARGET},
                        "branchProtectionRule": None,
                        "refUpdateRule": None,
                    },
                }
            }
        },
        "commits": [commit(PARENT, False), commit(HEAD, True)],
        "head": HEAD,
        "base_ref": "main",
        "comments": [],
        # From this branch-rules read onwards, these paths take these values.
        "change_at": 0,
        "change": [],
        "rules_reads": 0,
        "calls": [],
    }


def assign(state: dict[str, Any], path: list[Any], value: Any) -> None:
    target: Any = state
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value


def _ok(value: Any) -> tuple[int, str, str]:
    return 0, json.dumps(value), ""


def _rules(state: dict[str, Any], args: list[str]) -> tuple[int, str, str]:
    if "--include" not in args:
        state["rules_reads"] += 1
        if state["rules_reads"] == state["change_at"]:
            for path, value in state["change"]:
                assign(state, path, value)
    rules = state["rules"]
    paged = "--paginate" in args
    if rules["status"] == 200:
        if paged and rules.get("later_page_fails"):
            return 1, json.dumps(rules["body"])[:-1], "gh: Server Error (HTTP 502)"
        text = json.dumps(rules["body"] if paged else rules["body"][0])
        code, error = 0, ""
    else:
        body = rules["body"]
        text = body if isinstance(body, str) else json.dumps(body)
        code, error = 1, f"gh: synthetic failure (HTTP {rules['status']})"
    if "--include" in args:
        headers = "".join(f"{key}: {value}\r\n" for key, value in rules["headers"].items())
        text = rules.get("raw") or f"HTTP/2.0 {rules['status']} Synthetic\r\n{headers}\r\n{text}"
    return code, text, error


def respond(
    state: dict[str, Any], args: list[str], stdin: str | None = None
) -> tuple[int, str, str]:
    """Return the exit code, stdout and stderr `gh` would give."""
    state["calls"].append(args)
    joined = " ".join(args)
    prefix = f"repos/{REPO}"
    if "/rules/branches/" in joined:
        return _rules(state, args)
    if args[:2] == ["api", "user"]:
        return (0, "reviewer", "") if "--jq" in args else _ok({"login": "reviewer"})
    if args[:2] == ["pr", "view"]:
        return 0, state["head"], ""
    if args[:2] == ["api", "graphql"]:
        if "issueOrPullRequest" in joined:
            nodes = [
                {
                    "databaseId": row["id"],
                    "body": row["body"],
                    "author": row["user"],
                    "createdAt": row["created_at"],
                    "lastEditedAt": None,
                }
                for row in state["comments"]
            ]
            page = {
                "nodes": nodes,
                "totalCount": len(nodes),
                "pageInfo": {"hasNextPage": False, "endCursor": None},
            }
            return _ok([{"data": {"repository": {"issueOrPullRequest": {"comments": page}}}}])
        return _ok(state["graphql"])
    if "POST" in args:
        row = {
            "id": len(state["comments"]) + 1,
            "body": json.loads(stdin or "{}")["body"],
            "user": {"login": "reviewer"},
            "created_at": "2026-01-01T00:00:00Z",
        }
        state["comments"].append(row)
        return _ok(row)
    endpoint = next(arg for arg in args if arg.startswith("repos/"))
    if endpoint == prefix:
        return _ok(state["repo"])
    if endpoint.startswith(f"{prefix}/branches?protected=false"):
        return _ok(state["unprotected"])
    if endpoint.startswith(f"{prefix}/branches/"):
        return _ok(state["branch"])
    if endpoint == f"{prefix}/pulls/7":
        return _ok(
            {
                "commits": len(state["commits"]),
                "changed_files": 1,
                "head": {"sha": state["head"]},
                "base": {"ref": state["base_ref"]},
            }
        )
    if endpoint.startswith(f"{prefix}/pulls/7/commits"):
        return _ok([state["commits"]])
    if endpoint.startswith(f"{prefix}/pulls/7/files"):
        change = {"filename": "a.py", "status": "modified", "additions": 1, "deletions": 0}
        return _ok([[{**change, "patch": "+x"}]])
    if endpoint.startswith(f"{prefix}/pulls/7/comments"):
        return _ok([[]])
    if endpoint.startswith(f"{prefix}/issues/7/comments"):
        return _ok([state["comments"]])
    if endpoint.startswith(f"{prefix}/issues/comments/"):
        return _ok(state["comments"][int(endpoint.rsplit("/", 1)[1]) - 1])
    return 2, "", f"unexpected synthetic gh request: {args}"


def main() -> int:
    path = Path(os.environ["BRANCH_POLICY_STATE"])
    state = json.loads(path.read_text(encoding="utf-8"))
    stdin = sys.stdin.read() if "--input" in sys.argv else None
    code, out, error = respond(state, sys.argv[1:], stdin)
    path.write_text(json.dumps(state), encoding="utf-8")
    sys.stdout.write(out)
    sys.stderr.write(error)
    return code


if __name__ == "__main__":
    sys.exit(main())
