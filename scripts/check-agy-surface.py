#!/usr/bin/env python3
"""Check the real pinned Agy surface without launching a reviewer."""

from __future__ import annotations

import argparse
from pathlib import Path
import re
import subprocess
import sys

ROOTS = (".agents", ".claude", ".codex")
LEDGER = "skills/critique/scripts/review-ledger.version"
INTEGRITY = "skills/critique/scripts/review-ledger.integrity"
PIN = "skills/critique/scripts/agy-surface.sha"
LAUNCHER = "skills/critique/scripts/run-agy-review.sh"
INLINE_PIN = re.compile(r'^agy_surface_sha="([0-9a-f]{40})"$', re.MULTILINE)
# A rebuilt bundle can keep its version while its integrity hash changes, so
# both files must agree across harnesses and with the pinned surface.
FIELDS = ((LEDGER, "ledger version"), (INTEGRITY, "ledger integrity"))
REPAIR = (
    "Commit A must bump and vendor the ledger; commit B must write A to "
    "agy-surface.sha in both the .claude and .codex critique scripts. "
    "Land both commits together with a merge commit to preserve A; do not squash "
    "or split the upgrade across PRs. See CONTRIBUTING.md."
)


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=False
    )
    if result.returncode:
        raise ValueError(result.stderr.strip())
    return result.stdout.strip()


def check(repo: Path, ref: str | None = None) -> str:
    def read(path: str) -> str:
        return git(repo, "show", f"{ref}:{path}") if ref else (repo / path).read_text().strip()

    def exists(path: str) -> bool:
        return (
            subprocess.run(
                ["git", "-C", str(repo), "cat-file", "-e", f"{ref}:{path}"],
                capture_output=True,
                check=False,
            ).returncode
            == 0
        )

    pins = set()
    values: dict[str, set[str]] = {path: set() for path, _ in FIELDS}
    for root in ROOTS:
        # The native .agents agent-loop launcher trusts the fetched base, not
        # a companion pin. Its ledger must still agree with the relay surface.
        if root != ".agents":
            path = f"{root}/{PIN}"
            if ref and not exists(path):
                # A release made before the pin moved into its own file keeps
                # it on one line of its launcher.
                path = f"{root}/{LAUNCHER}"
                pin = " ".join(INLINE_PIN.findall(read(path)))
            else:
                pin = read(path).strip()
            if not re.fullmatch(r"[0-9a-f]{40}", pin):
                raise ValueError(f"{path}: expected exactly one full commit pin")
            pins.add(pin)
        for path, label in FIELDS:
            value = read(f"{root}/{path}")
            if not value:
                raise ValueError(f"{root}/{path}: empty {label}")
            values[path].add(value)
    if len(pins) != 1:
        raise ValueError("Agy launcher pins differ across harnesses")
    if len(values[LEDGER]) != 1:
        raise ValueError("Engine ledger versions differ across harnesses")
    if len(values[INTEGRITY]) != 1:
        raise ValueError("Engine ledger integrity hashes differ across harnesses")
    pin = pins.pop()
    current = {path: values[path].pop() for path, _ in FIELDS}
    for path, label in FIELDS:
        try:
            surface = git(repo, "show", f"{pin}:.agents/{path}")
        except ValueError as error:
            raise ValueError(
                f"Cannot read pinned surface {pin} .agents/{path}; fetch full history "
                f"(fetch-depth: 0) or fetch that SHA. {error}"
            ) from error
        if not surface:
            raise ValueError(f"Pinned surface {pin} .agents/{path}: empty {label}")
        if surface != current[path]:
            noun = "ledger" if path == LEDGER else "ledger integrity"
            raise ValueError(
                f"Pinned surface {pin} {noun} is {surface}; engine {noun} is {current[path]}"
            )
    return (
        f"Agy surface {pin}: all three engines match ledger {current[LEDGER]} "
        f"(integrity {current[INTEGRITY]})"
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path(__file__).resolve().parent.parent)
    parser.add_argument("--ref", help="Check a release commit instead of working files")
    args = parser.parse_args()
    try:
        print(check(args.repo, args.ref))
    except (OSError, ValueError) as error:
        print(f"Agy surface check failed: {error}\n{REPAIR}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
