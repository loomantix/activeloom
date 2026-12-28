"""Behavioral coverage for the backlog-refinement helper scripts."""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import threading
from datetime import timezone
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from tests.conftest import _load_script


REPO_ROOT = Path(__file__).resolve().parent.parent
CANDIDATES = REPO_ROOT / ".claude/skills/backlog-refinement/scripts/candidates.py"
BAIL_REPORT = REPO_ROOT / ".claude/skills/backlog-refinement/scripts/bail-report.py"


PRIORITIES = "priority: critical, priority: high, priority: medium, priority: low"


def _load_candidates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    marker: str = "",
    *,
    rubric: str | None = None,
    location: str = ".backlog/refinement.local.md",
    name: str | None = None,
) -> ModuleType:
    """Load candidates.py with ``tmp_path`` as the repository being refined.

    ``tmp_path`` is not a git checkout, so the script's repo-root lookup falls
    back to the working directory — which the test points at ``tmp_path``.
    ``rubric=None`` writes a local file with the given skip marker and the
    default priority labels; pass text to write it verbatim, or ``location=""``
    to write no rubric at all.
    """
    monkeypatch.chdir(tmp_path)
    if location:
        path = tmp_path / location
        path.parent.mkdir(parents=True, exist_ok=True)
        if rubric is None:
            rubric = (
                f"# Rubric\n\n<!-- auto-managed-labels: {marker} -->\n\n"
                f"<!-- priority-labels: {PRIORITIES} -->\n"
            )
        path.write_text(rubric, encoding="utf-8")
    return _load_script(name or f"candidates_{tmp_path.name}", CANDIDATES)


def _issue(*labels: str, title: str = "Task") -> dict[str, Any]:
    return {
        "number": 1,
        "title": title,
        "labels": [{"name": label} for label in labels],
        "assignees": [],
    }


def test_candidates_bail_label_wins_over_stale_ready_label(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = _load_candidates(tmp_path, monkeypatch)
    assert mod.classify(_issue("dev: agent", "agent-bail: spec-gap")) == "excluded"


def test_candidates_reads_the_repo_local_rubric(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = _load_candidates(tmp_path, monkeypatch, "nightly-digest, automated-report")
    assert mod.CONFIG.source == str(tmp_path / ".backlog/refinement.local.md")
    assert mod.CONFIG.auto_managed_labels == ("nightly-digest", "automated-report")
    assert mod.CONFIG.priority_labels == tuple(PRIORITIES.split(", "))
    assert mod.classify(_issue("nightly-digest")) == "skipped"
    assert mod.classify(_issue("unrelated")) == "unrefined"


def test_candidates_falls_back_to_a_legacy_harness_rubric(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A repo that predates `.backlog/` keeps working and is told to migrate.

    A legacy rubric predates the priority marker, so priority backfill stays off
    until `setup` migrates it rather than guessing at label names.
    """
    mod = _load_candidates(
        tmp_path,
        monkeypatch,
        rubric="# Legacy\n\n<!-- auto-managed-labels: legacy-skip -->\n",
        location=".codex/skills/backlog-refinement/RUBRIC.md",
    )
    assert mod.CONFIG.auto_managed_labels == ("legacy-skip",)
    assert mod.CONFIG.priority_labels == ()
    err = capsys.readouterr().err
    assert "legacy rubric" in err and "setup" in err


def test_candidates_local_rubric_wins_over_legacy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    legacy = tmp_path / ".claude/skills/backlog-refinement/RUBRIC.md"
    legacy.parent.mkdir(parents=True)
    legacy.write_text("<!-- auto-managed-labels: legacy-skip -->\n", encoding="utf-8")
    mod = _load_candidates(tmp_path, monkeypatch, "local-skip")
    assert mod.CONFIG.auto_managed_labels == ("local-skip",)


def test_candidates_without_any_rubric_uses_core_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    mod = _load_candidates(tmp_path, monkeypatch, location="")
    assert mod.CONFIG == mod.RubricConfig(None, (), ())
    assert "setup" in capsys.readouterr().err
    assert mod.classify(_issue("anything")) == "unrefined"


def test_candidates_absent_marker_disables_skipping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rubric without the markers must not crash (documented safe default)."""
    mod = _load_candidates(tmp_path, monkeypatch, rubric="# no marker\n")
    assert mod.CONFIG.auto_managed_labels == ()
    assert mod.CONFIG.priority_labels == ()
    assert mod.classify(_issue("anything")) == "unrefined"


def test_candidates_warns_on_an_off_shape_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    mod = _load_candidates(
        tmp_path, monkeypatch, rubric="- <!-- priority-labels: p1, p2 --> trailing\n"
    )
    assert mod.CONFIG.priority_labels == ()
    assert "not on a line of its own" in capsys.readouterr().err


def test_candidates_rejects_duplicate_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """More than one marker is ambiguous — fail closed rather than guess."""
    with pytest.raises(SystemExit) as exc_info:
        _load_candidates(
            tmp_path,
            monkeypatch,
            rubric="<!-- auto-managed-labels: one -->\n<!-- auto-managed-labels: two -->\n",
        )
    assert exc_info.value.code == 1


def test_candidates_backfill_flags_missing_priority_and_needs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = _load_candidates(tmp_path, monkeypatch)
    # A grill-class bail missing both.
    assert mod.backfill_gaps(_issue("agent: refined", "agent-bail: open-decision")) == [
        "priority",
        "needs",
    ]
    # A non-grill bail never needs a needs: label.
    assert mod.backfill_gaps(
        _issue("agent: refined", "agent-bail: credential-gate", "priority: low")
    ) == []
    # An existing needs: label and priority satisfy both.
    assert mod.backfill_gaps(
        _issue("agent-bail: epic", "needs: grill", "priority: high")
    ) == []
    # A ready issue still needs a priority.
    assert mod.backfill_gaps(_issue("dev: agent", "agent: refined")) == ["priority"]


def test_candidates_empty_priority_marker_disables_priority_backfill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = _load_candidates(
        tmp_path, monkeypatch, rubric="<!-- priority-labels: -->\n"
    )
    assert mod.backfill_gaps(_issue("dev: agent", "agent: refined")) == []


def test_candidates_reports_conflicting_priorities(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = _load_candidates(tmp_path, monkeypatch)
    assert mod.priority_conflicted(_issue("priority: high", "priority: low"))
    assert not mod.priority_conflicted(_issue("priority: high", "unrelated"))


def test_candidates_required_query_fails_closed_on_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = _load_candidates(tmp_path, monkeypatch)

    def timeout(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired("gh", 60)

    monkeypatch.setattr(mod.subprocess, "run", timeout)
    with pytest.raises(SystemExit) as exc_info:
        mod.fetch_open_issues()
    assert exc_info.value.code == 1


def test_candidates_rejects_invalid_json_and_possible_truncation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = _load_candidates(tmp_path, monkeypatch)
    monkeypatch.setattr(
        mod.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(args[0], 0, "not-json", ""),
    )
    with pytest.raises(SystemExit):
        mod.fetch_open_issues()

    payload = json.dumps([{}] * mod.GH_LIST_LIMIT)
    monkeypatch.setattr(
        mod.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(args[0], 0, payload, ""),
    )
    with pytest.raises(SystemExit):
        mod.fetch_open_issues()


def test_candidates_limit_rejects_negative_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = _load_candidates(tmp_path, monkeypatch)
    with pytest.raises(argparse.ArgumentTypeError, match="zero or greater"):
        mod.non_negative_int("-1")


@pytest.fixture(scope="module")
def bail_mod() -> ModuleType:
    return _load_script("bail_report_tests", BAIL_REPORT)


def test_bail_since_normalizes_offsets_to_utc(bail_mod: ModuleType) -> None:
    parsed = bail_mod.parse_since("2026-01-01T01:00:00+01:00")
    assert parsed.tzinfo == timezone.utc
    assert parsed.isoformat() == "2026-01-01T00:00:00+00:00"


def test_bail_bucket_uses_consumer_rca_before_legacy_default(
    bail_mod: ModuleType,
) -> None:
    assert bail_mod.is_bucket_a(
        {"_rca": {"bucket": "A", "category": "agent-bail: custom"}},
        "agent-bail: custom",
    )
    assert not bail_mod.is_bucket_a(
        {"_rca": {"bucket": "B", "category": "agent-bail: stale"}},
        "agent-bail: stale",
    )
    assert bail_mod.is_bucket_a({"_rca": None}, "agent-bail: stale")


def test_bail_bucket_does_not_apply_stub_to_another_category(
    bail_mod: ModuleType,
) -> None:
    issue = {
        "_rca": {"bucket": "A", "category": "agent-bail: custom"},
    }
    assert bail_mod.is_bucket_a(issue, "agent-bail: custom")
    assert not bail_mod.is_bucket_a(issue, "agent-bail: external")


def test_bail_report_fails_closed_on_timeout(
    bail_mod: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    def timeout(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired("gh", 60)

    monkeypatch.setattr(bail_mod.subprocess, "run", timeout)
    with pytest.raises(SystemExit) as exc_info:
        bail_mod.run_gh(["issue", "list"])
    assert exc_info.value.code == 1


def test_bail_report_rejects_possible_truncation(
    bail_mod: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        bail_mod,
        "run_gh",
        lambda args: [
            {"labels": [], "updatedAt": "2026-01-01T00:00:00Z"}
            for _ in range(bail_mod.GH_LIST_LIMIT)
        ],
    )
    with pytest.raises(SystemExit) as exc_info:
        bail_mod.fetch_bailed(None)
    assert exc_info.value.code == 1


def test_bail_report_parses_latest_rca_stub(
    bail_mod: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        bail_mod,
        "run_gh",
        lambda args: {
            "comments": [
                {"body": "<!-- agent-loop-rca\nbucket: B\ncategory: old\n-->"},
                {
                    "body": "<!-- agent-loop-rca\nbucket: A\n"
                    "category: agent-bail: custom\n-->"
                },
            ]
        },
    )
    assert bail_mod.parse_rca_stub(1) == {
        "bucket": "A",
        "category": "agent-bail: custom",
    }


def test_bail_report_parses_rca_stub_null_safety(
    bail_mod: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        bail_mod,
        "run_gh",
        lambda args: {
            "comments": [
                {"body": None},
                {"body": "<!-- agent-loop-rca\nBucket: B\nCategory: stale\n-->"},
            ]
        },
    )
    assert bail_mod.parse_rca_stub(1) == {
        "bucket": "B",
        "category": "stale",
    }


def test_bail_report_is_bucket_a_normalization(bail_mod: ModuleType) -> None:
    # 1. Custom category without agent-bail: prefix in RCA stub matches label
    issue_custom = {"_rca": {"bucket": "A", "category": "custom-rule"}}
    assert bail_mod.is_bucket_a(issue_custom, "agent-bail: custom-rule") is True

    # 2. Explicit bucket B override on default bucket A category
    issue_override = {"_rca": {"bucket": "B", "category": "stale"}}
    assert bail_mod.is_bucket_a(issue_override, "agent-bail: stale") is False

    # 3. Fallback when no RCA stub exists
    issue_none = {"_rca": None}
    assert bail_mod.is_bucket_a(issue_none, "agent-bail: stale") is True
    assert bail_mod.is_bucket_a(issue_none, "agent-bail: unlisted") is False


@pytest.mark.parametrize(
    "category",
    ["stale", "Stale", " stale ", "agent-bail: stale", "agent-bail:stale", "AGENT-BAIL:  Stale"],
)
def test_bail_report_near_miss_category_forms_match_without_warning(
    bail_mod: ModuleType, capsys: pytest.CaptureFixture[str], category: str
) -> None:
    issue = {
        "number": 7,
        "_bail_labels": ["agent-bail: stale"],
        "_rca": {"bucket": "B", "category": category},
    }
    assert bail_mod.is_bucket_a(issue, "agent-bail: stale") is False
    assert bail_mod.warn_unmatched_stub(issue) is False
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize(
    "category",
    ["stale-issue", "agent-bail stale", "bail: stale", "", "spec-gap"],
)
def test_bail_report_warns_when_stub_category_matches_no_label(
    bail_mod: ModuleType, capsys: pytest.CaptureFixture[str], category: str
) -> None:
    issue = {
        "number": 7,
        "_bail_labels": ["agent-bail: stale"],
        "_rca": {"bucket": "B", "category": category},
    }
    # The recorded bucket B is ignored and the legacy default (A) applies.
    assert bail_mod.is_bucket_a(issue, "agent-bail: stale") is True
    assert bail_mod.warn_unmatched_stub(issue) is True
    err = capsys.readouterr().err
    assert "issue #7" in err
    assert "bucket B" in err
    assert "agent-bail: stale" in err


@pytest.mark.parametrize("rca", [None, {}, {"bucket": "", "category": "x"}, {"bucket": "C", "category": "x"}])
def test_bail_report_no_warning_without_usable_bucket(
    bail_mod: ModuleType, capsys: pytest.CaptureFixture[str], rca: dict[str, str] | None
) -> None:
    issue = {"number": 7, "_bail_labels": ["agent-bail: stale"], "_rca": rca}
    assert bail_mod.warn_unmatched_stub(issue) is False
    assert capsys.readouterr().err == ""


def test_bail_report_main_warns_on_unmatched_stub(
    bail_mod: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def fake_run_gh(args: list[str]) -> Any:
        if args[:2] == ["issue", "list"]:
            return [{
                "number": 7, "title": "t", "state": "OPEN", "url": "u",
                "updatedAt": "2026-01-01T00:00:00Z",
                "labels": [{"name": "agent-bail: stale"}],
            }]
        return {"comments": [{"body": "<!-- agent-loop-rca\ncategory: stale-issue\nbucket: B\n-->"}]}

    monkeypatch.setattr(bail_mod, "run_gh", fake_run_gh)
    monkeypatch.setattr(bail_mod.sys, "argv", ["bail-report.py"])
    assert bail_mod.main() == 0
    captured = capsys.readouterr()
    assert "issue #7" in captured.err
    assert "BUCKET A" in captured.out


def test_candidates_backfill_gaps_requires_grill_interview_labels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = _load_candidates(tmp_path, monkeypatch)
    # Issue with unrelated needs: triage label still lacks interview label
    issue_unrelated = {
        "labels": [{"name": "agent-bail: spec-gap"}, {"name": "needs: triage"}]
    }
    assert "needs" in mod.backfill_gaps(issue_unrelated)

    # Issue with needs: grill satisfies the interview requirement
    issue_grill = {
        "labels": [{"name": "agent-bail: spec-gap"}, {"name": "needs: grill"}]
    }
    assert "needs" not in mod.backfill_gaps(issue_grill)


# --- rubric settings shared by the scripts ---------------------------------

RUBRIC = REPO_ROOT / ".claude/skills/backlog-refinement/scripts/rubric.py"
PRECHECK = REPO_ROOT / ".claude/skills/backlog-refinement/scripts/precheck.py"
APPLY_PLAN = REPO_ROOT / "prompts/skills/backlog-refinement/scripts/apply-plan.py"

FULL_RUBRIC = (
    "## Settings\n\n"
    "- **Integration branch:** `staging`\n"
    "- **Rewrite mode:** `suggest` <!-- edit | suggest -->\n\n"
    f"<!-- priority-labels: {PRIORITIES} -->\n\n"
    "<!-- auto-managed-labels: -->\n\n"
    "<!-- priority-title-prefixes: [P0], [P1], [P2], [P3] -->\n\n"
    "<!-- stale-action: close -->\n"
)


@pytest.fixture(autouse=True)
def _isolated_user_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point the default per-user settings location at an absent test file."""
    monkeypatch.delenv("ACTIVELOOM_BACKLOG_REFINEMENT_CONFIG", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "user-config"))
    return tmp_path / "user-config" / "activeloom" / "backlog-refinement.json"


def _load_rubric_config(tmp_path: Path, text: str) -> Any:
    path = tmp_path / ".backlog/refinement.local.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    mod = _load_script(f"rubric_{tmp_path.name}", RUBRIC)
    return mod, mod.load_config(str(tmp_path))


def test_rubric_reads_every_setting(tmp_path: Path) -> None:
    mod, config = _load_rubric_config(tmp_path, FULL_RUBRIC)
    assert config.integration_branch == "staging"
    assert config.rewrite_mode == "suggest"
    assert config.stale_action == "close"
    assert config.title_prefixes == ("[P0]", "[P1]", "[P2]", "[P3]")
    assert mod.title_priority("[P1][Ops] Rotate keys", config) == "priority: high"
    assert mod.title_priority("Rotate keys [P1]", config) is None


def test_rubric_defaults(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _, config = _load_rubric_config(
        tmp_path,
        "- **Integration branch:** `TODO(backlog): the branch loop PRs target`\n"
        f"<!-- priority-labels: {PRIORITIES} -->\n",
    )
    assert config.integration_branch is None
    assert config.stale_action == "close"
    assert config.rewrite_mode == "edit"
    assert "no Rewrite mode setting" in capsys.readouterr().err
    assert config.title_prefixes == ()


def test_rubric_ignores_prefixes_that_do_not_match_the_labels(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _, config = _load_rubric_config(
        tmp_path,
        f"<!-- priority-labels: {PRIORITIES} -->\n<!-- priority-title-prefixes: [P0], [P1] -->\n",
    )
    assert config.title_prefixes == ()
    assert "one prefix per label" in capsys.readouterr().err


def test_rubric_reads_an_explicit_recommend(tmp_path: Path) -> None:
    _, config = _load_rubric_config(tmp_path, "<!-- stale-action: recommend -->\n")
    assert config.stale_action == "recommend"


def test_rubric_rejects_an_unknown_stale_action(tmp_path: Path) -> None:
    with pytest.raises(SystemExit):
        _load_rubric_config(tmp_path, "<!-- stale-action: delete -->\n")


def test_candidates_recognises_bracketed_epic_titles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = _load_candidates(tmp_path, monkeypatch)
    assert mod.classify(_issue(title="[Epic] Track A")) == "epic"
    assert mod.classify(_issue(title="Epic: Track B")) == "epic"


def test_candidates_decomposed_epic_owes_no_needs_label(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = _load_candidates(tmp_path, monkeypatch)
    epic = _issue("agent: refined", "agent-bail: epic", "priority: high")
    assert mod.needs_sub_issue_check(epic)
    assert mod.backfill_gaps(epic) == ["needs"]
    assert mod.backfill_gaps(epic, decomposed=True) == []
    # Decomposition excuses only the epic bail, never an open decision.
    decision = _issue("agent-bail: open-decision", "priority: high")
    assert not mod.needs_sub_issue_check(decision)
    assert mod.backfill_gaps(decision, decomposed=True) == ["needs"]


def test_candidates_suggests_priority_from_a_title_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = _load_candidates(tmp_path, monkeypatch, rubric=FULL_RUBRIC)
    assert mod.suggested_priority(_issue(title="[P0][Security] Enable scanning")) == "priority: critical"
    # An existing label stands; the prefix suggests nothing.
    assert mod.suggested_priority(_issue("priority: low", title="[P0] Thing")) is None


def test_candidates_ranks_grill_queue_by_priority(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = _load_candidates(tmp_path, monkeypatch)
    assert mod.priority_rank(_issue("priority: critical")) == 0
    assert mod.priority_rank(_issue("priority: low")) == 3
    assert mod.priority_rank(_issue()) == 4


# --- precheck ----------------------------------------------------------------


@pytest.fixture(scope="module")
def precheck_mod() -> ModuleType:
    return _load_script("precheck_tests", PRECHECK)


def test_precheck_extracts_same_repo_refs_only(precheck_mod: ModuleType) -> None:
    text = "See #12, #7 and #12 again; not owner/repo#99, not #5abc, and not itself #40."
    assert precheck_mod.extract_refs(text, 40) == [7, 12]


def test_precheck_extracts_blockers_from_blocked_by_lines(precheck_mod: ModuleType) -> None:
    text = "Related: #3\n- Blocked by #12 and #14\nBlocks #20"
    assert precheck_mod.extract_blockers(text, 1) == [12, 14]


def test_precheck_extracts_path_anchors(precheck_mod: ModuleType) -> None:
    text = (
        "`apps/api/src/a.ts:10` then `apps/api/src/a.ts:40-52`, "
        "`README.md`, `pnpm test`, and `docs/x.md`"
    )
    assert precheck_mod.extract_anchors(text) == [
        {"path": "apps/api/src/a.ts", "line": 52},
        {"path": "docs/x.md", "line": None},
    ]


def test_precheck_finds_merged_prs_that_never_closed_the_issue(precheck_mod: ModuleType) -> None:
    prs = [
        {"number": 1, "title": "fix: thing (#123)", "body": "", "closingIssuesReferences": []},
        {"number": 2, "title": "fix", "body": "Closes #123", "closingIssuesReferences": [{"number": 123}]},
        {"number": 3, "title": "fix #1234", "body": None, "closingIssuesReferences": []},
    ]
    assert [p["number"] for p in precheck_mod.unclosed_pr_mentions(prs, 123)] == [1]


def test_precheck_resolves_package_relative_paths(precheck_mod: ModuleType) -> None:
    tree = ["apps/api/src/auth/guard.ts", "apps/web/src/auth/guard.ts", "apps/api/src/main.ts", "README.md"]
    assert precheck_mod.resolve_path("README.md", tree) == ["README.md"]
    assert precheck_mod.resolve_path("./README.md", tree) == ["README.md"]
    assert precheck_mod.resolve_path("src/main.ts", tree) == ["apps/api/src/main.ts"]
    assert precheck_mod.resolve_path("./src/main.ts", tree) == ["apps/api/src/main.ts"]
    assert precheck_mod.resolve_path("auth/guard.ts", tree) == [
        "apps/api/src/auth/guard.ts", "apps/web/src/auth/guard.ts",
    ]
    assert precheck_mod.resolve_path("gone/file.ts", tree) == []


def test_precheck_keeps_resolved_references_past_a_not_found(
    precheck_mod: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    # gh exits 1 on a partial NOT_FOUND but still prints the resolved nodes.
    out = json.dumps({
        "data": {"repository": {"n5": {"__typename": "Issue", "state": "CLOSED", "title": "t"}, "n333333": None}},
        "errors": [{"type": "NOT_FOUND"}],
    })
    monkeypatch.setattr(
        precheck_mod.subprocess, "run",
        lambda *a, **k: subprocess.CompletedProcess(a[0], 1, stdout=out, stderr="gh: not found"),
    )
    assert precheck_mod.reference_states("o", "r", [5, 333333]) == {
        "5": {"type": "Issue", "state": "CLOSED", "title": "t"},
    }

    monkeypatch.setattr(
        precheck_mod.subprocess, "run",
        lambda *a, **k: subprocess.CompletedProcess(a[0], 1, stdout="", stderr="HTTP 401"),
    )
    with pytest.raises(SystemExit):
        precheck_mod.reference_states("o", "r", [5])


def _facts(**overrides: Any) -> dict[str, Any]:
    facts: dict[str, Any] = {
        "sub_issues": {"total": 0, "open": [], "closed": []},
        "unclosed_pr_mentions": [],
        "blockers": [],
        "references": {},
        "anchors": [],
        "assignees": [],
        "title_priority": None,
    }
    facts.update(overrides)
    return facts


def test_precheck_hints_name_the_stale_shapes(precheck_mod: ModuleType) -> None:
    assert precheck_mod.hints_for(_facts()) == []
    hints = precheck_mod.hints_for(_facts(
        sub_issues={"total": 2, "open": [], "closed": [5, 6]},
        unclosed_pr_mentions=[{"number": 9, "title": "t", "merged_at": None}],
        blockers=[5],
        references={"5": {"type": "Issue", "state": "CLOSED", "title": "x"}},
        anchors=[
            {"path": "a/b.py", "line": None, "exists": False, "line_count": None},
            {"path": "a/c.py", "line": 90, "exists": True, "line_count": 40},
        ],
        assignees=["someone"],
        title_priority="priority: high",
    ))
    text = "\n".join(hints)
    for expected in ("All 2 sub-issues are closed", "#9", "blocker is closed", "`a/b.py` does not exist",
                     "`a/c.py:90` is past", "@someone", "priority: high"):
        assert expected in text


# --- apply-plan --------------------------------------------------------------


@pytest.fixture(scope="module")
def apply_mod() -> ModuleType:
    return _load_script("apply_plan_tests", APPLY_PLAN)


REPO_LABELS = {
    "dev: agent", "agent: refined", "agent-bail: stale", "agent-bail: epic",
    "agent-bail: open-decision", "agent-bail: spec-gap", "agent-bail: sensitive-domain", "needs: grill",
    "needs: product-grill", "status: blocked", "release: ship", *PRIORITIES.split(", "),
}
PRIORITY_TUPLE = tuple(PRIORITIES.split(", "))


def _entry(**overrides: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "number": 7,
        "verdict": "exclude",
        "add_labels": ["agent-bail: open-decision", "needs: grill", "priority: medium"],
        "remove_labels": [],
        "comment": "Backlog refinement: excluded.",
        "body": None,
        "close_reason": None,
    }
    entry.update(overrides)
    return entry


def test_apply_plan_accepts_a_well_formed_plan(apply_mod: ModuleType) -> None:
    plan = {"issues": [
        _entry(),
        _entry(number=8, verdict="ready", add_labels=["dev: agent", "priority: low"], body="## Goal\n"),
        _entry(number=9, verdict="stale", add_labels=["agent-bail: stale"], close_reason="completed"),
        _entry(number=11, verdict="stale", add_labels=["agent-bail: stale"], close_reason="completed",
               evidence=["abc1234"], validated=True),
        _entry(number=10, verdict="refined-only", add_labels=["priority: high"]),
    ]}
    assert apply_mod.validate(plan, REPO_LABELS, PRIORITY_TUPLE) == []


@pytest.mark.parametrize(
    ("entry", "message"),
    [
        (_entry(remove_labels=["none (no label present)"]), "does not exist"),
        (_entry(add_labels=None), "must be lists of label names"),
        (_entry(remove_labels=None), "must be lists of label names"),
        (_entry(verdict="ready", add_labels=["dev: agent"]), "needs the rewritten body"),
        (_entry(add_labels=["agent-bail: epic", "agent-bail: open-decision"]), "exactly one agent-bail"),
        (_entry(verdict="stale", add_labels=["agent-bail: stale"]), "close_reason"),
        (_entry(verdict="stale", add_labels=["agent-bail: stale"], close_reason="completed", validated=True), "non-empty evidence"),
        (_entry(verdict="stale", add_labels=["agent-bail: stale"], close_reason="completed", evidence=[" "], validated=True), "non-empty evidence"),
        (_entry(evidence=["abc1234"], validated=True), "only for a stale verdict"),
        (_entry(validated="yes"), "true or false"),
        (_entry(verdict="refined-only", add_labels=["needs: grill"]), "only accompanies"),
        (_entry(body="text"), "only for a ready verdict"),
        (_entry(comment="  "), "comment is required"),
        (_entry(add_labels=["agent-bail: epic", "priority: low", "priority: high"]), "more than one priority"),
        (_entry(add_labels=["agent-bail: epic", "dev: agent"]), "only a ready verdict"),
        (_entry(add_labels=["agent-bail: epic", "release: ship"]), "not one refinement sets"),
        (_entry(remove_labels=["release: ship"]), "not one refinement sets"),
        (_entry(verdict="ready", add_labels=["dev: agent", "status: blocked"], body="b"), "ready cannot carry"),
    ],
)
def test_apply_plan_refuses_unsafe_entries(apply_mod: ModuleType, entry: dict[str, Any], message: str) -> None:
    errors = apply_mod.validate({"issues": [entry]}, REPO_LABELS, PRIORITY_TUPLE)
    assert any(message in e for e in errors), errors


def test_apply_plan_refuses_a_repo_without_the_refined_label(apply_mod: ModuleType) -> None:
    errors = apply_mod.validate({"issues": [_entry()]}, REPO_LABELS - {"agent: refined"}, PRIORITY_TUPLE)
    assert any("'agent: refined' does not exist" in e for e in errors), errors


def test_apply_plan_refuses_duplicate_issues(apply_mod: ModuleType) -> None:
    errors = apply_mod.validate({"issues": [_entry(), _entry()]}, REPO_LABELS, PRIORITY_TUPLE)
    assert any("more than once" in e for e in errors)


def test_apply_plan_label_hygiene(apply_mod: ModuleType) -> None:
    ready = _entry(verdict="ready", add_labels=["dev: agent"], body="b")
    add, remove = apply_mod.label_changes(ready, {"agent-bail: spec-gap", "needs: grill", "status: blocked", "x"})
    assert add == ["dev: agent", "agent: refined"]
    assert remove == ["agent-bail: spec-gap", "needs: grill", "status: blocked"]

    # A new bail replaces the earlier one, and the ready label goes.
    add, remove = apply_mod.label_changes(_entry(), {"dev: agent", "agent-bail: epic", "agent: refined"})
    assert "agent: refined" not in add
    assert remove == ["agent-bail: epic", "dev: agent"]

    stale = _entry(verdict="stale", add_labels=["agent-bail: stale"], close_reason="completed")
    assert apply_mod.label_changes(stale, {"status: blocked"})[1] == ["status: blocked"]

    # A new bail without a needs: label drops the earlier assessment's needs:.
    remove = apply_mod.label_changes(stale, {"agent-bail: spec-gap", "needs: grill"})[1]
    assert remove == ["agent-bail: spec-gap", "needs: grill"]


@pytest.mark.parametrize('verdict', ['ready', 'exclude', 'dont-build'])
def test_apply_plan_hygiene_never_sweeps_the_hold_label(apply_mod: ModuleType, verdict: str) -> None:
    entry = {'ready': _entry(verdict='ready', add_labels=['dev: agent'], body='Spec.'),
             'exclude': _entry(add_labels=['agent-bail: sensitive-domain']),
             'dont-build': _entry(verdict='dont-build', add_labels=[], close_reason='not planned')}[verdict]
    current = {'agent: refined', 'agent-bail: sensitive-domain', 'agent-bail: grill-review', 'needs: grill'}
    _, remove = apply_mod.label_changes(entry, current)
    assert 'agent-bail: grill-review' not in remove
    assert 'needs: grill' in remove
    assert ('agent-bail: sensitive-domain' in remove) == (verdict != 'exclude')
    custom = (current - {'agent-bail: grill-review'}) | {'agent-bail: owner-check'}
    _, remove = apply_mod.label_changes(entry, custom, (), 'agent-bail: owner-check')
    assert 'agent-bail: owner-check' not in remove


def test_apply_plan_reads_the_configured_hold_label(
    apply_mod: ModuleType, tmp_path: Path
) -> None:
    assert apply_mod.load_hold_label(str(tmp_path)) == 'agent-bail: grill-review'
    (tmp_path / '.activeloom-herd.json').write_text(json.dumps({'schema_version': 1, 'grill': {'hold_label': 'agent-bail: owner-check'}}))
    assert apply_mod.load_hold_label(str(tmp_path)) == 'agent-bail: owner-check'
    (tmp_path / '.activeloom-herd.json').write_text(json.dumps({'schema_version': 1}))
    assert apply_mod.load_hold_label(str(tmp_path)) == 'agent-bail: grill-review'
    for broken in ('{', json.dumps({'grill': {'hold_label': ''}}), json.dumps({'grill': []})):
        (tmp_path / '.activeloom-herd.json').write_text(broken)
        with pytest.raises(SystemExit):
            apply_mod.load_hold_label(str(tmp_path))


@pytest.mark.parametrize('hold', ['needs: owner-review', 'status: blocked', 'dev: agent'])
def test_exclusion_keeps_configured_hold_during_hygiene(apply_mod: ModuleType, hold: str) -> None:
    entry = _entry(add_labels=['agent-bail: spec-gap', 'needs: grill'])
    _, remove = apply_mod.label_changes(entry, {hold, 'needs: other'}, (), hold)
    assert remove == ['needs: other']


HELD = ('agent: refined', 'agent-bail: sensitive-domain', 'agent-bail: grill-review')


def test_held_issue_with_restated_exclusion_validates_applies_and_keeps_the_hold(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    entry = _handback_entry('permanent')
    current = {7: set(HELD)}
    assert apply_mod.validate({'issues': [entry]}, REPO_LABELS, PRIORITY_TUPLE, current=current) == []
    fake, _ = _run_main(apply_mod, monkeypatch, tmp_path, {'issues': [entry]},
                        '--apply', '--confirm-summary', '--confirm-handback')
    fake.issue['labels'] = [{'name': n} for n in HELD]
    fake.issue['comments'] = [{'body': entry['decision_comment'], 'createdAt': '2026-01-02T00:00:00Z'}]
    assert apply_mod.main() == 0
    assert 'agent-bail: grill-review' not in json.dumps(fake.writes())
    out = capsys.readouterr().out
    assert '-agent-bail: grill-review' not in out and '-agent-bail' not in out


def test_preview_prints_the_computed_hygiene_removals(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ready = _entry(verdict='ready', add_labels=['dev: agent'], body='## Goal\nSpec.')
    fake, _ = _run_main(apply_mod, monkeypatch, tmp_path, {'issues': [ready]})
    fake.issue['labels'] = [{'name': n} for n in ('agent-bail: spec-gap', 'needs: grill', 'agent-bail: grill-review')]
    assert apply_mod.main() == 0
    line = next(x for x in capsys.readouterr().out.splitlines() if x.startswith('#7'))
    for label in ('+dev: agent', '+agent: refined', '-agent-bail: spec-gap', '-needs: grill'):
        assert label in line
    assert 'grill-review' not in line
    assert fake.writes() == []


def test_closed_preview_shows_no_mutations(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ready = _entry(verdict='ready', add_labels=['dev: agent'], body='Spec.')
    fake, _ = _run_main(apply_mod, monkeypatch, tmp_path, {'issues': [ready]}, '--apply')
    fake.issue.update(state='CLOSED', labels=[{'name': 'agent-bail: spec-gap'}])
    assert apply_mod.main() == 0
    out = capsys.readouterr().out
    row = next(line for line in out.splitlines() if line.startswith('#7 '))
    assert row.endswith('closed now; (no label change)')
    assert 'skipped: already closed' in out
    assert fake.writes() == []


def test_omitted_exclusion_names_the_label_the_issue_carries(apply_mod: ModuleType) -> None:
    entry = _entry(add_labels=[], decision_comment=_decision())
    errors = apply_mod.validate({'issues': [entry]}, REPO_LABELS, PRIORITY_TUPLE, current={7: set(HELD)})
    assert errors == ["#7: exclude restates no agent-bail: label, but the issue carries "
                      "'agent-bail: sensitive-domain'; restate the exclusion it keeps in add_labels "
                      "(the hold 'agent-bail: grill-review' stays on and is left out)"]
    unheld = apply_mod.validate({'issues': [entry]}, REPO_LABELS, PRIORITY_TUPLE,
                                current={7: {'agent-bail: sensitive-domain'}})
    assert unheld == ["#7: exclude restates no agent-bail: label, but the issue carries "
                      "'agent-bail: sensitive-domain'; restate the exclusion it keeps in add_labels"]
    # With nothing carried, the generic refusals stand.
    generic = apply_mod.validate({'issues': [entry]}, REPO_LABELS, PRIORITY_TUPLE, current={7: {'agent-bail: grill-review'}})
    assert any('exclude takes exactly one' in e for e in generic)


def test_apply_plan_never_stacks_a_second_priority(apply_mod: ModuleType) -> None:
    add, _ = apply_mod.label_changes(_entry(), {"priority: low"}, PRIORITY_TUPLE)
    assert "priority: medium" not in add
    add, remove = apply_mod.label_changes(_entry(), {"priority: low"}, PRIORITY_TUPLE, "priority: low")
    assert "priority: medium" not in add and "priority: low" not in remove
    # Replacing the existing priority on purpose still works.
    add, remove = apply_mod.label_changes(
        _entry(remove_labels=["priority: low"]), {"priority: low"}, PRIORITY_TUPLE
    )
    assert "priority: medium" in add and "priority: low" in remove


class FakeGh:
    """Records gh calls and answers `issue view` from a fixed issue."""

    def __init__(self, state: str = "OPEN", labels: tuple[str, ...] = (), comments: tuple[str, ...] = ()) -> None:
        self.calls: list[list[str]] = []
        self.issue: dict[str, Any] = {
            "state": state,
            "labels": [{"name": n} for n in labels],
            "comments": [{"body": c, "createdAt": "2026-01-02T00:00:00Z"} for c in comments],
            "assignees": [],
        }

    def __call__(self, args: list[str], *, stdin: str | None = None) -> str:
        self.calls.append(args)
        return json.dumps(self.issue) if args[:2] == ["issue", "view"] else ""

    def verbs(self) -> list[str]:
        return [" ".join(c[:2]) for c in self.calls]

    def writes(self) -> list[list[str]]:
        """Every call but the read-only `issue view` the preview makes."""
        return [c for c in self.calls if c[:2] != ["issue", "view"]]


def _config(apply_mod: ModuleType, **overrides: Any) -> Any:
    return apply_mod.RubricConfig(None, (), PRIORITY_TUPLE)._replace(**overrides)


def test_apply_plan_closes_only_validated_stale_entries_by_default(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    stale = _entry(verdict="stale", add_labels=["agent-bail: stale"], close_reason="not planned")
    validated = {**stale, "evidence": ["abc1234 (#12)"], "validated": True}

    fake = FakeGh()
    monkeypatch.setattr(apply_mod, "gh", fake)
    assert "not validated" in apply_mod.apply_entry(stale, _config(apply_mod))
    assert "issue close" not in fake.verbs()

    fake = FakeGh()
    monkeypatch.setattr(apply_mod, "gh", fake)
    assert "closed as not planned" in apply_mod.apply_entry(validated, _config(apply_mod))
    assert fake.verbs()[-1] == "issue close"
    assert fake.calls[-1][-1] == "not planned"


def test_apply_plan_recommend_setting_never_auto_closes(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    validated = _entry(verdict="stale", add_labels=["agent-bail: stale"], close_reason="completed",
                       evidence=["abc1234"], validated=True)
    fake = FakeGh()
    monkeypatch.setattr(apply_mod, "gh", fake)
    note = apply_mod.apply_entry(validated, _config(apply_mod, stale_action="recommend"))
    assert "stale-action: recommend" in note
    assert "issue close" not in fake.verbs()


def test_apply_plan_suggest_mode_posts_the_body_as_a_comment(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeGh()
    monkeypatch.setattr(apply_mod, "gh", fake)
    ready = _entry(verdict="ready", add_labels=["dev: agent"], body="## Goal\n")
    apply_mod.apply_entry(ready, _config(apply_mod, rewrite_mode="suggest"))
    assert not any("--body-file" in c and c[1] == "edit" for c in fake.calls)
    assert fake.verbs().count("issue comment") == 2


def test_apply_plan_edit_mode_replaces_the_body(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeGh()
    written: list[str] = []

    def gh(args: list[str], *, stdin: str | None = None) -> str:
        if args[:2] == ["issue", "edit"] and "--body-file" in args:
            written.append(Path(args[args.index("--body-file") + 1]).read_text(encoding="utf-8"))
        return fake(args, stdin=stdin)

    monkeypatch.setattr(apply_mod, "gh", gh)
    ready = _entry(verdict="ready", add_labels=["dev: agent"], body="## Goal\n\nShip it.\n\n")
    assert "body rewritten" in apply_mod.apply_entry(ready, _config(apply_mod))
    assert written == ["## Goal\n\nShip it.\n"]
    assert fake.verbs().count("issue comment") == 1


def test_apply_plan_skips_posted_comments_and_closed_issues(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeGh(comments=("Backlog refinement: excluded.",))
    monkeypatch.setattr(apply_mod, "gh", fake)
    apply_mod.apply_entry(_entry(), _config(apply_mod))
    assert "issue comment" not in fake.verbs()

    fake = FakeGh(state="CLOSED")
    monkeypatch.setattr(apply_mod, "gh", fake)
    assert apply_mod.apply_entry(_entry(), _config(apply_mod)).startswith("skipped")
    assert fake.verbs() == ["issue view"]


def test_apply_plan_records_progress(apply_mod: ModuleType, tmp_path: Path) -> None:
    path = str(tmp_path / "plan.json.applied.json")
    assert apply_mod.load_progress(path) == set()
    apply_mod.save_progress(path, {3, 1})
    assert apply_mod.load_progress(path) == {1, 3}


def _run_main(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    plan: dict[str, Any], *flags: str,
) -> tuple[FakeGh, str]:
    fake = FakeGh()
    labels = json.dumps([{"name": n} for n in REPO_LABELS])

    def gh(args: list[str], *, stdin: str | None = None) -> str:
        return labels if args[:2] == ["label", "list"] else fake(args, stdin=stdin)

    path = tmp_path / "plan.json"
    path.write_text(json.dumps(plan), encoding="utf-8")
    monkeypatch.setattr(apply_mod, "gh", gh)
    monkeypatch.setattr(apply_mod, "repo_root", lambda: str(tmp_path))
    monkeypatch.setattr(apply_mod, "load_config", lambda root: _config(apply_mod))
    monkeypatch.setattr("sys.argv", ["apply-plan.py", str(path), *flags])
    return fake, str(path)


def test_apply_plan_main_mutates_only_a_valid_plan_with_apply(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake, _ = _run_main(apply_mod, monkeypatch, tmp_path, {"issues": [_entry(add_labels=None)]}, "--apply")
    with pytest.raises(SystemExit):
        apply_mod.main()
    assert fake.writes() == []

    plan = {"issues": [_entry(), _entry(number=8)]}
    fake, _ = _run_main(apply_mod, monkeypatch, tmp_path, plan)
    assert apply_mod.main() == 0
    assert fake.writes() == []

    fake, path = _run_main(apply_mod, monkeypatch, tmp_path, plan, "--apply")
    apply_mod.save_progress(path + ".applied.json", {7})
    assert apply_mod.main() == 0
    assert {c[2] for c in fake.calls} == {"8"}
    assert apply_mod.load_progress(path + ".applied.json") == {7, 8}


# --- interview handback -------------------------------------------------------


def _decision(outcome: str = "settled", next_step: str = "refine", kind: str = "grill") -> str:
    return f"Confirmed decisions and their evidence.\n<!-- grill-decision kind: {kind}; outcome: {outcome}; next: {next_step} -->"


@pytest.mark.parametrize("text,kind,question", [
    ("Question for /grill: Which source?", "grill", "Which source?"),
    ("Question for /product-grill: Who needs this?", "product-grill", "Who needs this?"),
    ("**Question for the grill:** Which source?", "grill", "Which source?"),
    ("## Question for /product-grill\n\nWho needs this?", "product-grill", "Who needs this?"),
    ("Backlog refinement: excluded.\nWhich source?", "grill", "Which source?"),
])
def test_handback_question_shapes(text: str, kind: str, question: str) -> None:
    mod = _load_script("handback_rubric", RUBRIC)
    assert mod.parse_question(text, legacy_tail=True) == {"kind": kind, "question": question}


def test_handback_missing_question_and_quoted_examples() -> None:
    mod = _load_script("handback_rubric", RUBRIC)
    assert mod.parse_question("No interview question recorded.") is None
    assert mod.parse_question("> Question for /grill: Quoted?\n```\nQuestion for /grill: Example?\n```") is None
    assert mod.parse_decision(_decision()) == {"kind": "grill", "outcome": "settled", "next": "refine"}
    for invalid in ("```\n" + _decision() + "\n```", _decision() + "\ntrailing", _decision().replace("settled", "ready"),
                    _decision() + "\n" + _decision(), "> " + _decision().replace("\n", "\n> ")):
        assert mod.parse_decision(invalid) is None


@pytest.mark.parametrize("date,newer", [
    ("2026-01-02T12:00:01Z", True),
    ("2026-01-02T12:00:00Z", False),
    ("2026-01-01T12:00:00Z", False),
    ("2026-01-02T08:00:01-04:00", True),
    ("invalid", False),
    (None, False),
])
def test_handback_decision_ordering(date: str | None, newer: bool) -> None:
    mod = _load_script("handback_rubric", RUBRIC)
    comments = [
        {"body": _decision(), "createdAt": date},
        {"body": "Backlog refinement: excluded.\nQuestion for /grill: Which source?", "createdAt": "2026-01-02T12:00:00Z"},
    ]
    result = mod.grill_context("", comments)
    assert result['newer_decision'] is newer
    assert result['question']['question'] == "Which source?"
    assert result['decision']['outcome'] == 'settled'


def test_handback_new_refinement_supersedes_decision() -> None:
    mod = _load_script("handback_rubric", RUBRIC)
    result = mod.grill_context("## Question for the grill\nBody question?", [
        {"body": _decision(), "createdAt": "2026-01-02T12:00:00Z"},
        {"body": "Backlog refinement: a different blocker remains.", "createdAt": "2026-01-03T12:00:00Z"},
    ])
    assert not result['newer_decision']
    assert result['question']['question'] == 'Body question?'


def test_handback_uses_decision_from_the_active_interview() -> None:
    mod = _load_script("handback_rubric_kind", RUBRIC)
    comments = [
        {"body": "Backlog refinement: excluded.\nQuestion for /grill: Which API?", "createdAt": "2026-01-01T00:00:00Z"},
        {"body": _decision(kind="grill"), "createdAt": "2026-01-02T00:00:00Z"},
        {"body": _decision(kind="product-grill"), "createdAt": "2026-01-03T00:00:00Z"},
    ]
    result = mod.grill_context("", comments, "grill")
    assert result['newer_decision']
    assert result['decision']['kind'] == 'grill'


@pytest.mark.parametrize('setting', ['ask', 'auto'])
def test_handback_local_setting(tmp_path: Path, setting: str) -> None:
    _, config = _load_rubric_config(tmp_path, FULL_RUBRIC + f'\n<!-- grill-handback: {setting} -->\n')
    assert config.grill_handback == setting
    _, default = _load_rubric_config(tmp_path, FULL_RUBRIC)
    assert default.grill_handback == 'ask'


@pytest.mark.parametrize('value', ['yes', 'ask, auto', ''])
def test_handback_invalid_setting_refused(tmp_path: Path, value: str) -> None:
    with pytest.raises(SystemExit):
        _load_rubric_config(tmp_path, FULL_RUBRIC + f'\n<!-- grill-handback: {value} -->\n')


def _write_user_settings(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")


@pytest.mark.parametrize('repo, user, expected', [
    ('ask', 'auto', 'auto'),
    ('auto', 'ask', 'ask'),
    (None, 'auto', 'auto'),
    ('auto', None, 'auto'),
])
def test_handback_user_setting_overrides_repo_marker(
    tmp_path: Path, _isolated_user_settings: Path, capsys: pytest.CaptureFixture[str],
    repo: str | None, user: str | None, expected: str,
) -> None:
    if user is not None:
        _write_user_settings(_isolated_user_settings, {'schema_version': 1, 'grill_handback': user})
    marker = f'\n<!-- grill-handback: {repo} -->\n' if repo else ''
    _, config = _load_rubric_config(tmp_path, FULL_RUBRIC + marker)
    assert config.grill_handback == expected
    err = capsys.readouterr().err
    assert (str(_isolated_user_settings) in err) == (user is not None)


def test_handback_user_setting_without_mode_keeps_repo_marker(tmp_path: Path, _isolated_user_settings: Path) -> None:
    _write_user_settings(_isolated_user_settings, {'schema_version': 1})
    _, config = _load_rubric_config(tmp_path, FULL_RUBRIC + '\n<!-- grill-handback: auto -->\n')
    assert config.grill_handback == 'auto'


def test_handback_user_setting_applies_without_local_rubric(tmp_path: Path, _isolated_user_settings: Path) -> None:
    _write_user_settings(_isolated_user_settings, {'schema_version': 1, 'grill_handback': 'auto'})
    mod = _load_script(f"rubric_{tmp_path.name}", RUBRIC)
    assert mod.load_config(str(tmp_path)).grill_handback == 'auto'


def test_handback_user_setting_default_location(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv('XDG_CONFIG_HOME', str(tmp_path / 'xdg'))
    _write_user_settings(tmp_path / 'xdg/activeloom/backlog-refinement.json', {'schema_version': 1, 'grill_handback': 'auto'})
    _, config = _load_rubric_config(tmp_path, FULL_RUBRIC)
    assert config.grill_handback == 'auto'


@pytest.mark.parametrize('data', [
    {'schema_version': 1, 'grill_handback': 'yes'},
    {'schema_version': 1, 'grill_handback': ''},
    {'schema_version': 1, 'grill_handback': True},
    {'schema_version': 1, 'grill_handback': ['auto']},
    {'schema_version': 2, 'grill_handback': 'auto'},
    {'schema_version': True, 'grill_handback': 'auto'},
    {'grill_handback': 'auto'},
    {'schema_version': 1, 'grill_handback': 'auto', 'grill-handback': 'auto'},
    ['auto'],
    'not json',
])
def test_handback_invalid_user_setting_fails_closed(
    tmp_path: Path, _isolated_user_settings: Path, capsys: pytest.CaptureFixture[str], data: Any,
) -> None:
    _write_user_settings(_isolated_user_settings, data)
    with pytest.raises(SystemExit) as exc:
        _load_rubric_config(tmp_path, FULL_RUBRIC + '\n<!-- grill-handback: auto -->\n')
    assert exc.value.code == 1
    assert str(_isolated_user_settings) in capsys.readouterr().err


def test_handback_user_setting_explicit_path_must_exist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    missing = tmp_path / 'typo' / 'backlog-refinement.json'
    monkeypatch.setenv('ACTIVELOOM_BACKLOG_REFINEMENT_CONFIG', str(missing))
    with pytest.raises(SystemExit) as exc:
        _load_rubric_config(tmp_path, FULL_RUBRIC + '\n<!-- grill-handback: auto -->\n')
    assert exc.value.code == 1
    assert str(missing) in capsys.readouterr().err


def test_handback_user_setting_explicit_path_overrides_default(
    tmp_path: Path, _isolated_user_settings: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_user_settings(_isolated_user_settings, {'schema_version': 1, 'grill_handback': 'auto'})
    explicit = tmp_path / 'explicit.json'
    _write_user_settings(explicit, {'schema_version': 1, 'grill_handback': 'ask'})
    monkeypatch.setenv('ACTIVELOOM_BACKLOG_REFINEMENT_CONFIG', str(explicit))
    _, config = _load_rubric_config(tmp_path, FULL_RUBRIC + '\n<!-- grill-handback: auto -->\n')
    assert config.grill_handback == 'ask'


def test_handback_user_setting_path_must_be_absolute(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv('ACTIVELOOM_BACKLOG_REFINEMENT_CONFIG', 'relative.json')
    with pytest.raises(SystemExit):
        _load_rubric_config(tmp_path, FULL_RUBRIC)


def test_handback_user_setting_does_not_mask_invalid_repo_marker(tmp_path: Path, _isolated_user_settings: Path) -> None:
    _write_user_settings(_isolated_user_settings, {'schema_version': 1, 'grill_handback': 'auto'})
    with pytest.raises(SystemExit):
        _load_rubric_config(tmp_path, FULL_RUBRIC + '\n<!-- grill-handback: yes -->\n')


def test_handback_grill_queue_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    mod = _load_candidates(tmp_path, monkeypatch)
    issue = _issue('needs: grill', 'agent-bail: open-decision', 'priority: high')
    monkeypatch.setattr(mod, 'fetch_open_issues', lambda: [issue])
    monkeypatch.setattr('sys.argv', ['candidates.py', '--grill', '--json'])
    detail = {'body': '', 'comments': [
        {'body': 'Backlog refinement: excluded.\nQuestion for /grill: Which source?', 'createdAt': '2026-01-01T00:00:00Z'},
        {'body': _decision(), 'createdAt': '2026-01-02T00:00:00Z'},
    ]}
    calls = []

    def run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, json.dumps(detail), '')

    monkeypatch.setattr(mod.subprocess, 'run', run)
    assert mod.main() == 0
    row = json.loads(capsys.readouterr().out)['grill_queues']['needs: grill'][0]
    assert row['question']['question'] == 'Which source?'
    assert row['newer_decision'] and row['decision']['next'] == 'refine'
    assert calls == [['gh', 'issue', 'view', '1', '--json', 'body,comments']]


def _handback_entry(outcome: str) -> dict[str, Any]:
    if outcome == 'ready':
        return _entry(verdict='ready', add_labels=['dev: agent'], body='## Goal\nConfirmed goal.\n\n## Acceptance criteria\n- Verified.', decision_comment=_decision())
    if outcome == 'permanent':
        return _entry(add_labels=['agent-bail: sensitive-domain'], decision_comment=_decision())
    if outcome in ('grill', 'product-grill'):
        return _entry(add_labels=['agent-bail: open-decision', f'needs: {outcome}'],
                      decision_comment=_decision(next_step=outcome, kind='product-grill' if outcome == 'grill' else 'grill'),
                      comment=f'Backlog refinement: another question.\nQuestion for /{outcome}: What remains?')
    if outcome == 'provisional':
        return _entry(decision_comment=_decision('provisional', 'grill'), comment='Backlog refinement: blocked on evidence.')
    if outcome == 'dont-build':
        return _entry(verdict='dont-build', add_labels=[], decision_comment=_decision('dont-build', 'none'), close_reason='not planned')
    child = _entry(verdict='ready', add_labels=['dev: agent'], body='## Goal\nBounded child.')
    child.pop('number')
    return _entry(add_labels=['agent-bail: epic'], decision_comment=_decision('split'),
                  children=[{'key': 'bounded-task', 'title': 'A bounded task', 'body': 'Initial child scope', 'assessment': child}])


@pytest.mark.parametrize('outcome', ['ready', 'permanent', 'grill', 'product-grill', 'provisional', 'dont-build', 'split'])
def test_handback_valid_outcomes(apply_mod: ModuleType, outcome: str) -> None:
    assert apply_mod.validate({'issues': [_handback_entry(outcome)]}, REPO_LABELS, PRIORITY_TUPLE) == []


@pytest.mark.parametrize('outcome', ['ready', 'permanent', 'grill', 'product-grill', 'provisional', 'dont-build'])
def test_handback_applies_outcomes(apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch, outcome: str) -> None:
    entry = _handback_entry(outcome)
    old_needs = 'needs: product-grill' if outcome == 'grill' else 'needs: grill'
    fake = FakeGh(labels=('agent-bail: open-decision', old_needs), comments=(entry['decision_comment'],))
    monkeypatch.setattr(apply_mod, 'gh', fake)
    apply_mod.apply_entry(entry, _config(apply_mod), close_confirmed=outcome == 'dont-build')
    edits = [call for call in fake.calls if call[:2] == ['issue', 'edit']]
    add, remove = apply_mod.label_changes(entry, {'agent-bail: open-decision', old_needs})
    for label in add:
        assert any('--add-label' in call and label in call[call.index('--add-label')+1] for call in edits)
    for label in remove:
        assert any('--remove-label' in call and label in call[call.index('--remove-label')+1] for call in edits)
    assert ('issue close' in fake.verbs()) == (outcome == 'dont-build')
    if outcome == 'provisional':
        assert old_needs not in remove
    if outcome == 'permanent':
        assert old_needs in remove


@pytest.mark.parametrize('change', [
    {'decision_comment': 'No marker'},
    {'decision_comment': _decision('provisional'), 'verdict': 'ready', 'add_labels': ['dev: agent'], 'body': 'b'},
    {'decision_comment': _decision(next_step='product-grill')},
    {'decision_comment': _decision('split'), 'children': []},
    {'decision_comment': _decision('dont-build', 'none')},
    {'children': [{'key': '../unsafe', 'title': 'x', 'body': 'x', 'assessment': {}}]},
])
def test_handback_invalid_outcomes_refused(apply_mod: ModuleType, change: dict[str, Any]) -> None:
    assert apply_mod.validate({'issues': [_entry(**change)]}, REPO_LABELS, PRIORITY_TUPLE)


@pytest.mark.parametrize(('outcome', 'next_step'), [
    ('settled', 'none'),
    ('settled', 'refine'),
    ('provisional', 'refine'),
    ('provisional', 'product-grill'),
])
def test_handback_invalid_outcome_routes_refused(
    apply_mod: ModuleType, outcome: str, next_step: str
) -> None:
    entry = _entry(
        decision_comment=_decision(outcome, next_step),
        add_labels=['agent-bail: open-decision', 'needs: grill'],
    )
    assert apply_mod.validate({'issues': [entry]}, REPO_LABELS, PRIORITY_TUPLE)


@pytest.mark.parametrize('entry', [
    _entry(verdict='refined-only', add_labels=[], decision_comment=_decision()),
    _entry(
        verdict='exclude',
        add_labels=['agent-bail: open-decision'],
        decision_comment=_decision(),
    ),
])
def test_handback_settled_refine_cannot_orphan_an_interview(
    apply_mod: ModuleType, entry: dict[str, Any]
) -> None:
    assert apply_mod.validate({'issues': [entry]}, REPO_LABELS, PRIORITY_TUPLE)


def test_handback_requires_record_before_mutation(apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeGh()
    monkeypatch.setattr(apply_mod, 'gh', fake)
    with pytest.raises(SystemExit):
        apply_mod.apply_entry(_handback_entry('ready'), _config(apply_mod))
    assert fake.verbs() == ['issue view']


def test_handback_refuses_a_superseded_decision(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = _handback_entry('ready')
    fake = FakeGh(comments=(entry['decision_comment'],))
    fake.issue['comments'][0]['createdAt'] = '2026-01-01T00:00:00Z'
    fake.issue['comments'].append({
        'body': 'Backlog refinement: a new question.\nQuestion for /grill: Which source?',
        'createdAt': '2026-01-02T00:00:00Z',
    })
    monkeypatch.setattr(apply_mod, 'gh', fake)
    with pytest.raises(SystemExit):
        apply_mod.apply_entry(entry, _config(apply_mod))
    assert fake.verbs() == ['issue view']


def test_handback_accepts_a_comment_equal_to_the_decision(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = _handback_entry('ready')
    entry['comment'] = entry['decision_comment'] + '\n'
    fake = FakeGh(comments=(entry['decision_comment'],))
    monkeypatch.setattr(apply_mod, 'gh', fake)
    apply_mod.check_handback(entry, fake.issue)
    fake.issue['comments'].append({
        'body': 'Backlog refinement: a new question.\nQuestion for /grill: Which source?',
        'createdAt': '2030-01-02T00:00:00Z',
    })
    with pytest.raises(SystemExit):
        apply_mod.check_handback(entry, fake.issue)


def test_handback_freshness_uses_the_exact_interview_decision(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = _handback_entry('ready')
    entry['decision_comment'] = _decision(kind='product-grill')
    fake = FakeGh(comments=())
    fake.issue['comments'] = [
        {'body': entry['decision_comment'], 'createdAt': '2026-01-01T00:00:00Z'},
        {
            'body': 'Backlog refinement: product question.\nQuestion for /product-grill: Who?',
            'createdAt': '2026-01-02T00:00:00Z',
        },
        {
            'body': 'Backlog refinement: technical question.\nQuestion for /grill: How?',
            'createdAt': '2026-01-03T00:00:00Z',
        },
        {'body': _decision(kind='grill'), 'createdAt': '2026-01-04T00:00:00Z'},
    ]
    monkeypatch.setattr(apply_mod, 'gh', fake)
    with pytest.raises(SystemExit):
        apply_mod.apply_entry(entry, _config(apply_mod))
    assert fake.verbs() == ['issue view']


def test_provisional_handback_resets_needs_label_changed_by_an_earlier_pass(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Pass 1 moved the issue to needs: product-grill; a later grill pass returns provisional.
    entry = _handback_entry('provisional')
    current = {7: {'agent-bail: open-decision', 'needs: product-grill'}}
    assert apply_mod.validate({'issues': [entry]}, REPO_LABELS, PRIORITY_TUPLE, current=current) == []
    fake, _ = _run_main(apply_mod, monkeypatch, tmp_path, {'issues': [entry]},
                        '--apply', '--confirm-summary', '--confirm-handback')
    fake.issue['labels'] = [{'name': n} for n in sorted(current[7])]
    fake.issue['comments'] = [{'body': entry['decision_comment'], 'createdAt': '2026-01-02T00:00:00Z'}]
    assert apply_mod.main() == 0
    edit = next(c for c in fake.calls if c[:2] == ['issue', 'edit'])
    assert 'needs: grill' in edit[edit.index('--add-label') + 1]
    assert 'needs: product-grill' in edit[edit.index('--remove-label') + 1]


def test_handback_preserves_assignment(apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    entry = _handback_entry('provisional')
    fake = FakeGh(labels=('needs: product-grill',), comments=(entry['decision_comment'],))
    fake.issue['assignees'] = [{'login': 'owner'}]
    monkeypatch.setattr(apply_mod, 'gh', fake)
    with pytest.raises(SystemExit):
        apply_mod.apply_entry(entry, _config(apply_mod))
    assert fake.verbs() == ['issue view']


def _closed(fake: FakeGh, reason: str) -> FakeGh:
    fake.issue['state'] = 'CLOSED'
    fake.issue['stateReason'] = reason
    return fake


def test_dont_build_on_a_not_planned_close_records_only_the_decision(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = _handback_entry('dont-build')
    fake = _closed(FakeGh(labels=('agent-bail: open-decision', 'needs: grill'),
                          comments=(entry['decision_comment'],)), 'NOT_PLANNED')
    monkeypatch.setattr(apply_mod, 'gh', fake)
    note = apply_mod.apply_entry(entry, _config(apply_mod), close_confirmed=True)
    assert 'already closed as not planned' in note
    assert fake.writes() == [['issue', 'comment', '7', '--body-file', '-']]
    view = fake.calls[0]
    assert 'stateReason' in view[view.index('--json') + 1].split(',')
    fake.calls.clear()
    fake.issue['comments'].append({'body': entry['comment'], 'createdAt': '2026-01-03T00:00:00Z'})
    apply_mod.apply_entry(entry, _config(apply_mod), close_confirmed=True)
    assert fake.writes() == []


@pytest.mark.parametrize('state,verb', [('CLOSED', None), ('OPEN', 'issue close')])
def test_dont_build_rerun_resumes_after_its_comment_was_posted(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, state: str, verb: str | None
) -> None:
    entry = _handback_entry('dont-build')
    fake, _ = _run_main(apply_mod, monkeypatch, tmp_path, {'issues': [entry]},
                        '--apply', '--confirm-summary', '--confirm-handback', '--confirm-close', '7')
    fake.issue.update(state=state, stateReason='NOT_PLANNED' if state == 'CLOSED' else '')
    fake.issue['comments'] = [{'body': entry['decision_comment'], 'createdAt': '2026-01-02T00:00:00Z'},
                              {'body': entry['comment'], 'createdAt': '2026-01-03T00:00:00Z'}]
    assert apply_mod.main() == 0
    assert 'issue comment' not in fake.verbs()
    assert verb is None or fake.verbs()[-1] == verb


def test_handback_still_refuses_a_different_newer_refinement(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = _handback_entry('dont-build')
    fake = _closed(FakeGh(comments=(entry['decision_comment'],)), 'NOT_PLANNED')
    fake.issue['comments'].append({'body': 'Backlog refinement: reassessed.', 'createdAt': '2026-01-03T00:00:00Z'})
    monkeypatch.setattr(apply_mod, 'gh', fake)
    with pytest.raises(SystemExit):
        apply_mod.apply_entry(entry, _config(apply_mod), close_confirmed=True)
    assert fake.writes() == []


@pytest.mark.parametrize('outcome,reason,confirmed', [
    ('dont-build', 'COMPLETED', True),
    ('dont-build', 'NOT_PLANNED', False),
    ('provisional', 'NOT_PLANNED', True),
    ('permanent', 'NOT_PLANNED', True),
    ('split', 'NOT_PLANNED', True),
])
def test_closed_issue_refuses_handbacks_that_disagree_with_the_close(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch, outcome: str, reason: str, confirmed: bool
) -> None:
    entry = _handback_entry(outcome)
    fake = _closed(FakeGh(comments=(entry['decision_comment'],)), reason)
    monkeypatch.setattr(apply_mod, 'gh', fake)
    with pytest.raises(SystemExit):
        apply_mod.apply_entry(entry, _config(apply_mod), close_confirmed=confirmed)
    assert fake.writes() == []


def test_closed_dont_build_still_needs_a_current_decision(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = _handback_entry('dont-build')
    fake = _closed(FakeGh(), 'NOT_PLANNED')
    monkeypatch.setattr(apply_mod, 'gh', fake)
    with pytest.raises(SystemExit):
        apply_mod.apply_entry(entry, _config(apply_mod), close_confirmed=True)
    assert fake.writes() == []


def test_main_applies_an_agreeing_dont_build_to_a_closed_issue(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    entry = _handback_entry('dont-build')
    fake, path = _run_main(apply_mod, monkeypatch, tmp_path, {'issues': [entry]},
                           '--apply', '--confirm-summary', '--confirm-handback', '--confirm-close', '7')
    _closed(fake, 'NOT_PLANNED')
    fake.issue['comments'] = [{'body': entry['decision_comment'], 'createdAt': '2026-01-02T00:00:00Z'}]
    assert apply_mod.main() == 0
    assert [c[:2] for c in fake.writes()] == [['issue', 'comment']]
    assert apply_mod.load_progress(path + '.applied.json') == {7}


def test_provisional_handback_preserves_a_needs_prefixed_hold(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    entry = _handback_entry('provisional')
    fake, _ = _run_main(apply_mod, monkeypatch, tmp_path, {'issues': [entry]},
                        '--apply', '--confirm-summary', '--confirm-handback')
    hold = 'needs: owner-review'
    (tmp_path / '.activeloom-herd.json').write_text(json.dumps({'grill': {'hold_label': hold}}))
    fake.issue['labels'] = [{'name': hold}, {'name': 'needs: grill'}]
    fake.issue['comments'] = [{'body': entry['decision_comment'], 'createdAt': '2026-01-02T00:00:00Z'}]
    assert apply_mod.main() == 0
    assert hold not in json.dumps(fake.writes())


@pytest.mark.parametrize('auto,flags,allowed', [
    ('ask', [], False), ('auto', [], False),
    ('ask', ['--confirm-summary'], False),
    ('auto', ['--confirm-summary'], True),
    ('ask', ['--confirm-summary', '--confirm-handback'], True),
])
def test_handback_confirmation_gates(apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
                                    auto: str, flags: list[str], allowed: bool) -> None:
    entry = _handback_entry('permanent')
    fake, _ = _run_main(apply_mod, monkeypatch, tmp_path, {'issues': [entry]}, '--apply', *flags)
    fake.issue['comments'] = [
        {'body': entry['decision_comment'], 'createdAt': '2026-01-02T00:00:00Z'}
    ]
    monkeypatch.setattr(apply_mod, 'load_config', lambda root: _config(apply_mod, grill_handback=auto))
    if allowed:
        assert apply_mod.main() == 0
        assert 'issue edit' in fake.verbs()
    else:
        with pytest.raises(SystemExit):
            apply_mod.main()
        assert not any(call[1] in ('edit', 'comment', 'close') for call in fake.calls)


@pytest.mark.parametrize('repo, user, flags, allowed', [
    ('ask', 'auto', ['--confirm-summary'], True),
    ('auto', 'ask', ['--confirm-summary'], False),
    ('auto', 'ask', ['--confirm-summary', '--confirm-handback'], True),
    ('ask', 'auto', [], False),
])
def test_handback_apply_honours_resolved_user_setting(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, _isolated_user_settings: Path,
    repo: str, user: str, flags: list[str], allowed: bool,
) -> None:
    rubric_mod = _load_script(f"rubric_apply_{tmp_path.name}", RUBRIC)
    rubric = tmp_path / '.backlog/refinement.local.md'
    rubric.parent.mkdir(parents=True, exist_ok=True)
    rubric.write_text(FULL_RUBRIC + f'\n<!-- grill-handback: {repo} -->\n', encoding='utf-8')
    _write_user_settings(_isolated_user_settings, {'schema_version': 1, 'grill_handback': user})
    entry = _handback_entry('permanent')
    fake, _ = _run_main(apply_mod, monkeypatch, tmp_path, {'issues': [entry]}, '--apply', *flags)
    fake.issue['comments'] = [
        {'body': entry['decision_comment'], 'createdAt': '2026-01-02T00:00:00Z'}
    ]
    real = rubric_mod.load_config
    monkeypatch.setattr(apply_mod, 'load_config', lambda root: real(root)._replace(priority_labels=PRIORITY_TUPLE))
    if allowed:
        assert apply_mod.main() == 0
        assert 'issue edit' in fake.verbs()
    else:
        with pytest.raises(SystemExit):
            apply_mod.main()
        assert not any(call[1] in ('edit', 'comment', 'close') for call in fake.calls)


def test_handback_auto_never_authorizes_close(apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    entry = _handback_entry('dont-build')
    fake, _ = _run_main(apply_mod, monkeypatch, tmp_path, {'issues': [entry]}, '--apply', '--confirm-summary')
    monkeypatch.setattr(apply_mod, 'load_config', lambda root: _config(apply_mod, grill_handback='auto', stale_action='close'))
    with pytest.raises(SystemExit):
        apply_mod.main()
    assert fake.writes() == []
    fake, _ = _run_main(apply_mod, monkeypatch, tmp_path, {'issues': [entry]}, '--apply', '--confirm-summary', '--confirm-handback', '--confirm-close', '7')
    fake.issue['comments'] = [
        {'body': entry['decision_comment'], 'createdAt': '2026-01-02T00:00:00Z'}
    ]
    assert apply_mod.main() == 0
    assert fake.verbs()[-1] == 'issue close'


def test_handback_split_retries_created_child_after_link_failure(apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    entry = _handback_entry('split')
    children: list[dict[str, Any]] = []
    linked: list[dict[str, Any]] = []
    calls: list[list[str]] = []
    fail_link = True

    def gh(args: list[str], *, stdin: str | None = None) -> str:
        nonlocal fail_link
        calls.append(args)
        if args[:2] == ['issue', 'list']:
            return json.dumps(children)
        if args[0] == 'api' and args[1].endswith('/sub_issues'):
            if '--method' not in args:
                return json.dumps([linked])
            if fail_link:
                fail_link = False
                raise SystemExit('simulated link failure')
            linked.extend(children)
            return '{}'
        if args[0] == 'api' and args[1].endswith('/issues'):
            assert stdin is not None
            child = {'id': 80, 'number': 8, **json.loads(stdin)}
            children.append(child)
            return json.dumps(child)
        if args[0] == 'api':
            return json.dumps(children[0])
        if args[:2] == ['issue', 'view']:
            return json.dumps({
                'state': 'OPEN',
                'labels': [],
                'comments': [
                    {'body': entry['decision_comment'], 'createdAt': '2026-01-02T00:00:00Z'}
                ] if args[2] == '7' else [],
                'assignees': [],
            })
        if args[:2] == ['issue', 'edit'] and args[2]=='8' and '--body-file' in args:
            children[0]['body'] = Path(args[args.index('--body-file')+1]).read_text()
        return ''

    monkeypatch.setattr(apply_mod, 'gh', gh)
    recovery = {
        'plan_sha256': 'test',
        'children': {'7:bounded-task': {'nonce': 'a' * 32, 'number': None}},
    }
    saved: list[dict[str, Any]] = []
    monkeypatch.setattr(apply_mod, 'save_child_recovery', lambda path, state: saved.append(json.loads(json.dumps(state))))
    with pytest.raises(SystemExit):
        apply_mod.apply_entry(entry, _config(apply_mod), child_recovery=recovery, child_recovery_file='state')
    assert len(children) == 1
    assert not any(c[:3] == ['issue', 'edit', '7'] for c in calls)
    apply_mod.apply_entry(entry, _config(apply_mod), child_recovery=recovery, child_recovery_file='state')
    apply_mod.apply_entry(entry, _config(apply_mod), child_recovery=recovery, child_recovery_file='state')
    assert len(children) == len(linked) == 1
    assert 'refinement-child parent: 7; key: bounded-task; nonce: ' + 'a' * 32 in children[0]['body']
    assert saved and saved[0]['children']['7:bounded-task']['number'] == 8
    assert any(c[:3] == ['issue', 'edit', '8'] for c in calls)
    assert any(c[:3] == ['issue', 'edit', '7'] for c in calls)


class FlakyCreateRemote:
    """A split remote whose child creates fail as scripted.

    Each script item is 'ok', 'fail' (gh exits non-zero, nothing created),
    'fail-created' (gh exits non-zero after GitHub created the issue) or
    'empty' (gh exits 0 with no output after creating the issue).
    """

    def __init__(self, mod: ModuleType, entry: dict[str, Any], script: list[str]) -> None:
        self.mod = mod
        self.entry = entry
        self.script = list(script)
        self.children: list[dict[str, Any]] = []
        self.posts = 0
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str], *, stdin: str | None = None) -> str:
        self.calls.append(args)
        if args[:2] == ['issue', 'list']:
            return json.dumps([{'number': c['number'], 'body': c['body']} for c in self.children])
        if args[0] == 'api' and args[1].endswith('/sub_issues'):
            return '[[]]' if '--method' not in args else '{}'
        if args[0] == 'api' and args[1].endswith('/issues'):
            self.posts += 1
            step = self.script.pop(0) if self.script else 'ok'
            if step == 'fail':
                raise self.mod.GhFailed('unexpected end of JSON input')
            child = {'id': 80 + len(self.children), 'number': 8 + len(self.children), **json.loads(stdin or '{}')}
            self.children.append(child)
            if step == 'fail-created':
                raise self.mod.GhFailed('unexpected end of JSON input')
            return '' if step == 'empty' else json.dumps(child)
        if args[0] == 'api':
            number = int(args[1].rsplit('/', 1)[1])
            return json.dumps(next(c for c in self.children if c['number'] == number))
        if args[:2] == ['issue', 'view']:
            return json.dumps({
                'state': 'OPEN', 'labels': [], 'assignees': [],
                'comments': [{'body': self.entry['decision_comment'], 'createdAt': '2026-01-02T00:00:00Z'}]
                if args[2] == '7' else [],
            })
        return ''


def _run_flaky_split(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch, script: list[str],
) -> tuple[FlakyCreateRemote, dict[str, Any]]:
    entry = _handback_entry('split')
    remote = FlakyCreateRemote(apply_mod, entry, script)
    recovery = {'plan_sha256': 'test', 'children': {'7:bounded-task': {'nonce': 'c' * 32, 'number': None}}}
    monkeypatch.setattr(apply_mod, 'gh', remote)
    monkeypatch.setattr(apply_mod, 'save_child_recovery', lambda path, state: None)
    monkeypatch.setattr(apply_mod.time, 'sleep', lambda seconds: None)
    return remote, recovery


@pytest.mark.parametrize('script,posts', [
    (['fail'], 2),
    (['fail', 'fail'], 3),
    (['fail-created'], 1),
    (['empty'], 1),
    (['fail', 'fail-created'], 2),
])
def test_split_retries_a_failed_child_create_without_a_duplicate(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch, script: list[str], posts: int
) -> None:
    remote, recovery = _run_flaky_split(apply_mod, monkeypatch, script)
    apply_mod.apply_entry(remote.entry, _config(apply_mod), child_recovery=recovery, child_recovery_file='state')
    assert len(remote.children) == 1
    assert remote.posts == posts
    assert recovery['children']['7:bounded-task']['number'] == remote.children[0]['number']
    assert any(c[:3] == ['issue', 'edit', '7'] for c in remote.calls)


def test_split_retry_stops_when_listed_marker_is_gone_on_fetch(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote, recovery = _run_flaky_split(apply_mod, monkeypatch, ['fail-created'])

    def edited_after_list(args: list[str], *, stdin: str | None = None) -> str:
        response = remote(args, stdin=stdin)
        if args[:2] == ['issue', 'list'] and remote.children:
            remote.children[0]['body'] = 'replaced'
        return response

    monkeypatch.setattr(apply_mod, 'gh', edited_after_list)
    with pytest.raises(SystemExit):
        apply_mod.apply_entry(remote.entry, _config(apply_mod), child_recovery=recovery, child_recovery_file='state')
    assert remote.posts == 1
    assert recovery['children']['7:bounded-task']['number'] is None
    assert remote.calls[-1] == ['api', 'repos/{owner}/{repo}/issues/8']


def test_split_retry_stops_when_an_earlier_create_appears_late(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    remote, recovery = _run_flaky_split(apply_mod, monkeypatch, ['fail-created'])
    lists = 0

    def late_list(args: list[str], *, stdin: str | None = None) -> str:
        nonlocal lists
        response = remote(args, stdin=stdin)
        if args[:2] == ['issue', 'list']:
            lists += 1
            if lists == 2:  # The lookup before the retry misses the created child.
                return '[]'
        return response

    monkeypatch.setattr(apply_mod, 'gh', late_list)
    with pytest.raises(SystemExit):
        apply_mod.apply_entry(remote.entry, _config(apply_mod), child_recovery=recovery, child_recovery_file='state')
    assert 'multiple children match bounded-task' in capsys.readouterr().err
    assert remote.posts == 2
    assert recovery['children']['7:bounded-task']['number'] is None


def test_split_child_create_gives_up_after_its_bound(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    remote, recovery = _run_flaky_split(apply_mod, monkeypatch, ['fail'] * 5)
    with pytest.raises(SystemExit):
        apply_mod.apply_entry(remote.entry, _config(apply_mod), child_recovery=recovery, child_recovery_file='state')
    assert remote.posts == apply_mod.CREATE_ATTEMPTS
    assert remote.children == [] and recovery['children']['7:bounded-task']['number'] is None
    assert not any(c[:2] == ['issue', 'edit'] for c in remote.calls)
    err = capsys.readouterr().err
    assert err.count('unexpected end of JSON input') == apply_mod.CREATE_ATTEMPTS
    # A later run creates the child once.
    apply_mod.apply_entry(remote.entry, _config(apply_mod), child_recovery=recovery, child_recovery_file='state')
    assert len(remote.children) == 1


def test_gh_hands_the_whole_payload_to_stdin_and_raises_a_retryable_failure(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[Any] = []

    def run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.append(kwargs['input'])
        return subprocess.CompletedProcess(cmd, 1, '', 'unexpected end of JSON input\n')

    monkeypatch.setattr(apply_mod.subprocess, 'run', run)
    payload = json.dumps({'title': 't', 'body': 'x' * 70000})
    with pytest.raises(apply_mod.GhFailed) as raised:
        apply_mod.gh(['api', 'repos/{owner}/{repo}/issues', '--method', 'POST', '--input', '-'], stdin=payload)
    assert seen == [payload]
    assert raised.value.code == 'unexpected end of JSON input'


def test_gh_timeout_is_a_retryable_failure(apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    def run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd, kwargs['timeout'])

    monkeypatch.setattr(apply_mod.subprocess, 'run', run)
    with pytest.raises(apply_mod.GhFailed, match='Timed out after'):
        apply_mod.gh(['api', 'repos/{owner}/{repo}/issues'])


def test_handback_child_recovery_is_bound_to_the_exact_plan(
    apply_mod: ModuleType, tmp_path: Path
) -> None:
    plan = {'issues': [_handback_entry('split')]}
    path = str(tmp_path / 'plan.json.children.json')
    state = apply_mod.load_child_recovery(path, plan)
    assert state is not None
    record = state['children']['7:bounded-task']
    assert len(record['nonce']) == 32 and record['number'] is None
    assert apply_mod.load_child_recovery(path, plan) == state

    changed = json.loads(json.dumps(plan))
    changed['issues'][0]['children'][0]['title'] = 'Changed after preview'
    with pytest.raises(SystemExit):
        apply_mod.load_child_recovery(path, changed)

    without_children = json.loads(json.dumps(plan))
    without_children['issues'][0].pop('children')
    without_children['issues'][0].pop('decision_comment')
    with pytest.raises(SystemExit):
        apply_mod.load_child_recovery(path, without_children)


def test_handback_plan_lock_serializes_applications(
    apply_mod: ModuleType, tmp_path: Path
) -> None:
    first_entered = threading.Event()
    release_first = threading.Event()
    second_entered = threading.Event()

    def first() -> None:
        with apply_mod.plan_apply_lock(str(tmp_path / 'plan.json')):
            first_entered.set()
            assert release_first.wait(2)

    def second() -> None:
        assert first_entered.wait(2)
        with apply_mod.plan_apply_lock(str(tmp_path / 'plan.json')):
            second_entered.set()

    first_thread = threading.Thread(target=first)
    second_thread = threading.Thread(target=second)
    first_thread.start()
    second_thread.start()
    assert first_entered.wait(2)
    assert not second_entered.wait(0.1)
    release_first.set()
    first_thread.join(2)
    second_thread.join(2)
    assert second_entered.is_set()


def test_handback_closed_split_work_fails_closed(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeGh()
    fake.issue['state'] = 'CLOSED'
    monkeypatch.setattr(apply_mod, 'gh', fake)
    with pytest.raises(SystemExit):
        apply_mod.apply_entry(_handback_entry('split'), _config(apply_mod))

    child = _entry(verdict='ready', add_labels=['dev: agent'], body='bounded')
    with pytest.raises(SystemExit):
        apply_mod.apply_entry(child, _config(apply_mod), require_open=True)


def test_handback_split_does_not_adopt_a_forged_public_marker(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = _handback_entry('split')
    forged = {'id': 70, 'number': 70, 'body': '<!-- refinement-child parent: 7; key: bounded-task -->'}
    created: list[dict[str, Any]] = []

    def gh(args: list[str], *, stdin: str | None = None) -> str:
        if args[:2] == ['issue', 'list']:
            return json.dumps([forged, *created])
        if args[0] == 'api' and args[1].endswith('/sub_issues'):
            return '[]' if '--method' not in args else '{}'
        if args[0] == 'api' and args[1].endswith('/issues'):
            child = {'id': 80, 'number': 8, **json.loads(stdin or '{}')}
            created.append(child)
            return json.dumps(child)
        if args[0] == 'api':
            return json.dumps(created[0])
        if args[:2] == ['issue', 'view']:
            return json.dumps({
                'state': 'OPEN',
                'labels': [],
                'comments': [
                    {'body': entry['decision_comment'], 'createdAt': '2026-01-02T00:00:00Z'}
                ] if args[2] == '7' else [],
                'assignees': [],
            })
        return ''

    recovery = {
        'plan_sha256': 'test',
        'children': {'7:bounded-task': {'nonce': 'b' * 32, 'number': None}},
    }
    monkeypatch.setattr(apply_mod, 'gh', gh)
    monkeypatch.setattr(apply_mod, 'save_child_recovery', lambda path, state: None)
    apply_mod.apply_entry(
        entry,
        _config(apply_mod),
        child_recovery=recovery,
        child_recovery_file='state',
    )
    assert [child['number'] for child in created] == [8]


def test_handback_unconfirmed_standalone_split_refused(apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    entry = _handback_entry('split')
    entry.pop('decision_comment')
    fake, _ = _run_main(apply_mod, monkeypatch, tmp_path, {'issues': [entry]}, '--apply')
    with pytest.raises(SystemExit):
        apply_mod.main()
    assert fake.writes() == []


class ExistingChildRemote:
    """Stateful, rejecting transport for the complete existing-child CLI path."""

    def __init__(self, issues: dict[int, dict[str, Any]], journal: Path) -> None:
        self.issues = issues
        self.journal = journal
        self.linked = [102]
        self.mutations: list[tuple[int, str]] = []
        self.uncertain_body_write = False
        self.assign_after_preflight = False
        self.assign_after_body = False

    def __call__(self, args: list[str], *, stdin: str | None = None) -> str:
        if args[:2] == ['label', 'list']:
            return json.dumps([{'name': n} for n in REPO_LABELS | {'agent-bail: credential-gate'}])
        if args[:2] == ['repo', 'view']:
            return json.dumps({'nameWithOwner': 'example/project'})
        if args[:2] == ['issue', 'view']:
            if self.assign_after_preflight and self.journal.exists():
                self.issues[102]['assignees'] = [{'login': 'owner'}]
            return json.dumps(self.issues[int(args[2])])
        if args == ['api', 'repos/{owner}/{repo}/issues/101/sub_issues', '--paginate', '--slurp']:
            return json.dumps([[{'number': n} for n in self.linked]])
        if args[:2] == ['issue', 'edit'] and '--body-file' in args:
            number = int(args[2])
            self.issues[number]['body'] = Path(args[args.index('--body-file') + 1]).read_text()
            self.mutations.append((number, 'body'))
            if self.assign_after_body:
                self.issues[number]['assignees'] = [{'login': 'owner'}]
            if self.uncertain_body_write:
                self.uncertain_body_write = False
                raise SystemExit('publication uncertain after body write')
            return ''
        if args[:2] == ['issue', 'comment'] and args[-2:] == ['--body-file', '-']:
            number = int(args[2])
            self.issues[number]['comments'].append({'body': stdin, 'createdAt': '2026-01-03T00:00:00Z'})
            self.mutations.append((number, 'comment'))
            return ''
        raise AssertionError(f'Unexpected operation; no network fallback: {args}')


def _existing_child_setup(
    mod: ModuleType, monkeypatch: pytest.MonkeyPatch, directory: Path,
    *, mode: str = 'edit', auto: str = 'ask', flags: tuple[str, ...] = ('--confirm-summary', '--confirm-handback'),
    child_verdict: str = 'exclude', bail_labels: list[str] | None = None, carry: bool = False,
) -> tuple[dict[str, Any], Path, Path, ExistingChildRemote]:
    """Bind a new plan to a previous private split receipt and native link."""
    original = directory / 'original.json'
    child_labels = ['dev: agent'] if child_verdict == 'ready' else bail_labels or ['agent-bail: credential-gate']
    original_assessment = _entry(verdict=child_verdict, add_labels=child_labels,
                                 body='Old child specification.' if child_verdict == 'ready' else None)
    original_assessment.pop('number')
    split = {'issues': [_entry(number=101, add_labels=['agent-bail: epic'],
                              decision_comment=_decision('split', kind='product-grill'),
                              children=[{'key': 'evidence', 'title': 'Obtain qualified evidence',
                                         'body': 'Old evidence specification.', 'assessment': original_assessment}])]}
    original.write_text(json.dumps(split))
    Path(str(original) + '.applied.json').write_text('[101]')
    Path(str(original) + '.children.json').write_text(json.dumps({
        'plan_sha256': mod.plan_digest(split),
        'children': {'101:evidence': {'nonce': 'a' * 32, 'number': 102}},
    }))
    marker = '<!-- refinement-child parent: 101; key: evidence; nonce: ' + 'a' * 32 + ' -->'
    bodies = {101: 'Coordination contract.\n', 102: 'Old evidence specification.\n\n' + marker + '\n'}
    parent = _entry(number=101, add_labels=['agent-bail: epic'], decision_comment=_decision(kind='product-grill'),
                    existing_children=[102], expected_body_sha256=hashlib.sha256(bodies[101].encode()).hexdigest())
    child = _entry(number=102, verdict=child_verdict, add_labels=child_labels, handback_parent=101,
                   body='Revised evidence specification; approval still owed.\n\n' + marker + '\n',
                   expected_body_sha256=hashlib.sha256(bodies[102].encode()).hexdigest())
    if carry:
        child.update(body=None, comment=None)
    plan = {'issues': [parent, child]}
    path = directory / 'follow-up.json'
    path.write_text(json.dumps(plan))
    issues = {n: {'state': 'OPEN', 'body': bodies[n], 'assignees': [],
                  'labels': [{'name': label} for label in ['agent: refined', 'priority: high', *entry['add_labels']]],
                  'comments': [{'body': parent['decision_comment'], 'createdAt': '2026-01-02T00:00:00Z'}] if n == 101 else []}
              for n, entry in [(101, parent), (102, child)]}
    remote = ExistingChildRemote(issues, Path(str(path) + '.existing-handback.json'))
    monkeypatch.setattr(mod, 'gh', remote)
    monkeypatch.setattr(mod, 'repo_root', lambda: str(directory))
    monkeypatch.setattr(mod, 'load_config', lambda root: _config(mod, rewrite_mode=mode, grill_handback=auto))
    monkeypatch.setattr('sys.argv', ['apply-plan.py', str(path), '--apply', *flags, '--existing-child-plan', str(original)])
    return plan, path, original, remote


@pytest.mark.parametrize('child_verdict', ['exclude', 'ready'])
@pytest.mark.parametrize('mode', ['edit', 'suggest'])
def test_existing_child_handback_preserves_exclusion_and_retries_exactly(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, mode: str, child_verdict: str
) -> None:
    plan, path, _, remote = _existing_child_setup(
        apply_mod, monkeypatch, tmp_path, mode=mode, child_verdict=child_verdict
    )
    old_body = remote.issues[102]['body']
    old_labels = {n: issue['labels'][:] for n, issue in remote.issues.items()}
    assert apply_mod.main() == 0
    assert remote.issues[102]['body'] == (plan['issues'][1]['body'] if mode == 'edit' else old_body)
    assert {n: i['labels'] for n, i in remote.issues.items()} == old_labels
    assert all(i['state'] == 'OPEN' and not i['assignees'] for i in remote.issues.values())
    assert remote.mutations[-1] == (101, 'comment')
    assert all(n == 102 for n, _ in remote.mutations[:-1])
    if child_verdict == 'exclude':
        assert 'agent-ready' not in json.dumps(remote.issues[102]['comments'])
    elif mode == 'suggest':
        assert 'Suggested agent-ready body' in json.dumps(remote.issues[102]['comments'])
    mutations = remote.mutations[:]
    assert apply_mod.main() == 0
    assert remote.mutations == mutations
    assert json.loads(Path(str(path) + '.existing-handback.json').read_text())['done'] == [102, 101]


@pytest.mark.parametrize('change', [
    {'existing_children': []}, {'existing_children': [102, 102]}, {'existing_children': [True]},
    {'existing_children': [101]}, {'existing_children': [103]}, {'handback_parent': 102},
    {'expected_body_sha256': 'not-a-hash'}, {'decision_comment': None},
    {'add_labels': ['agent-bail: epic', 'needs: grill']},
    {'verdict': 'ready', 'add_labels': ['dev: agent']},
    {'decision_comment': _decision(next_step='grill')},
])
def test_existing_child_handback_rejects_malformed_parent_bindings(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, change: dict[str, Any]
) -> None:
    plan, _, _, _ = _existing_child_setup(apply_mod, monkeypatch, tmp_path)
    plan['issues'][0].update(change)
    assert apply_mod.validate(plan, REPO_LABELS | {'agent-bail: credential-gate'}, PRIORITY_TUPLE)


@pytest.mark.parametrize('change', [
    {'handback_parent': 999}, {'handback_parent': True}, {'handback_parent': 102},
    {'body': ''}, {'expected_body_sha256': None},
    {'verdict': 'ready', 'add_labels': ['dev: agent', 'priority: low']},
    {'verdict': 'exclude', 'add_labels': ['agent-bail: stale']},
    {'add_labels': ['agent-bail: credential-gate', 'priority: low']},
    {'remove_labels': ['priority: high']}, {'decision_comment': _decision()},
])
def test_existing_child_handback_rejects_unbound_or_promoted_children(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, change: dict[str, Any]
) -> None:
    plan, _, _, _ = _existing_child_setup(apply_mod, monkeypatch, tmp_path)
    plan['issues'][1].update(change)
    assert apply_mod.validate(plan, REPO_LABELS | {'agent-bail: credential-gate'}, PRIORITY_TUPLE)


@pytest.mark.parametrize('fault', ['closed-parent', 'closed-child', 'assigned', 'unlinked', 'forged-marker',
                                      'body-drift', 'newer-decision', 'pending-interview', 'missing-proof',
                                      'other-interview-decision', 'other-interview-question', 'unfinished-split',
                                      'bad-proof', 'promoted-child', 'demoted-child', 'blocked-ready-child'])
def test_existing_child_handback_preflights_every_entry_before_any_write(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fault: str
) -> None:
    child_verdict = 'ready' if fault in ('demoted-child', 'blocked-ready-child') else 'exclude'
    plan, path, original, remote = _existing_child_setup(
        apply_mod, monkeypatch, tmp_path, child_verdict=child_verdict
    )
    if fault.startswith('closed-'):
        remote.issues[101 if fault == 'closed-parent' else 102]['state'] = 'CLOSED'
    elif fault == 'assigned':
        remote.issues[102]['assignees'] = [{'login': 'owner'}]
    elif fault == 'unlinked':
        remote.linked = []
    elif fault == 'forged-marker':
        remote.issues[102]['body'] = remote.issues[102]['body'].replace('a' * 32, 'b' * 32)
        plan['issues'][1]['expected_body_sha256'] = hashlib.sha256(remote.issues[102]['body'].encode()).hexdigest()
        path.write_text(json.dumps(plan))
    elif fault == 'body-drift':
        remote.issues[102]['body'] += 'Concurrent edit.\n'
    elif fault == 'newer-decision':
        remote.issues[101]['comments'].append({'body': _decision('provisional', 'product-grill', 'product-grill'),
                                              'createdAt': '2026-01-04T00:00:00Z'})
    elif fault == 'pending-interview':
        remote.issues[101]['labels'].append({'name': 'needs: grill'})
    elif fault == 'other-interview-decision':
        remote.issues[101]['comments'].append({'body': _decision('provisional', 'grill', 'grill'),
                                              'createdAt': '2026-01-04T00:00:00Z'})
    elif fault == 'other-interview-question':
        remote.issues[101]['comments'].append({'body': 'Backlog refinement: technical gap.\nQuestion for /grill: Which input?',
                                              'createdAt': '2026-01-04T00:00:00Z'})
    elif fault == 'missing-proof':
        Path(str(original) + '.children.json').unlink()
    elif fault == 'unfinished-split':
        Path(str(original) + '.applied.json').write_text('[]')
    elif fault == 'promoted-child':
        plan['issues'][1].update({'verdict': 'ready', 'add_labels': ['dev: agent']})
        path.write_text(json.dumps(plan))
    elif fault == 'demoted-child':
        plan['issues'][1].update({'verdict': 'exclude', 'add_labels': ['agent-bail: credential-gate']})
        path.write_text(json.dumps(plan))
    elif fault == 'blocked-ready-child':
        remote.issues[102]['labels'].append({'name': 'status: blocked'})
    else:
        original.write_text(json.dumps({'issues': []}))
    with pytest.raises(SystemExit):
        apply_mod.main()
    assert remote.mutations == []


@pytest.mark.parametrize('auto,flags', [('auto', ('--confirm-summary',)), ('ask', ('--confirm-handback',)), ('ask', ())])
def test_existing_child_handback_always_requires_exact_confirmation(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, auto: str, flags: tuple[str, ...]
) -> None:
    _, _, _, remote = _existing_child_setup(apply_mod, monkeypatch, tmp_path, auto=auto, flags=flags)
    with pytest.raises(SystemExit):
        apply_mod.main()
    assert remote.mutations == []


def test_existing_child_handback_stops_assignment_drift_after_full_preflight(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _, _, _, remote = _existing_child_setup(apply_mod, monkeypatch, tmp_path)
    remote.assign_after_preflight = True
    with pytest.raises(SystemExit):
        apply_mod.main()
    assert remote.mutations == []


def test_existing_child_handback_reconciles_uncertain_body_without_duplicate_write(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _, _, _, remote = _existing_child_setup(apply_mod, monkeypatch, tmp_path)
    remote.uncertain_body_write = True
    with pytest.raises(SystemExit, match='publication uncertain'):
        apply_mod.main()
    assert remote.mutations == [(102, 'body')]
    assert apply_mod.main() == 0
    assert remote.mutations.count((102, 'body')) == 1
    assert remote.mutations[-1] == (101, 'comment')


def test_existing_child_handback_rejects_reverted_completed_child_before_parent(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    plan, path, original, remote = _existing_child_setup(apply_mod, monkeypatch, tmp_path)
    old_body = remote.issues[102]['body']
    context = apply_mod.ExistingHandback(plan, str(path), [str(original)], _config(apply_mod), set())
    apply_mod.apply_entry(plan['issues'][1], _config(apply_mod), existing_handback=context)
    context.complete(102)
    apply_mod.save_progress(apply_mod.progress_path(str(path)), {102})
    remote.issues[102]['body'] = old_body
    mutations = remote.mutations[:]

    with pytest.raises(SystemExit) as exit_info:
        apply_mod.main()
    assert exit_info.value.code == 1
    assert capsys.readouterr().err == '#102: completed replacement body changed outside this exact approved handback\n'
    assert remote.mutations == mutations
    assert all(number == 102 for number, _ in mutations)
    assert json.loads(Path(str(path) + '.existing-handback.json').read_text())['done'] == [102]


def test_existing_child_handback_rejects_changed_plan_after_partial_publication(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    plan, path, _, remote = _existing_child_setup(apply_mod, monkeypatch, tmp_path)
    remote.uncertain_body_write = True
    with pytest.raises(SystemExit):
        apply_mod.main()
    plan['issues'][1]['comment'] += ' Different scope.'
    path.write_text(json.dumps(plan))
    with pytest.raises(SystemExit) as exit_info:
        apply_mod.main()
    assert exit_info.value.code == 1
    assert capsys.readouterr().err == 'Existing handback identity changed; use a new reviewed plan path\n'
    assert remote.mutations == [(102, 'body')]


def test_existing_child_handback_does_not_adopt_an_unintended_matching_body(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    plan, _, _, remote = _existing_child_setup(apply_mod, monkeypatch, tmp_path)
    remote.issues[102]['body'] = plan['issues'][1]['body']
    with pytest.raises(SystemExit) as exit_info:
        apply_mod.main()
    assert exit_info.value.code == 1
    assert capsys.readouterr().err == '#102: body changed outside this exact approved handback\n'
    assert remote.mutations == []


def test_existing_child_handback_stops_partial_write_before_parent_and_resumes(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _, _, _, remote = _existing_child_setup(apply_mod, monkeypatch, tmp_path)
    remote.assign_after_body = True
    with pytest.raises(SystemExit):
        apply_mod.main()
    assert remote.mutations == [(102, 'body')]
    remote.assign_after_body = False
    remote.issues[102]['assignees'] = []
    assert apply_mod.main() == 0
    assert remote.mutations.count((102, 'body')) == 1
    assert remote.mutations[-1] == (101, 'comment')


def test_existing_child_handback_refuses_unbound_old_progress(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _, path, _, remote = _existing_child_setup(apply_mod, monkeypatch, tmp_path)
    Path(str(path) + '.applied.json').write_text('[102]')
    with pytest.raises(SystemExit) as exit_info:
        apply_mod.main()
    assert exit_info.value.code == 1
    assert capsys.readouterr().err == 'Unbound progress cannot authorize an existing-child handback\n'
    assert remote.mutations == []


def test_existing_child_handback_rejects_entry_changes_after_preflight(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    plan, path, original, remote = _existing_child_setup(apply_mod, monkeypatch, tmp_path)
    context = apply_mod.ExistingHandback(plan, str(path), [str(original)], _config(apply_mod), set())
    plan['issues'][1]['body'] += 'Unapproved change.\n'
    with pytest.raises(SystemExit) as exit_info:
        apply_mod.apply_entry(plan['issues'][1], _config(apply_mod), existing_handback=context)
    assert exit_info.value.code == 1
    assert capsys.readouterr().err == 'Entry differs from the exact preflighted handback\n'
    assert remote.mutations == []


@pytest.mark.parametrize('mutation', ['orphan', 'extra-entry', 'cycle', 'duplicate-owner'])
def test_existing_child_handback_rejects_scope_expansion_and_cycles(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, mutation: str
) -> None:
    plan, _, _, _ = _existing_child_setup(apply_mod, monkeypatch, tmp_path)
    if mutation == 'orphan':
        plan['issues'] = plan['issues'][1:]
    elif mutation == 'extra-entry':
        plan['issues'].append(_entry(number=103))
    elif mutation == 'cycle':
        plan['issues'][0]['handback_parent'] = 102
    else:
        other = dict(plan['issues'][0], number=103)
        plan['issues'].append(other)
    assert apply_mod.validate(plan, REPO_LABELS | {'agent-bail: credential-gate'}, PRIORITY_TUPLE)


CARRY_LABELS = REPO_LABELS | {'agent-bail: credential-gate', 'agent-bail: grill-review', 'needs: human'}
GRILL_BAILS = ['agent-bail: epic', 'agent-bail: open-decision', 'agent-bail: spec-gap']
PENDING_STATES = [
    ['agent-bail: open-decision', 'needs: grill'],
    ['agent-bail: open-decision', 'needs: product-grill'],
    ['agent-bail: spec-gap', 'needs: grill'],
    ['agent-bail: epic', 'needs: grill'],
]


@pytest.mark.parametrize('bail', GRILL_BAILS)
@pytest.mark.parametrize('mode', ['edit', 'suggest'])
def test_later_pass_rewrites_a_grill_class_child_preserving_its_bail(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, bail: str, mode: str
) -> None:
    plan, path, _, remote = _existing_child_setup(apply_mod, monkeypatch, tmp_path, mode=mode, bail_labels=[bail])
    old_body, old_labels = remote.issues[102]['body'], remote.issues[102]['labels'][:]
    assert apply_mod.validate(plan, CARRY_LABELS, PRIORITY_TUPLE) == []
    assert apply_mod.main() == 0
    assert remote.issues[102]['labels'] == old_labels
    assert remote.issues[102]['body'] == (plan['issues'][1]['body'] if mode == 'edit' else old_body)
    assert remote.mutations[-1] == (101, 'comment')
    assert json.loads(Path(str(path) + '.existing-handback.json').read_text())['done'] == [102, 101]


@pytest.mark.parametrize('labels', [[bail] for bail in GRILL_BAILS] + PENDING_STATES)
def test_no_change_carry_writes_nothing_to_the_child_and_retries_exactly(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, labels: list[str]
) -> None:
    plan, path, _, remote = _existing_child_setup(apply_mod, monkeypatch, tmp_path, bail_labels=labels, carry=True)
    before = json.dumps(remote.issues[102])
    assert apply_mod.validate(plan, CARRY_LABELS, PRIORITY_TUPLE) == []
    assert apply_mod.main() == 0
    assert json.dumps(remote.issues[102]) == before
    assert remote.mutations == [(101, 'comment')]
    assert apply_mod.main() == 0
    assert remote.mutations == [(101, 'comment')]
    assert json.loads(Path(str(path) + '.existing-handback.json').read_text())['done'] == [102, 101]


def test_no_change_carry_treats_omitted_body_and_comment_as_null(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    plan, path, _, remote = _existing_child_setup(apply_mod, monkeypatch, tmp_path, bail_labels=PENDING_STATES[0], carry=True)
    del plan['issues'][1]['body'], plan['issues'][1]['comment']
    path.write_text(json.dumps(plan))
    assert apply_mod.main() == 0
    assert remote.mutations == [(101, 'comment')]


@pytest.mark.parametrize('body,comment', [('Revised.', 'Backlog refinement: revised.'), ('Revised.', None),
                                          (None, 'Backlog refinement: note.')])
@pytest.mark.parametrize('mode', ['edit', 'suggest'])
def test_child_with_a_pending_interview_refuses_a_rewrite_or_comment_and_names_the_owed_line(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
    mode: str, body: str | None, comment: str | None,
) -> None:
    plan, path, _, remote = _existing_child_setup(
        apply_mod, monkeypatch, tmp_path, mode=mode, bail_labels=PENDING_STATES[0], carry=True)
    plan['issues'][1].update(body=body, comment=comment)
    path.write_text(json.dumps(plan))
    with pytest.raises(SystemExit):
        apply_mod.main()
    assert remote.mutations == []
    err = capsys.readouterr().err
    if comment is None and body is not None:
        assert 'comment is required' in err
    else:
        assert 'Owed to #102: <change>' in err


def test_owed_line_continues_the_handback_and_stays_on_the_parent_record(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    plan, path, _, remote = _existing_child_setup(
        apply_mod, monkeypatch, tmp_path, bail_labels=PENDING_STATES[0], carry=True)
    decision = 'Owed to #102: use the confirmed retention period.\n' + plan['issues'][0]['decision_comment']
    plan['issues'][0]['decision_comment'] = decision
    remote.issues[101]['comments'][0]['body'] = decision
    path.write_text(json.dumps(plan))
    before = json.dumps(remote.issues[102])
    assert apply_mod.main() == 0
    assert json.dumps(remote.issues[102]) == before
    assert remote.issues[101]['comments'][0]['body'].startswith('Owed to #102: ')


@pytest.mark.parametrize('owed', ['Owed to #999: change.', 'Owed to #101: change.'])
def test_owed_line_must_name_a_carried_child_of_this_parent(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, owed: str
) -> None:
    plan, _, _, _ = _existing_child_setup(apply_mod, monkeypatch, tmp_path, bail_labels=PENDING_STATES[0], carry=True)
    plan['issues'][0]['decision_comment'] = f"{owed}\n{plan['issues'][0]['decision_comment']}"
    assert any('Owed to' in e for e in apply_mod.validate(plan, CARRY_LABELS, PRIORITY_TUPLE))


@pytest.mark.parametrize('owed', ['- Owed to #102: change.', '**Owed to #102:** change.', 'owed to #102: change.',
                                  'Owed to #102 : change.', 'Owed to #102:', 'Owed to 102: change.',
                                  '  Owed to #102: change.', '1. Owed to #102: change.',
                                  'Owed to child #102: change.', 'Owed to issue #102: change.',
                                  'Owed to sub-issue #102: change.', 'Owed to: #102 change.'])
def test_owed_line_near_miss_is_refused(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, owed: str
) -> None:
    plan, _, _, _ = _existing_child_setup(apply_mod, monkeypatch, tmp_path, bail_labels=PENDING_STATES[0], carry=True)
    plan['issues'][0]['decision_comment'] = f"Confirmed.\n{owed}\n{plan['issues'][0]['decision_comment']}"
    assert any('on its own line' in e for e in apply_mod.validate(plan, CARRY_LABELS, PRIORITY_TUPLE))


@pytest.mark.parametrize('line', ['### Owed to other issues', 'Owed to other issues: #102 needs a note.'])
def test_owed_section_heading_is_not_a_near_miss(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, line: str
) -> None:
    plan, _, _, _ = _existing_child_setup(apply_mod, monkeypatch, tmp_path, bail_labels=PENDING_STATES[0], carry=True)
    plan['issues'][0]['decision_comment'] = f"Confirmed.\n{line}\n{plan['issues'][0]['decision_comment']}"
    assert apply_mod.validate(plan, CARRY_LABELS, PRIORITY_TUPLE) == []


def test_owed_line_cannot_name_another_parents_pending_child(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    plan, _, _, _ = _existing_child_setup(apply_mod, monkeypatch, tmp_path, bail_labels=PENDING_STATES[0], carry=True)
    parent, child = plan['issues']
    other_parent = {**parent, 'number': 201, 'existing_children': [202],
                    'decision_comment': f"Confirmed.\nOwed to #102: change.\n{parent['decision_comment']}"}
    plan['issues'] = [parent, child, other_parent, {**child, 'number': 202, 'handback_parent': 201}]
    assert any('#201: Owed to #102' in e for e in apply_mod.validate(plan, CARRY_LABELS, PRIORITY_TUPLE))


def test_coordination_parent_cannot_use_the_child_carry_form(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    plan, _, _, _ = _existing_child_setup(apply_mod, monkeypatch, tmp_path, bail_labels=[GRILL_BAILS[1]], carry=True)
    plan['issues'][0].update(handback_parent=None, comment=None)
    assert any('#101: comment is required' in e for e in apply_mod.validate(plan, CARRY_LABELS, PRIORITY_TUPLE))


def test_linked_child_left_out_of_the_plan_is_not_touched(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _, _, _, remote = _existing_child_setup(apply_mod, monkeypatch, tmp_path, bail_labels=[GRILL_BAILS[1]], carry=True)
    remote.linked = [102, 555]
    assert apply_mod.main() == 0
    assert remote.mutations == [(101, 'comment')]


def test_owed_line_cannot_defer_a_child_with_no_pending_interview(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    plan, _, _, _ = _existing_child_setup(apply_mod, monkeypatch, tmp_path, bail_labels=[GRILL_BAILS[1]], carry=True)
    plan['issues'][0]['decision_comment'] = f"Owed to #102: change.\n{plan['issues'][0]['decision_comment']}"
    assert any('Owed to #102' in e for e in apply_mod.validate(plan, CARRY_LABELS, PRIORITY_TUPLE))


def _several_children_setup(
    mod: ModuleType, monkeypatch: pytest.MonkeyPatch, directory: Path, *, rewrite: frozenset[int] = frozenset(),
) -> tuple[dict[str, Any], ExistingChildRemote]:
    """One parent with one child per state: 102 epic, 103 open-decision, 104 spec-gap, 105 pending."""
    states = {102: ['agent-bail: epic'], 103: ['agent-bail: open-decision'], 104: ['agent-bail: spec-gap'],
              105: ['agent-bail: open-decision', 'needs: grill']}
    original = directory / 'original.json'
    children = [{'key': f'part-{n}', 'title': f'Part {n}', 'body': f'Part {n}.',
                 'assessment': {k: v for k, v in _entry(add_labels=labels).items() if k != 'number'}}
                for n, labels in states.items()]
    split = {'issues': [_entry(number=101, add_labels=['agent-bail: epic'], children=children,
                               decision_comment=_decision('split'))]}
    original.write_text(json.dumps(split))
    Path(str(original) + '.applied.json').write_text('[101]')
    Path(str(original) + '.children.json').write_text(json.dumps({
        'plan_sha256': mod.plan_digest(split),
        'children': {f'101:part-{n}': {'nonce': 'a' * 32, 'number': n} for n in states},
    }))
    bodies = {101: 'Coordination contract.\n'}
    entries = [_entry(number=101, add_labels=['agent-bail: epic'], decision_comment=_decision(),
                      existing_children=list(states), expected_body_sha256=hashlib.sha256(bodies[101].encode()).hexdigest())]
    for n, labels in states.items():
        marker = f'<!-- refinement-child parent: 101; key: part-{n}; nonce: {"a" * 32} -->'
        bodies[n] = f'Part {n}.\n\n{marker}\n'
        changed = n in rewrite
        entries.append(_entry(number=n, add_labels=labels, handback_parent=101,
                              body=f'Revised part {n}.\n\n{marker}\n' if changed else None,
                              comment='Backlog refinement: revised, still excluded.' if changed else None,
                              expected_body_sha256=hashlib.sha256(bodies[n].encode()).hexdigest()))
    plan = {'issues': entries}
    path = directory / 'follow-up.json'
    path.write_text(json.dumps(plan))
    issues: dict[int, dict[str, Any]] = {e['number']: {'state': 'OPEN', 'body': bodies[e['number']], 'assignees': [],
                            'labels': [{'name': x} for x in ['agent: refined', *e['add_labels']]],
                            'comments': []} for e in entries}
    issues[101]['comments'].append({'body': entries[0]['decision_comment'], 'createdAt': '2026-01-02T00:00:00Z'})
    remote = ExistingChildRemote(issues, Path(str(path) + '.existing-handback.json'))
    remote.linked = list(states)
    monkeypatch.setattr(mod, 'gh', remote)
    monkeypatch.setattr(mod, 'repo_root', lambda: str(directory))
    monkeypatch.setattr(mod, 'load_config', lambda root: _config(mod))
    monkeypatch.setattr('sys.argv', ['apply-plan.py', str(path), '--apply', '--confirm-summary',
                                     '--confirm-handback', '--existing-child-plan', str(original)])
    return plan, remote


def test_parent_with_several_children_carries_them_all_unchanged(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    plan, remote = _several_children_setup(apply_mod, monkeypatch, tmp_path)
    before = {n: json.dumps(remote.issues[n]) for n in (102, 103, 104, 105)}
    assert apply_mod.validate(plan, CARRY_LABELS, PRIORITY_TUPLE) == []
    assert apply_mod.main() == 0
    assert {n: json.dumps(remote.issues[n]) for n in before} == before
    assert remote.mutations == [(101, 'comment')]


def test_parent_with_several_children_rewrites_those_it_changes_and_carries_the_pending_one(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    plan, remote = _several_children_setup(apply_mod, monkeypatch, tmp_path, rewrite=frozenset({102, 103, 104}))
    entries = {e['number']: e for e in plan['issues']}
    labels = {n: remote.issues[n]['labels'][:] for n in (102, 103, 104, 105)}
    pending = json.dumps(remote.issues[105])
    assert apply_mod.main() == 0
    assert all(remote.issues[n]['body'] == entries[n]['body'] for n in (102, 103, 104))
    assert {n: remote.issues[n]['labels'] for n in labels} == labels
    assert json.dumps(remote.issues[105]) == pending
    assert not any(n == 105 for n, _ in remote.mutations)
    assert remote.mutations[-1] == (101, 'comment')


def test_parent_with_several_children_cannot_slip_a_rewrite_past_the_pending_one(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _, remote = _several_children_setup(apply_mod, monkeypatch, tmp_path, rewrite=frozenset({102, 105}))
    with pytest.raises(SystemExit):
        apply_mod.main()
    assert remote.mutations == []


def _carry_with_unrelated_child(
    plan: dict[str, Any], path: Path, remote: ExistingChildRemote, marker_body: str,
) -> None:
    """Point the plan at #103: linked natively, carrying the given body, with no private proof."""
    remote.issues[103] = {**json.loads(json.dumps(remote.issues[102])), 'body': marker_body}
    remote.linked = [102, 103]
    entry = {**plan['issues'][1], 'number': 103,
             'expected_body_sha256': hashlib.sha256(marker_body.encode()).hexdigest()}
    plan['issues'][0]['existing_children'] = [103]
    plan['issues'][1] = entry
    path.write_text(json.dumps(plan))
    del remote.issues[102]


@pytest.mark.parametrize('form', ['carry-pending', 'carry-bail', 'rewrite-bail'])
@pytest.mark.parametrize('fault', ['unrelated-child', 'copied-public-marker', 'closed-child', 'assigned-child',
                                   'body-drift', 'parent-unlinked', 'other-parent-proof', 'missing-proof',
                                   'unfinished-split', 'needs-added', 'needs-removed', 'needs-swapped',
                                   'bail-changed', 'parent-pending-interview', 'forged-marker'])
def test_chain_child_refusals_still_hold_for_carried_grill_class_children(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
    form: str, fault: str,
) -> None:
    pending = form == 'carry-pending'
    plan, path, original, remote = _existing_child_setup(
        apply_mod, monkeypatch, tmp_path,
        bail_labels=PENDING_STATES[0] if pending else [GRILL_BAILS[1]], carry=form != 'rewrite-bail')
    labels: list[dict[str, str]] = remote.issues[102]['labels']
    public_marker = re.findall(r'<!-- refinement-child.*?-->', remote.issues[102]['body'])[0]
    if fault == 'unrelated-child':
        _carry_with_unrelated_child(plan, path, remote, 'Someone else\'s work.\n')
    elif fault == 'copied-public-marker':
        _carry_with_unrelated_child(plan, path, remote, f'Someone else\'s work.\n\n{public_marker}\n')
    elif fault == 'forged-marker':
        forged = remote.issues[102]['body'].replace('a' * 32, 'b' * 32)
        remote.issues[102]['body'] = forged
        plan['issues'][1]['expected_body_sha256'] = hashlib.sha256(forged.encode()).hexdigest()
        path.write_text(json.dumps(plan))
    elif fault == 'closed-child':
        remote.issues[102]['state'] = 'CLOSED'
    elif fault == 'assigned-child':
        remote.issues[102]['assignees'] = [{'login': 'owner'}]
    elif fault == 'body-drift':
        remote.issues[102]['body'] += 'Concurrent edit.\n'
    elif fault == 'parent-unlinked':
        remote.linked = []
    elif fault == 'other-parent-proof':
        recovery = Path(str(original) + '.children.json')
        split = json.loads(original.read_text())
        split['issues'][0]['number'] = 201
        original.write_text(json.dumps(split))
        record = json.loads(recovery.read_text())
        record['plan_sha256'] = apply_mod.plan_digest(split)
        record['children'] = {'201:evidence': record['children']['101:evidence']}
        recovery.write_text(json.dumps(record))
        Path(str(original) + '.applied.json').write_text('[201]')
    elif fault == 'missing-proof':
        Path(str(original) + '.children.json').unlink()
    elif fault == 'unfinished-split':
        Path(str(original) + '.applied.json').write_text('[]')
    elif fault == 'needs-added':
        labels.append({'name': 'needs: product-grill'})
    elif fault == 'needs-removed':
        labels[:] = [x for x in labels if not x['name'].startswith('needs:')]
        if not pending:
            labels.append({'name': 'needs: grill'})
    elif fault == 'needs-swapped':
        labels[:] = [x for x in labels if not x['name'].startswith('needs:')] + [{'name': 'needs: product-grill'}]
    elif fault == 'bail-changed':
        labels[:] = [x for x in labels if not x['name'].startswith('agent-bail:')] + [{'name': 'agent-bail: spec-gap'}]
    else:
        remote.issues[101]['labels'].append({'name': 'needs: grill'})
    with pytest.raises(SystemExit):
        apply_mod.main()
    assert remote.mutations == []
    expected = {
        'unrelated-child': 'private creation proof', 'copied-public-marker': 'private creation proof',
        'closed-child': 'existing handback requires OPEN', 'assigned-child': 'existing handback requires OPEN',
        'body-drift': 'body changed outside', 'parent-unlinked': 'native parent-child relationship',
        'other-parent-proof': 'private creation proof', 'missing-proof': 'Could not read',
        'unfinished-split': 'completed original split', 'needs-added': 'existing handback requires OPEN',
        'needs-removed': 'existing handback requires OPEN', 'needs-swapped': 'existing handback requires OPEN',
        'bail-changed': 'existing handback requires OPEN', 'parent-pending-interview': 'existing handback requires OPEN',
        'forged-marker': 'exact privately recorded child marker',
    }[fault]
    assert expected in capsys.readouterr().err


@pytest.mark.parametrize('labels', [['agent-bail: credential-gate'], ['agent-bail: grill-review'], ['agent-bail: stale'],
                                    ['agent-bail: credential-gate', 'needs: grill'],
                                    ['agent-bail: open-decision', 'needs: human'],
                                    ['agent-bail: open-decision', 'agent-bail: grill-review']])
def test_no_change_carry_stays_closed_outside_the_named_states(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, labels: list[str]
) -> None:
    plan, _, _, _ = _existing_child_setup(apply_mod, monkeypatch, tmp_path, bail_labels=labels, carry=True)
    assert apply_mod.validate(plan, CARRY_LABELS, PRIORITY_TUPLE)


def test_grill_class_child_cannot_take_a_comment_without_a_body(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    plan, _, _, _ = _existing_child_setup(
        apply_mod, monkeypatch, tmp_path, bail_labels=['agent-bail: open-decision'], carry=True)
    plan['issues'][1].update(body=None, comment='Backlog refinement: note.')
    errors = apply_mod.validate(plan, CARRY_LABELS, PRIORITY_TUPLE)
    assert any('only a grill-class exclusion can be carried unchanged' in e for e in errors)


def test_no_change_carry_stays_closed_for_a_ready_child(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    plan, _, _, _ = _existing_child_setup(apply_mod, monkeypatch, tmp_path, child_verdict='ready', carry=True)
    assert apply_mod.validate(plan, CARRY_LABELS, PRIORITY_TUPLE)


def test_other_bails_keep_their_replacement_body_handback(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    plan, _, _, _ = _existing_child_setup(apply_mod, monkeypatch, tmp_path, bail_labels=['agent-bail: credential-gate'])
    assert apply_mod.validate(plan, CARRY_LABELS, PRIORITY_TUPLE) == []


def test_a_plan_never_names_the_hold_label(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    plan, _, _, _ = _existing_child_setup(apply_mod, monkeypatch, tmp_path, bail_labels=['agent-bail: grill-review'])
    errors = apply_mod.validate(plan, CARRY_LABELS, PRIORITY_TUPLE)
    assert any("'agent-bail: grill-review' is the hgrill hold" in e for e in errors)
    entry = _entry(add_labels=['agent-bail: sensitive-domain'], remove_labels=['agent-bail: grill-review'])
    assert any('is the hgrill hold' in e for e in apply_mod.validate({'issues': [entry]}, CARRY_LABELS, PRIORITY_TUPLE))


@pytest.mark.parametrize('held', [101, 102])
@pytest.mark.parametrize('hold', ['agent-bail: grill-review', 'needs: owner-review'])
def test_held_existing_handback_passes_preflight_and_keeps_the_hold(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, held: int, hold: str
) -> None:
    """A held coordination parent or child restates its bail; guard() and apply leave the hold alone."""
    _, _, _, remote = _existing_child_setup(apply_mod, monkeypatch, tmp_path, bail_labels=[GRILL_BAILS[1]], carry=True)
    (tmp_path / '.activeloom-herd.json').write_text(json.dumps({'grill': {'hold_label': hold}}))
    remote.issues[held]['labels'].append({'name': hold})
    before = {n: [x['name'] for x in i['labels']] for n, i in remote.issues.items()}
    assert apply_mod.main() == 0
    assert {n: [x['name'] for x in i['labels']] for n, i in remote.issues.items()} == before
    assert remote.mutations == [(101, 'comment')]


class SplitThenHandbackRemote(ExistingChildRemote):
    """Adds the creation surface so one parent can take a split and a later handback."""

    def __init__(self, issues: dict[int, dict[str, Any]], journal: Path) -> None:
        super().__init__(issues, journal)
        self.linked = []

    def __call__(self, args: list[str], *, stdin: str | None = None) -> str:
        if args[:2] == ['issue', 'list']:
            return json.dumps([{'number': n, 'body': i['body']} for n, i in self.issues.items()])
        if args == ['api', 'repos/{owner}/{repo}/issues/101/sub_issues', '--paginate', '--slurp']:
            return json.dumps([[{'id': n, 'number': n} for n in self.linked]])
        if args[:2] == ['api', 'repos/{owner}/{repo}/issues'] and '--method' in args:
            number = max(self.issues) + 1
            self.issues[number] = {'state': 'OPEN', 'body': json.loads(stdin or '{}')['body'], 'assignees': [],
                                   'labels': [], 'comments': []}
            self.mutations.append((number, 'create'))
            return json.dumps({'id': number, 'number': number})
        if args[:2] == ['api', 'repos/{owner}/{repo}/issues/101/sub_issues'] and '--method' in args:
            self.linked.append(json.loads(stdin or '{}')['sub_issue_id'])
            return ''
        if args[0] == 'api' and args[1].startswith('repos/{owner}/{repo}/issues/'):
            number = int(args[1].rsplit('/', 1)[1])
            return json.dumps({'id': number, 'number': number, 'body': self.issues[number]['body']})
        if args[:2] == ['issue', 'edit'] and '--body-file' not in args:
            labels = self.issues[int(args[2])]['labels']
            for name in args[args.index('--add-label') + 1].split(',') if '--add-label' in args else []:
                labels.append({'name': name})
            removed = args[args.index('--remove-label') + 1].split(',') if '--remove-label' in args else []
            labels[:] = [x for x in labels if x['name'] not in removed]
            self.mutations.append((int(args[2]), 'labels'))
            return ''
        return super().__call__(args, stdin=stdin)


@pytest.mark.parametrize('labels', [[bail] for bail in GRILL_BAILS] + [PENDING_STATES[0]])
def test_split_then_existing_children_handback_on_one_parent_does_not_deadlock(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, labels: list[str]
) -> None:
    """Two real handbacks: the split's own output is what the later pass carries."""
    split_decision = _decision('split')
    assessment = {k: v for k, v in _entry(add_labels=labels, comment='Backlog refinement: child excluded.').items()
                  if k != 'number'}
    split = {'issues': [_entry(number=101, add_labels=['agent-bail: epic'], decision_comment=split_decision,
                               children=[{'key': 'part', 'title': 'Bounded part', 'body': 'Part spec.',
                                          'assessment': assessment}])]}
    original = tmp_path / 'split.json'
    original.write_text(json.dumps(split))
    remote = SplitThenHandbackRemote(
        {101: {'state': 'OPEN', 'body': 'Coordination contract.\n', 'assignees': [],
               'labels': [{'name': 'agent: refined'}],
               'comments': [{'body': split_decision, 'createdAt': '2026-01-02T00:00:00Z'}]}},
        Path(str(tmp_path / 'follow-up.json') + '.existing-handback.json'))
    monkeypatch.setattr(apply_mod, 'gh', remote)
    monkeypatch.setattr(apply_mod, 'repo_root', lambda: str(tmp_path))
    monkeypatch.setattr(apply_mod, 'load_config', lambda root: _config(apply_mod))
    monkeypatch.setattr('sys.argv', ['apply-plan.py', str(original), '--apply', '--confirm-summary', '--confirm-handback'])
    assert apply_mod.main() == 0
    child = next(n for n in remote.issues if n != 101)
    assert remote.linked == [child]
    settled = _decision() + '\n'
    remote.issues[101]['comments'].append({'body': settled, 'createdAt': '2026-01-04T00:00:00Z'})
    parent = _entry(number=101, add_labels=['agent-bail: epic'], decision_comment=settled, existing_children=[child],
                    comment='Backlog refinement: settled coordination.',
                    expected_body_sha256=hashlib.sha256(remote.issues[101]['body'].encode()).hexdigest())
    carried = _entry(number=child, add_labels=labels, handback_parent=101, body=None, comment=None,
                     expected_body_sha256=hashlib.sha256(remote.issues[child]['body'].encode()).hexdigest())
    follow_up = tmp_path / 'follow-up.json'
    follow_up.write_text(json.dumps({'issues': [parent, carried]}))
    before = json.dumps(remote.issues[child])
    mutations = len(remote.mutations)
    monkeypatch.setattr('sys.argv', ['apply-plan.py', str(follow_up), '--apply', '--confirm-summary',
                                     '--confirm-handback', '--existing-child-plan', str(original)])
    assert apply_mod.main() == 0
    assert json.dumps(remote.issues[child]) == before
    assert remote.mutations[mutations:] == [(101, 'comment')]


@pytest.mark.parametrize('skill', ['grill', 'product-grill', 'backlog-refinement'])
def test_skill_text_names_the_bails_a_later_pass_preserves(skill: str) -> None:
    text = ' '.join((REPO_ROOT / 'prompts/skills' / skill / 'SKILL.md').read_text().split())
    assert all(bail in text for bail in ('agent-bail: epic', '`open-decision`', '`spec-gap`'))
    assert 'Owed to #<child>: <change>' in text
    assert 'out of date' in text
    assert 'newer than' in text
    assert 'latest decision comment' not in text.split('Owed to #<child>: <change>')[1]


PRIOR_BAIL = 'agent-bail: credential-gate'


def _split_bail_carrying_parent(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> tuple[SplitThenHandbackRemote, Path, int]:
    """Split a parent that carries its own bail and interview; each child inherits the bail."""
    split_decision = _decision('split')
    assessment = {k: v for k, v in _entry(add_labels=[PRIOR_BAIL], comment='Backlog refinement: child excluded.').items()
                  if k != 'number'}
    split = {'issues': [_entry(number=101, add_labels=['agent-bail: epic'], decision_comment=split_decision,
                               children=[{'key': 'part', 'title': 'Bounded part', 'body': 'Part spec.',
                                          'assessment': assessment}])]}
    original = tmp_path / 'split.json'
    original.write_text(json.dumps(split))
    remote = SplitThenHandbackRemote(
        {101: {'state': 'OPEN', 'body': 'Coordination contract.\n', 'assignees': [],
               'labels': [{'name': 'agent: refined'}, {'name': PRIOR_BAIL}, {'name': 'needs: grill'}],
               'comments': [{'body': split_decision, 'createdAt': '2026-01-02T00:00:00Z'}]}},
        Path(str(tmp_path / 'follow-up.json') + '.existing-handback.json'))
    monkeypatch.setattr(apply_mod, 'gh', remote)
    monkeypatch.setattr(apply_mod, 'repo_root', lambda: str(tmp_path))
    monkeypatch.setattr(apply_mod, 'load_config', lambda root: _config(apply_mod))
    monkeypatch.setattr('sys.argv', ['apply-plan.py', str(original), '--apply', '--confirm-summary', '--confirm-handback'])
    assert apply_mod.main() == 0
    child = next(n for n in remote.issues if n != 101)
    return remote, original, child


def _follow_up_plan(remote: SplitThenHandbackRemote, tmp_path: Path, child: int) -> Path:
    settled = _decision() + '\n'
    remote.issues[101]['comments'].append({'body': settled, 'createdAt': '2026-01-04T00:00:00Z'})
    marker = re.search(r'<!-- refinement-child\b.*?-->', remote.issues[child]['body'])
    assert marker
    parent = _entry(number=101, add_labels=['agent-bail: epic'], decision_comment=settled, existing_children=[child],
                    comment='Backlog refinement: settled coordination.',
                    expected_body_sha256=hashlib.sha256(remote.issues[101]['body'].encode()).hexdigest())
    revised = _entry(number=child, add_labels=[PRIOR_BAIL], handback_parent=101,
                     comment='Backlog refinement: revised part, still excluded.',
                     body='Revised part spec.\n\n' + marker.group(0) + '\n',
                     expected_body_sha256=hashlib.sha256(remote.issues[child]['body'].encode()).hexdigest())
    follow_up = tmp_path / 'follow-up.json'
    follow_up.write_text(json.dumps({'issues': [parent, revised]}))
    return follow_up


def _names(remote: SplitThenHandbackRemote, number: int) -> set[str]:
    return {x['name'] for x in remote.issues[number]['labels']}


def test_split_moves_the_parent_exclusion_to_its_children_and_the_next_handback_validates(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    remote, original, child = _split_bail_carrying_parent(apply_mod, monkeypatch, tmp_path)
    assert _names(remote, 101) == {'agent: refined', 'agent-bail: epic'}
    assert PRIOR_BAIL in _names(remote, child)
    follow_up = _follow_up_plan(remote, tmp_path, child)
    monkeypatch.setattr('sys.argv', ['apply-plan.py', '--preflight-parent', '101'])
    assert apply_mod.main() == 0
    monkeypatch.setattr('sys.argv', ['apply-plan.py', str(follow_up), '--apply', '--confirm-summary',
                                     '--confirm-handback', '--existing-child-plan', str(original)])
    assert apply_mod.main() == 0
    assert _names(remote, 101) == {'agent: refined', 'agent-bail: epic'}
    assert remote.issues[child]['body'].startswith('Revised part spec.')
    assert remote.mutations[-1] == (101, 'comment')


def test_split_parent_with_a_second_bail_is_refused_before_any_lock_or_write(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    remote, original, child = _split_bail_carrying_parent(apply_mod, monkeypatch, tmp_path)
    remote.issues[101]['labels'].append({'name': PRIOR_BAIL})
    follow_up = _follow_up_plan(remote, tmp_path, child)
    remediation = (f"#101: split parent carries 'agent-bail: epic' plus {PRIOR_BAIL!r}; remove {PRIOR_BAIL!r} "
                   "from #101 after confirming each child carries it, then rerun")
    mutations = remote.mutations[:]
    capsys.readouterr()
    for argv in (['--preflight-parent', '101'],
                 [str(follow_up), '--existing-child-plan', str(original)],
                 [str(follow_up), '--apply', '--confirm-summary', '--confirm-handback', '--existing-child-plan', str(original)]):
        monkeypatch.setattr('sys.argv', ['apply-plan.py', *argv])
        with pytest.raises(SystemExit) as exc:
            apply_mod.main()
        assert exc.value.code == 1
        assert remediation in capsys.readouterr().err
    assert remote.mutations == mutations
    assert not Path(str(follow_up) + '.apply.lock').exists()
    assert not Path(str(follow_up) + '.existing-handback.json').exists()
    assert not Path(str(follow_up) + '.applied.json').exists()


def test_split_parent_preflight_ignores_the_hold_label(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    remote, _, _ = _split_bail_carrying_parent(apply_mod, monkeypatch, tmp_path)
    remote.issues[101]['labels'].append({'name': 'agent-bail: grill-review'})
    monkeypatch.setattr('sys.argv', ['apply-plan.py', '--preflight-parent', '101'])
    assert apply_mod.main() == 0
    assert apply_mod.split_parent_conflict(7, {'agent-bail: grill-review', PRIOR_BAIL}) is None


def test_resumed_preview_checks_completed_parent_for_a_second_bail(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _, path, original, remote = _existing_child_setup(apply_mod, monkeypatch, tmp_path)
    assert apply_mod.main() == 0
    mutations = remote.mutations[:]
    remote.issues[101]['labels'].append({'name': PRIOR_BAIL})
    monkeypatch.setattr('sys.argv', ['apply-plan.py', str(path), '--existing-child-plan', str(original)])
    with pytest.raises(SystemExit):
        apply_mod.main()
    assert 'after confirming each child carries it' in capsys.readouterr().err
    assert remote.mutations == mutations


def test_apply_guard_uses_the_configured_hold_for_parent_bails(
    apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    plan, path, original, remote = _existing_child_setup(apply_mod, monkeypatch, tmp_path)
    config = _config(apply_mod, hold_label='agent-bail: custom-hold')
    remote.issues[101]['labels'].append({'name': config.hold_label})
    handback = apply_mod.ExistingHandback(plan, str(path), [str(original)], config, set())
    remote.issues[101]['labels'].append({'name': apply_mod.DEFAULT_HOLD_LABEL})
    with pytest.raises(SystemExit):
        handback.guard()
    assert f"remove {apply_mod.DEFAULT_HOLD_LABEL!r} from #101" in capsys.readouterr().err
    assert remote.mutations == []


@pytest.mark.parametrize('argv', [
    [], ['plan.json', '--preflight-parent', '101'], ['--preflight-parent', '0'],
    ['--preflight-parent', '101', '--apply'], ['--preflight-parent', '101', '--confirm-summary'],
    ['--preflight-parent', '101', '--confirm-handback'], ['--preflight-parent', '101', '--confirm-close', '101'],
    ['--preflight-parent', '101', '--confirm-split', '101'],
])
def test_preflight_parent_usage_is_exclusive(apply_mod: ModuleType, monkeypatch: pytest.MonkeyPatch, argv: list[str]) -> None:
    monkeypatch.setattr('sys.argv', ['apply-plan.py', *argv])
    with pytest.raises(SystemExit) as exc:
        apply_mod.parse_args()
    assert exc.value.code == 2


@pytest.mark.parametrize('source', ['grill/SKILL.md', 'product-grill/SKILL.md', 'hgrill/SKILL.md',
                                    'backlog-refinement/core-rubric.md'])
def test_skill_text_moves_a_split_parents_exclusion_to_its_children(source: str) -> None:
    text = ' '.join((REPO_ROOT / 'prompts/skills' / source).read_text().split())
    assert "A split moves the parent's exclusion to its children" in text
    assert 'pre-split bail' in text
    if source in ('hgrill/SKILL.md', 'backlog-refinement/core-rubric.md'):
        assert 'apply-plan.py --preflight-parent <n>' in text
