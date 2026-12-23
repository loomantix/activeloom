"""Contract for the per-user review profile helper that launchers resolve through."""

from __future__ import annotations

import importlib.util
import json
import os
import pty
import select
import stat
import subprocess
import sys
import time
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "prompts/skills/review-setup/scripts"
COPIES = [
    ROOT / ".claude/skills/review-setup/scripts",
    ROOT / ".codex/skills/review-setup/scripts",
    ROOT / ".agents/skills/review-setup/scripts",
    ROOT / ".claude/skills/critique/scripts",
    ROOT / ".codex/skills/critique/scripts",
]
FILES = ("review-profile.py", "review-profile.defaults.json", "review-settings.py")
# The effective order mode of a profile that has never opted in.
FIXED = {"lean": "fixed", "deep": "fixed"}


def load() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "review_profile", ROOT / ".claude/skills/review-setup/scripts/review-profile.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def profile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "config" / "review-profile.json"
    monkeypatch.setenv("ACTIVELOOM_REVIEW_PROFILE", str(path))
    monkeypatch.delenv("ACTIVELOOM_REVIEW_MODEL", raising=False)
    monkeypatch.delenv("ACTIVELOOM_REVIEW_EFFORT", raising=False)
    return path


def run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    status = load().main(list(argv))
    captured = capsys.readouterr()
    return status, captured.out, captured.err


@pytest.mark.parametrize("copy", COPIES, ids=lambda p: str(p.relative_to(ROOT)))
def test_every_shipped_copy_matches_the_single_source(copy: Path) -> None:
    for name in FILES:
        assert (copy / name).read_bytes() == (SOURCE / name).read_bytes()


def test_recommended_defaults_are_a_valid_profile(
    capsys: pytest.CaptureFixture[str],
) -> None:
    status, out, _ = run(capsys, "defaults")
    assert status == 0
    defaults = json.loads(out)
    assert set(defaults["engines"]) == {"claude", "codex", "gemini"}
    assert set(defaults["order"]) == {"lean", "deep"}


def test_no_profile_blocks_resolution_and_points_at_setup(
    profile: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for command in (
        ["resolve", "--engine", "claude"],
        ["launch-args", "--engine", "gemini"],
        ["order", "--tier", "deep"],
        ["set", "claude.effort=high"],
    ):
        status, out, err = run(capsys, *command)
        assert status == 3, command
        assert out == ""
        assert "review-setup" in err
    assert not profile.exists()


def test_show_reports_an_unconfigured_profile_without_failing(
    profile: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    status, out, _ = run(capsys, "show")
    report = json.loads(out)
    assert status == 0
    assert report["configured"] is False
    assert report["path"] == str(profile)


def test_init_writes_confirmed_defaults_privately(
    profile: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    status, _, _ = run(capsys, "init", "--accept-defaults", "claude.effort=high")
    assert status == 0
    assert stat.S_IMODE(profile.stat().st_mode) == 0o600
    stored = json.loads(profile.read_text())
    assert stored["engines"]["claude"] == {
        "model": "claude-opus-5-5",
        "effort": "high",
        "worker": {"model": "claude-opus-5-5", "effort": "high"},
    }
    assert stored["confirmed_at"]
    status, out, _ = run(capsys, "resolve", "--engine", "claude")
    assert json.loads(out) == {
        "engine": "claude",
        "model": "claude-opus-5-5",
        "effort": "high",
        "launch": "pane",
        "order_mode": {"lean": "fixed", "deep": "fixed"},
        "source": "user profile",
    }


def test_init_refuses_to_overwrite_without_replace(
    profile: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(capsys, "init", "--accept-defaults")[0] == 0
    before = profile.read_bytes()
    assert run(capsys, "init", "--accept-defaults", "codex.effort=max")[0] == 1
    assert profile.read_bytes() == before
    assert (
        run(capsys, "init", "--accept-defaults", "--replace", "codex.effort=max")[0]
        == 0
    )
    assert json.loads(profile.read_text())["engines"]["codex"]["effort"] == "max"


def test_capacity_fallback_is_optional_atomic_and_overridable(
    profile: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(capsys, "init", "--accept-defaults")[0] == 0
    assert "fallback" not in json.loads(run(capsys, "resolve", "--engine", "codex")[1])
    assert run(capsys, "set", "codex.fallback.model=gpt-5.6-sol")[0] == 2
    assert "fallback" not in json.loads(profile.read_text())["engines"]["codex"]
    assert (
        run(
            capsys,
            "set",
            "codex.fallback.model=gpt-5.6-sol",
            "codex.fallback.effort=medium",
        )[0]
        == 0
    )
    settings = json.loads(run(capsys, "resolve", "--engine", "codex")[1])
    assert settings["fallback"] == {"model": "gpt-5.6-sol", "effort": "medium"}
    assert (
        run(capsys, "set", "--repo", "example/project", "codex.fallback=none")[0] == 0
    )
    assert (
        json.loads(
            run(capsys, "resolve", "--engine", "codex", "--repo", "example/project")[1]
        )["fallback"]
        is None
    )
    assert run(capsys, "unset", "--repo", "example/project", "codex.fallback")[0] == 0
    assert (
        json.loads(
            run(capsys, "resolve", "--engine", "codex", "--repo", "example/project")[1]
        )["fallback"]
        == settings["fallback"]
    )
    assert run(capsys, "set", "codex.fallback=none")[0] == 0
    assert (
        json.loads(run(capsys, "resolve", "--engine", "codex")[1])["fallback"] is None
    )


@pytest.mark.parametrize(
    "assignments",
    [
        ["codex.fallback.model=inherit", "codex.fallback.effort=medium"],
        ["codex.fallback.model=--unsafe", "codex.fallback.effort=medium"],
        ["codex.fallback.model=gpt-5.6-sol", "codex.fallback.effort=extreme"],
        ["claude.fallback.model=sonnet", "claude.fallback.effort=medium"],
    ],
)
def test_invalid_fallback_does_not_change_profile(
    profile: Path, capsys: pytest.CaptureFixture[str], assignments: list[str]
) -> None:
    run(capsys, "init", "--accept-defaults")
    before = profile.read_bytes()
    assert run(capsys, "set", *assignments)[0] == 2
    assert profile.read_bytes() == before


def test_init_from_file_validates_the_whole_document(
    tmp_path: Path, profile: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = tmp_path / "chosen.json"
    source.write_text(
        json.dumps(
            {
                "engines": {
                    "claude": {"model": "sonnet", "effort": "low"},
                    "codex": {"model": "inherit", "effort": "medium"},
                    "gemini": {"model": "gemini-3.7-flash-high", "effort": "high"},
                },
                "order": {"lean": ["codex"], "deep": ["codex", "claude"]},
            }
        )
    )
    assert run(capsys, "init", "--from-file", str(source))[0] == 0
    assert run(capsys, "order", "--tier", "deep")[1].strip() == "codex,claude"


@pytest.mark.parametrize(
    "assignment",
    [
        "claude.effort=extreme",
        "gemini.effort=xhigh",
        "gemini.model=inherit",
        "claude.model=--dangerously-skip-permissions",
        "claude.model=has space",
        "order.deep=claude,claude",
        "order.deep=claude,copilot",
        "order.nightly=claude",
        "claude.temperature=1",
        "claude.effort",
    ],
)
def test_invalid_settings_are_rejected_without_writing(
    profile: Path, capsys: pytest.CaptureFixture[str], assignment: str
) -> None:
    assert run(capsys, "init", "--accept-defaults")[0] == 0
    before = profile.read_bytes()
    status, _, err = run(capsys, "set", assignment)
    assert status == 2
    assert err.startswith("review profile:")
    assert profile.read_bytes() == before


def test_repository_overrides_layer_over_user_settings(
    profile: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run(capsys, "init", "--accept-defaults")
    assert (
        run(
            capsys,
            "set",
            "--repo",
            "example/project",
            "codex.model=example-model",
            "order.lean=codex,gemini",
        )[0]
        == 0
    )
    other = json.loads(run(capsys, "resolve", "--engine", "codex")[1])
    scoped = json.loads(
        run(capsys, "resolve", "--engine", "codex", "--repo", "example/project")[1]
    )
    assert other["model"] == "gpt-6-astra"
    assert scoped == {
        "engine": "codex",
        "model": "example-model",
        "effort": "medium",
        "launch": "pane",
        "order_mode": FIXED,
        "source": "repository override",
    }
    assert run(capsys, "order", "--tier", "lean", "--repo", "example/project")[
        1
    ].strip() == ("codex,gemini")

    assert run(capsys, "unset", "--repo", "example/project", "codex.model")[0] == 0
    assert "repos" in json.loads(profile.read_text())
    assert run(capsys, "unset", "--repo", "example/project", "order.lean")[0] == 0
    assert "repos" not in json.loads(profile.read_text())
    assert run(capsys, "unset", "--repo", "example/project")[0] == 1


@pytest.mark.parametrize("legacy", [False, True])
def test_repository_override_identity_is_case_insensitive(
    profile: Path, capsys: pytest.CaptureFixture[str], legacy: bool
) -> None:
    assert run(capsys, "init", "--accept-defaults")[0] == 0
    assert run(
        capsys, "set", "--repo", "Example/Project", "codex.model=example-model",
        "order.lean=codex,gemini",
    )[0] == 0
    document = json.loads(profile.read_text())
    assert list(document["repos"]) == ["example/project"]
    if legacy:
        document["repos"]["Example/Project"] = document["repos"].pop("example/project")
        profile.write_text(json.dumps(document))
    resolved = json.loads(
        run(capsys, "resolve", "--engine", "codex", "--repo", "EXAMPLE/PROJECT")[1]
    )
    assert resolved["model"] == "example-model"
    assert resolved["source"] == "repository override"
    assert run(capsys, "order", "--tier", "lean", "--repo", "example/PROJECT")[
        1
    ].strip() == "codex,gemini"
    assert run(capsys, "set", "--repo", "EXAMPLE/project", "codex.effort=max")[0] == 0
    assert list(json.loads(profile.read_text())["repos"]) == ["example/project"]
    assert run(capsys, "unset", "--repo", "EXAMPLE/project", "codex.model")[0] == 0
    assert run(capsys, "unset", "--repo", "example/PROJECT")[0] == 0
    assert "repos" not in json.loads(profile.read_text())


def test_import_rejects_duplicate_repository_case_variants(
    tmp_path: Path, profile: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(capsys, "init", "--accept-defaults")[0] == 0
    before = profile.read_bytes()
    document = json.loads(before)
    document["repos"] = {
        "Example/Project": {"engines": {"codex": {"effort": "low"}}},
        "example/project": {"engines": {"codex": {"effort": "max"}}},
    }
    source = tmp_path / "duplicate-repos.json"
    source.write_text(json.dumps(document))
    status, _, error = run(capsys, "init", "--replace", "--from-file", str(source))
    assert status == 2
    assert "duplicate repository" in error
    assert profile.read_bytes() == before


def test_run_pinned_settings_take_precedence_and_are_validated(
    profile: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ACTIVELOOM_REVIEW_MODEL", "opus")
    monkeypatch.setenv("ACTIVELOOM_REVIEW_EFFORT", "max")
    status, out, _ = run(capsys, "launch-args", "--engine", "claude")
    assert status == 0
    assert out == "opus\nmax\n"
    assert not profile.exists()

    monkeypatch.setenv("ACTIVELOOM_REVIEW_EFFORT", "max")
    assert run(capsys, "launch-args", "--engine", "gemini")[0] == 2

    monkeypatch.delenv("ACTIVELOOM_REVIEW_EFFORT")
    assert run(capsys, "resolve", "--engine", "claude")[0] == 2


def test_profile_file_problems_are_reported_not_ignored(
    tmp_path: Path, profile: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    profile.parent.mkdir(parents=True)
    profile.write_text("{not json")
    assert run(capsys, "resolve", "--engine", "claude")[0] == 2

    run(capsys, "init", "--accept-defaults", "--replace")
    document = json.loads(profile.read_text())
    document["extra"] = True
    profile.write_text(json.dumps(document))
    status, _, err = run(capsys, "show")
    assert status == 2
    assert "unknown keys" in err

    target = tmp_path / "elsewhere.json"
    target.write_text("{}")
    profile.unlink()
    os.symlink(target, profile)
    assert run(capsys, "resolve", "--engine", "claude")[0] == 2


def test_profile_location_follows_xdg_and_rejects_relative_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("ACTIVELOOM_REVIEW_PROFILE", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    assert run(capsys, "path")[1].strip() == str(
        tmp_path / "activeloom/review-profile.json"
    )
    monkeypatch.setenv("ACTIVELOOM_REVIEW_PROFILE", "relative.json")
    assert run(capsys, "path")[0] == 2


def test_detect_reports_each_engine_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "agy"
    fake.write_text("#!/bin/sh\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir))
    report = json.loads(run(capsys, "detect")[1])
    assert report["gemini"] == {
        "cli": "agy",
        "installed": True,
        "suggested_availability": "available",
    }
    assert report["claude"]["installed"] is False
    assert report["claude"]["suggested_availability"] == "unavailable"


# Schema v2: engine availability, worker settings, and missing-key status.

REVIEWER_V1 = {
    "claude": {"model": "opus", "effort": "medium"},
    "codex": {"model": "inherit", "effort": "high"},
    "gemini": {"model": "gemini-3.7-flash-high", "effort": "high"},
}


def write_profile(path: Path, **fields: object) -> None:
    document: dict[str, object] = {
        "schema_version": 2,
        "defaults_version": "2026.09.13",
        "confirmed_at": "2026-01-01T00:00:00Z",
        "engines": json.loads(json.dumps(REVIEWER_V1)),
        "order": {"lean": ["claude", "codex"], "deep": ["claude", "codex", "gemini"]},
    }
    document.update(fields)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document))


def test_defaults_prefill_worker_settings_from_reviewer_values(
    capsys: pytest.CaptureFixture[str],
) -> None:
    defaults = json.loads(run(capsys, "defaults")[1])
    assert defaults["schema_version"] == 9
    assert "checker" not in defaults  # the checker has no default
    for settings in defaults["engines"].values():
        assert settings["worker"] == {
            "model": settings["model"],
            "effort": settings["effort"],
        }


def test_v1_profile_is_read_without_rewriting_and_reports_missing_worker_keys(
    profile: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_profile(profile, schema_version=1)
    before = profile.read_bytes()
    status, out, _ = run(capsys, "resolve", "--engine", "claude")
    assert status == 0
    assert json.loads(out) == {
        "engine": "claude",
        "model": "opus",
        "effort": "medium",
        "launch": "pane",
        "order_mode": FIXED,
        "source": "user profile",
    }
    assert run(capsys, "order", "--tier", "deep")[1].strip() == "claude,codex,gemini"
    report = json.loads(run(capsys, "show")[1])
    assert report["missing"] == [
        f"{engine}.worker.{field}"
        for engine in ("claude", "codex", "gemini")
        for field in ("model", "effort")
    ]
    assert report["suggested"]["claude.worker.model"] == "opus"
    assert report["suggested"]["codex.worker.effort"] == "high"
    status, out, _ = run(capsys, "check")
    assert status == 3
    assert json.loads(out)["missing"] == report["missing"]
    status, out, err = run(capsys, "resolve", "--engine", "codex", "--role", "worker")
    assert status == 3
    assert json.loads(out)["missing"] == ["codex.worker.model", "codex.worker.effort"]
    assert "review-setup" in err
    assert profile.read_bytes() == before

    assert (
        run(capsys, "set", "claude.worker.model=sonnet", "claude.worker.effort=low")[0]
        == 0
    )
    stored = json.loads(profile.read_text())
    assert stored["schema_version"] == 2
    assert stored["engines"]["claude"] == {
        "model": "opus",
        "effort": "medium",
        "worker": {"model": "sonnet", "effort": "low"},
    }
    assert stored["engines"]["codex"] == REVIEWER_V1["codex"]


def test_profile_without_version_2_settings_is_still_written_as_version_1(
    profile: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Older synced copies of the helper read only version 1, and the profile is
    # shared by every repository on the machine.
    write_profile(profile, schema_version=1)
    assert run(capsys, "set", "claude.effort=high", "codex.fallback=none")[0] == 0
    assert run(capsys, "set", "--repo", "example/project", "codex.model=gpt-x")[0] == 0
    stored = json.loads(profile.read_text())
    assert stored["schema_version"] == 1
    assert run(capsys, "set", "--repo", "example/project", "codex.worker.effort=low")[
        0
    ] == 0
    assert json.loads(profile.read_text())["schema_version"] == 2
    assert run(capsys, "unset", "--repo", "example/project", "codex.worker.effort")[0] == 0
    assert json.loads(profile.read_text())["schema_version"] == 1
    assert run(capsys, "set", "gemini.availability=available")[0] == 0
    assert json.loads(profile.read_text())["schema_version"] == 2


def test_profile_missing_only_new_keys_exits_3_not_2(
    profile: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    engines = json.loads(json.dumps(REVIEWER_V1))
    del engines["gemini"]
    write_profile(profile, engines=engines)
    assert run(capsys, "resolve", "--engine", "claude")[0] == 0
    status, out, err = run(capsys, "launch-args", "--engine", "gemini")
    assert status == 3
    assert json.loads(out)["missing"] == ["gemini.model", "gemini.effort"]
    assert "exactly" not in err
    status, out, _ = run(capsys, "check", "--need", "gemini")
    assert status == 3
    report = json.loads(out)
    assert report["complete"] is False
    assert report["missing"] == ["gemini.model", "gemini.effort"]


def test_check_answers_whether_a_run_has_what_it_needs(
    profile: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    status, out, _ = run(capsys, "check", "--need", "claude")
    assert status == 3
    assert json.loads(out) == {
        "complete": False,
        "configured": False,
        "missing": ["claude.model", "claude.effort"],
        "order_mode": FIXED,
        "path": str(profile),
        "suggested": {},
        "unavailable": [],
    }
    write_profile(profile)
    assert run(capsys, "check", "--need", "claude", "codex", "order.deep")[0] == 0
    status, out, _ = run(capsys, "check", "--need", "claude.worker")
    assert status == 3
    assert json.loads(out)["missing"] == ["claude.worker.model", "claude.worker.effort"]
    assert run(capsys, "check", "--need", "copilot")[0] == 2
    assert run(capsys, "check", "--need", "claude.reviewer")[0] == 2

    assert run(capsys, "init", "--accept-defaults", "--replace")[0] == 0
    status, out, _ = run(capsys, "check")
    assert status == 0
    assert json.loads(out)["complete"] is True
    assert json.loads(out)["missing"] == []


def test_init_prefills_workers_from_the_chosen_reviewer_values(
    profile: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert (
        run(
            capsys,
            "init",
            "--accept-defaults",
            "claude.model=sonnet",
            "codex.effort=max",
            "codex.worker.effort=low",
        )[0]
        == 0
    )
    engines = json.loads(profile.read_text())["engines"]
    assert engines["claude"]["worker"] == {"model": "sonnet", "effort": "medium"}
    assert engines["codex"]["worker"] == {"model": "gpt-6-astra", "effort": "low"}


def test_worker_settings_resolve_separately_from_reviewer_settings(
    profile: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    assert run(capsys, "init", "--accept-defaults")[0] == 0
    assert (
        run(capsys, "set", "claude.worker.model=sonnet", "claude.worker.effort=high")[0]
        == 0
    )
    assert json.loads(run(capsys, "resolve", "--engine", "claude")[1]) == {
        "engine": "claude",
        "model": "claude-opus-5-5",
        "effort": "medium",
        "launch": "pane",
        "order_mode": FIXED,
        "source": "user profile",
    }
    assert json.loads(
        run(capsys, "resolve", "--engine", "claude", "--role", "worker")[1]
    ) == {
        "engine": "claude",
        "role": "worker",
        "model": "sonnet",
        "effort": "high",
        "execution": "local",
        "source": "user profile",
    }
    assert (
        run(capsys, "launch-args", "--engine", "claude", "--role", "worker")[1]
        == "sonnet\nhigh\n"
    )
    # Run pins cover reviewer settings only.
    monkeypatch.setenv("ACTIVELOOM_REVIEW_MODEL", "opus")
    monkeypatch.setenv("ACTIVELOOM_REVIEW_EFFORT", "max")
    assert (
        run(capsys, "launch-args", "--engine", "claude", "--role", "worker")[1]
        == "sonnet\nhigh\n"
    )


def test_worker_fallback_follows_the_codex_fallback_rules(
    profile: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(capsys, "init", "--accept-defaults")[0] == 0
    before = profile.read_bytes()
    for assignments in (
        ["claude.worker.fallback.model=sonnet"],
        ["claude.worker.fallback.model=inherit", "claude.worker.fallback.effort=low"],
        ["claude.worker.fallback.model=sonnet", "claude.worker.fallback.effort=huge"],
        ["gemini.worker.model=inherit"],
        ["claude.worker.temperature=1"],
    ):
        assert run(capsys, "set", *assignments)[0] == 2, assignments
        assert profile.read_bytes() == before
    assert (
        run(
            capsys,
            "set",
            "claude.worker.fallback.model=sonnet",
            "claude.worker.fallback.effort=low",
        )[0]
        == 0
    )
    worker = json.loads(
        run(capsys, "resolve", "--engine", "claude", "--role", "worker")[1]
    )
    assert worker["fallback"] == {"model": "sonnet", "effort": "low"}
    assert "fallback" not in json.loads(run(capsys, "resolve", "--engine", "claude")[1])
    assert run(capsys, "set", "claude.worker.fallback=none")[0] == 0
    assert (
        json.loads(run(capsys, "resolve", "--engine", "claude", "--role", "worker")[1])[
            "fallback"
        ]
        is None
    )


def test_repository_overrides_may_set_worker_keys_but_not_availability(
    profile: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(capsys, "init", "--accept-defaults")[0] == 0
    assert (
        run(
            capsys,
            "set",
            "--repo",
            "example/project",
            "codex.worker.effort=low",
            "codex.worker.fallback.model=example-model",
            "codex.worker.fallback.effort=medium",
        )[0]
        == 0
    )
    scoped = json.loads(
        run(
            capsys,
            "resolve",
            "--engine",
            "codex",
            "--role",
            "worker",
            "--repo",
            "example/project",
        )[1]
    )
    assert scoped["model"] == "gpt-6-astra"
    assert scoped["effort"] == "low"
    assert scoped["fallback"] == {"model": "example-model", "effort": "medium"}
    assert scoped["source"] == "repository override"
    assert run(capsys, "unset", "--repo", "example/project", "codex.worker.effort")[0] == 0
    assert (
        run(capsys, "unset", "--repo", "example/project", "codex.worker.fallback")[0]
        == 0
    )
    assert "repos" not in json.loads(profile.read_text())

    before = profile.read_bytes()
    status, _, err = run(
        capsys, "set", "--repo", "example/project", "gemini.availability=unavailable"
    )
    assert status == 2
    assert "global" in err
    assert profile.read_bytes() == before


def test_unavailable_engines_are_stored_only_by_setup_and_kept_out_of_orders(
    profile: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(capsys, "init", "--accept-defaults")[0] == 0
    before = profile.read_bytes()
    # The deep order still names gemini, so marking it unavailable is refused.
    status, _, err = run(capsys, "set", "gemini.availability=unavailable")
    assert status == 1
    assert "order.deep" in err
    assert profile.read_bytes() == before
    assert run(capsys, "set", "gemini.availability=maybe")[0] == 2
    assert (
        run(
            capsys, "set", "order.deep=claude,codex", "gemini.availability=unavailable"
        )[0]
        == 0
    )
    stored = json.loads(profile.read_text())
    assert stored["engines"]["gemini"]["availability"] == "unavailable"
    assert stored["engines"]["gemini"]["model"] == "gemini-3.8-flash-high"
    snapshot = profile.read_bytes()
    assert run(capsys, "set", "order.lean=claude,gemini")[0] == 1
    assert run(capsys, "set", "--repo", "example/project", "order.lean=gemini")[0] == 1
    assert profile.read_bytes() == snapshot

    assert run(capsys, "resolve", "--engine", "gemini")[0] == 1
    assert run(capsys, "launch-args", "--engine", "gemini", "--role", "worker")[0] == 1
    status, out, _ = run(capsys, "check", "--need", "claude", "gemini.worker")
    assert status == 1
    assert json.loads(out)["unavailable"] == ["gemini"]
    # A full check skips engines the user does not have.
    assert run(capsys, "check")[0] == 0

    assert run(capsys, "set", "gemini.availability=available")[0] == 0
    assert run(capsys, "resolve", "--engine", "gemini")[0] == 0


def test_init_leaves_unavailable_engines_out_of_proposed_orders(
    profile: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert (
        run(capsys, "init", "--accept-defaults", "gemini.availability=unavailable")[0]
        == 0
    )
    stored = json.loads(profile.read_text())
    assert stored["order"] == {"lean": ["claude", "codex"], "deep": ["claude", "codex"]}
    assert stored["engines"]["gemini"]["availability"] == "unavailable"
    status, _, _ = run(
        capsys,
        "init",
        "--accept-defaults",
        "--replace",
        "codex.availability=unavailable",
        "order.lean=codex",
    )
    assert status == 1
    assert json.loads(profile.read_text()) == stored


def test_detect_suggests_unavailability_but_never_writes_it(
    tmp_path: Path,
    profile: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert run(capsys, "init", "--accept-defaults")[0] == 0
    before = profile.read_bytes()
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    report = json.loads(run(capsys, "detect")[1])
    assert {entry["suggested_availability"] for entry in report.values()} == {
        "unavailable"
    }
    assert profile.read_bytes() == before


# --- version skew between synced copies of this helper -----------------------
#
# The profile is one machine-global file, but the helper that reads it ships as
# a per-repository copy, so at any moment some checkouts are behind. That makes
# the file a wire protocol between helper versions rather than a local config,
# and these pin the parts of that contract a reader cannot re-derive: read
# forward, refuse to write what you cannot represent, and say so when a write
# raises the floor for everyone else.


def newer_profile(profile: Path, capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
    """A valid current profile relabelled as the next schema, with future content."""
    run(capsys, "init", "--accept-defaults", "--replace")
    document: dict[str, Any] = json.loads(profile.read_text())
    module = load()
    document["schema_version"] = module.SCHEMA_VERSION + 1
    document["telemetry"] = {"enabled": True}
    document["engines"]["claude"]["reasoning"] = "extended"
    document["engines"]["claude"].setdefault("worker", {})["concurrency"] = 4
    document["engines"]["qwen"] = {"model": "q", "effort": "high"}
    profile.write_text(json.dumps(document, indent=2))
    return document


def test_a_newer_profile_still_resolves_the_settings_this_helper_models(
    profile: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    newer_profile(profile, capsys)

    status, out, _ = run(capsys, "resolve", "--engine", "claude")

    # The unknown engine, the unknown engine key and the unknown top-level key
    # are all set aside; the reviewer pair this helper does understand resolves.
    assert status == 0
    assert json.loads(out)["engine"] == "claude"


def test_a_newer_profile_is_never_written_back(
    profile: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    newer_profile(profile, capsys)
    before = profile.read_bytes()

    status, _, err = run(capsys, "set", "claude.effort=high")

    # Writing would serialize only the modelled subset and silently delete the
    # rest, which is worse than refusing: the settings lost belong to a checkout
    # that is ahead, not behind.
    assert status == 1
    assert "sync this checkout" in err
    assert profile.read_bytes() == before


def test_a_profile_that_declares_a_reader_floor_is_refused_outright(
    profile: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    document = newer_profile(profile, capsys)
    module = load()
    document["min_reader_version"] = module.SCHEMA_VERSION + 1
    profile.write_text(json.dumps(document, indent=2))

    status, _, err = run(capsys, "resolve", "--engine", "claude")

    # Forward tolerance assumes a newer schema only ADDED content. This is the
    # escape hatch for a change that does not hold that promise, so it must not
    # be read on a best-effort basis.
    assert status == 2
    assert "min_reader_version" not in err  # the message names the remedy, not the field
    assert "sync this checkout" in err


def test_raising_the_stored_version_warns_that_older_checkouts_lose_the_profile(
    profile: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run(capsys, "init", "--accept-defaults", "--replace")
    # The recommended defaults already carry worker pairs, which is itself a
    # version 2 profile. Strip them to get the version 1 shape an older
    # checkout would have written.
    document = json.loads(profile.read_text())
    for settings in document["engines"].values():
        settings.pop("worker", None)
    document["schema_version"] = 1
    profile.write_text(json.dumps(document, indent=2))
    assert json.loads(profile.read_text())["schema_version"] == 1

    status, _, err = run(
        capsys, "set", "claude.worker.model=opus", "claude.worker.effort=medium"
    )

    # The only moment a human is present and the consequence is still cheap to
    # avoid. Storing a worker pair is what forces version 2, and every checkout
    # on a version 1 helper stops being able to read the file.
    assert status == 0
    assert json.loads(profile.read_text())["schema_version"] == 2
    assert "schema_version 2 (was 1)" in err
    assert "sync" in err


def test_tolerance_does_not_extend_to_the_current_schema(
    profile: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run(capsys, "init", "--accept-defaults", "--replace")
    document = json.loads(profile.read_text())
    document["telemetry"] = {"enabled": True}
    profile.write_text(json.dumps(document, indent=2))

    # At or below this helper's version an unrecognized key is a typo or a
    # corrupted file, not content from the future. Guards the forward rule
    # against widening into "ignore anything unexpected".
    assert run(capsys, "show")[0] == 2


def run_with_reader_version(
    capsys: pytest.CaptureFixture[str], version: int, *argv: str
) -> tuple[int, str, str]:
    """Drive a reader that models an older schema than the writer on disk.

    `load()` returns a fresh module per call, so lowering SCHEMA_VERSION on one
    instance simulates a checkout that has not synced yet without vendoring a
    second copy of the helper that would rot on its own schedule.
    """
    module = load()
    # setattr rather than attribute assignment: `load()` is typed ModuleType,
    # whose attributes mypy --strict will not let us assign to by name.
    setattr(module, "SCHEMA_VERSION", version)
    status = module.main(list(argv))
    captured = capsys.readouterr()
    return status, captured.out, captured.err


def test_the_current_writers_output_is_readable_by_an_older_reader(
    profile: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The forward rule has to hold for real writer output, not only synthetic documents.

    Every other forward-tolerance test here builds the newer profile by hand. That
    proves the reader honours the rule but not that the writer stays inside it, so
    an additive change to the writer alone would pass them all and still break every
    checkout that has not synced — the exact failure this tolerance exists to stop.
    """
    run(capsys, "init", "--accept-defaults", "--replace")
    stored = json.loads(profile.read_text())["schema_version"]
    assert stored >= 2, "writer must store a version an older reader can be behind"

    status, out, _ = run_with_reader_version(
        capsys, stored - 1, "resolve", "--engine", "claude"
    )

    assert status == 0
    assert json.loads(out)["engine"] == "claude"


def test_an_older_reader_that_models_everything_present_may_still_write(
    profile: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Forward tolerance must not refuse more than it has to.

    The write refusal is keyed on content this reader cannot represent, not on
    the version number alone. A reader that is merely behind, and models every
    setting the profile actually holds, loses nothing by saving it — refusing
    there would strand a checkout that is perfectly capable of the edit. The
    truncation case, where content really would be dropped, is covered by
    test_a_newer_profile_is_never_written_back.
    """
    run(capsys, "init", "--accept-defaults", "--replace")
    stored = json.loads(profile.read_text())["schema_version"]
    engines_before = json.loads(profile.read_text())["engines"]

    status, _, err = run_with_reader_version(
        capsys, stored - 1, "set", "claude.effort=high"
    )

    assert status == 0, err
    after = json.loads(profile.read_text())
    assert after["engines"]["claude"]["effort"] == "high"
    # Every engine and every setting that was there is still there.
    assert set(after["engines"]) == set(engines_before)
    for engine, settings in engines_before.items():
        assert set(after["engines"][engine]) >= set(settings)


def test_every_key_the_current_writer_emits_is_modelled_by_the_reader(
    profile: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Hold the shared key constants to the writer.

    `prune_foreign` keeps exactly the modelled keys and `validate_profile`
    rejects everything else. A key the writer emits but neither constant names
    would be pruned out of a newer profile silently, so this fails at the moment
    the writer gains it rather than when somebody's checkout stops reading.
    """
    run(capsys, "init", "--accept-defaults", "--replace")
    module = load()
    document = json.loads(profile.read_text())

    assert set(document) <= module.PROFILE_KEYS
    for engine, settings in document.get("engines", {}).items():
        assert set(settings) <= module.engine_settings_keys(engine)
        worker = settings.get("worker")
        if isinstance(worker, dict):
            assert set(worker) <= module.worker_keys(engine)
    for override in document.get("repos", {}).values():
        assert set(override) <= module.REPO_OVERRIDE_KEYS


def test_reviewit_availability_can_be_set_and_checked(
    profile: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(capsys, "init", "--accept-defaults")[0] == 0

    # Initially reviewit is not configured; check --need reviewit succeeds.
    status, out, _ = run(capsys, "check", "--need", "reviewit")
    assert status == 0

    # Marking reviewit unavailable succeeds and reflects in profile and show.
    status, _, _ = run(capsys, "set", "reviewit.availability=unavailable")
    assert status == 0
    stored = json.loads(profile.read_text())
    assert stored["reviewit"]["availability"] == "unavailable"

    status, out, _ = run(capsys, "show")
    assert status == 0
    assert json.loads(out)["reviewit"]["availability"] == "unavailable"

    # check --need reviewit now refuses with status 1.
    status, out, err = run(capsys, "check", "--need", "reviewit")
    assert status == 1
    assert "marked unavailable: reviewit" in err
    assert json.loads(out)["unavailable"] == ["reviewit"]

    # General check without --need still succeeds.
    assert run(capsys, "check")[0] == 0

    # Setting reviewit back to available succeeds.
    assert run(capsys, "set", "reviewit.availability=available")[0] == 0
    assert run(capsys, "check", "--need", "reviewit")[0] == 0

    # Invalid availability is rejected.
    assert run(capsys, "set", "reviewit.availability=maybe")[0] == 2

    # Repository override cannot set reviewit.
    status, _, err = run(
        capsys, "set", "--repo", "example/project", "reviewit.availability=unavailable"
    )
    assert status == 2
    assert "global only" in err


def test_a_profile_holding_reviewit_stays_readable_by_a_reader_without_it(
    profile: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Storing `reviewit` must raise the stored version past readers that lack it.

    Stored at their own version, those readers treat the key as corruption and
    fail every preflight on the machine; stored above it, they read what they
    model and refuse only the write.
    """
    assert run(capsys, "init", "--accept-defaults", "--replace")[0] == 0
    status, _, err = run(capsys, "set", "reviewit.availability=unavailable")
    assert status == 0, err
    stored = json.loads(profile.read_text())["schema_version"]
    assert stored == 3
    assert f"storing schema_version {stored}" in err

    def older_reader(*argv: str) -> tuple[int, str]:
        module = load()
        setattr(module, "SCHEMA_VERSION", stored - 1)
        setattr(module, "PROFILE_KEYS", module.PROFILE_KEYS - {"reviewit"})
        status = module.main(list(argv))
        return status, capsys.readouterr().out

    status, out = older_reader("resolve", "--engine", "claude")
    assert status == 0
    assert json.loads(out)["engine"] == "claude"

    before = profile.read_bytes()
    assert older_reader("set", "claude.effort=high")[0] == 1
    assert profile.read_bytes() == before


def test_claude_worker_execution_defaults_local_and_is_claude_only(
    profile: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(capsys, "init", "--accept-defaults")[0] == 0
    assert "execution" not in json.loads(profile.read_text())["engines"]["claude"]["worker"]

    def worker(engine: str, *repo: str) -> dict[str, Any]:
        argv = ["resolve", "--engine", engine, "--role", "worker", *repo]
        status, out, _ = run(capsys, *argv)
        assert status == 0
        return dict(json.loads(out))

    assert worker("claude")["execution"] == "local"
    # Only Claude has a cloud runner, so other engines neither report nor accept it.
    assert "execution" not in worker("codex")
    before = profile.read_bytes()
    for assignment in ("codex.worker.execution=cloud", "claude.worker.execution=remote"):
        assert run(capsys, "set", assignment)[0] == 2, assignment
        assert profile.read_bytes() == before

    assert run(capsys, "set", "claude.worker.execution=cloud")[0] == 0
    assert worker("claude")["execution"] == "cloud"
    # launch-args stays two lines; execution never becomes a CLI flag.
    assert (
        run(capsys, "launch-args", "--engine", "claude", "--role", "worker")[1]
        == "claude-opus-5-5\nmedium\n"
    )
    assert run(capsys, "set", "claude.worker.execution=local")[0] == 0

    # Per-repository scope layers over the user's value and unsets cleanly.
    repo = ("--repo", "example/project")
    assert run(capsys, "set", *repo, "claude.worker.execution=cloud")[0] == 0
    assert worker("claude", *repo)["execution"] == "cloud"
    assert worker("claude", *repo)["source"] == "repository override"
    assert worker("claude")["execution"] == "local"
    assert run(capsys, "unset", *repo, "claude.worker.execution")[0] == 0
    assert worker("claude", *repo)["execution"] == "local"


def test_storing_worker_execution_keeps_the_profile_readable_by_older_readers(
    profile: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`execution` raises the stored version only when present, past readers lacking it."""
    assert run(capsys, "init", "--accept-defaults", "--replace")[0] == 0
    assert json.loads(profile.read_text())["schema_version"] == 2
    status, _, err = run(capsys, "set", "--repo", "example/project", "claude.worker.execution=cloud")
    assert status == 0, err
    assert json.loads(profile.read_text())["schema_version"] == 4
    assert "storing schema_version 4" in err

    def older_reader(*argv: str) -> tuple[int, str]:
        module = load()
        setattr(module, "SCHEMA_VERSION", 3)
        setattr(module, "EXECUTION_ENGINES", ())
        status = module.main(list(argv))
        return status, capsys.readouterr().out

    status, out = older_reader(
        "resolve", "--engine", "claude", "--role", "worker", "--repo", "example/project"
    )
    assert status == 0
    assert "execution" not in json.loads(out)
    before = profile.read_bytes()
    assert older_reader("set", "claude.effort=high")[0] == 1
    assert profile.read_bytes() == before

    # Removing the only `execution` lets the profile drop back to its oldest version.
    assert run(capsys, "unset", "--repo", "example/project")[0] == 0
    assert json.loads(profile.read_text())["schema_version"] == 2


def test_silent_repos_are_stored_with_a_reader_floor(
    profile: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(capsys, "init", "--accept-defaults")[0] == 0
    status, out, _ = run(capsys, "silent", "--add", "Client/*", "--repo", "client/app")
    assert status == 0
    assert json.loads(out) == {
        "pattern": "client/*", "repo": "client/app", "repos": ["client/*"], "silent": True,
    }
    stored = json.loads(profile.read_text())
    assert stored["silent"] == {"repos": ["client/*"]}
    # A copy that predates `silent` would drop it and post; the floor makes it refuse.
    assert stored["schema_version"] == 5
    assert stored["min_reader_version"] == 5

    assert json.loads(run(capsys, "silent", "--repo", "loomantix/x")[1])["silent"] is False
    assert run(capsys, "silent", "--remove", "client/*")[0] == 0
    stored = json.loads(profile.read_text())
    assert "silent" not in stored and "min_reader_version" not in stored


def test_silent_rejects_malformed_patterns(
    profile: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(capsys, "init", "--accept-defaults")[0] == 0
    assert run(capsys, "silent", "--add", "client")[0] == 2
    assert run(capsys, "silent", "--remove", "client/app")[0] == 1
    document = json.loads(profile.read_text())
    document["silent"] = {"repos": []}
    profile.write_text(json.dumps(document))
    assert run(capsys, "show")[0] == 2


def test_silent_matcher_agrees_with_the_ledger_helper() -> None:
    module = load()
    vectors = json.loads((ROOT / "tests/fixtures/silent-globs.json").read_text())
    for vector in vectors:
        assert module.silent_pattern_matches(vector["pattern"], vector["repo"]) is vector["match"]


def test_reviewer_launch_defaults_to_pane_and_layers_per_repository(
    profile: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(capsys, "init", "--accept-defaults")[0] == 0

    def launch(engine: str, *repo: str) -> str:
        status, out, err = run(capsys, "resolve", "--engine", engine, *repo)
        assert status == 0, err
        return str(json.loads(out)["launch"])

    assert {engine: launch(engine) for engine in ("claude", "codex", "gemini")} == {
        "claude": "pane", "codex": "pane", "gemini": "pane",
    }
    # Unset is not stored; show reports the effective value per engine.
    assert "launch" not in json.loads(profile.read_text())["engines"]["gemini"]
    assert json.loads(run(capsys, "show")[1])["launch"]["gemini"] == "pane"

    before = profile.read_bytes()
    for assignment in ("gemini.reviewer.launch=terminal", "gemini.launch=user"):
        assert run(capsys, "set", assignment)[0] == 2, assignment
        assert profile.read_bytes() == before

    repo = ("--repo", "example/project")
    assert run(capsys, "set", *repo, "gemini.reviewer.launch=user")[0] == 0
    assert launch("gemini", *repo) == "user"
    assert launch("gemini") == "pane"
    assert launch("claude", *repo) == "pane"
    assert json.loads(run(capsys, "show", *repo)[1])["launch"]["gemini"] == "user"
    # Placement never reaches the launch flags.
    assert run(capsys, "launch-args", "--engine", "gemini", *repo)[1] == "gemini-3.8-flash-high\nhigh\n"

    assert run(capsys, "set", "codex.reviewer.launch=user")[0] == 0
    assert launch("codex", *repo) == "user"
    assert run(capsys, "set", *repo, "codex.reviewer.launch=pane")[0] == 0
    assert launch("codex", *repo) == "pane"
    assert launch("codex") == "user"

    assert run(capsys, "unset", *repo, "gemini.reviewer.launch")[0] == 0
    assert launch("gemini", *repo) == "pane"


def test_storing_reviewer_launch_keeps_the_profile_readable_by_older_readers(
    profile: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(capsys, "init", "--accept-defaults", "--replace")[0] == 0
    assert json.loads(profile.read_text())["schema_version"] == 2
    status, _, err = run(capsys, "set", "gemini.reviewer.launch=user")
    assert status == 0, err
    stored = json.loads(profile.read_text())
    assert stored["schema_version"] == 6
    assert "min_reader_version" not in stored

    # An older copy sets the placement aside, still resolves, and refuses to write.
    def older_reader(*argv: str) -> tuple[int, str]:
        module = load()
        setattr(module, "SCHEMA_VERSION", 5)
        keys = module.engine_settings_keys
        setattr(module, "engine_settings_keys", lambda engine: keys(engine) - {"launch"})
        status = module.main(list(argv))
        return status, capsys.readouterr().out

    status, out = older_reader("resolve", "--engine", "gemini")
    assert status == 0
    assert json.loads(out)["engine"] == "gemini"
    before = profile.read_bytes()
    assert older_reader("set", "claude.effort=high")[0] == 1
    assert profile.read_bytes() == before

    assert run(capsys, "set", "gemini.reviewer.launch=pane")[0] == 0
    assert json.loads(profile.read_text())["schema_version"] == 6


# --- agy policy ----------------------------------------------------------------
#
# The policy ships off. These tests turn it on in a temporary copy of the helper
# with schema 7, as activation will. HOME and the profile are always temporary,
# agy itself is never started, and the secret is fake.

AGY_PLANS = ("consumer", "api-key", "adc", "business-sign-in")
LEAK_MARKER = "fake-secret-value-for-tests"
ACK = {"notice_version": 1, "accepted_at": "2026-01-01T00:00:00Z"}
BLOCK_STATUS = {
    "manual": 1,
    "acknowledgement-outdated": 1,
    "route-conflict": 1,
    "route-mismatch": 1,
    "route-undetermined": 1,
    "check-failed": 2,
    "profile-newer": 2,
    "unanswered": 3,
}


def agy_section(plan: str, orchestration: str) -> dict[str, Any]:
    section: dict[str, Any] = {"plan": plan, "orchestration": orchestration}
    if (plan, orchestration) == ("consumer", "automated"):
        section["risk_ack"] = dict(ACK)
    return section


class ActivePolicy:
    """A temporary copy of the helper with the policy on and schema 7."""

    def __init__(
        self, directory: Path, profile: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        self.profile = profile
        self.capsys = capsys
        self.notice_version = 1
        directory.mkdir()
        self.script = directory / "review-profile.py"
        text = (SOURCE / "review-profile.py").read_text()
        for off, on in (
            ("\nAGY_POLICY_ACTIVE = False\n", "\nAGY_POLICY_ACTIVE = True\n"),
        ):
            assert text.count(off) == 1
            text = text.replace(off, on)
        self.script.write_text(text)
        defaults = json.loads((SOURCE / "review-profile.defaults.json").read_text())
        (directory / "review-profile.defaults.json").write_text(json.dumps(defaults))

    def load(self) -> ModuleType:
        spec = importlib.util.spec_from_file_location("active_profile", self.script)
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        setattr(module, "AGY_NOTICE_VERSION", self.notice_version)
        return module

    def run(self, *argv: str) -> tuple[int, str, str]:
        status = self.load().main(list(argv))
        captured = self.capsys.readouterr()
        return status, captured.out, captured.err

    def check(self, *launch_args: str) -> tuple[int, dict[str, Any]]:
        status, out, err = self.run("agy-check", "--", *launch_args)
        assert LEAK_MARKER not in out + err
        report = dict(json.loads(out))
        if status:
            assert report["decision"] == "blocked"
            assert "agy launch blocked:" in err
            assert "Why: " in err and "Next: " in err
            assert "notice, version 1" in err or self.notice_version != 1
        else:
            assert report["decision"] == "allowed"
        return status, report

    def blocked(self, *launch_args: str) -> str:
        status, report = self.check(*launch_args)
        reason = str(report["reason"])
        assert status == BLOCK_STATUS[reason], reason
        return reason

    def store(self, section: Any, **fields: object) -> None:
        write_profile(self.profile, schema_version=7, agy=section, **fields)

    def stored(self) -> dict[str, Any]:
        return dict(json.loads(self.profile.read_text()))

    def enable_in_terminal(self, plan: str, phrase: str) -> tuple[int, str]:
        master, slave = pty.openpty()
        process = subprocess.Popen(
            [sys.executable, "-I", str(self.script), "agy-enable", "--plan", plan],
            stdin=slave, stdout=slave, stderr=slave, start_new_session=True,
        )
        os.close(slave)
        output = b""
        answered = False
        deadline = time.monotonic() + 20
        try:
            while time.monotonic() < deadline:
                if not select.select([master], [], [], 0.1)[0]:
                    continue
                try:
                    chunk = os.read(master, 4096)
                except OSError:  # Linux reports EIO once the terminal closes.
                    break
                if not chunk:
                    break
                output += chunk
                if not answered and output.endswith(b"\n> "):
                    os.write(master, phrase.encode() + b"\n")
                    answered = True
            return process.wait(timeout=10), output.decode()
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
            os.close(master)


@pytest.fixture
def active(
    tmp_path: Path,
    profile: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> ActivePolicy:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    for name in ("GEMINI_API_KEY", "AGY_ADC_AUTH"):
        monkeypatch.delenv(name, raising=False)
    return ActivePolicy(tmp_path / "active", profile, capsys)


def agy_user_settings(text: str) -> Path:
    path = Path(os.environ["HOME"]) / ".gemini/antigravity-cli/settings.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def select_route(plan: str, monkeypatch: pytest.MonkeyPatch) -> None:
    if plan == "api-key":
        agy_user_settings('{"modelProvider": "gemini"}')
        monkeypatch.setenv("GEMINI_API_KEY", LEAK_MARKER)
    elif plan == "adc":
        monkeypatch.setenv("AGY_ADC_AUTH", "true")


def test_agy_policy_ships_off_and_nothing_outside_the_code_turns_it_on(
    profile: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    module = load()
    assert module.AGY_POLICY_ACTIVE is False
    assert module.SCHEMA_VERSION == 9
    assert module.AGY_SCHEMA_VERSION == 7
    for value in ("1", "true"):
        monkeypatch.setenv("AGY_POLICY_ACTIVE", value)
        monkeypatch.setenv("ACTIVELOOM_AGY_POLICY_ACTIVE", value)
        assert load().AGY_POLICY_ACTIVE is False

    inactive = (0, {"decision": "policy-inactive"})

    def check() -> tuple[int, Any]:
        status, out, _ = run(capsys, "agy-check", "--", "--model", "m")
        return status, json.loads(out)

    assert check() == inactive
    assert run(capsys, "init", "--accept-defaults")[0] == 0
    before = profile.read_bytes()
    assert run(capsys, "set", "agy.plan=consumer")[0] == 2
    assert run(capsys, "set", "agy.orchestration=automated")[0] == 2
    assert run(capsys, "check", "--need", "agy")[0] == 2
    for plan in AGY_PLANS:
        status, _, err = run(capsys, "agy-enable", "--plan", plan)
        assert status == 1
        assert "policy-inactive" in err
    assert profile.read_bytes() == before
    for command in ("show", "check"):
        assert "agy" not in json.loads(run(capsys, command)[1])

    source = profile.with_name("source.json")
    document = json.loads(before)
    for orchestration in ("manual", "automated"):
        document["agy"] = agy_section("api-key", orchestration)
        source.write_text(json.dumps(document))
        assert run(capsys, "init", "--replace", "--from-file", str(source))[0] == 2
        assert profile.read_bytes() == before
    del document["agy"]
    document["min_reader_version"] = load().SCHEMA_VERSION + 1
    source.write_text(json.dumps(document))
    assert run(capsys, "init", "--replace", "--from-file", str(source))[0] == 2
    assert profile.read_bytes() == before
    # A profile cannot turn it on either, whatever schema it claims.
    for version in (6, 7, 8):
        write_profile(profile, schema_version=version, agy=agy_section("adc", "manual"))
        assert check() == inactive


@pytest.mark.parametrize("plan", AGY_PLANS)
@pytest.mark.parametrize("orchestration", ["manual", "automated"])
def test_every_valid_agy_policy_loads(
    active: ActivePolicy,
    monkeypatch: pytest.MonkeyPatch,
    plan: str,
    orchestration: str,
) -> None:
    section = agy_section(plan, orchestration)
    active.store(section)
    assert json.loads(active.run("show")[1])["agy"] == section
    assert active.run("check", "--need", "agy")[0] == 0
    select_route(plan, monkeypatch)
    if orchestration == "manual":
        assert active.blocked() == "manual"
        return
    status, report = active.check("--model", "m", "--print", "prompt")
    assert status == 0
    checked = plan in ("api-key", "adc")
    assert report == {
        "decision": "allowed",
        "plan": plan,
        "orchestration": "automated",
        "route": "configuration-checked" if checked else "declared-not-verified",
    }
    # An unrelated write keeps the policy exactly as it was confirmed.
    assert active.run("set", "claude.effort=high")[0] == 0
    assert active.stored()["agy"] == section


@pytest.mark.parametrize(
    "section",
    [
        None,
        [],
        {},
        {"plan": "consumer"},
        {"orchestration": "manual"},
        {"plan": LEAK_MARKER, "orchestration": "manual"},
        {"plan": "enterprise", "orchestration": "manual"},
        {"plan": ["adc"], "orchestration": "manual"},
        {"plan": "adc", "orchestration": LEAK_MARKER},
        {"plan": "adc", "orchestration": "manual", LEAK_MARKER: True},
        {"plan": "consumer", "orchestration": "automated"},
        {"plan": "consumer", "orchestration": "manual", "risk_ack": ACK},
        *(
            {"plan": plan, "orchestration": mode, "risk_ack": ACK}
            for plan in AGY_PLANS[1:]
            for mode in ("manual", "automated")
        ),
        *(
            {"plan": "consumer", "orchestration": "automated", "risk_ack": ack}
            for ack in (
                None,
                True,
                {},
                {"notice_version": 1},
                {"accepted_at": ACK["accepted_at"]},
                {**ACK, "extra": 1},
                {**ACK, "notice_version": True},
                {**ACK, "notice_version": 0},
                {**ACK, "notice_version": "1"},
                {**ACK, "accepted_at": None},
                {**ACK, "accepted_at": LEAK_MARKER},
            )
        ),
    ],
)
def test_invalid_agy_policies_are_rejected_and_block(
    active: ActivePolicy, section: Any
) -> None:
    active.store(section)
    before = active.profile.read_bytes()
    assert active.blocked() == "check-failed"
    status, out, err = active.run("set", "claude.effort=high")
    assert status == 2
    assert LEAK_MARKER not in out + err
    assert active.profile.read_bytes() == before


def test_unanswered_and_unreadable_profiles_block_only_agy(
    active: ActivePolicy, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    assert active.check()[0] == 3
    assert active.blocked() == "unanswered"
    for version in range(1, 8):
        write_profile(active.profile, schema_version=version)
        before = active.profile.read_bytes()
        # Launch placement, sign-in settings and credentials are never an answer.
        select_route("api-key", monkeypatch)
        assert active.blocked() == "unanswered"
        assert active.run("resolve", "--engine", "codex")[0] == 0
        assert active.run("resolve", "--engine", "gemini")[0] == 0
        assert active.profile.read_bytes() == before
    write_profile(active.profile, schema_version=6, agy=agy_section("adc", "manual"))
    assert active.blocked() == "check-failed"
    for content in (b"{not json", b"\xff\xfe", LEAK_MARKER.encode()):
        active.profile.write_bytes(content)
        assert active.check()[0] == 2
    active.profile.unlink()
    active.profile.mkdir()
    assert active.blocked() == "check-failed"
    active.profile.rmdir()
    active.profile.symlink_to(tmp_path / "elsewhere.json")
    assert active.blocked() == "check-failed"
    monkeypatch.setenv("ACTIVELOOM_REVIEW_PROFILE", "relative.json")
    assert active.blocked() == "check-failed"


@pytest.mark.parametrize("plan", AGY_PLANS)
@pytest.mark.parametrize(
    "setting",
    [
        {"launch": "pane"},
        {"launch": "user"},
        {"availability": "available"},
        {"availability": "unavailable"},
    ],
)
def test_engine_and_sign_in_settings_never_answer_the_policy(
    active: ActivePolicy,
    monkeypatch: pytest.MonkeyPatch,
    setting: dict[str, str],
    plan: str,
) -> None:
    engines = {**REVIEWER_V1, "gemini": {**REVIEWER_V1["gemini"], **setting}}
    write_profile(active.profile, schema_version=6, engines=engines)
    before = active.profile.read_bytes()
    select_route(plan, monkeypatch)
    assert active.check() == (3, {"decision": "blocked", "reason": "unanswered"})
    assert active.profile.read_bytes() == before


@pytest.mark.parametrize("error", ["RuntimeError", "ProfileError"])
def test_agy_check_blocks_on_an_unexpected_error(
    active: ActivePolicy, capsys: pytest.CaptureFixture[str], error: str
) -> None:
    module = active.load()
    error_type = getattr(module, error, RuntimeError)

    def broken() -> None:
        raise error_type(LEAK_MARKER)

    setattr(module, "load_profile", broken)
    assert module.main(["agy-check"]) == 2
    captured = capsys.readouterr()
    assert json.loads(captured.out)["reason"] == "check-failed"
    assert LEAK_MARKER not in captured.out + captured.err


def test_agy_check_never_repeats_an_invalid_stored_model(active: ActivePolicy) -> None:
    claude = {"model": f"invalid {LEAK_MARKER}", "effort": "high"}
    active.store(
        agy_section("business-sign-in", "automated"),
        engines={**REVIEWER_V1, "claude": claude},
    )
    assert active.blocked() == "check-failed"


def test_repeated_keys_without_a_policy_still_load_while_it_is_on(
    active: ActivePolicy,
) -> None:
    for version in range(1, 8):
        write_profile(active.profile, schema_version=version)
        text = active.profile.read_text()
        active.profile.write_text(
            text.replace("{", '{"confirmed_at": "repeated", ', 1)
        )
        for engine in ("claude", "codex", "gemini"):
            assert active.run("resolve", "--engine", engine)[0] == 0
        assert active.blocked() == "unanswered"


def test_repeated_profile_keys_still_load_while_the_policy_is_off(
    profile: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for version in range(1, 7):
        write_profile(profile, schema_version=version)
        text = profile.read_text()
        profile.write_text(text.replace("{", '{"confirmed_at": "repeated", ', 1))
        for engine in ("claude", "codex", "gemini"):
            assert run(capsys, "resolve", "--engine", engine)[0] == 0


def test_ambiguous_saved_policy_blocks(active: ActivePolicy) -> None:
    active.store(agy_section("business-sign-in", "automated"))
    assert active.check()[0] == 0
    text = active.profile.read_text().replace(
        '"orchestration":', '"orchestration": "manual", "orchestration":'
    )
    active.profile.write_text(text)
    assert active.blocked() == "check-failed"
    # A repeated section is ambiguous too, whichever copy comes last.
    active.store(agy_section("business-sign-in", "automated"))
    manual = json.dumps(agy_section("business-sign-in", "manual"))
    text = active.profile.read_text().replace("{", '{"agy": ' + manual + ", ", 1)
    active.profile.write_text(text)
    assert active.blocked() == "check-failed"


@pytest.mark.parametrize("policy", ["inactive", "active"])
@pytest.mark.parametrize(
    "argv",
    [
        ("agy-check", f"--settings={LEAK_MARKER}"),
        ("agy-check", "--settings", LEAK_MARKER),
        ("agy-check", LEAK_MARKER, "--", "--model", "m"),
        (f"--settings={LEAK_MARKER}", "agy-check"),
        (f"--settings={LEAK_MARKER}", "agy-check", "--", "--model", "m"),
        ("agy-check", f"--help={LEAK_MARKER}"),
        ("agy-check", "--model", "m", "--help"),
        ("agy-check", "--help"),
        ("agy-check", "-h"),
        ("agy-check", "--h"),
        ("--", "agy-check"),
        ("--", "agy-check", "--help"),
        ("--", "agy-check", f"--settings={LEAK_MARKER}"),
        ("--", "agy-check", "--", f"--settings={LEAK_MARKER}"),
        ("--", "--", "agy-check", f"--settings={LEAK_MARKER}"),
    ],
)
def test_agy_check_blocks_arguments_outside_the_split_without_repeating_them(
    active: ActivePolicy,
    capsys: pytest.CaptureFixture[str],
    policy: str,
    argv: tuple[str, ...],
) -> None:
    active.store(agy_section("business-sign-in", "automated"))
    status, out, err = active.run(*argv) if policy == "active" else run(capsys, *argv)
    assert status == 2
    assert json.loads(out) == {"decision": "blocked", "reason": "invalid-arguments"}
    assert "agy launch blocked:" in err
    assert LEAK_MARKER not in out + err


def test_a_newer_profile_with_unknown_agy_settings_blocks_agy(
    active: ActivePolicy,
) -> None:
    for section in (
        {**agy_section("business-sign-in", "automated"), "limit": 1},
        {
            **agy_section("consumer", "automated"),
            "risk_ack": {**ACK, "scope": "x"},
        },
    ):
        write_profile(
            active.profile, schema_version=active.load().SCHEMA_VERSION + 1, agy=section
        )
        assert active.blocked() == "profile-newer"
        assert active.run("resolve", "--engine", "claude")[0] == 0
        assert active.run("set", "agy.orchestration=manual")[0] == 1


def test_set_saves_only_whole_manual_policies(active: ActivePolicy) -> None:
    assert active.run("init", "--accept-defaults")[0] == 0
    before = active.profile.read_bytes()
    # Without a plan, this would be a partial policy.
    assert active.run("set", "agy.orchestration=manual")[0] == 2
    assert active.run("set", "agy.plan=enterprise")[0] == 2
    for refused in ("agy.risk_ack=1", "agy.risk_ack.notice_version=1", "agy.other=1"):
        assert active.run("set", "agy.plan=consumer", refused)[0] == 2
    repo = ("--repo", "example/project")
    for assignment in ("agy.plan=consumer", "agy.orchestration=manual"):
        status, _, err = active.run("set", *repo, assignment)
        assert status == 2
        assert "global only" in err
    assert active.profile.read_bytes() == before

    for assignments in (
        ("agy.plan=adc",),
        ("agy.plan=adc", "agy.orchestration=manual"),
        ("agy.orchestration=manual", "agy.plan=adc"),
    ):
        active.profile.write_bytes(before)
        assert active.run("set", *assignments)[0] == 0
        assert active.stored()["agy"] == agy_section("adc", "manual")
    assert active.stored()["schema_version"] == 7


@pytest.mark.parametrize("old", AGY_PLANS)
@pytest.mark.parametrize("new", AGY_PLANS)
def test_saving_a_plan_resets_automation_and_acknowledgement(
    active: ActivePolicy, old: str, new: str
) -> None:
    active.store(agy_section(old, "automated"))
    before = active.profile.read_bytes()
    assert active.run("set", "agy.orchestration=automated")[0] == 1
    assert active.run("set", f"agy.plan={new}", "agy.orchestration=automated")[0] == 1
    assert active.profile.read_bytes() == before
    assert active.run("set", f"agy.plan={new}")[0] == 0
    assert active.stored()["agy"] == agy_section(new, "manual")

    active.store(agy_section(old, "automated"))
    assert active.run("set", "agy.orchestration=manual")[0] == 0
    assert active.stored()["agy"] == agy_section(old, "manual")


def test_init_leaves_agy_unanswered_and_cannot_save_automated(
    active: ActivePolicy, tmp_path: Path
) -> None:
    status, _, err = active.run("init", "--accept-defaults")
    assert status == 0
    assert "unanswered" in err
    assert "agy" not in active.stored()
    before = active.profile.read_bytes()
    replace = ("init", "--replace")
    assert (
        active.run(*replace, "--accept-defaults", "agy.orchestration=automated")[0] == 1
    )
    source = tmp_path / "source.json"
    for plan in AGY_PLANS:
        document = {**json.loads(before), "agy": agy_section(plan, "automated")}
        source.write_text(json.dumps(document))
        assert active.run(*replace, "--from-file", str(source))[0] == 1
        assert active.profile.read_bytes() == before
    assert active.run(*replace, "--accept-defaults", "agy.plan=consumer")[0] == 0
    assert active.stored()["agy"] == agy_section("consumer", "manual")


def test_importing_manual_warns_even_when_the_source_has_its_floor(
    active: ActivePolicy, tmp_path: Path
) -> None:
    source = tmp_path / "source.json"
    assert active.run("init", "--accept-defaults", "agy.plan=adc")[0] == 0
    assert active.stored()["min_reader_version"] == 7
    source.write_bytes(active.profile.read_bytes())
    active.profile.unlink()
    for replace in ((), ("--replace",)):
        status, _, err = active.run("init", *replace, "--from-file", str(source))
        assert status == 0
        assert "cannot use any engine, including Claude and Codex" in err
        assert active.stored()["min_reader_version"] == 7
        # The next import replaces a profile that has no floor.
        assert active.run("init", "--replace", "--accept-defaults")[0] == 0
        assert "min_reader_version" not in active.stored()
    # A floor this helper did not set still survives an import.
    document = {**active.stored(), "min_reader_version": 6}
    source.write_text(json.dumps(document))
    assert active.run("init", "--replace", "--from-file", str(source))[0] == 0
    assert active.stored()["min_reader_version"] == 6


def test_check_reports_an_unanswered_agy_policy_separately(
    active: ActivePolicy,
) -> None:
    status, out, _ = active.run("check", "--need", "agy")
    assert status == 3
    assert json.loads(out)["configured"] is False
    assert active.run("init", "--accept-defaults")[0] == 0
    status, out, _ = active.run("check")
    report = json.loads(out)
    assert status == 0
    assert report["complete"] is True and report["missing"] == []
    assert report["agy"] == {"answered": False}
    status, out, _ = active.run("check", "--need", "agy")
    report = json.loads(out)
    assert status == 3
    assert report["complete"] is False
    assert report["missing"] == ["agy.plan", "agy.orchestration"]
    # Runs that never start agy are unaffected.
    assert "agy" not in json.loads(active.run("check", "--need", "claude")[1])

    assert active.run("set", "agy.plan=consumer")[0] == 0
    status, out, _ = active.run("check", "--need", "agy")
    assert status == 0
    assert json.loads(out)["agy"] == {
        "answered": True, "plan": "consumer", "orchestration": "manual",
    }


def test_reader_floors_combine_and_drop_independently(active: ActivePolicy) -> None:
    def floor() -> int | None:
        value = active.stored().get("min_reader_version")
        assert value is None or isinstance(value, int)
        return value

    def automate() -> None:
        # Stands in for agy-enable, which needs a terminal.
        module = active.load()
        document = module.load_profile()
        document["agy"] = agy_section("adc", "automated")
        module.save_profile(document)

    assert active.run("init", "--accept-defaults")[0] == 0
    assert floor() is None
    assert active.run("silent", "--add", "client/*")[0] == 0
    assert floor() == 5
    status, _, err = active.run("set", "agy.plan=adc")
    assert status == 0
    assert "cannot use any engine, including Claude and Codex" in err
    assert floor() == 7
    # An unrelated write neither repeats the warning nor lowers the floor.
    assert "any engine" not in active.run("set", "claude.effort=high")[2]
    assert floor() == 7
    automate()
    assert floor() == 5
    assert active.run("silent", "--remove", "client/*")[0] == 0
    assert floor() is None

    assert active.run("set", "agy.orchestration=manual")[0] == 0
    assert active.run("silent", "--add", "client/*")[0] == 0
    assert active.run("silent", "--remove", "client/*")[0] == 0
    assert floor() == 7
    automate()
    assert floor() is None

    # A floor this helper did not set is never lowered.
    active.store(agy_section("adc", "manual"), min_reader_version=6)
    assert active.run("set", "claude.effort=high")[0] == 0
    assert floor() == 7
    active.store(agy_section("adc", "automated"), min_reader_version=6)
    assert active.run("set", "claude.effort=high")[0] == 0
    assert floor() == 6


def test_a_policy_off_reader_refuses_manual_and_reads_automated(
    active: ActivePolicy, capsys: pytest.CaptureFixture[str]
) -> None:
    # The shipped module has the policy off. Although it is a schema 8 reader,
    # it models no agy section, so it must treat one as a pre-7 reader did.
    shipped = load()
    assert shipped.SCHEMA_VERSION == 9 and shipped.AGY_POLICY_ACTIVE is False
    assert active.run("init", "--accept-defaults")[0] == 0
    assert active.stored()["schema_version"] == 2
    assert "min_reader_version" not in active.stored()
    assert run(capsys, "resolve", "--engine", "gemini")[0] == 0
    assert run(capsys, "set", "claude.effort=high")[0] == 0

    for plan in AGY_PLANS:
        assert active.run("set", f"agy.plan={plan}")[0] == 0
        for engine in ("claude", "codex", "gemini"):
            status, _, err = run(capsys, "resolve", "--engine", engine)
            assert status == 2
            assert "sync this checkout" in err

        module = active.load()
        document = module.load_profile()
        document["agy"] = agy_section(plan, "automated")
        module.save_profile(document)
        capsys.readouterr()
        assert active.stored()["schema_version"] == 7
        assert "min_reader_version" not in active.stored()
        for engine in ("claude", "codex", "gemini"):
            assert run(capsys, "resolve", "--engine", engine)[0] == 0
        before = active.profile.read_bytes()
        assert run(capsys, "set", "claude.effort=low")[0] == 1
        assert active.profile.read_bytes() == before


def test_manual_overrides_global_and_repository_pane_launch(
    active: ActivePolicy,
) -> None:
    repo = ("--repo", "example/project")
    assert active.run("init", "--accept-defaults", "gemini.reviewer.launch=pane")[0] == 0
    assert active.run("set", *repo, "gemini.reviewer.launch=pane")[0] == 0

    def resolve(engine: str, *argv: str) -> dict[str, Any]:
        status, out, err = active.run("resolve", "--engine", engine, *argv)
        assert status == 0, err
        return dict(json.loads(out))

    assert resolve("gemini", *repo)["launch"] == "pane"
    assert "launch_reason" not in resolve("gemini")
    assert active.run("set", "agy.plan=adc")[0] == 0
    for scope in ((), repo):
        assert resolve("gemini", *scope)["launch"] == "user"
        assert "agy policy is manual" in resolve("gemini", *scope)["launch_reason"]
        shown = json.loads(active.run("show", *scope)[1])["launch"]
        assert shown == {"claude": "pane", "codex": "pane", "gemini": "user"}
        assert resolve("claude", *scope)["launch"] == "pane"
        assert "launch_reason" not in resolve("claude", *scope)
    # The stored placement is kept for when the policy changes.
    assert active.stored()["engines"]["gemini"]["launch"] == "pane"
    active.store(
        agy_section("adc", "automated"),
        **{key: active.stored()[key] for key in ("engines", "order", "repos")},
    )
    for scope in ((), repo):
        assert resolve("gemini", *scope)["launch"] == "pane"
        assert "launch_reason" not in resolve("gemini", *scope)
        assert json.loads(active.run("show", *scope)[1])["launch"]["gemini"] == "pane"


def test_agy_check_reads_the_saved_profile_live_despite_run_pins(
    active: ActivePolicy, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ACTIVELOOM_REVIEW_MODEL", "gemini-pinned")
    monkeypatch.setenv("ACTIVELOOM_REVIEW_EFFORT", "high")
    assert active.run("launch-args", "--engine", "gemini")[0] == 0
    assert active.blocked() == "unanswered"
    active.store(agy_section("business-sign-in", "automated"))
    before = active.profile.read_bytes()
    assert active.check()[0] == 0
    assert active.profile.read_bytes() == before
    assert active.run("set", "agy.orchestration=manual")[0] == 0
    assert active.blocked() == "manual"
    status, out, err = active.run("resolve", "--engine", "gemini")
    assert status == 0, err
    resolved = json.loads(out)
    assert (resolved["model"], resolved["effort"]) == ("gemini-pinned", "high")
    assert resolved["launch"] == "user"
    assert "agy policy is manual" in resolved["launch_reason"]


PINNED_GEMINI = {
    "engine": "gemini",
    "model": "gemini-pinned",
    "effort": "high",
    "source": "run-pinned",
}


@pytest.mark.parametrize("text", [None, "{"])
def test_pinned_resolve_ignores_the_profile_while_the_policy_is_off(
    profile: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    text: str | None,
) -> None:
    monkeypatch.setenv("ACTIVELOOM_REVIEW_MODEL", "gemini-pinned")
    monkeypatch.setenv("ACTIVELOOM_REVIEW_EFFORT", "high")
    if text is not None:
        profile.parent.mkdir()
        profile.write_text(text)
    status, out, err = run(capsys, "resolve", "--engine", "gemini")
    assert status == 0, err
    assert json.loads(out) == PINNED_GEMINI


def test_pinned_resolve_reports_only_a_saved_reviewer_placement(
    active: ActivePolicy, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ACTIVELOOM_REVIEW_MODEL", "gemini-pinned")
    monkeypatch.setenv("ACTIVELOOM_REVIEW_EFFORT", "high")

    def resolve(*argv: str) -> dict[str, Any]:
        status, out, err = active.run("resolve", "--engine", "gemini", *argv)
        assert status == 0, err
        return dict(json.loads(out))

    assert resolve() == PINNED_GEMINI
    assert active.run("init", "--accept-defaults")[0] == 0
    document = active.stored()
    document["schema_version"] = 7
    document["agy"] = agy_section("business-sign-in", "automated")
    document["repos"] = {"example/repo": {"engines": {"gemini": {"launch": "user"}}}}
    active.profile.write_text(json.dumps(document))
    assert resolve() == {**PINNED_GEMINI, "launch": "pane"}
    override = resolve("--repo", "example/repo")
    assert override == {**PINNED_GEMINI, "launch": "user"}

    worker = ("gemini.worker.model=gemini-worker", "gemini.worker.effort=high")
    assert active.run("set", "agy.orchestration=manual", *worker)[0] == 0
    resolved = resolve("--role", "worker")
    assert resolved["role"] == "worker"
    assert not {"launch", "launch_reason"} & set(resolved)


def test_consumer_acknowledgement_expires_when_the_notice_changes(
    active: ActivePolicy,
) -> None:
    active.store(agy_section("consumer", "automated"))
    assert active.check()[0] == 0
    active.notice_version = 2
    assert active.blocked() == "acknowledgement-outdated"
    # It blocks agy only; the profile itself stays valid.
    assert active.run("resolve", "--engine", "claude")[0] == 0
    # A newer checkout's acknowledgement covers this older notice.
    active.notice_version = 1
    section = agy_section("consumer", "automated")
    section["risk_ack"]["notice_version"] = 2
    active.store(section)
    assert active.check()[0] == 0
    # Other plans store no acknowledgement, so a new notice does not block them.
    active.notice_version = 2
    active.store(agy_section("business-sign-in", "automated"))
    assert active.check()[0] == 0


@pytest.mark.parametrize("plan", AGY_PLANS)
@pytest.mark.parametrize("route", ["none", "api-key", "adc", "both"])
def test_agy_check_requires_the_route_the_plan_names(
    active: ActivePolicy, monkeypatch: pytest.MonkeyPatch, plan: str, route: str
) -> None:
    active.store(agy_section(plan, "automated"))
    if route in ("api-key", "both"):
        select_route("api-key", monkeypatch)
    if route in ("adc", "both"):
        select_route("adc", monkeypatch)
    expected = plan if plan in ("api-key", "adc") else "none"
    if route == "both":
        assert active.blocked() == "route-conflict"
    elif route == expected:
        assert active.check()[0] == 0
    else:
        assert active.blocked() == "route-mismatch"


def test_api_key_needs_both_the_provider_and_a_nonempty_key(
    active: ActivePolicy, monkeypatch: pytest.MonkeyPatch
) -> None:
    active.store(agy_section("api-key", "automated"))
    agy_user_settings('{"modelProvider": "gemini"}')
    for value in (None, "", "  "):
        if value is not None:
            monkeypatch.setenv("GEMINI_API_KEY", value)
        assert active.blocked() == "route-mismatch"
    monkeypatch.setenv("GEMINI_API_KEY", LEAK_MARKER)
    assert active.check()[0] == 0
    agy_user_settings("{}")
    assert active.blocked() == "route-mismatch"
    # On its own the key selects nothing, so it does not contradict other plans.
    active.store(agy_section("business-sign-in", "automated"))
    assert active.check()[0] == 0


@pytest.mark.parametrize("value", ["", "1", "TRUE", "false", LEAK_MARKER])
@pytest.mark.parametrize("plan", AGY_PLANS)
def test_undocumented_adc_values_block_every_plan(
    active: ActivePolicy, monkeypatch: pytest.MonkeyPatch, plan: str, value: str
) -> None:
    active.store(agy_section(plan, "automated"))
    select_route(plan, monkeypatch)
    monkeypatch.setenv("AGY_ADC_AUTH", value)
    assert active.blocked() == "route-undetermined"


def test_settings_argument_is_part_of_the_route(
    active: ActivePolicy, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    gemini = '{"modelProvider": "gemini", "note": "%s"}' % LEAK_MARKER
    cleared = '{"modelProvider": ""}'
    unrelated = '{"enableTerminalSandbox": false}'
    settings = tmp_path / "launch.json"
    settings.write_text(gemini)
    active.store(agy_section("api-key", "automated"))
    monkeypatch.setenv("GEMINI_API_KEY", LEAK_MARKER)

    # No user settings: --settings alone selects the provider.
    for launch in (
        ("--settings", gemini),
        (f"--settings={gemini}",),
        ("--settings", str(settings)),
        ("--model", "m", f"--settings={settings}", "--print", "prompt"),
        ("--dangerously-skip-permissions", "--settings", gemini),
        ("--settings", gemini, "--settings", gemini),
    ):
        assert active.check(*launch)[0] == 0, launch
    assert active.blocked("--settings", unrelated) == "route-mismatch"

    # The user file selects Gemini: an override that differs, or that would drop
    # the provider if it replaced the file, leaves the route unknown.
    agy_user_settings(gemini)
    assert active.check("--settings", gemini)[0] == 0
    for launch in (
        ("--settings", cleared),
        ("--settings", unrelated),
        ("--settings", gemini, "--settings", cleared),
        ("--settings", cleared, "--settings", gemini),
    ):
        assert active.blocked(*launch) == "route-undetermined", launch

    agy_user_settings(cleared)
    assert active.blocked("--settings", gemini) == "route-undetermined"

    active.store(agy_section("consumer", "automated"))
    agy_user_settings("{}")
    assert active.check("--settings", unrelated)[0] == 0
    assert active.blocked("--settings", gemini) == "route-mismatch"
    active.store(agy_section("adc", "automated"))
    monkeypatch.setenv("AGY_ADC_AUTH", "true")
    assert active.check("--settings", unrelated)[0] == 0
    assert active.blocked("--settings", gemini) == "route-conflict"


def test_each_known_flag_keeps_a_later_settings_argument_clear(
    active: ActivePolicy, monkeypatch: pytest.MonkeyPatch
) -> None:
    active.store(agy_section("api-key", "automated"))
    monkeypatch.setenv("GEMINI_API_KEY", LEAK_MARKER)
    settings = ("--settings", '{"modelProvider": "gemini"}')
    # Listed here, not read from the helper, so moving a flag fails.
    for switch in (
        "--continue",
        "--dangerously-skip-permissions",
        "--disable-slash-commands",
        "--sandbox",
    ):
        assert active.check(switch, *settings)[0] == 0, switch
        assert active.blocked(switch, "prompt", *settings) == "route-undetermined", switch
    for option in (
        "--model",
        "--effort",
        "--mode",
        "--add-dir",
        "--output-format",
        "--print-timeout",
        "--print",
        "-p",
    ):
        assert active.check(option, "value", *settings)[0] == 0, option
        blocked = active.blocked(option, "value", "prompt", *settings)
        assert blocked == "route-undetermined", option


def test_unclear_settings_arguments_block(
    active: ActivePolicy, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    active.store(agy_section("api-key", "automated"))
    monkeypatch.setenv("GEMINI_API_KEY", LEAK_MARKER)
    gemini = '{"modelProvider": "gemini"}'
    fifo = tmp_path / "settings.fifo"
    os.mkfifo(fifo)
    binary = tmp_path / "binary.json"
    binary.write_bytes(b"\xff")
    # Readable from here, but agy may start in another directory.
    relative = "launch.json"
    (tmp_path / relative).write_text(gemini)
    monkeypatch.chdir(tmp_path)
    assert active.check("--settings", str(tmp_path / relative))[0] == 0
    for launch in (
        ("--settings",),
        ("--settings=",),
        ("--settings", "--model"),
        ("--settings", "~/settings.json"),
        ("--settings", relative),
        (f"--settings={relative}",),
        ("--settings", str(tmp_path / LEAK_MARKER)),
        ("--settings", str(tmp_path)),
        ("--settings", str(fifo)),
        ("--settings", str(binary)),
        ("--settings", "{" + LEAK_MARKER),
        ("-settings", gemini),
        (f"--Settings={gemini}",),
        # These may be a prompt or a positional argument, not the flag.
        ("--print", f"--settings={gemini}"),
        ("-p", "--settings", gemini),
        ("--", "--settings", gemini),
        # agy may stop reading flags at a positional argument.
        ("prompt", f"--settings={gemini}"),
        ("-", f"--settings={gemini}"),
        ("--sandbox", "prompt", "--settings", gemini),
        ("--model=m", "prompt", "--settings", gemini),
        ("--model", "m", "prompt", "--settings", gemini),
        ("a=b", "--settings", gemini),
        ("--unknown-option", "prompt", "--settings", gemini),
        ("--unknown-option", "--settings", gemini),
        ("--settings", '{"modelProvider":"gemini","extra":Infinity}'),
        ("--settings", gemini, "prompt", "--settings", gemini),
    ):
        assert active.blocked(*launch) == "route-undetermined", launch


@pytest.mark.parametrize(
    "text",
    [
        "",
        "[]",
        "{" + LEAK_MARKER,
        '{"modelProvider": null}',
        '{"modelProvider": false}',
        '{"modelProvider": ["gemini"]}',
        '{"modelProvider": "%s"}' % LEAK_MARKER,
        '{"modelprovider": "gemini"}',
        '{"modelProvider": "gemini", "MODELPROVIDER": ""}',
        '{"modelProvider": "gemini", "modelProvider": ""}',
        '{"modelProvider": "gemini"} // comment',
        '{"modelProvider": "gemini", "extra": NaN}',
    ],
)
@pytest.mark.parametrize("plan", ["consumer", "api-key"])
def test_unclear_agy_settings_block(
    active: ActivePolicy, monkeypatch: pytest.MonkeyPatch, plan: str, text: str
) -> None:
    active.store(agy_section(plan, "automated"))
    monkeypatch.setenv("GEMINI_API_KEY", LEAK_MARKER)
    path = agy_user_settings(text)
    assert active.blocked() == "route-undetermined"
    path.unlink()
    path.symlink_to(path.with_name("missing.json"))
    assert active.blocked() == "route-undetermined"
    path.unlink()
    path.mkdir()
    assert active.blocked() == "route-undetermined"
    path.rmdir()
    for home in ("", "relative"):
        monkeypatch.setenv("HOME", home)
        assert active.blocked() == "route-undetermined"


def test_inaccessible_settings_lookup_blocks(
    active: ActivePolicy, monkeypatch: pytest.MonkeyPatch
) -> None:
    active.store(agy_section("business-sign-in", "automated"))
    settings = agy_user_settings("{}")
    lstat = os.lstat

    def deny_settings(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        if Path(path) == settings:
            raise PermissionError
        return lstat(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", deny_settings)
    assert active.blocked() == "route-undetermined"


# Audit hooks see every Python-level open, and cannot be removed, so this runs
# in a child process.
AUDITED_CHECK = """
import json, os, runpy, sys
events = []
def record(event, args):
    if event == "open" and isinstance(args[0], (str, bytes)):
        path = os.path.abspath(os.fsdecode(args[0]))
        if path.startswith(os.environ["HOME"] + os.sep):
            events.append(path)
    elif event in ("subprocess.Popen", "os.system", "os.posix_spawn", "os.exec",
                   "os.fork", "socket.connect", "socket.getaddrinfo"):
        events.append(event)
script = sys.argv[1]
sys.argv = [script, "agy-check"]
sys.addaudithook(record)
try:
    runpy.run_path(script, run_name="__main__")
except SystemExit as stop:
    status = stop.code or 0
else:
    status = 0
print(json.dumps({"status": status, "events": events}))
"""


@pytest.mark.parametrize("plan", AGY_PLANS)
def test_route_checks_read_only_the_named_settings(
    active: ActivePolicy, monkeypatch: pytest.MonkeyPatch, plan: str
) -> None:
    active.store(agy_section(plan, "automated"))
    settings = agy_user_settings("{}")
    select_route(plan, monkeypatch)
    (settings.parent / "oauth_creds.json").write_text(LEAK_MARKER)
    result = subprocess.run(
        [sys.executable, "-I", "-c", AUDITED_CHECK, str(active.script)],
        capture_output=True, text=True, timeout=20,
    )
    assert LEAK_MARKER not in result.stdout + result.stderr
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout.splitlines()[-1])
    assert report == {"status": 0, "events": [str(settings)]}


@pytest.mark.parametrize("plan", AGY_PLANS)
def test_agy_enable_refuses_without_a_terminal_or_the_exact_phrase(
    active: ActivePolicy, monkeypatch: pytest.MonkeyPatch, plan: str
) -> None:
    select_route(plan, monkeypatch)
    active.store(agy_section(plan, "manual"), min_reader_version=7)
    before = active.profile.read_bytes()
    phrase = active.load().agy_phrase(plan)
    piped = subprocess.run(
        [sys.executable, "-I", str(active.script), "agy-enable", "--plan", plan],
        input=phrase + "\n", capture_output=True, text=True, timeout=20,
    )
    assert piped.returncode == 1
    assert "terminal" in piped.stderr
    other = active.load().agy_phrase("adc" if plan != "adc" else "api-key")
    wrong = [other, f"{phrase} {LEAK_MARKER}"]
    if plan == "consumer":
        # Naming the plan is not enough: the phrase must also accept the risk.
        wrong.append("enable automated agy on consumer")
    for typed in wrong:
        status, output = active.enable_in_terminal(plan, typed)
        assert status == 1, output
        assert "did not match" in output
    assert active.profile.read_bytes() == before


@pytest.mark.parametrize("plan", AGY_PLANS)
def test_agy_enable_saves_the_plan_and_mode_after_confirmation(
    active: ActivePolicy, monkeypatch: pytest.MonkeyPatch, plan: str
) -> None:
    select_route(plan, monkeypatch)
    assert active.run("init", "--accept-defaults")[0] == 0
    phrase = active.load().agy_phrase(plan)
    assert plan in phrase
    assert ("accept the risk" in phrase) is (plan == "consumer")
    status, output = active.enable_in_terminal(plan, phrase)
    assert status == 0, output
    shown, prompt, _ = output.replace("\r\n", "\n").partition("To turn on automation")
    assert prompt and active.load().agy_notice() in shown
    assert LEAK_MARKER not in output
    stored = active.stored()
    section = stored["agy"]
    assert stored["schema_version"] == 7
    assert "min_reader_version" not in stored
    ack = section.pop("risk_ack", None)
    assert section == {"plan": plan, "orchestration": "automated"}
    if plan == "consumer":
        assert ack == {"notice_version": 1, "accepted_at": stored["confirmed_at"]}
    else:
        assert ack is None
    assert active.check()[0] == 0


def test_reenabling_consumer_automation_needs_a_new_acknowledgement(
    active: ActivePolicy,
) -> None:
    phrase = active.load().agy_phrase("consumer")
    for leave in ("agy.orchestration=manual", "agy.plan=adc"):
        active.store(agy_section("consumer", "automated"))
        assert active.run("set", leave)[0] == 0
        assert "risk_ack" not in active.stored()["agy"]
        assert active.enable_in_terminal("consumer", "no")[0] == 1
        assert active.blocked() == "manual"
        assert active.enable_in_terminal("consumer", phrase)[0] == 0
        assert active.stored()["agy"]["risk_ack"]["accepted_at"] != ACK["accepted_at"]
    # Accepting again also replaces an acknowledgement that is still stored.
    active.store(agy_section("consumer", "automated"))
    assert active.enable_in_terminal("consumer", phrase)[0] == 0
    assert active.stored()["agy"]["risk_ack"]["accepted_at"] != ACK["accepted_at"]


@pytest.mark.parametrize("plan", [plan for plan in AGY_PLANS if plan != "consumer"])
def test_enabling_another_plan_drops_the_consumer_acknowledgement(
    active: ActivePolicy, monkeypatch: pytest.MonkeyPatch, plan: str
) -> None:
    phrases = active.load().agy_phrase
    active.store(agy_section("consumer", "automated"))
    with monkeypatch.context() as route:
        select_route(plan, route)
        status, output = active.enable_in_terminal(plan, phrases(plan))
        assert status == 0, output
    assert active.stored()["agy"] == agy_section(plan, "automated")
    agy_user_settings("{}")
    status, output = active.enable_in_terminal("consumer", phrases("consumer"))
    assert status == 0, output
    stored = active.stored()
    assert stored["agy"]["risk_ack"]["accepted_at"] == stored["confirmed_at"]
    assert stored["confirmed_at"] != ACK["accepted_at"]


class FakeTerminal:
    def __init__(self, typed: str, on_read: Any = None, tty: bool = True) -> None:
        self.typed = typed
        self.on_read = on_read
        self.tty = tty

    def isatty(self) -> bool:
        return self.tty

    def readline(self) -> str:
        if self.on_read:
            self.on_read()
        return self.typed


@pytest.mark.parametrize("plan", AGY_PLANS)
@pytest.mark.parametrize("stdin_tty", [True, False])
def test_agy_enable_needs_both_streams_to_be_terminals(
    active: ActivePolicy,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    plan: str,
    stdin_tty: bool,
) -> None:
    select_route(plan, monkeypatch)
    active.store(agy_section(plan, "manual"), min_reader_version=7)
    before = active.profile.read_bytes()
    module = active.load()
    reads: list[bool] = []
    typed = FakeTerminal(module.agy_phrase(plan), lambda: reads.append(True), stdin_tty)
    with monkeypatch.context() as patch:
        patch.setattr(sys, "stdin", typed)
        patch.setattr(sys.stdout, "isatty", lambda: not stdin_tty, raising=False)
        status = module.main(["agy-enable", "--plan", plan])
    assert status == 1
    assert "needs a terminal" in capsys.readouterr().err
    assert reads == []
    assert active.profile.read_bytes() == before


def test_accepting_a_newer_notice_records_its_version(
    active: ActivePolicy,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    active.store(agy_section("consumer", "automated"))
    active.notice_version = 2
    assert active.blocked() == "acknowledgement-outdated"
    module = active.load()
    with monkeypatch.context() as patch:
        patch.setattr(sys, "stdin", FakeTerminal(module.agy_phrase("consumer")))
        patch.setattr(sys.stdout, "isatty", lambda: True, raising=False)
        assert module.main(["agy-enable", "--plan", "consumer"]) == 0
    assert "notice, version 2" in capsys.readouterr().out
    assert active.stored()["agy"]["risk_ack"]["notice_version"] == 2
    assert active.check()[0] == 0


def test_agy_enable_checks_the_route_and_profile_before_saving(
    active: ActivePolicy,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    module = active.load()

    def enable(plan: str, terminal: FakeTerminal) -> tuple[int, str]:
        with monkeypatch.context() as patch:
            patch.setattr(sys, "stdin", terminal)
            patch.setattr(sys.stdout, "isatty", lambda: True, raising=False)
            status = module.main(["agy-enable", "--plan", plan])
        captured = capsys.readouterr()
        assert LEAK_MARKER not in captured.out + captured.err
        return int(status), captured.err

    def unexpected() -> None:
        raise AssertionError("asked for confirmation before the checks passed")

    assert enable("adc", FakeTerminal("", unexpected))[0] == 3
    assert active.run("init", "--accept-defaults")[0] == 0
    before = active.profile.read_bytes()
    assert enable(LEAK_MARKER, FakeTerminal("", unexpected))[0] == 2
    for plan in ("api-key", "adc"):
        status, err = enable(plan, FakeTerminal("", unexpected))
        assert status == 1
        assert "agy-enable blocked" in err
    assert active.profile.read_bytes() == before

    def interrupt() -> None:
        raise KeyboardInterrupt

    assert enable("consumer", FakeTerminal("", interrupt))[0] == 1
    assert enable("consumer", FakeTerminal(""))[0] == 1
    assert active.profile.read_bytes() == before

    # A policy saved while the prompt was open wins; other settings are kept.
    phrase = module.agy_phrase("consumer")

    def change_route() -> None:
        agy_user_settings('{"modelProvider":"gemini"}')

    assert enable("consumer", FakeTerminal(phrase, change_route))[0] == 1
    assert active.profile.read_bytes() == before
    agy_user_settings("{}")

    def change(assignment: str) -> Any:
        return lambda: active.load().main(["set", assignment])

    status, err = enable("consumer", FakeTerminal(phrase, change("agy.plan=adc")))
    assert status == 1
    assert "changed while waiting" in err
    assert active.stored()["agy"] == agy_section("adc", "manual")
    status, _ = enable("consumer", FakeTerminal(phrase, change("claude.effort=max")))
    assert status == 0
    assert active.stored()["agy"]["orchestration"] == "automated"
    assert active.stored()["engines"]["claude"]["effort"] == "max"


def test_agy_notice_is_one_versioned_draft(active: ActivePolicy) -> None:
    status, out, _ = active.run("agy-notice")
    assert status == 0
    text = " ".join(out.split())
    assert text.startswith("agy policy notice, version 1 (DRAFT: not yet checked")
    for required in (
        "is not supported under consumer plans",
        "suspension or termination",
        "does NOT make the use compliant",
        "cannot see your agreement",
        "do not settle",
        "Confirming a route does not make a use compliant",
        "its own cautious choice",
        "schema 7 reader for the shared profile",
        "not legal advice",
        "/terms",
        "/docs/faq",
    ):
        assert required in text, required
    # Blocks carry the same version and draft marker.
    err = active.run("agy-check")[2]
    assert out.splitlines()[0] in err


@pytest.mark.parametrize(
    ("section", "selected"),
    [(agy_section("adc", "automated"), True), (agy_section("adc", "manual"), True),
     (agy_section("adc", "automated"), False)],
    ids=["allowed", "manual", "route-mismatch"],
)
def test_bare_agy_check_is_a_launch_with_no_arguments(
    active: ActivePolicy,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    section: dict[str, Any],
    selected: bool,
) -> None:
    """Owner decision for #686: `agy-check` with no `--` checks an empty launch."""
    active.store(section)
    if selected:
        monkeypatch.setenv("AGY_ADC_AUTH", "true")
    bare = active.run("agy-check")
    split = active.run("agy-check", "--")
    assert bare[:2] == split[:2]
    assert json.loads(bare[1])["decision"] in ("allowed", "blocked")
    # With the policy off, the bare form is a launch too: policy-inactive, not a misuse.
    assert run(capsys, "agy-check") == (0, '{"decision": "policy-inactive"}\n', "")


# --- the invariant classifier's checker slot (schema 8) ---------------------

CHECKER = {"engine": "claude", "model": "example-small-model", "effort": "low"}


def test_checker_is_set_changed_and_cleared_at_the_lowest_fitting_version(
    profile: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_profile(profile, schema_version=2)
    assert json.loads(run(capsys, "show")[1])["checker"] is None

    status, _, err = run(
        capsys,
        "set",
        "checker.engine=claude",
        "checker.model=example-small-model",
        "checker.effort=low",
    )
    assert status == 0, err
    stored = json.loads(profile.read_text())
    # Version 7 stays reserved for the agy policy; no reader floor is raised,
    # so an older checkout still reads the profile and sets the checker aside.
    assert stored["schema_version"] == 8
    assert stored["checker"] == CHECKER
    assert "min_reader_version" not in stored
    assert "schema_version 8 (was 2)" in err

    assert run(capsys, "set", "checker.engine=codex", "checker.effort=minimal")[0] == 0
    assert json.loads(profile.read_text())["checker"] == {
        "engine": "codex",
        "model": "example-small-model",
        "effort": "minimal",
    }
    assert json.loads(run(capsys, "show")[1])["checker"]["engine"] == "codex"

    assert run(capsys, "set", "checker=none")[0] == 0
    stored = json.loads(profile.read_text())
    assert "checker" not in stored
    # Back to the oldest version that holds what is left.
    assert stored["schema_version"] < 7


@pytest.mark.parametrize(
    ("assignments", "message"),
    [
        (["checker.engine=gemini", "checker.model=m", "checker.effort=low"], "checker.engine"),
        (["checker.engine=claude", "checker.model=inherit", "checker.effort=low"], "explicit model"),
        (["checker.engine=claude", "checker.model=m", "checker.effort=minimal"], "invalid effort"),
        (["checker.engine=claude", "checker.model=m"], "all required"),
        (["checker.timeout=30"], "unknown setting checker.timeout"),
    ],
)
def test_checker_must_be_a_complete_explicit_claude_or_codex_setting(
    profile: Path,
    capsys: pytest.CaptureFixture[str],
    assignments: list[str],
    message: str,
) -> None:
    write_profile(profile)
    before = profile.read_bytes()
    status, _, err = run(capsys, "set", *assignments)
    assert status == 2
    assert message in err
    assert profile.read_bytes() == before


def test_checker_is_global_only(
    profile: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_profile(profile)
    before = profile.read_bytes()
    for assignment in ("checker.effort=high", "checker=none"):
        status, _, err = run(capsys, "set", "--repo", "example/project", assignment)
        assert status == 2
        assert "global only" in err
    assert profile.read_bytes() == before


def test_check_reports_a_missing_checker_only_when_asked(
    profile: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run(capsys, "init", "--accept-defaults")
    # Optional: a complete profile without a checker is still complete.
    assert run(capsys, "check")[0] == 0
    status, out, _ = run(capsys, "check", "--need", "checker")
    assert status == 3
    assert json.loads(out)["missing"] == [
        "checker.engine",
        "checker.model",
        "checker.effort",
    ]
    run(capsys, "set", *(f"checker.{k}={v}" for k, v in CHECKER.items()))
    assert run(capsys, "check", "--need", "checker")[0] == 0


def test_profiles_without_a_checker_migrate_unchanged(
    profile: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for version in (1, 2, 6):
        write_profile(profile, schema_version=version)
        before = profile.read_bytes()
        assert run(capsys, "resolve", "--engine", "claude")[0] == 0
        assert json.loads(run(capsys, "show")[1])["checker"] is None
        assert profile.read_bytes() == before


def test_an_unknown_checker_key_at_the_current_version_is_an_error(
    profile: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_profile(profile, schema_version=8, checker={**CHECKER, "timeout": 30})
    assert run(capsys, "show")[0] == 2


def run_as_pre_checker_reader(
    capsys: pytest.CaptureFixture[str], *argv: str
) -> tuple[int, str, str]:
    """A schema 6 copy: it models no `checker` key at all."""
    module = load()
    setattr(module, "SCHEMA_VERSION", 6)
    setattr(module, "PROFILE_KEYS", module.PROFILE_KEYS - {"checker"})
    status = module.main(list(argv))
    captured = capsys.readouterr()
    return status, captured.out, captured.err


def test_an_older_reader_sets_the_checker_aside_and_refuses_to_write(
    profile: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run(capsys, "init", "--accept-defaults")
    run(capsys, "set", *(f"checker.{k}={v}" for k, v in CHECKER.items()))
    before = profile.read_bytes()
    assert json.loads(before)["schema_version"] == 8

    status, out, _ = run_as_pre_checker_reader(capsys, "resolve", "--engine", "codex")
    assert status == 0
    assert json.loads(out)["engine"] == "codex"
    assert run_as_pre_checker_reader(capsys, "order", "--tier", "lean")[0] == 0

    status, _, err = run_as_pre_checker_reader(capsys, "set", "claude.effort=high")
    assert status == 1
    assert "checker" in err and "sync this checkout" in err
    assert profile.read_bytes() == before


def test_a_newer_checker_key_is_set_aside_not_rejected(
    profile: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_profile(profile, schema_version=10, checker={**CHECKER, "concurrency": 2})
    before = profile.read_bytes()
    assert json.loads(run(capsys, "show")[1])["checker"] == CHECKER
    status, _, err = run(capsys, "set", "claude.effort=high")
    assert status == 1
    assert "checker.concurrency" in err
    assert profile.read_bytes() == before


def test_checker_and_agy_policy_coexist_with_agy_schema_7_reserved(
    active: ActivePolicy,
) -> None:
    module = active.load()
    assert module.AGY_SCHEMA_VERSION == 7
    assert module.CHECKER_SCHEMA_VERSION == 8 and module.SCHEMA_VERSION == 9
    assert active.run("init", "--accept-defaults")[0] == 0
    assert active.run("set", "agy.plan=api-key")[0] == 0
    assert active.stored()["schema_version"] == 7
    assert active.stored()["min_reader_version"] == 7
    assert active.run("set", *(f"checker.{k}={v}" for k, v in CHECKER.items()))[0] == 0
    stored = active.stored()
    assert stored["schema_version"] == 8
    # The checker raises no floor of its own; agy manual keeps its 7.
    assert stored["min_reader_version"] == 7
    assert stored["checker"] == CHECKER
    assert active.run("set", "checker=none")[0] == 0
    assert active.stored()["schema_version"] == 7


@pytest.mark.parametrize("schema_version", [7, 8, 9, 10])
def test_inactive_agy_policy_refuses_manual_floor_and_sets_aside_automated(
    profile: Path, capsys: pytest.CaptureFixture[str], schema_version: int
) -> None:
    write_profile(
        profile,
        schema_version=schema_version,
        min_reader_version=7,
        agy={"plan": "api-key", "orchestration": "manual"},
    )
    status, _, err = run(capsys, "show")
    assert status == 2
    assert "requires a reader of at least version 7" in err

    write_profile(
        profile,
        schema_version=schema_version,
        agy={"plan": "api-key", "orchestration": "automated"},
    )
    before = profile.read_bytes()
    assert run(capsys, "resolve", "--engine", "claude")[0] == 0
    assert "agy" not in json.loads(run(capsys, "show")[1])
    status, _, err = run(capsys, "set", "claude.effort=high")
    assert status == 1
    assert "agy" in err
    assert profile.read_bytes() == before


def test_checker_rejects_unavailable_engine_and_check_reports_it(
    profile: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run(capsys, "init", "--accept-defaults")
    assert (
        run(capsys, "set", "claude.availability=unavailable", "order.lean=codex", "order.deep=codex,gemini")[0]
        == 0
    )
    status, _, err = run(
        capsys, "set", *(f"checker.{k}={v}" for k, v in CHECKER.items())
    )
    assert status == 1
    assert "checker.engine names unavailable engine claude" in err

    # Hand-crafted profile with an unavailable checker engine: check --need checker reports it.
    data = json.loads(profile.read_text(encoding="utf-8"))
    data["schema_version"] = 8
    data["checker"] = dict(CHECKER)
    profile.write_text(json.dumps(data), encoding="utf-8")
    status, out, err = run(capsys, "check", "--need", "checker")
    assert status == 1
    assert "marked unavailable: checker" in err
    report = json.loads(out)
    assert report["complete"] is False
    assert report["unavailable"] == ["checker"]


# order_mode: an opt-in, per-tier choice between the listed order and a drawn
# one. This helper stores and reports it; drawing is the review controller's.


def run_as_pre_order_mode_reader(
    capsys: pytest.CaptureFixture[str], *argv: str
) -> tuple[int, str, str]:
    """A schema 8 copy: it models no `order_mode` key anywhere."""
    module = load()
    setattr(module, "SCHEMA_VERSION", 8)
    setattr(module, "PROFILE_KEYS", module.PROFILE_KEYS - {"order_mode"})
    setattr(module, "REPO_OVERRIDE_KEYS", module.REPO_OVERRIDE_KEYS - {"order_mode"})
    status = module.main(list(argv))
    captured = capsys.readouterr()
    return status, captured.out, captured.err


def test_order_mode_merges_per_tier_repository_over_global_over_fixed(
    profile: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_profile(profile)
    check = ("check", "--need", "claude", "order.lean", "order.deep")
    for command in (("show",), ("resolve", "--engine", "claude"), check):
        report = json.loads(run(capsys, *command)[1])
        assert report["order_mode"] == FIXED
        assert "order_mode_note" not in report

    assert run(capsys, "set", "order_mode.deep=random")[0] == 0
    assert run(
        capsys, "set", "--repo", "example/project", "order_mode.lean=random",
        "order_mode.deep=fixed",
    )[0] == 0
    assert run(capsys, "set", "--repo", "example/other", "order_mode.lean=random")[0] == 0

    expected = {
        None: {"lean": "fixed", "deep": "random"},
        "example/project": {"lean": "random", "deep": "fixed"},
        # A tier the repository leaves alone falls back to the global value.
        "Example/Other": {"lean": "random", "deep": "random"},
        "example/unlisted": {"lean": "fixed", "deep": "random"},
    }
    for repo, modes in expected.items():
        scope = ("--repo", repo) if repo else ()
        for command in (("show",), ("resolve", "--engine", "codex"), check):
            status, out, _ = run(capsys, *command, *scope)
            assert status == 0
            report = json.loads(out)
            assert report["order_mode"] == modes
            assert "older checkout runs the fixed order" in report["order_mode_note"]
            assert "a review controller that draws it" in report["order_mode_note"]
        # The participant list and its order are unchanged by the mode.
        status, out, _ = run(capsys, "order", "--tier", "deep", *scope)
        assert (status, out) == (0, "claude,codex,gemini\n")


def test_order_mode_is_stored_at_schema_9_only_while_present_and_sets_no_floor(
    profile: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_profile(profile)
    status, _, err = run(capsys, "set", "order_mode.lean=random")
    assert status == 0
    assert "schema_version 9 (was 2)" in err
    assert "may ignore new settings" in err
    assert "cannot read this profile" not in err
    assert "records no order provenance" in err
    stored = json.loads(profile.read_text())
    assert stored["schema_version"] == 9
    assert stored["order_mode"] == {"lean": "random"}
    assert "min_reader_version" not in stored

    # A global `fixed` is the default, so it is dropped rather than stored.
    status, _, err = run(capsys, "set", "order_mode.lean=fixed", "order_mode.deep=fixed")
    assert status == 0
    assert "provenance" not in err
    stored = json.loads(profile.read_text())
    assert "order_mode" not in stored
    # Back to the oldest version that holds what is left.
    assert stored["schema_version"] == 1

    # A repository `fixed` is kept: it overrides a global `random`.
    assert run(capsys, "set", "--repo", "example/project", "order_mode.deep=fixed")[0] == 0
    stored = json.loads(profile.read_text())
    # The empty `order` keeps the override nonempty for a reader that sets
    # `order_mode` aside; an empty override would fail its validation.
    assert stored["repos"] == {
        "example/project": {"order": {}, "order_mode": {"deep": "fixed"}}
    }
    assert stored["schema_version"] == 9

    assert run(capsys, "unset", "--repo", "example/project", "order_mode.deep")[0] == 0
    stored = json.loads(profile.read_text())
    assert "repos" not in stored and stored["schema_version"] == 1
    status, _, err = run(capsys, "unset", "--repo", "example/project", "order_mode.deep")
    assert status == 1


def test_the_empty_order_placeholder_follows_order_mode(
    profile: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_profile(profile)
    repo = ("--repo", "example/project")
    assert run(capsys, "set", *repo, "order_mode.lean=random")[0] == 0
    assert run(capsys, "set", *repo, "order.lean=codex,claude")[0] == 0
    stored = json.loads(profile.read_text())["repos"]["example/project"]
    assert stored == {"order": {"lean": ["codex", "claude"]}, "order_mode": {"lean": "random"}}
    assert run(capsys, "unset", *repo, "order.lean")[0] == 0
    stored = json.loads(profile.read_text())["repos"]["example/project"]
    assert stored == {"order": {}, "order_mode": {"lean": "random"}}
    assert run(capsys, "set", *repo, "codex.effort=high")[0] == 0
    assert run(capsys, "unset", *repo, "order_mode.lean")[0] == 0
    stored = json.loads(profile.read_text())["repos"]["example/project"]
    assert stored == {"engines": {"codex": {"effort": "high"}}}


def test_order_mode_keeps_existing_reader_floors(
    profile: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_profile(profile)
    assert run(capsys, "silent", "--add", "client/*")[0] == 0
    assert run(capsys, "set", "order_mode.deep=random")[0] == 0
    stored = json.loads(profile.read_text())
    assert stored["schema_version"] == 9
    assert stored["min_reader_version"] == 5
    assert run(capsys, "set", "order_mode.deep=fixed")[0] == 0
    stored = json.loads(profile.read_text())
    assert stored["schema_version"] == 5
    assert stored["min_reader_version"] == 5


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (("set", "order_mode.middle=random"), "unknown tier 'middle'"),
        (("set", "order_mode.deep=shuffled"), "invalid value 'shuffled'"),
        (("set", "order_mode.deep=Random"), "invalid value 'Random'"),
        (("set", "--repo", "example/project", "order_mode.lean=balanced"), "invalid value"),
        (("set", "--repo", "example/project", "order_mode.all=random"), "unknown tier"),
        (("set", "order_mode=random"), "invalid assignment"),
        (("unset", "--repo", "example/project", "order_mode.middle"), "unknown tier 'middle'"),
    ],
)
def test_invalid_order_mode_settings_exit_2_without_writing(
    profile: Path,
    capsys: pytest.CaptureFixture[str],
    argv: tuple[str, ...],
    message: str,
) -> None:
    write_profile(profile)
    before = profile.read_bytes()
    status, _, err = run(capsys, *argv)
    assert status == 2
    assert message in err
    assert profile.read_bytes() == before


@pytest.mark.parametrize(
    "fields",
    [
        {"order_mode": {"deep": "shuffled"}},
        {"order_mode": {"middle": "random"}},
        {"order_mode": {}},
        {"order_mode": ["random"]},
        {"repos": {"example/project": {"order_mode": {"lean": "balanced"}}}},
        {"repos": {"example/project": {"order_mode": {}}}},
    ],
)
def test_an_invalid_stored_order_mode_at_the_current_schema_exits_2(
    profile: Path, capsys: pytest.CaptureFixture[str], fields: dict[str, Any]
) -> None:
    write_profile(profile, schema_version=9, **fields)
    assert run(capsys, "show")[0] == 2
    assert run(capsys, "resolve", "--engine", "claude")[0] == 2


def test_init_accepts_an_order_mode_choice(
    profile: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    status, _, err = run(capsys, "init", "--accept-defaults", "order_mode.deep=random")
    assert status == 0 and "a review controller that draws it" in err
    stored = json.loads(profile.read_text())
    assert stored["order_mode"] == {"deep": "random"}
    assert stored["schema_version"] == 9
    status, _, err = run(capsys, "init", "--replace", "--accept-defaults", "order_mode.x=random")
    assert status == 2 and "unknown tier" in err


@pytest.mark.parametrize("order_mode", [None, [], "random"])
def test_init_from_a_file_with_a_malformed_order_mode_exits_2(
    profile: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    order_mode: Any,
) -> None:
    write_profile(profile)
    source = tmp_path / "source.json"
    source.write_text(json.dumps({**json.loads(profile.read_text()), "order_mode": order_mode}))
    profile.unlink()
    status, _, err = run(
        capsys, "init", "--from-file", str(source), "order_mode.deep=random"
    )
    assert status == 2 and "order_mode must be an object" in err
    assert not profile.exists()


def test_legacy_profiles_read_as_fixed_and_are_not_rewritten(
    profile: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for version in (1, 2, 5, 8):
        write_profile(profile, schema_version=version)
        before = profile.read_bytes()
        assert json.loads(run(capsys, "show")[1])["order_mode"] == FIXED
        assert json.loads(run(capsys, "resolve", "--engine", "claude")[1])["order_mode"] == FIXED
        assert run(capsys, "order", "--tier", "lean")[1] == "claude,codex\n"
        assert profile.read_bytes() == before


def test_an_older_reader_runs_the_fixed_order_and_refuses_to_write(
    profile: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_profile(profile)
    run(capsys, "set", "order_mode.deep=random")
    run(capsys, "set", "--repo", "example/project", "order_mode.lean=random")
    before = profile.read_bytes()
    stored = json.loads(before)
    assert "min_reader_version" not in stored
    # Every override keeps a key that readers before schema 9 model, so pruning
    # `order_mode` never leaves one empty (which those readers reject).
    for override in stored["repos"].values():
        assert set(override) - {"order_mode"} and set(override) <= {"engines", "order", "order_mode"}

    # No reader floor: a pre-9 copy still reads the profile and runs the
    # listed order, with nothing about the mode it cannot model.
    for scope in ((), ("--repo", "example/project")):
        status, out, _ = run_as_pre_order_mode_reader(capsys, "resolve", "--engine", "claude", *scope)
        assert status == 0 and json.loads(out)["model"]
        status, out, _ = run_as_pre_order_mode_reader(capsys, "order", "--tier", "deep", *scope)
        assert (status, out) == (0, "claude,codex,gemini\n")

    status, _, err = run_as_pre_order_mode_reader(capsys, "set", "claude.effort=high")
    assert status == 1
    assert "order_mode" in err and "sync this checkout" in err
    assert profile.read_bytes() == before


def test_unset_distinguishes_invalid_order_mode_tier_from_missing_override(
    profile: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_profile(profile, repos={"example/project": {"order_mode": {"lean": "random"}}})
    before = profile.read_bytes()
    args = ("unset", "--repo", "example/project")
    assert run(capsys, *args, "order_mode.middle")[0] == 2
    assert run(capsys, *args, "order_mode.deep")[0] == 1
    assert profile.read_bytes() == before


def test_a_newer_order_mode_is_set_aside_as_fixed_not_rejected(
    profile: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_profile(
        profile,
        schema_version=10,
        order_mode={"lean": "random", "deep": "balanced-v1", "audit": "random"},
        repos={"example/project": {"order_mode": {"lean": "balanced-v1"}}},
    )
    before = profile.read_bytes()
    report = json.loads(run(capsys, "show", "--repo", "example/project")[1])
    # An unknown mode reads as `fixed` in its own scope, so the repository's
    # override does not fall back to the global `random`.
    assert report["order_mode"] == FIXED
    assert json.loads(run(capsys, "show")[1])["order_mode"] == {
        "lean": "random",
        "deep": "fixed",
    }
    status, _, err = run(capsys, "set", "claude.effort=high")
    assert status == 1
    assert "order_mode.deep" in err and "repos.example/project.order_mode.lean" in err
    assert profile.read_bytes() == before


def test_a_newer_unknown_tier_only_order_mode_is_pruned_and_refuses_writes(
    profile: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_profile(
        profile,
        schema_version=10,
        order_mode={"audit": "random"},
        repos={"example/project": {"order_mode": {"audit": "random"}}},
    )
    before = profile.read_bytes()
    assert json.loads(run(capsys, "show")[1])["order_mode"] == FIXED
    assert json.loads(run(capsys, "show", "--repo", "example/project")[1])["order_mode"] == FIXED
    status, _, err = run(capsys, "set", "claude.effort=high")
    assert status == 1
    assert "order_mode.audit" in err and "repos.example/project.order_mode.audit" in err
    assert profile.read_bytes() == before


@pytest.mark.parametrize(
    ("extra", "expected_error"),
    [
        ({"order_mode": {}}, "order_mode must be a nonempty object"),
        ({"repos": {"example/project": {}}}, "override must be a nonempty object"),
    ],
)
def test_a_newer_profile_still_rejects_empty_order_mode_and_empty_repo_override(
    profile: Path,
    capsys: pytest.CaptureFixture[str],
    extra: dict[str, Any],
    expected_error: str,
) -> None:
    write_profile(profile, schema_version=10, **extra)
    status, _, err = run(capsys, "show")
    assert status == 2 and expected_error in err


def test_adding_another_repo_override_drops_the_empty_order_placeholder(
    profile: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_profile(profile)
    assert run(capsys, "set", "--repo", "example/project", "order_mode.lean=random")[0] == 0
    assert json.loads(profile.read_text())["repos"]["example/project"] == {
        "order": {},
        "order_mode": {"lean": "random"},
    }
    assert run(capsys, "set", "--repo", "example/project", "claude.effort=high")[0] == 0
    override = json.loads(profile.read_text())["repos"]["example/project"]
    assert "order" not in override
    assert override == {
        "engines": {"claude": {"effort": "high"}},
        "order_mode": {"lean": "random"},
    }


def test_run_pinned_resolve_neither_reads_nor_reports_order_mode(
    profile: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ACTIVELOOM_REVIEW_MODEL", "opus")
    monkeypatch.setenv("ACTIVELOOM_REVIEW_EFFORT", "max")
    status, out, _ = run(capsys, "resolve", "--engine", "claude")
    assert status == 0
    assert "order_mode" not in json.loads(out)
    assert not profile.exists()
