#!/usr/bin/env python3
"""Verify every engine's critique lens table matches SUPPORTED_LENSES in review-ledger."""

from __future__ import annotations

import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
CONSTANTS_PATH = REPO_ROOT / "packages/review-ledger/src/constants.ts"

# A lens table row, or a numbered lens entry in the engines that list them.
LENS_ENTRY_RE = re.compile(r"^(?:\|[^|\n]*\| |\d+\. \*\*)`([a-z-]+)`", re.MULTILINE)

ENGINE_TEMPLATES: dict[str, Path] = {
    "claude": REPO_ROOT / "prompts/review/claude/skills/critique/SKILL.md.hbs",
    "codex": REPO_ROOT / "prompts/review/codex/skills/critique/SKILL.md.hbs",
    "agents": REPO_ROOT / "prompts/review/agents/skills/critique/SKILL.md.hbs",
}

RENDERED_SKILLS: dict[str, Path] = {
    ".claude": REPO_ROOT / ".claude/skills/critique/SKILL.md",
    ".codex": REPO_ROOT / ".codex/skills/critique/SKILL.md",
    ".agents": REPO_ROOT / ".agents/skills/critique/SKILL.md",
}


def load_canonical_lenses(constants_path: Path = CONSTANTS_PATH) -> tuple[str, ...]:
    text = constants_path.read_text(encoding="utf-8")
    match = re.search(
        r"export const SUPPORTED_LENSES\s*:[^=]*=\s*\[(?P<body>[^\]]+)\]",
        text,
        re.DOTALL,
    )
    if match is None:
        raise ValueError(f"SUPPORTED_LENSES not found in {constants_path}")
    lenses = re.findall(r"'([a-z0-9-]+)'", match.group("body"))
    if not lenses or len(set(lenses)) != len(lenses):
        raise ValueError(f"SUPPORTED_LENSES in {constants_path} is empty or has duplicates")
    return tuple(lenses)


def check_file(path: Path, canonical: tuple[str, ...]) -> list[str]:
    if not path.is_file():
        return [f"{path}: file missing"]
    text = path.read_text(encoding="utf-8")
    listed = LENS_ENTRY_RE.findall(text)
    if sorted(listed) != sorted(canonical):
        return [
            f"{path}: lens list {', '.join(listed) or '(none)'} "
            f"does not match SUPPORTED_LENSES {', '.join(canonical)}"
        ]
    return []


def check_all(repo_root: Path = REPO_ROOT) -> list[str]:
    canonical = load_canonical_lenses(
        repo_root / "packages/review-ledger/src/constants.ts"
    )
    errors: list[str] = []
    for path in (
        *(repo_root / p.relative_to(REPO_ROOT) for p in ENGINE_TEMPLATES.values()),
        *(repo_root / p.relative_to(REPO_ROOT) for p in RENDERED_SKILLS.values()),
    ):
        errors.extend(check_file(path, canonical))
    return errors


def main() -> int:
    errors = check_all()
    if errors:
        for err in errors:
            print(f"lint-review-lenses: {err}", file=sys.stderr)
        return 1
    canonical = load_canonical_lenses()
    print(f"lint-review-lenses: OK ({len(canonical)} canonical lenses verified across all engines)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
