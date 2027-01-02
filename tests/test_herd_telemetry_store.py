"""Herd panes take the review metrics destination from the repository's herd config.

The value comes from `.activeloom-herd.json` on the integration branch, never
from an engine harness's own config, and reaches the ledger as an environment
variable on the pane. The bundles themselves stay free of a gate file, so a
bundle used outside a herd pane resolves exactly as before.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.regression

ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / "prompts/skills/hreview/scripts/herd-config.py"
STORE = "LOOM_REVIEW_TELEMETRY_STORE"
BUNDLES = (".agents", ".claude", ".codex")


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def commit_config(
    work: Path,
    branch: str,
    config: dict[str, Any] | None,
    telemetry_files: dict[str, str] | None = None,
) -> None:
    git(work, "checkout", "-q", "-B", branch)
    target = work / ".activeloom-herd.json"
    if config is None:
        target.unlink(missing_ok=True)
    else:
        target.write_text(json.dumps(config))
    for bundle in BUNDLES:
        (work / bundle / "skills/critique/scripts/review-telemetry.json").unlink(
            missing_ok=True
        )
    for rel_path, content in (telemetry_files or {}).items():
        dest = work / rel_path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(content)
    (work / "touch").write_text(branch)
    git(work, "add", "-A")
    git(
        work,
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@example.com",
        "commit",
        "-q",
        "-m",
        branch,
    )
    git(work, "push", "-q", "-f", "origin", branch)


@pytest.fixture
def work(tmp_path: Path) -> Path:
    origin, checkout = tmp_path / "origin.git", tmp_path / "work"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    git(tmp_path, "init", "-q", "-b", "main", str(checkout))
    git(checkout, "remote", "add", "origin", str(origin))
    return checkout


def pane_env(work: Path) -> list[str]:
    result = subprocess.run(
        ["python3", "-I", str(HELPER), "pane-env", "--repo-dir", str(work)],
        capture_output=True,
        text=True,
        check=True,
    )
    entries: list[str] = json.loads(result.stdout)
    return entries


def resolved_store(bundle: str, entries: list[str]) -> str:
    """The store this bundle's gate reader resolves in a pane created with `entries`."""
    env = {k: v for k, v in os.environ.items() if k != STORE}
    for entry in entries:
        key, value = entry.split("=", 1)
        env[key] = value
    gates = ROOT / bundle / "skills/critique/scripts/review-telemetry-gates.js"
    script = f"import({json.dumps(gates.as_uri())}).then(m => process.stdout.write(m.resolveGates().store))"
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout


def test_absent_setting_adds_nothing_to_a_pane(work: Path) -> None:
    commit_config(work, "main", {"schema_version": 1})
    assert pane_env(work) == []


@pytest.mark.parametrize("store", ["pr", "issue"])
def test_setting_becomes_the_pane_variable(work: Path, store: str) -> None:
    commit_config(work, "main", {"schema_version": 1, "telemetry": {"store": store}})
    assert pane_env(work) == [f"{STORE}={store}"]


def test_pull_request_head_cannot_choose_the_store(work: Path) -> None:
    commit_config(work, "main", {"schema_version": 1})
    commit_config(
        work, "feature", {"schema_version": 1, "telemetry": {"store": "issue"}}
    )
    assert pane_env(work) == []


@pytest.mark.parametrize("bundle", BUNDLES)
def test_herd_pane_routes_every_bundle_to_the_issue_store(
    work: Path, bundle: str
) -> None:
    # `.agents` is the bundle Gemini passes load, from the pinned surface clone.
    commit_config(work, "main", {"schema_version": 1, "telemetry": {"store": "issue"}})
    assert resolved_store(bundle, pane_env(work)) == "issue"


@pytest.mark.parametrize("bundle", BUNDLES)
def test_bundle_outside_a_herd_pane_still_resolves_to_pr(bundle: str) -> None:
    # Personal installs and the shared Agy surface link these directories; no
    # gate file beside them means they keep the default wherever else they run.
    assert not (
        ROOT / bundle / "skills/critique/scripts/review-telemetry.json"
    ).exists()
    assert resolved_store(bundle, []) == "pr"


@pytest.mark.fast
@pytest.mark.parametrize("root", ["prompts", *BUNDLES])
def test_pane_rule_covers_every_engine(root: str) -> None:
    reference = (ROOT / root / "references/herdr.md").read_text()
    panes = reference.split("## Tabs and panes", 1)[1].split("\n## ", 1)[0]
    assert (
        "Every new tab or split for a session, of any engine, also takes `--env <entry>`"
        in panes
    )
    assert "`pane-env`" in panes


@pytest.mark.parametrize("bundle", BUNDLES)
def test_null_herd_store_falls_back_to_consumer_review_telemetry_json(
    work: Path, bundle: str
) -> None:
    # Consumer has telemetry.store: null in .activeloom-herd.json but configures
    # LOOM_REVIEW_TELEMETRY_STORE=issue in its synced review-telemetry.json.
    # Pinned central snapshots have no review-telemetry.json beside their bundle,
    # so pane-env must export the consumer's configured store from the integration branch.
    commit_config(
        work,
        "main",
        {"schema_version": 1, "telemetry": {"store": None}},
        telemetry_files={
            f"{bundle}/skills/critique/scripts/review-telemetry.json": json.dumps(
                {"LOOM_REVIEW_TELEMETRY": "on", STORE: "issue"}
            )
        },
    )
    entries = pane_env(work)
    assert entries == [f"{STORE}=issue"]
    assert resolved_store(bundle, entries) == "issue"


def gate_file(bundle: str, gates: dict[str, str]) -> dict[str, str]:
    return {
        f"{bundle}/skills/critique/scripts/review-telemetry.json": json.dumps(gates)
    }


@pytest.mark.parametrize("config", [None, {"schema_version": 1}])
def test_absent_herd_setting_falls_back_to_review_telemetry_json(
    work: Path, config: dict[str, Any] | None
) -> None:
    commit_config(work, "main", config, gate_file(".agents", {STORE: "issue"}))
    assert pane_env(work) == [f"{STORE}=issue"]


def test_fallback_reads_the_integration_branch_not_the_default(work: Path) -> None:
    config = {"schema_version": 1, "integration_branch": "staging"}
    commit_config(work, "main", config, gate_file(".agents", {STORE: "pr"}))
    commit_config(work, "staging", config, gate_file(".agents", {STORE: "issue"}))
    git(work, "remote", "set-head", "origin", "main")
    assert pane_env(work) == [f"{STORE}=issue"]


def test_file_without_a_store_key_names_no_store(work: Path) -> None:
    emit_only = gate_file(".claude", {"LOOM_REVIEW_TELEMETRY": "on"})
    commit_config(work, "main", None, emit_only)
    assert pane_env(work) == []
    commit_config(
        work, "main", None, {**emit_only, **gate_file(".agents", {STORE: "issue"})}
    )
    assert pane_env(work) == [f"{STORE}=issue"]


def test_unreadable_review_telemetry_json_is_not_read_as_absent(work: Path) -> None:
    files = gate_file(".agents", {STORE: "issue"})
    commit_config(work, "main", None, files)
    blob = git(work, "rev-parse", f"HEAD:{next(iter(files))}")
    (work / ".git/objects" / blob[:2] / blob[2:]).unlink()
    result = subprocess.run(
        [
            "python3",
            "-I",
            str(HELPER),
            "pane-env",
            "--repo-dir",
            str(work),
            "--default-branch",
            "main",
            "--no-fetch",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 2
    assert result.stdout == ""
    assert next(iter(files)) in result.stderr


def rollout_event(kind: str, payload: dict[str, Any]) -> str:
    stamp = "2026-08-20T12:00:00.000Z"
    return json.dumps({"type": kind, "timestamp": stamp, "payload": payload}) + "\n"


def token_count(input_tokens: int, output_tokens: int) -> str:
    usage = {
        "input_tokens": input_tokens,
        "cached_input_tokens": 0,
        "cache_write_input_tokens": 0,
        "output_tokens": output_tokens,
        "reasoning_output_tokens": 0,
    }
    return rollout_event(
        "event_msg", {"type": "token_count", "info": {"total_token_usage": usage}}
    )


def test_codex_relay_usage_commands_measure_the_pass(tmp_path: Path) -> None:
    text = (ROOT / ".codex/skills/pr-critique/SKILL.md").read_text()
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    session_log = sessions / "rollout-relay.jsonl"
    session_log.write_text(
        rollout_event("session_meta", {"id": "relay", "cwd": str(tmp_path)})
        + rollout_event("turn_context", {"model": "test-model", "effort": "low"})
        + token_count(10, 2)
    )
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("CODEX_", "LOOM_REVIEW_TELEMETRY"))
    }
    env.update(CODEX_SESSIONS_DIR=str(sessions), CODEX_THREAD_ID="relay")

    def run_documented(command: str) -> dict[str, Any]:
        prefix = f"`node .codex/skills/critique/scripts/usage-snapshot.js {command}"
        arguments = text.split(prefix, 1)[1].split("`", 1)[0]
        result = subprocess.run(
            [
                "node",
                str(ROOT / ".codex/skills/critique/scripts/usage-snapshot.js"),
                command,
                *shlex.split(
                    arguments.replace("<telemetry-dir>", str(tmp_path / "telemetry"))
                ),
            ],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        payload: dict[str, Any] = json.loads(result.stdout)
        assert payload["error"] is None
        return payload

    assert run_documented("snapshot")["scoped"] is True
    with session_log.open("a") as stream:
        stream.write(token_count(35, 7))
    delta = run_documented("delta")
    assert delta["tokenSource"] == "session-log-delta"
    (tokens,) = json.loads(Path(delta["tokensFile"]).read_text())
    assert (tokens["input"], tokens["output"]) == (25, 5)


@pytest.mark.fast
@pytest.mark.parametrize("root", [".agents", ".codex"])
def test_relay_prior_pass_pointer_resolves(root: str) -> None:
    skill = " ".join((ROOT / root / "skills/pr-critique/SKILL.md").read_text().split())
    title = "Read the prior pass before every review"
    assert f'`{root}/REVIEW_WORKFLOW.md` "{title}"' in skill
    assert f"\n### {title}\n" in (ROOT / root / "REVIEW_WORKFLOW.md").read_text()


@pytest.mark.fast
@pytest.mark.parametrize("bundle", [".agents", ".codex"])
def test_relay_skill_owns_the_only_review_record(bundle: str) -> None:
    text = (ROOT / bundle / "skills/pr-critique/SKILL.md").read_text()
    owner = " ".join(text.split())
    assert "Phase 1 reuses this boundary and key and emits nothing" in owner


@pytest.mark.fast
def test_store_schema_accepts_explicit_fallback() -> None:
    schema = json.loads(HELPER.with_suffix(".schema.json").read_text())
    store = schema["properties"]["telemetry"]["properties"]["store"]
    assert set(store["enum"]) == {"pr", "issue", None}


def test_explicit_herd_store_overrides_review_telemetry_json(work: Path) -> None:
    commit_config(
        work,
        "main",
        {"schema_version": 1, "telemetry": {"store": "pr"}},
        telemetry_files={
            ".agents/skills/critique/scripts/review-telemetry.json": json.dumps(
                {STORE: "issue"}
            )
        },
    )
    assert pane_env(work) == [f"{STORE}=pr"]


def test_pr_head_review_telemetry_json_cannot_choose_store(work: Path) -> None:
    commit_config(work, "main", {"schema_version": 1, "telemetry": {"store": None}})
    commit_config(
        work,
        "feature",
        {"schema_version": 1, "telemetry": {"store": None}},
        telemetry_files={
            ".agents/skills/critique/scripts/review-telemetry.json": json.dumps(
                {STORE: "issue"}
            )
        },
    )
    assert pane_env(work) == []


def test_agreeing_review_telemetry_files_name_one_store(work: Path) -> None:
    files = {
        **gate_file(".claude", {STORE: "issue"}),
        **gate_file(".codex", {STORE: " Issue "}),
        **gate_file(".agents", {STORE: "issue"}),
    }
    commit_config(work, "main", None, files)
    assert pane_env(work) == [f"{STORE}=issue"]


def test_conflicting_review_telemetry_json_fails_closed(work: Path) -> None:
    commit_config(
        work,
        "main",
        {"schema_version": 1, "telemetry": {"store": None}},
        telemetry_files={
            ".claude/skills/critique/scripts/review-telemetry.json": json.dumps(
                {STORE: "issue"}
            ),
            ".agents/skills/critique/scripts/review-telemetry.json": json.dumps(
                {STORE: "pr"}
            ),
        },
    )
    result = subprocess.run(
        ["python3", "-I", str(HELPER), "pane-env", "--repo-dir", str(work)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert "conflicting" in result.stderr


@pytest.mark.parametrize(
    ("gates", "key"),
    [
        ({STORE: "bogus"}, STORE),
        ({STORE: "issue", "LOOM_REVIEW_TELEMETRY": "of"}, "LOOM_REVIEW_TELEMETRY"),
        ({"LOOM_REVIEW_TELEMETRY_EXTRACT": False}, "LOOM_REVIEW_TELEMETRY_EXTRACT"),
        ({"UNKNOWN": "on"}, "UNKNOWN"),
    ],
)
def test_invalid_review_telemetry_json_fails_closed(
    work: Path, gates: dict[str, object], key: str
) -> None:
    commit_config(
        work,
        "main",
        {"schema_version": 1, "telemetry": {"store": None}},
        telemetry_files={
            ".agents/skills/critique/scripts/review-telemetry.json": json.dumps(gates)
        },
    )
    result = subprocess.run(
        ["python3", "-I", str(HELPER), "pane-env", "--repo-dir", str(work)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert result.stdout == ""
    assert key in result.stderr


@pytest.mark.fast
@pytest.mark.parametrize(
    "skill",
    ["critique", "deepcritique", "pr-critique", "refactorpass"],
)
def test_agents_review_skills_include_explicit_telemetry_steps(skill: str) -> None:
    text = (ROOT / ".agents/skills" / skill / "SKILL.md").read_text(encoding="utf-8")
    assert "usage-snapshot.js" in text
    assert "emit-telemetry" in text


@pytest.mark.fast
@pytest.mark.parametrize(
    ("bundle", "skill"),
    [
        (".agents", "critique"),
        (".agents", "refactorpass"),
        (".agents", "pr-critique"),
        (".codex", "pr-critique"),
    ],
)
def test_measurement_follows_human_glance_gate(bundle: str, skill: str) -> None:
    text = (ROOT / bundle / "skills" / skill / "SKILL.md").read_text()
    gate = text.index("## Step 0: Human-glance gate")
    boundary = text.index("Only measure passes that continue past Step 0")
    assert gate < boundary < text.index("usage-snapshot.js snapshot")
    assert "before diff classification" not in text[boundary:]
