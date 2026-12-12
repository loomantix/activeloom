"""The guardrail ladder and the two skills that point at it stay consistent."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
ROOTS = (".claude", ".codex", ".agents")
LADDER_URL = (
    "https://github.com/loomantix/activeloom/blob/main/docs/"
    "review-learning-loop.md#the-guardrail-ladder"
)


def _section(body: str, heading: str) -> str:
    start = body.index(f"\n{heading}\n")
    end = body.find("\n## ", start + len(heading) + 2)
    return body[start : end if end != -1 else len(body)]


@pytest.mark.fast
def test_the_ladder_names_four_rungs_in_order() -> None:
    body = (ROOT / "docs/review-learning-loop.md").read_text(encoding="utf-8")
    ladder = _section(body, "## The guardrail ladder")
    rungs = re.findall(r"^- \*\*(\w+)\*\* —", ladder, flags=re.MULTILINE)
    assert rungs == ["Structural", "Deterministic", "Classifier", "Prose"]
    # Named, not numbered: a later rung insertion must not renumber citations.
    assert not re.search(r"(?i)\brung \d", body)
    assert "`kind: command`" in ladder
    assert "`kind: classifier`" in ladder
    # The harvest step consults the ladder before the routing test.
    harvest = _section(body, "## The harvest step")
    assert harvest.index("#the-guardrail-ladder") < harvest.index("#the-routing-test")
    assert "**Prune on promotion.**" in _section(body, "## Hygiene")


@pytest.mark.fast
@pytest.mark.parametrize("root", ("prompts", *ROOTS))
def test_grill_carries_the_conditional_guardrail_check(root: str) -> None:
    body = (ROOT / root / "skills/grill/SKILL.md").read_text(encoding="utf-8")
    language = body.index("\n## Ubiquitous language\n")
    check = body.index("\n## Guardrail check\n")
    done = body.index("\n## Done\n")
    assert language < check < done


@pytest.mark.fast
@pytest.mark.parametrize("root", ("prompts", *ROOTS))
def test_rca_links_the_ladder_by_absolute_url(root: str) -> None:
    body = (ROOT / root / "skills/backlog-refinement/SKILL.md").read_text(
        encoding="utf-8"
    )
    step4 = next(
        line
        for line in body.splitlines()
        if line.startswith("4. **Loop-mechanics bail")
    )
    # docs/ is not synced, so a relative link would break in every consumer.
    assert f"({LADDER_URL})" in step4
    assert "**Rubric/loop change**" in step4
