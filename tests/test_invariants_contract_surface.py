"""The repo-owned invariant contract stays out of every sync destination."""

from __future__ import annotations

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.fast
def test_no_sync_target_writes_under_review() -> None:
    manifest = (ROOT / "scripts/sync-targets.yml").read_text(encoding="utf-8")
    # `.review/addendum.local.md` and `.review/invariants.json` are consumer-owned:
    # nothing upstream may write there, so the manifest never names the directory.
    assert ".review/" not in manifest
    assert ".review/**" not in manifest


@pytest.mark.fast
def test_the_learning_loop_documents_the_fourth_layer() -> None:
    body = (ROOT / "docs/review-learning-loop.md").read_text(encoding="utf-8")
    assert "## The fourth layer: executable invariants" in body
    assert "`kind` is `command`, the deterministic option." in body
    # Every workflow entry links to this section by anchor.
    herdr = (ROOT / "prompts/references/herdr.md").read_text(encoding="utf-8")
    assert "review-learning-loop.md#the-fourth-layer-executable-invariants" in herdr


@pytest.mark.fast
@pytest.mark.parametrize("root", (".claude", ".codex", ".agents"))
def test_every_workflow_entry_uses_the_shared_receipt_check(root: str) -> None:
    herdr = (ROOT / root / "references/herdr.md").read_text(encoding="utf-8")
    assert (
        "invariants check --repo <repo> --pr <n> --base <target tip> --head <full head> [--ship]"
        in herdr
    )
    assert "Never run `approve` or write an approval yourself" in herdr
    horch = (ROOT / root / "skills/horch/SKILL.md").read_text(encoding="utf-8")
    # Build before BUILD-PR, review-chain entry, and the ship gate.
    assert (
        horch.count("[Invariant gate](../../references/herdr.md#invariant-gate)") == 3
    )
    assert "with `--ship` passes at that head" in horch
    hreview = (ROOT / root / "skills/hreview/SKILL.md").read_text(encoding="utf-8")
    assert (
        "[Invariant gate](../../references/herdr.md#invariant-gate) at this head with `$L`"
        in hreview
    )
    critique = (ROOT / root / "skills/critique/SKILL.md").read_text(encoding="utf-8")
    assert "## Invariant report audit" in critique
    loop = (ROOT / root / "skills/agent-loop/scripts/agent-loop.sh").read_text(
        encoding="utf-8"
    )
    assert 'node "$REVIEW_LEDGER" invariants check --repo "$GH_REPO"' in loop
    gate = loop.index('invariant_gate "$initial_base_sha" "$initial_pr_sha"')
    assert loop.index('open_draft_pr "$SELECTED_ID" "$branch"') < gate
    assert loop.index("if human_glance_gate ", gate) < loop.index(
        "\n    run_review_convergence 1"
    )
    assert gate < loop.index("\n    run_review_convergence 1")
