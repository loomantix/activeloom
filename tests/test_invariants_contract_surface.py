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
    assert "`kind` is `command`, the deterministic option, or `classifier`" in body
    assert "### Classifier rules" in body
    assert "**YES means violated**" in body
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
    # Glance and auto-glance routing end a PR's path before step 9, and review
    # fixes move the head before the ready flip: both are gated too.
    link = "[Invariant gate](../../references/herdr.md#invariant-gate)"
    routing = hreview.index("before any glance, auto-glance, dependency or chain routing")
    early_gate = hreview.index(link)
    silent = hreview.index("For an explicit `--silent`")
    assert silent < hreview.index("node $L silent-pin", silent) < early_gate
    assert "verify `silent: true`" in hreview[silent:early_gate]
    assert hreview.rindex(link, 0, routing) < hreview.index("**`glance.auto` is `true`**")
    ship = hreview.index(f"{link} with `--ship` at `$head`")
    assert ship < hreview.index("Then run `gh pr ready <n>`")
    critique =(ROOT / root / "skills/critique/SKILL.md").read_text(encoding="utf-8")
    assert "## Invariant report audit" in critique
    loop = (ROOT / root / "skills/agent-loop/scripts/agent-loop.sh").read_text(
        encoding="utf-8"
    )
    # The codex copy's contract v4 runs every ledger call through the
    # base-pinned runtime; the gate must not fall back to the checkout's copy.
    runner = "run_review_ledger" if root == ".codex" else 'node "$REVIEW_LEDGER"'
    assert f'{runner} invariants check --repo "$GH_REPO"' in loop
    assert (root == ".codex") != ('node "$REVIEW_LEDGER" invariants check' in loop)
    gate = loop.index('invariant_gate "$initial_base_sha" "$initial_pr_sha"')
    assert loop.index('open_draft_pr "$SELECTED_ID" "$branch"') < gate
    assert loop.index("if human_glance_gate ", gate) < loop.index(
        "\n    run_review_convergence 1"
    )
    assert gate < loop.index("\n    run_review_convergence 1")


@pytest.mark.fast
@pytest.mark.parametrize("root", (".claude", ".codex", ".agents"))
def test_agent_loop_gates_the_head_it_marks_ready(root: str) -> None:
    loop = (ROOT / root / "skills/agent-loop/scripts/agent-loop.sh").read_text(
        encoding="utf-8"
    )
    start = loop.index("\nfinalize_pr() {")
    body = loop[start : loop.index("\n}\n", start)]
    gate = body.index('invariant_gate "$REVIEWED_BASE_SHA" "$final_sha" --ship')
    # Review rounds can push fixes after the draft-open check: the head that
    # becomes ready is gated before the finalizing checkpoint and the flip.
    assert gate < body.index("update_run_state finalizing")
    assert gate < body.index('gh pr ready "$AGENT_LOOP_PR_NUMBER"')
    assert '--head "$head_sha" "${@:3}"' in loop


@pytest.mark.fast
@pytest.mark.parametrize("root", (".claude", ".codex", ".agents"))
def test_agent_loop_resume_runs_invariant_gate_before_human_glance(root: str) -> None:
    loop = (ROOT / root / "skills/agent-loop/scripts/agent-loop.sh").read_text(
        encoding="utf-8"
    )
    start = loop.index("\nresume_review_run() {")
    body = loop[start : loop.index("\n}\n", start)]
    gate = body.index('invariant_gate "$resume_base_sha" "$current_head"')
    glance = body.index('stop_resumed_human_glance "$current_head"')
    assert gate < glance
    assert 'resume_base_sha="$(jq -er \'.baseSha\' <<<"$RESUME_STATE_JSON")"' in body
