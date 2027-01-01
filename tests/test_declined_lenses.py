"""Regression tests for v4 structured lens recording and declined-lens convergence (#846)."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
# A harness copy, so the ledger beside it is the vendored one and needs no build.
HANDOFF_PATH = REPO_ROOT / ".claude/skills/critique/scripts/local-review-handoff.py"
HERD_CONFIG_PATH = REPO_ROOT / "prompts/skills/hreview/scripts/herd-config.py"
LINT_LENSES_PATH = REPO_ROOT / "scripts/lint-review-lenses.py"

BASE = "1" * 40
HEAD1 = "2" * 40
HEAD2 = "3" * 40
REFUSAL_SHA = "4" * 64
RESULT_SHA = "5" * 64
ROSTER_SHA = "6" * 64


def _load_module(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _make_run_row(
    handoff: Any,
    *,
    comment_id: int = 10,
    tier: str = "deep",
    sequence: str = "codex,claude,gemini",
    mode: str = "cycle",
    pin_v4: bool = True,
) -> tuple[dict[str, Any], dict[str, Any]]:
    max_rounds = 4 if tier == "deep" else 2
    seq_marker = (
        f"<!-- local-review-plan:v1 mode=chain engines={sequence} -->"
        if mode == "chain"
        else f"<!-- local-review-sequence:v1 engines={sequence} -->"
    )
    parts = [seq_marker]
    if pin_v4:
        parts.append(handoff.LENS_PROTOCOL_V4_MARKER)
    parts.append("Authorized run.")
    content = "\n\n".join(parts) + "\n"
    run_id = handoff._run_digest(
        tier=tier,
        max_rounds=max_rounds,
        base=BASE,
        start_head=HEAD1,
        supersedes=None,
        content=content,
    )
    body = (
        f"<!-- local-review-run:v1 id={run_id} tier={tier} max-rounds={max_rounds} "
        f"base={BASE} start-head={HEAD1} supersedes=none content-sha256={run_id} -->\n{content}"
    )
    row = {"id": comment_id, "body": body}
    rec = handoff._run_record(row)
    assert rec is not None
    return row, rec


def _roster_row(
    comment_id: int,
    author: str = "claude",
    reviewers: str = "codex,gemini",
    head: str = HEAD1,
    exclude_author: bool | None = None,
) -> dict[str, Any]:
    excl = "" if exclude_author is None else f" exclude-author={'true' if exclude_author else 'false'}"
    return {
        "id": comment_id,
        "body": (
            f"<!-- local-review-roster:v2 author={author} reviewers={reviewers} "
            f"head={head} supersedes=none{excl} declaration-sha256={ROSTER_SHA} -->\n"
            f"author={author} author_source=flag\n"
        ),
    }


def _v4_pass_row(
    comment_id: int,
    engine: str,
    round_num: int,
    head: str,
    completed: str,
    declined: str = "none",
    *,
    classification: str | None = None,
    before: str = HEAD1,
) -> dict[str, Any]:
    if classification is None:
        marker = (
            f"<!-- local-review-pass:v4 engine={engine} round={round_num} "
            f"base={BASE} head={head} completed={completed} declined={declined} "
            f"result-sha256={RESULT_SHA} -->"
        )
    else:
        marker = (
            f"<!-- local-review-complete:v4 engine={engine} round={round_num} "
            f"base={BASE} before={before} head={head} classification={classification} "
            f"fingerprints=fp-1 completed={completed} declined={declined} "
            f"result-sha256={RESULT_SHA} -->"
        )
    return {"id": comment_id, "body": f"{marker}\nAttested.\n"}


def test_v4_run_pin_and_downgrade_rejection() -> None:
    handoff = _load_module("handoff_i846_1", HANDOFF_PATH)
    run_row, run = _make_run_row(handoff, pin_v4=True)
    assert run["lens_protocol_version"] == 4

    v3_pass = {
        "id": 20,
        "body": (
            f"<!-- local-review-pass:v3 engine=codex round=1 base={BASE} "
            f"head={HEAD1} result-sha256={RESULT_SHA} -->\nClean.\n"
        ),
    }
    with pytest.raises(handoff.HandoffError, match="rejects downgraded v3"):
        handoff._sequence_decision([run_row, _roster_row(15), v3_pass], run, HEAD1)


def test_declined_lens_routes_owed_and_converges_when_covered() -> None:
    handoff = _load_module("handoff_i846_2", HANDOFF_PATH)
    run_row, run = _make_run_row(handoff, pin_v4=True)
    roster = _roster_row(15, author="claude", reviewers="codex,gemini", head=HEAD1)
    sec_decline = f"security-reviewer:policy-refusal:gpt-6.3-astra:{REFUSAL_SHA}:original"

    p1 = _v4_pass_row(20, "codex", 1, HEAD1, "code-reviewer", sec_decline)
    d1 = handoff._sequence_decision([run_row, roster, p1], run, HEAD1)
    assert d1["status"] == "next"
    assert d1["engine"] == "claude"
    assert d1["uncovered_lenses"] == ["security-reviewer"]
    # Claude is the author, so security-reviewer is not owed to Claude.
    assert "owed_lenses" not in d1

    p2 = _v4_pass_row(30, "claude", 1, HEAD1, "code-reviewer,security-reviewer")
    d2 = handoff._sequence_decision([run_row, roster, p1, p2], run, HEAD1)
    assert d2["status"] == "next"
    assert d2["engine"] == "gemini"
    # Gemini is an eligible non-author reviewer: security-reviewer is owed!
    assert d2["owed_lenses"] == ["security-reviewer"]

    p3 = _v4_pass_row(40, "gemini", 1, HEAD1, "code-reviewer,security-reviewer")
    d3 = handoff._sequence_decision([run_row, roster, p1, p2, p3], run, HEAD1)
    assert d3["status"] == "converged"
    assert d3["uncovered_lenses"] == []
    assert d3["declined_lenses"][0]["coveredBy"] == ["gemini"]


def test_uncovered_lens_exhausts_when_no_eligible_engine_remains() -> None:
    handoff = _load_module("handoff_i846_3", HANDOFF_PATH)
    run_row, run = _make_run_row(
        handoff, tier="lean", sequence="codex,claude", pin_v4=True
    )
    roster = _roster_row(15, author="claude", reviewers="codex", head=HEAD1)
    sec_decline = f"security-reviewer:policy-refusal:gpt-6.3-astra:{REFUSAL_SHA}:original"

    p1 = _v4_pass_row(20, "codex", 1, HEAD1, "code-reviewer", sec_decline)
    # Ordinary obligations not yet done: Claude still runs round 1.
    d1 = handoff._sequence_decision([run_row, roster, p1], run, HEAD1)
    assert d1["status"] == "next"
    assert d1["engine"] == "claude"

    # Once Claude completes round 1, ordinary obligations are complete and no
    # eligible non-author engine can cover security-reviewer -> exhausted!
    p2 = _v4_pass_row(30, "claude", 1, HEAD1, "code-reviewer,security-reviewer")
    d2 = handoff._sequence_decision([run_row, roster, p1, p2], run, HEAD1)
    assert d2["status"] == "exhausted"
    assert d2["uncovered_lenses"] == ["security-reviewer"]


def test_head_movement_invalidates_prior_cover_and_exhausted_refuses_policy_restart() -> None:
    handoff = _load_module("handoff_i846_4", HANDOFF_PATH)
    run_row, run = _make_run_row(handoff, pin_v4=True)
    roster = _roster_row(15, author="claude", reviewers="codex,gemini", head=HEAD2)
    sec_decline = f"security-reviewer:policy-refusal:gpt-6.3-astra:{REFUSAL_SHA}:original"

    # Codex declined at HEAD1, Gemini covered at HEAD1, then Claude made a
    # material fix moving head to HEAD2 -> Gemini must re-cover at HEAD2.
    p1 = _v4_pass_row(20, "codex", 1, HEAD1, "code-reviewer", sec_decline)
    p2 = _v4_pass_row(
        30, "claude", 1, HEAD2, "code-reviewer", classification="material", before=HEAD1
    )
    p3 = _v4_pass_row(40, "gemini", 1, HEAD1, "code-reviewer,security-reviewer")
    d = handoff._sequence_decision([run_row, roster, p1, p2, p3], run, HEAD2)
    assert d["status"] == "next"
    assert d["engine"] == "codex"
    assert d["suppressed_lenses"] == ["security-reviewer"]
    assert d["uncovered_lenses"] == ["security-reviewer"]

    # Check _run_end parsing of uncovered-lenses on exhausted marker.
    end_marker = (
        f"<!-- local-review-run-end:v1 id={run['run_id']} outcome=exhausted "
        f"head={HEAD1} uncovered-lenses=security-reviewer -->"
    )
    end_body = handoff._run_end_body(
        end_marker, "exhausted", HEAD1, ["security-reviewer"]
    )
    parsed_end = handoff._run_end([{"id": 99, "body": end_body}], run["run_id"])
    assert parsed_end is not None
    assert parsed_end["uncovered_lenses"] == ["security-reviewer"]


def test_policy_restart_refused_after_uncovered_lens_exhaustion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    herd = _load_module("herd_config_i846", HERD_CONFIG_PATH)
    monkeypatch.setattr(
        herd,
        "_policy_report",
        lambda: {
            "protected": True,
            "mode": "full",
            "launch_blocked": False,
            "stops": [],
            "policy_sha256": "a" * 64,
            "restart_budget": 3,
            "reason": "ok",
        },
    )
    monkeypatch.setattr(
        herd,
        "_split_target",
        lambda repo, pr: Path("/nonexistent-i846-split-path"),
    )
    monkeypatch.setattr(
        herd,
        "_restart_inventory",
        lambda repo, pr, head: {
            "state": "ended",
            "latest": {"run_id": "b" * 64},
            "end": {
                "outcome": "exhausted",
                "head": HEAD1,
                "uncovered_lenses": ["security-reviewer"],
            },
            "declined": None,
            "budget_used": 0,
        },
    )
    # Even when head moved from HEAD1 -> HEAD2, automatic restart is refused!
    with pytest.raises(
        herd.ApprovalError, match="exhausted with uncovered declined lenses"
    ):
        herd._automatic_restart_gate("loomantix/activeloom", 846, HEAD2)


def test_lint_review_lenses_passes() -> None:
    proc = subprocess.run(
        [sys.executable, str(LINT_LENSES_PATH)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert "7 canonical lenses verified" in proc.stdout


def test_lint_review_lenses_compares_the_table_not_the_prose(tmp_path: Path) -> None:
    lint = _load_module("lint_lenses_i846", LINT_LENSES_PATH)
    canonical = lint.load_canonical_lenses()
    skill = tmp_path / "SKILL.md"
    rows = "".join(f"| signal | `{lens}` |\n" for lens in canonical)
    skill.write_text(rows)
    assert lint.check_file(skill, canonical) == []
    skill.write_text(rows.replace("| signal | `security-reviewer` |", "| signal | `security-review` |")
                     + "\nRun `security-reviewer`.\n")
    assert "does not match" in lint.check_file(skill, canonical)[0]


def test_required_ci_gate_accepts_the_vendored_ledger_protocol() -> None:
    jobs = yaml.safe_load((REPO_ROOT / ".github/workflows/ci.yml").read_text())["jobs"]
    [step] = [step for step in jobs["static-checks"]["steps"]
              if "--protocol-version" in step.get("run", "")]
    proc = subprocess.run(["bash", "-c", step["run"]], cwd=REPO_ROOT, capture_output=True,
                          text=True, check=False)
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_declined_lens_without_a_roster_fails_closed() -> None:
    handoff = _load_module("handoff_i846_5", HANDOFF_PATH)
    run_row, run = _make_run_row(handoff)
    decline = f"security-reviewer:policy-refusal:unknown:{REFUSAL_SHA}:original"
    declined = _v4_pass_row(20, "codex", 1, HEAD1, "code-reviewer", decline)
    with pytest.raises(handoff.HandoffError, match="need a declared roster"):
        handoff._sequence_decision([run_row, declined], run, HEAD1)
    clean = _v4_pass_row(20, "codex", 1, HEAD1, "code-reviewer")
    assert handoff._sequence_decision([run_row, clean], run, HEAD1)["status"] == "next"


def test_reviewer_entry_accepts_shipped_ledger_and_rejects_unknown_protocol(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entry = _load_module("entry_i846", HERD_CONFIG_PATH.with_name("reviewer-entry.py"))
    root = REPO_ROOT / ".agents"
    cli, version, _ = entry.check_bundle(root)
    assert cli.with_suffix(".version").read_text().strip() == version
    monkeypatch.setattr(entry, "run", lambda *args: "5" if args[-1] == "--protocol-version" else version)
    with pytest.raises(ValueError, match="unsupported review protocol"):
        entry.check_bundle(root)


def test_agent_loop_accepts_v4_and_blocks_on_declined_lens() -> None:
    for root in (".claude", ".codex", ".agents"):
        script = (REPO_ROOT / root / "skills/agent-loop/scripts/agent-loop.sh").read_text(
            encoding="utf-8"
        )
        assert '[ "$ledger_protocol" = 4 ]' in script
        assert "local-review-pass:v4" in script
        assert "local-review-complete:v4" in script
        assert "review declined lens(es)" in script
        assert "review-blocked" in script


def test_a_one_engine_plan_ends_exhausted_when_that_engine_declines() -> None:
    handoff = _load_module("handoff_i846_solo", HANDOFF_PATH)
    run_row, run = _make_run_row(handoff, sequence="claude", mode="chain")
    declined = f"security-reviewer:policy-refusal:unknown:{REFUSAL_SHA}:original"
    passed = _v4_pass_row(20, "claude", 1, HEAD1, "code-reviewer", declined)
    decision = handoff._sequence_decision([run_row, passed], run, HEAD1)
    assert decision["status"] == "exhausted"
    assert decision["uncovered_lenses"] == ["security-reviewer"]


def _shell_block(script: str, start: str, end: str) -> str:
    begin = script.index(start)
    return script[begin:script.index(end, begin) + len(end)]


@pytest.mark.parametrize("root", [".claude", ".codex", ".agents"])
@pytest.mark.parametrize("declined", [True, False])
def test_agent_loop_recovery_keeps_the_declined_lens_stop(tmp_path: Path, root: str, declined: bool) -> None:
    script = (REPO_ROOT / root / "skills/agent-loop/scripts/agent-loop.sh").read_text(encoding="utf-8")
    recover = _shell_block(script, "recover_v3_review_pass() {", "\n}\n")
    slug = "gemini" if root == ".agents" else "codex"
    caller = _shell_block(script, f'recover_v3_review_pass {slug.title()} {slug} "$round" "$round_base_sha" || {{',
                          "\n            }\n")
    lenses = '[{"lens":"security-reviewer"}]' if declined else "[]"
    (tmp_path / f"{slug}-review-round-1.result.json").write_text(
        f'{{"status":"clean","afterSha":"{HEAD1}","declinedLenses":{lenses}}}'
    )
    program = f"""
AGENT_LOOP_LOG_DIR={tmp_path}
git() {{ echo {HEAD1}; }}
review_outcome_signature() {{ echo file:x; }}
require_review_outcome_signature() {{ :; }}
verify_v3_result_attestation() {{ :; }}
run_validation() {{ return 1; }}
recovery_message() {{ echo "stop: $1"; }}
{recover}
resume() {{ local round=1 round_base_sha={BASE}
{caller}
}}
resume || echo "status $?"
"""
    done = subprocess.run(["bash", "-c", program], capture_output=True, text=True, check=True)
    assert "status 1" in done.stdout
    assert ("review declined lens(es) in round 1: security-reviewer" in done.stdout) is declined
    assert ("Could not recover the completed" in done.stdout) is not declined


@pytest.mark.parametrize("harness", ["codex", "agents"])
def test_convergence_sections_keep_owed_lenses(harness: str) -> None:
    skill = (REPO_ROOT / f".{harness}/skills/critique/SKILL.md").read_text(encoding="utf-8")
    section = skill.split("## Convergence Rounds", 1)[1].split("\n## ", 1)[0]
    assert "plus any lens the pass brief names as owed" in " ".join(section.split())


def test_default_author_inclusion_converges_when_author_covers_declined_lens() -> None:
    """#852: with [codex, claude, gemini] and exclude_author=false, when codex
    declines security-reviewer and claude pushes a material fix, gemini (as PR
    author) covers security-reviewer cleanly and converges."""
    handoff = _load_module("handoff_i852_included", HANDOFF_PATH)
    run_row, run = _make_run_row(handoff, sequence="codex,claude,gemini", pin_v4=True)
    roster = _roster_row(
        15,
        author="gemini",
        reviewers="codex,claude,gemini",
        head=HEAD1,
        exclude_author=False,
    )
    sec_decline = f"security-reviewer:policy-refusal:gpt-6.3-astra:{REFUSAL_SHA}:original"
    sec_carried = f"security-reviewer:policy-refusal:gpt-6.3-astra:{REFUSAL_SHA}:carried"

    p1 = _v4_pass_row(20, "codex", 1, HEAD1, "code-reviewer", sec_decline)
    p2 = _v4_pass_row(
        30,
        "claude",
        1,
        HEAD2,
        "code-reviewer,security-reviewer",
        classification="material",
        before=HEAD1,
    )
    d2 = handoff._sequence_decision([run_row, roster, p1, p2], run, HEAD2)
    assert d2["status"] == "next"
    assert d2["engine"] == "gemini"
    assert d2["owed_lenses"] == ["security-reviewer"]

    p3 = _v4_pass_row(40, "gemini", 1, HEAD2, "code-reviewer,security-reviewer")
    d3 = handoff._sequence_decision([run_row, roster, p1, p2, p3], run, HEAD2)
    assert d3["status"] == "next"
    assert d3["engine"] == "codex"
    assert d3["suppressed_lenses"] == ["security-reviewer"]

    p4 = _v4_pass_row(50, "codex", 2, HEAD2, "code-reviewer", sec_carried)
    d4 = handoff._sequence_decision([run_row, roster, p1, p2, p3, p4], run, HEAD2)
    assert d4["status"] == "converged"
    assert d4["uncovered_lenses"] == []
    assert d4["declined_lenses"][0]["coveredBy"] == ["gemini"]


@pytest.mark.parametrize(("exclude_author", "status", "uncovered"), [
    (False, "converged", []),
    (True, "exhausted", ["security-reviewer"]),
    (None, "exhausted", ["security-reviewer"]),
])
def test_author_covers_a_declined_lens_only_when_the_roster_includes_it(
    exclude_author: bool | None, status: str, uncovered: list[str]
) -> None:
    """#852: a listed author covers a declined lens by default, and never under
    strict exclusion or on an older marker that names no mode."""
    handoff = _load_module("handoff_i852_mode", HANDOFF_PATH)
    run_row, run = _make_run_row(handoff, sequence="codex,claude", pin_v4=True)
    roster = _roster_row(
        15, author="claude", reviewers="codex,claude", head=HEAD1, exclude_author=exclude_author
    )
    sec_decline = f"security-reviewer:policy-refusal:gpt-6.3-astra:{REFUSAL_SHA}:original"
    passes = [
        _v4_pass_row(20, "codex", 1, HEAD1, "code-reviewer", sec_decline),
        _v4_pass_row(30, "claude", 1, HEAD1, "code-reviewer,security-reviewer"),
    ]
    decision = handoff._sequence_decision([run_row, roster, *passes], run, HEAD1)
    assert decision["status"] == status
    assert decision["uncovered_lenses"] == uncovered
