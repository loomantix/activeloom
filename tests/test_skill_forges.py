"""GitHub-only skills (scripts/skill-forges.txt, ADR 0022).

A skill listed there is installed only for a consumer on a named forge: the
sync engine skips its files and `activeloom add` skips the skill (tested in
tests/cli/skill-forges.test.js). Each listed skill also stops at its first
step on any other forge.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
CANONICAL = ".activeloom-config.yml"
GITHUB_ONLY = {"actions-usage-audit", "copilot-review", "pr-stats", "reviewit"}
ROOTS = (".claude", ".codex", ".agents")
FAIL_FAST = re.compile(r"\*\*GitHub only\.\*\* Before anything else, check the forge\.")


def _skill_files() -> dict[str, list[Path]]:
    """Every tracked SKILL.md source and rendered copy, by skill name."""
    listing = subprocess.run(
        ["git", "ls-files", "-z", "--", *(f"{r}/skills/*/SKILL.md" for r in ROOTS), "prompts/**/SKILL.md.hbs"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    found: dict[str, list[Path]] = {}
    for rel in filter(None, listing.split("\0")):
        path = Path(rel)
        found.setdefault(path.parent.name, []).append(REPO_ROOT / path)
    return found


def test_declared_skills(sync_engine: ModuleType) -> None:
    declared = sync_engine.parse_skill_forges(REPO_ROOT)
    assert declared == {name: frozenset({"github"}) for name in GITHUB_ONLY}


def test_each_declared_skill_is_synced() -> None:
    """A declaration for a skill no target ships would be dead."""
    manifest = yaml.safe_load((REPO_ROOT / "scripts/sync-targets.yml").read_text())
    shipped = {
        target["destination"].split("/")[2]
        for harness in manifest["harnesses"].values()
        for target in harness["targets"]
        if "/skills/" in target.get("destination", "") and not target.get("delete")
    }
    assert GITHUB_ONLY <= shipped


def test_github_only_skills_fail_fast_and_others_do_not() -> None:
    files = _skill_files()
    for name in GITHUB_ONLY:
        assert files.get(name), name
        for path in files[name]:
            text = path.read_text(encoding="utf-8")
            # The check is the first paragraph under the title.
            first = re.search(r"^# .*\n\n(.*)\n", text, re.M)
            assert first and FAIL_FAST.match(first.group(1)), f"{path} lacks the GitHub-only check"
            assert f'"`{name}` works only on GitHub;' in first.group(1), path
    for name, paths in files.items():
        if name in GITHUB_ONLY:
            continue
        for path in paths:
            assert not FAIL_FAST.search(path.read_text(encoding="utf-8")), path


@pytest.mark.parametrize(
    ("text", "fragment"),
    [
        ("reviewit\n", "expected `<skill>: <forge ...>`"),
        ("reviewit:\n", "names no forge"),
        ("reviewit: bitbucket\n", "unknown forge(s) bitbucket"),
        ("reviewit: github\nreviewit: gitlab\n", "listed more than once"),
        ("Bad Name: github\n", "expected `<skill>: <forge ...>`"),
    ],
)
def test_malformed_declarations_refuse(
    sync_engine: ModuleType,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    text: str,
    fragment: str,
) -> None:
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts/skill-forges.txt").write_text(text)
    assert sync_engine.parse_skill_forges(tmp_path) is None
    assert fragment in capsys.readouterr().err


def test_missing_declaration_file_restricts_nothing(sync_engine: ModuleType, tmp_path: Path) -> None:
    assert sync_engine.parse_skill_forges(tmp_path) == {}


def _write(path: Path, doc: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(doc))


def _upstream(root: Path, retire: bool = False) -> Path:
    upstream = root / "upstream"
    (upstream / "scripts").mkdir(parents=True)
    for name in ("gh.md", "gh-script.py", "any.md"):
        (upstream / name).write_text(f"{name}\n")
    (upstream / "scripts/skill-forges.txt").write_text("# comment\ngh-only: github\n")
    targets: list[dict[str, Any]] = [
        {"source": "gh.md", "destination": ".claude/skills/gh-only/SKILL.md", "substitutions": []},
        {"source": "gh-script.py", "destination": ".claude/skills/gh-only/scripts/run.py", "substitutions": []},
        {"source": "any.md", "destination": ".claude/skills/any/SKILL.md", "substitutions": []},
    ]
    if retire:
        targets.append({"destination": ".claude/skills/gh-only/old.md", "delete": True})
    _write(
        upstream / "scripts/sync-targets.yml",
        {
            "harnesses": {"claude": {"root": ".claude", "targets": targets}},
            "shared": {"targets": [{"source": "any.md", "destination": "docs/skills/gh-only/x.md", "substitutions": []}]},
        },
    )
    return upstream


def _sync(
    sync_engine: ModuleType,
    upstream: Path,
    consumer: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: dict[str, Any],
) -> int:
    _write(consumer / CANONICAL, config)
    monkeypatch.setattr(
        "sys.argv",
        ["sync-engine.py", "--upstream-repo", str(upstream), "--consumer-dir", str(consumer)],
    )
    return int(sync_engine.main())


@pytest.fixture
def consumer(tmp_path: Path) -> Path:
    path = tmp_path / "consumer"
    path.mkdir()
    return path


@pytest.mark.parametrize("forge", [None, "github"])
def test_github_consumer_receives_github_only_skills(
    sync_engine: ModuleType,
    tmp_path: Path,
    consumer: Path,
    monkeypatch: pytest.MonkeyPatch,
    forge: str | None,
) -> None:
    config: dict[str, Any] = {"harnesses": ["claude"], "allowed_destinations": ["**"]}
    if forge:
        config["forge"] = forge
    assert _sync(sync_engine, _upstream(tmp_path), consumer, monkeypatch, config) == 0
    assert (consumer / ".claude/skills/gh-only/SKILL.md").is_file()
    assert (consumer / ".claude/skills/gh-only/scripts/run.py").is_file()
    assert (consumer / ".claude/skills/any/SKILL.md").is_file()


def test_gitlab_consumer_skips_github_only_skills(
    sync_engine: ModuleType,
    tmp_path: Path,
    consumer: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # The allowlist does not name the skipped skill: it is dropped before
    # admission control, so it needs no grant.
    config = {
        "harnesses": ["claude"],
        "forge": "gitlab",
        "forge_host": "gitlab.example.com",
        "allowed_destinations": [".claude/skills/any/**", "docs/**"],
    }
    assert _sync(sync_engine, _upstream(tmp_path), consumer, monkeypatch, config) == 0
    assert not (consumer / ".claude/skills/gh-only").exists()
    assert (consumer / ".claude/skills/any/SKILL.md").is_file()
    # Only harness skill directories are matched; a shared target is not a skill.
    assert (consumer / "docs/skills/gh-only/x.md").is_file()
    out = capsys.readouterr().out
    assert "skip .claude/skills/gh-only/SKILL.md (`gh-only` runs on github only; this repository's forge is gitlab)" in out
    assert "2 skipped" in out


def test_retirement_still_applies_on_gitlab(
    sync_engine: ModuleType,
    tmp_path: Path,
    consumer: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old = consumer / ".claude/skills/gh-only/old.md"
    old.parent.mkdir(parents=True)
    old.write_text("retired\n")
    config = {"harnesses": ["claude"], "forge": "gitlab", "allowed_destinations": ["**"]}
    assert _sync(sync_engine, _upstream(tmp_path, retire=True), consumer, monkeypatch, config) == 0
    assert not old.exists()


def test_malformed_declaration_refuses_the_sync(
    sync_engine: ModuleType,
    tmp_path: Path,
    consumer: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    upstream = _upstream(tmp_path)
    (upstream / "scripts/skill-forges.txt").write_text("gh-only: svn\n")
    config = {"harnesses": ["claude"], "allowed_destinations": ["**"]}
    assert _sync(sync_engine, upstream, consumer, monkeypatch, config) == 1
    assert not (consumer / ".claude/skills/any/SKILL.md").exists()
