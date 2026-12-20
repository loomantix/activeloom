#!/usr/bin/env python3
"""Read-only CI gate for a staging PR, including repositories without required checks.

On a GitLab repository the gate reads the merge request's head pipeline at the
exact head through the review ledger's `pipeline-gate`, and the PR is a merge
request (`--pr` its IID, `--repo` its project path).
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

LEDGER = Path(__file__).resolve().parents[2] / "critique/scripts/review-ledger.js"
FORGE_DEFAULT_HOSTS = {
    "github": "github.com",
    "gitlab": "gitlab.com",
}


def gh(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["gh", *args], capture_output=True, text=True, timeout=60, check=False,
    )


def ledger(*args: str) -> Any:
    result = subprocess.run(
        ["node", str(LEDGER), *args], capture_output=True, text=True, timeout=120, check=False,
    )
    if result.returncode:
        raise ValueError(result.stderr.strip() or "review ledger command failed")
    return json.loads(result.stdout)


def _may_be_gitlab() -> bool:
    """Cheap pre-check: False only when nothing could select GitLab."""
    root = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True, check=False,
    )
    if root.returncode != 0:
        return True
    config = Path(root.stdout.strip()) / ".activeloom-config.yml"
    try:
        if "forge" in config.read_text(encoding="utf-8"):
            return True
    except FileNotFoundError:
        pass
    except (OSError, UnicodeError):
        return True
    origin = subprocess.run(
        ["git", "remote", "get-url", "origin"], capture_output=True, text=True, check=False,
    )
    return origin.returncode == 0 and FORGE_DEFAULT_HOSTS["gitlab"] in origin.stdout.lower()


def on_gitlab() -> bool:
    """Ask the review ledger, which owns forge resolution, when GitLab is possible."""
    if not _may_be_gitlab():
        return False
    if not LEDGER.is_file():
        raise ValueError(f"GitLab checks require the review ledger helper at {LEDGER}")
    forge = ledger("forge")
    if not isinstance(forge, dict) or forge.get("kind") not in ("github", "gitlab"):
        raise ValueError("Could not resolve the repository forge")
    return forge["kind"] == "gitlab"


def verify_gitlab(repo: str, pr: str, head: str, jobs: list[str]) -> dict[str, object]:
    """Exact-head pipeline gate and mergeability for a GitLab merge request."""
    args = ["pipeline-gate", "--repo", repo, "--pr", pr, "--head", head]
    for job in jobs:
        args += ["--job", job]
    gate = ledger(*args)
    if not isinstance(gate, dict) or not isinstance(gate.get("verdict"), str):
        raise ValueError("Invalid pipeline gate response")
    verdict, reason = gate["verdict"], gate.get("reason", "")
    if verdict == "pending":
        raise ValueError("Checks are still pending")
    if verdict in ("stale", "none"):
        raise ValueError(f"No CI evidence at the head: {reason}")
    if verdict != "green":
        raise ValueError(f"Checks are not acceptable for merge: {reason}")
    if gate.get("mergeStatus") != "mergeable":
        raise ValueError(f"MR is not mergeable: {gate.get('mergeStatus')}")
    return {"head": head, "verdict": verdict, "merge_status": "mergeable"}


def pr_identity(repo: str, pr: str) -> dict[str, str]:
    fields = ("headRefOid", "headRefName", "mergeable", "mergeStateStatus")
    result = gh("pr", "view", pr, "--repo", repo, "--json", ",".join(fields))
    if result.returncode:
        raise ValueError("Could not read PR identity")
    data = json.loads(result.stdout)
    if not isinstance(data, dict) or not all(
        isinstance(data.get(key), str) and data[key] for key in fields
    ):
        raise ValueError("Invalid PR identity response")
    return {key: data[key] for key in fields}


def checks(repo: str, pr: str, branch: str, *, required: bool) -> list[dict[str, str]]:
    args = ["pr", "checks", pr, "--repo", repo, "--json", "bucket,name,state"]
    if required:
        args.append("--required")
    result = gh(*args)
    # gh reports the empty required subset as an error, even when CI exists.
    # Match only that complete diagnostic; other errors remain failures.
    if (
        required
        and result.returncode == 1
        and not result.stdout.strip()
        and result.stderr.strip() == f"no required checks reported on the '{branch}' branch"
    ):
        return []
    if result.returncode not in (0, 8):
        raise ValueError("Could not read checks or a check failed")
    if result.returncode == 8:
        raise ValueError("Checks are still pending")
    data = json.loads(result.stdout)
    if not isinstance(data, list) or not all(
        isinstance(item, dict)
        and all(isinstance(item.get(key), str) for key in ("bucket", "name", "state"))
        for item in data
    ):
        raise ValueError("Invalid checks response")
    # Skips remain provisional until verify reads same-head mergeability after CI.
    allowed = {"pass", "skipping"}
    if any(item["bucket"] not in allowed for item in data):
        raise ValueError("Checks are not acceptable for merge")
    return data


def verify(repo: str, pr: str, head: str) -> dict[str, object]:
    identity = pr_identity(repo, pr)
    if identity["headRefOid"] != head:
        raise ValueError("PR head changed; refresh the ship preflight")
    required = checks(repo, pr, identity["headRefName"], required=True)
    available = checks(repo, pr, identity["headRefName"], required=False)
    if not available:
        raise ValueError("No available CI evidence; cannot verify checks")
    final = pr_identity(repo, pr)
    if any(final[key] != identity[key] for key in ("headRefOid", "headRefName")):
        raise ValueError("PR head changed while checking CI")
    if final["mergeable"] != "MERGEABLE" or final["mergeStateStatus"] not in {"CLEAN", "HAS_HOOKS"}:
        raise ValueError("PR is not mergeable with CLEAN or HAS_HOOKS state")
    return {"head": head, "required_count": len(required), "available_count": len(available)}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--pr", required=True)
    parser.add_argument("--head", required=True)
    parser.add_argument(
        "--job", action="append", default=[],
        help="GitLab only: require this job alongside any project pipeline requirement (repeatable)",
    )
    args = parser.parse_args()
    try:
        if on_gitlab():
            result = verify_gitlab(args.repo, args.pr, args.head, args.job)
        elif args.job:
            raise ValueError("--job applies only to GitLab merge requests")
        else:
            result = verify(args.repo, args.pr, args.head)
    except (ValueError, OSError, subprocess.TimeoutExpired) as error:
        print(f"CI gate refused: {error}", file=sys.stderr)
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
