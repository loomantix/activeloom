"""Each runtime-defect heuristic reaches every lens meant to carry it.

The heuristics are written once for Claude (a partial composed into the
`critique` brief, because the `pr-review-toolkit` lenses are plugin agents this
repository does not own) and by hand, in each file's own voice, into the Codex
and Gemini/Agy role files. Matching whole sentences would couple unrelated
wording across formats, so each heuristic carries a short anchor phrase and this
test checks the anchor arrives where the heuristic is meant to: the rendered
Claude brief under the right lens, the synced agent definition, both role
trees, and the rendered skills.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parent.parent
ROLE_ROOTS = (".codex", ".agents")
HARNESS_ROOTS = (".claude", ".codex", ".agents")

CAUSE_MASKING = "last diagnostic cause"
INHERITED_DEFAULT = "omitted override"
SILENT_PASS = "required assertion disappears"
RED_BEFORE_GREEN = "red-before-green evidence"
COMMENT_GUARDRAIL = "independently of comments"
SHARED_THRESHOLD = "share a counter or capacity"

# (lens, anchor) pairs as the grill settled them.
LENS_ANCHORS = (
    ("silent-failure-hunter", CAUSE_MASKING),
    ("silent-failure-hunter", COMMENT_GUARDRAIL),
    ("code-reviewer", INHERITED_DEFAULT),
    ("type-design-analyzer", INHERITED_DEFAULT),
    ("pr-test-analyzer", SILENT_PASS),
    ("pr-test-analyzer", RED_BEFORE_GREEN),
    ("pr-test-analyzer", COMMENT_GUARDRAIL),
)


def read(path: str) -> str:
    return (ROOT / path).read_text(encoding="utf-8")


def flat(text: str) -> str:
    return re.sub(r"\s+", " ", text)


def claude_phase1_bullets() -> list[str]:
    text = read(".claude/skills/critique/SKILL.md")
    start = text.index("## Phase 1: Select the review lenses")
    end = text.index("### Convergence rounds", start)
    return [flat(item) for item in text[start:end].split("\n- ")[1:]]


@pytest.mark.parametrize(("lens", "anchor"), LENS_ANCHORS)
def test_claude_critique_briefs_the_named_lens(lens: str, anchor: str) -> None:
    assert any(
        f"`{lens}`" in bullet and anchor in bullet
        for bullet in claude_phase1_bullets()
    ), f"{anchor!r} is not in a Phase 1 heuristic naming `{lens}`"


@pytest.mark.parametrize("root", ROLE_ROOTS)
@pytest.mark.parametrize(("lens", "anchor"), LENS_ANCHORS)
def test_role_file_carries_its_heuristic(root: str, lens: str, anchor: str) -> None:
    assert anchor in flat(read(f"{root}/references/roles/{lens}.md"))


@pytest.mark.parametrize("root", ROLE_ROOTS)
def test_red_before_green_advisory_is_deep_only(root: str) -> None:
    role = read(f"{root}/references/roles/pr-test-analyzer.md")
    assert f"Missing {RED_BEFORE_GREEN} (Deep reviews only)" in role


@pytest.mark.parametrize("root", ROLE_ROOTS)
@pytest.mark.parametrize(
    ("lens", "anchor"),
    [
        ("code-reviewer", CAUSE_MASKING),
        ("code-reviewer", SILENT_PASS),
        ("silent-failure-hunter", INHERITED_DEFAULT),
        ("pr-test-analyzer", CAUSE_MASKING),
        ("type-design-analyzer", SHARED_THRESHOLD),
    ],
)
def test_role_file_omits_heuristics_placed_elsewhere(
    root: str, lens: str, anchor: str
) -> None:
    assert anchor not in flat(read(f"{root}/references/roles/{lens}.md"))


def test_claude_code_reviewer_agent_carries_inherited_defaults() -> None:
    assert INHERITED_DEFAULT in flat(read(".claude/agents/code-reviewer.md"))


def test_shared_thresholds_stay_out_of_per_pr_lenses() -> None:
    assert SHARED_THRESHOLD not in flat(read(".claude/skills/critique/SKILL.md"))
    for root in ROLE_ROOTS:
        for role in (ROOT / root / "references/roles").glob("*.md"):
            assert SHARED_THRESHOLD not in flat(role.read_text(encoding="utf-8"))


@pytest.mark.parametrize("root", HARNESS_ROOTS)
def test_red_team_carries_masking_and_shared_thresholds(root: str) -> None:
    text = flat(read(f"{root}/skills/red-team/SKILL.md"))
    assert CAUSE_MASKING in text
    assert SHARED_THRESHOLD in text


@pytest.mark.parametrize("root", HARNESS_ROOTS)
@pytest.mark.parametrize("skill", ["diagnosing-bugs", "issues", "hloop"])
def test_builder_skills_record_red_before_green(root: str, skill: str) -> None:
    assert RED_BEFORE_GREEN in flat(read(f"{root}/skills/{skill}/SKILL.md"))
