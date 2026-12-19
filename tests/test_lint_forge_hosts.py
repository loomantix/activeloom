"""Unit tests for `scripts/lint-forge-hosts.py` (ADR 0022 host portability)."""
from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "scripts" / "lint-forge-hosts.py"

_spec = importlib.util.spec_from_file_location("lint_forge_hosts", SCRIPT)
assert _spec is not None and _spec.loader is not None
lint = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(lint)


def test_repository_has_no_hard_coded_gitlab_host() -> None:
    result = subprocess.run(
        [sys.executable, "-I", str(SCRIPT)], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr


def test_default_host_table_entries_are_allowed() -> None:
    for line in (
        '    "gitlab": "gitlab.com",',
        "  gitlab: 'gitlab.com',",
        "  Object.freeze({ github: 'github.com', gitlab: 'gitlab.com' });",
        'var FORGE_DEFAULT_HOSTS = Object.freeze({ github: "github.com", gitlab: "gitlab.com" });',
    ):
        assert lint.violations("x.py", line) == [], line


def test_other_host_spellings_are_flagged() -> None:
    for line in (
        'url = "https://gitlab.com/api/v4"',
        "glab api --hostname gitlab.com user",
        "host = 'GitLab.com'",
        "docs = 'https://docs.gitlab.com/api'",
        "  gitlab: 'gitlab.com', mirror: 'gitlab.com',",
    ):
        assert lint.violations("x.py", line) == ["x.py:1: hard-coded GitLab host"], line


def test_scope_covers_code_and_prompt_sources_only() -> None:
    assert lint.scanned("packages/review-ledger/src/forges/gitlab.ts")
    assert lint.scanned("scripts/sync-engine.py")
    assert lint.scanned("prompts/partials/forge/gitlab/critique.hbs")
    assert lint.scanned("prompts/skills/issues/SKILL.md")
    assert not lint.scanned("tests/fixtures/forge-config-cases.json")
    assert not lint.scanned("packages/review-ledger/src/__tests__/forge-gitlab.test.ts")
    assert not lint.scanned("docs/decisions/0022-gitlab-forge-abstraction.md")
    assert not lint.scanned(".claude/skills/critique/SKILL.md")
