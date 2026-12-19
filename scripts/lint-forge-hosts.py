#!/usr/bin/env python3
"""Flag a hard-coded default GitLab host outside the forge default-host tables.

ADR 0022: GitLab support is designed for any host, so code reads the host from
`forge_host` and falls back to one default-host table per language. Each table
spells the default as a `gitlab: "gitlab.com"` mapping entry; any other
occurrence in tracked code or prompt sources is reported. Tests, fixtures and
prose documentation may name the default host and are not scanned.
"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
HOST_RE = re.compile(r"gitlab\.com", re.IGNORECASE)
DEFAULT_ENTRY_RE = re.compile(r"""\bgitlab["']?\s*:\s*["']gitlab\.com["']""")
SKIPPED_PREFIXES = ("tests/", "docs/", "packages/review-ledger/src/__tests__/")
BINARY_SUFFIXES = (".png", ".jpg", ".gif", ".svg", ".lock")
SKIPPED_SUFFIXES = (".md", *BINARY_SUFFIXES)
SKIPPED_NAMES = frozenset({"pnpm-lock.yaml", "package-lock.json"})


def violations(path: str, text: str) -> list[str]:
    """Return `path:line` reports for each hard-coded host in `text`."""
    found = []
    for number, line in enumerate(text.splitlines(), start=1):
        if HOST_RE.search(line) and not (
            DEFAULT_ENTRY_RE.search(line) and len(HOST_RE.findall(line)) == 1
        ):
            found.append(f"{path}:{number}: hard-coded GitLab host")
    return found


def scanned(path: str) -> bool:
    """Whether a repository-relative path is code or a prompt source."""
    if path.startswith("prompts/"):
        return not path.endswith(BINARY_SUFFIXES)
    return not (
        path.startswith(SKIPPED_PREFIXES)
        or path.endswith(SKIPPED_SUFFIXES)
        or Path(path).name in SKIPPED_NAMES
    )


def main() -> int:
    listed = subprocess.run(
        ["git", "ls-files", "-z"],
        cwd=REPO_ROOT,
        capture_output=True,
        check=True,
    ).stdout.decode("utf-8")
    reports: list[str] = []
    for path in filter(None, listed.split("\0")):
        if not scanned(path):
            continue
        try:
            text = (REPO_ROOT / path).read_text(encoding="utf-8")
        except (UnicodeDecodeError, FileNotFoundError, IsADirectoryError):
            continue
        reports.extend(violations(path, text))
    for report in reports:
        print(report, file=sys.stderr)
    if reports:
        print(
            "Read the host from `forge_host` and fall back to the forge default-host "
            "table (ADR 0022).",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
