"""The human-glance outcome: gated before the chain, labelled on the PR.

A docs/config-only range must leave every review entry point before that entry
point can produce a side effect — a draft PR, a ledger result, an attestation, a
tier or refactor marker, or a telemetry record. These tests hold the prompt
surface and the label workflow to that ordering, because the ordering is the
whole feature: a gate that runs after the PR is opened has already spent what it
was meant to save.
"""

from __future__ import annotations

from pathlib import Path
import re
from typing import Any

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[1]

GATE_HEADING = "## Step 0: Human-glance gate"

# Every entry point named by the workflow's "Human glance" section, per root.
ENTRY_POINTS = [
    (".claude", "critique"),
    (".claude", "deepcritique"),
    (".claude", "refactorpass"),
    (".claude", "reviewit"),
    (".claude", "codex-review"),
    (".codex", "critique"),
    (".codex", "deepcritique"),
    (".codex", "pr-critique"),
    (".codex", "refactorpass"),
    (".codex", "reviewit"),
    (".agents", "critique"),
    (".agents", "deepcritique"),
    (".agents", "pr-critique"),
    (".agents", "refactorpass"),
    (".agents", "reviewit"),
]

HARNESS_ROOTS = [".claude", ".codex", ".agents"]


@pytest.mark.parametrize("root", HARNESS_ROOTS)
def test_zero_file_policy_requires_complete_local_remote_and_lifecycle_evidence(root: str) -> None:
    body = " ".join((ROOT / root / "REVIEW_WORKFLOW.md").read_text().split())
    rule = body.split("**Verified zero-file comparison.**", 1)[1].split(
        'When the output has `"skip": true` and a non-empty', 1
    )[0]
    for requirement in (
        "successful, complete classification",
        '`"skip": true`',
        "`classifications: []`",
        "`dependencyPaths: []`",
        "`reviewSignificantFiles: 0`",
        "every `files` count zero",
        "fetch the base and head refs successfully",
        "classify that exact committed range",
        "`git diff --name-status <merge-base sha> <head sha>` to exit 0 with empty stdout",
        "binary, mode-only, rename and other nonempty file diffs retain normal routing",
        "failed commands, incomplete history or unavailable reads are blocks",
        "state,headRefOid,baseRefName,baseRefOid,changedFiles",
        "`changedFiles: 0`",
        "base SHA equal to the fetched refs",
        "local HEAD must equal that head",
        "only `none` qualifies",
        "active runs stay with their controller",
        "foreign, ended or transitioned runs keep their existing ownership, restart and scope restrictions",
        "without a chain, auto-glance, roster",
        "no AI content review needed",
        "Immediately before merge, including after any CI wait, repeat the complete verification",
        "same head and base SHAs",
        "normal CI, mergeability, tests and repository-authority gates",
        "`git merge-tree --write-tree <base sha> <head sha>` to exit 0 with a tree equal to `git rev-parse <base sha>^{tree}`",
        "with several merge bases, an empty diff against one of them does not show",
        "Validate that the prospective merge preserves the target/integration tree",
        "record the target tree and candidate merge tree, require equal trees",
        "validate the resulting tree after merge",
        "For an ancestry-only repair, also record the intended ancestor commits",
        "require them reachable from the candidate merge",
        "validate the resulting ancestry after merge",
        "no restart, merge or deployment authority",
        "`<base sha>` is the fetched base-branch tip",
        "never the `$base_sha` merge base",
        "`git rev-list <base sha>..<head sha>`",
        "a merge commit, a commit that changes no files against its first parent, or an intended ancestor",
        "any other commit blocks shipping",
    ):
        assert requirement in rule, requirement
    assert (
        "An empty merge-base diff that fails verification while the PR-wide lifecycle is `none`, or with no PR,"
        in body
    )
    assert "blocks this range's path: report the block and start no chain or auto-glance, and do not ship" in body
    assert "An empty range or a classifier that cannot run is not human glance" not in body


@pytest.mark.parametrize("root,skill", ENTRY_POINTS, ids=lambda v: str(v))
def test_direct_review_entries_return_on_verified_zero_files(root: str, skill: str) -> None:
    body = " ".join(_skill(root, skill).split())
    gate = body.split(GATE_HEADING, 1)[1].split("## ", 1)[0]
    assert "**Verified zero-file comparison** first" in gate
    assert "return without a chain or auto-glance" in gate
    assert "existing run is not bypassed by an empty diff" in gate
    assert "Failed or unavailable reads block this route" in gate
    assert "An empty range that fails verification with no existing run reports the block and stops" in gate
    assert gate.index("**Verified zero-file comparison**") < gate.index("Continue when")

# Side effects the gate must precede. Each is named in the gate's own text, so
# a rewrite that quietly drops one from the ordering fails here.
GATED_SIDE_EFFECTS = (
    "draft PR",
    "ledger result",
    "attestation",
    "tier or refactor marker",
    "telemetry record",
)


def _skill(root: str, skill: str) -> str:
    return (ROOT / root / "skills" / skill / "SKILL.md").read_text(encoding="utf-8")


@pytest.mark.parametrize("root,skill", ENTRY_POINTS, ids=lambda v: str(v))
def test_the_gate_is_the_first_section_of_every_entry_point(root: str, skill: str) -> None:
    body = _skill(root, skill)
    sections = re.findall(r"^## .*$", body, re.M)
    assert sections, f"{root}/{skill} has no sections"
    if skill in ("critique", "deepcritique", "refactorpass"):
        assert sections[:2] == ["## Reviewer environment preflight — hard stop", GATE_HEADING]
    else:
        assert sections[0] == GATE_HEADING


@pytest.mark.parametrize("root,skill", ENTRY_POINTS, ids=lambda v: str(v))
def test_the_gate_stops_before_each_side_effect(root: str, skill: str) -> None:
    body = _skill(root, skill)
    gate = " ".join(body.split(GATE_HEADING, 1)[1].split("\n## ", 1)[0].split())
    for effect in GATED_SIDE_EFFECTS:
        assert effect in gate, f"{root}/{skill} gate does not name {effect!r}"
    assert "Human glance" in gate


@pytest.mark.parametrize("root,skill", ENTRY_POINTS, ids=lambda v: str(v))
def test_no_entry_point_keeps_an_in_chain_skip(root: str, skill: str) -> None:
    """The in-chain skip is unreachable now; leaving it invites a second answer."""
    body = _skill(root, skill)
    assert "docs/config-only skip" not in body
    assert "Skip docs/config-only" not in body
    assert "`skipped`" not in body, (
        f"{root}/{skill} still routes a changeset to a skipped telemetry record"
    )


@pytest.mark.parametrize("root", HARNESS_ROOTS)
def test_the_workflow_defines_human_glance_ahead_of_the_tier(root: str) -> None:
    body = (ROOT / root / "REVIEW_WORKFLOW.md").read_text(encoding="utf-8")
    assert "### Human glance" in body
    assert body.index("### Human glance") < body.index("### What sets the tier")
    assert "classify-changeset" in body
    assert (
        "Human glance: N docs/config files, no review-significant changes — "
        "read the diff and merge. No review chain run." in body
    )
    # The override and the controller carve-out are the only two ways past it.
    assert "trigger 6" in body.split("### Human glance", 1)[1]
    assert "AGENT_LOOP_REVIEW_RESULT_FILE" in body.split("### Human glance", 1)[1]


@pytest.mark.parametrize("root,skill", ENTRY_POINTS, ids=lambda v: str(v))
def test_the_gate_stops_on_a_small_change(root: str, skill: str) -> None:
    body = _skill(root, skill)
    gate = " ".join(body.split(GATE_HEADING, 1)[1].split("\n## ", 1)[0].split())
    assert (
        "On `smallChange: true`, print that section's small-change recommendation "
        "and stop the same way." in gate
    )
    assert "and is neither a small change nor a dependency update" in gate
    assert "overrode a small-change recommendation" in gate
    # A relay already under way is not stopped by a later session's gate.
    assert "when a small change's open PR already carries a tier marker" in gate


@pytest.mark.parametrize("root", HARNESS_ROOTS)
def test_the_workflow_recommends_a_glance_for_a_small_change(root: str) -> None:
    body = " ".join((ROOT / root / "REVIEW_WORKFLOW.md").read_text(encoding="utf-8").split())
    gate = body.split("### Human glance", 1)[1].split("### What sets the tier", 1)[0]
    assert '`"smallChange": true`' in gate
    assert (
        "Human glance recommended: N changed lines of code or config and T of tests "
        "in M files. Triggers: <matched triggers, or none>. Read the diff and merge, "
        "or ask for the review chain to run." in gate
    )
    # Test lines sit outside the limit, so the line reports them.
    assert "T as `linesChanged.test`" in gate
    # The override runs the chain without selecting Deep, whenever it was asked.
    assert "the request is trigger 6 only when it asks for a deep review. The same holds" in gate
    assert "For a range with no review-significant file, that request is trigger 6" in gate
    # The human who asks for an automatic chain is there to answer.
    assert (
        "applies this gate in full, small-change recommendation included, before it "
        "starts the runner" in gate
    )
    # No human acts on a recommendation inside agent-loop.
    assert "so it gates on `skip` and `dependencyUpdate` alone and ignores `smallChange`" in gate
    # A recommendation never supplies merge authority.
    assert "No human-glance recommendation authorizes a merge." in gate


@pytest.mark.parametrize("root,skill", ENTRY_POINTS, ids=lambda v: str(v))
def test_the_gate_routes_a_dependency_update_to_the_analysis(root: str, skill: str) -> None:
    body = _skill(root, skill)
    gate = " ".join(body.split(GATE_HEADING, 1)[1].split("\n## ", 1)[0].split())
    assert "On `dependencyUpdate: true`" in gate
    assert "dep-analysis" in gate
    assert "no review chain runs on a dependency update, whatever the tier marker or skill name" in gate
    # Direct and standing human requests persist across invocation boundaries.
    assert "current or previously applied `review: full` label" in gate
    assert "matching always-Deep repository tier extension" in gate
    assert "label removal alone does not cancel it" in gate
    assert "classify again with `--force-review` and continue as for a mixed range" in gate
    # The dependency route is decided before anything that would continue the chain.
    assert gate.index("On `dependencyUpdate: true`") < gate.index("Continue when")
    assert "the range is mixed: continue for the code" in gate
    assert "Routine dependency updates" not in gate


@pytest.mark.parametrize("root", HARNESS_ROOTS)
def test_the_workflow_gives_a_dependency_update_no_chain(root: str) -> None:
    body = " ".join((ROOT / root / "REVIEW_WORKFLOW.md").read_text(encoding="utf-8").split())
    assert "**Routine dependency updates.**" not in body
    rule = body.split("**Dependency updates.**", 1)[1].split(
        "No human-glance recommendation authorizes a merge.", 1
    )[0]
    for requirement in (
        '`"dependencyUpdate": true`',
        "No review chain runs on it",
        "unless the dependency review override below applies",
        "Dependency update: N dependency files, no review chain.",
        "is **mixed**",
        "leave the dependency files to the analysis, except under the dependency review override",
        "the session that ends the run",
        "at the converged head before marking the PR ready",
        "<!-- dependency-analysis:v1 head=<sha> verdict=<clear|gaps|broken|blocked> -->",
        "requires `verdict=clear` at the exact current head",
        "separate issue documenting the test and telemetry gaps",
    ):
        assert requirement in rule, requirement
    tier = body.split("### What does not set the tier", 1)[1]
    assert "**Dependency updates take no tier.**" in tier
    # An explicit request on a dependency update is the dependency review override.
    assert "on a dependency update, that request is the dependency review override below" in body
    override = body.split("**Dependency review override.**", 1)[1].split("- **Small-change override.**", 1)[0]
    for requirement in (
        "best-effort heuristic",
        "the open PR carries the `review: full` label",
        "complete paginated label-event history",
        "Label removal alone never revokes the request",
        "always-Deep surface",
        "takes precedence over dependency routing",
        "classify again with `--force-review`",
        '`"dependencyReviewForced": true`',
        "with `dependencyPaths` kept",
        "those files can set the tier",
        "still covers `dependencyPaths` at the converged head",
        "A session never adds the label or the flag on its own reading of the diff",
    ):
        assert requirement in override, requirement


@pytest.mark.parametrize("root", HARNESS_ROOTS)
def test_dependency_evidence_rejects_edits_before_ready_or_shipping(root: str) -> None:
    workflow = " ".join((ROOT / root / "REVIEW_WORKFLOW.md").read_text().split())
    evidence = workflow.split("The analysis records its outcome", 1)[1].split(
        "No human-glance recommendation", 1
    )[0]
    assert "including `author`, `body`, `createdAt` and `lastEditedAt`" in evidence
    assert "Select that actor's latest analysis comment before" in evidence
    assert "`lastEditedAt` to be null" in evidence
    assert "never fall back to an older report" in evidence
    assert "immediately before readiness or shipping" in evidence
    analysis = " ".join(_skill(root, "dep-analysis").split())
    ready = analysis.split("### 7. Ready", 1)[1]
    assert "label-event history and tier extensions" in ready
    assert "unedited exact-head `clear` report" in ready
    for skill in ("horch", "hreview"):
        consumer = " ".join(_skill(root, skill).split())
        assert "lastEditedAt" in consumer
        assert "durable" in consumer


@pytest.mark.parametrize("root", HARNESS_ROOTS)
def test_gap_fix_pr_takes_the_review_route_and_is_handed_back(root: str) -> None:
    analysis = " ".join(_skill(root, "dep-analysis").split())
    fix = analysis.split("### 6. Fix test gaps", 1)[1].split("### 7. Ready", 1)[0]
    for requirement in (
        "Runs only on verdict `gaps`",
        "step 1 reported `\"dependencyUpdate\": true`",
        "`--no-fix`",
        "A missing signal, or a test that needs a change to product code",
        "no other open PR (besides `<pr>`) already updates these dependencies or claims the issue",
        "before running any package manager install or lifecycle script",
        "never hand-edit a lockfile",
        "must fail at the base and pass with the fix",
        '`node $L classify-changeset --base "$fix_base_sha" --head "$(git rev-parse HEAD)"`',
        "Every file in `classifications` must be in `dependencyPaths` or have `class: \"test\"`",
        "Inspect each non-dependency file's diff to confirm it changes only tests",
        "a test-class path can contain configuration, product code or test tooling",
        "The whole-range `smallChangeLines` includes dependency manifest changes, so it is not an eligibility check",
        "`gh pr create --draft --base <base-branch>`",
        "`Closes #<issue>`",
        "This skill does not review, mark ready or merge the fix PR",
        "takes the normal review route",
        "DEP-FIX-PR: <fix pr number> <fix head sha> issue=<issue number> supersedes=<analysed pr number>",
    ):
        assert requirement in fix, requirement
    rules = analysis.split("## Rules", 1)[1]
    assert "No merge." in rules
    assert "belong to its review chain and the orchestrator" in rules
    horch = " ".join(_skill(root, "horch").split())
    assert "Once the herder is `done` or `idle`, a dependency analysis at `gaps` whose pane prints a `DEP-FIX-PR: <fix> <head> issue=<i> supersedes=<n>` line" in horch
    assert "`isCrossRepository: false`" in horch
    assert "start a review chain for it as for any PR" in horch
    assert "Leave `<n>` unshipped" in horch
    hreview = " ".join(_skill(root, "hreview").split())
    assert "end this PR's final report with its `DEP-FIX-PR` line" in hreview
    assert "Start no chain for the fix PR in this invocation" in hreview


@pytest.mark.parametrize("root", HARNESS_ROOTS)
def test_first_party_review_evidence_precedes_installation(root: str) -> None:
    body = " ".join(_skill(root, "dep-analysis").split())
    preflight, tests = body.split("### 3. Tests", 1)
    assert "exact target SHA or artifact's source commit" in preflight
    assert "reviewed or explicitly accepted by a human" in preflight
    assert "source-to-artifact binding" in preflight
    assert "Missing or inaccessible evidence blocks the analysis before installation" in preflight
    assert "could not establish required first-party review evidence" in tests
    assert "`clear` — no provenance change, required first-party review evidence established" in body
    herder = " ".join(_skill(root, "hreview").split())
    assert "provenance and first-party review evidence checks" in herder


@pytest.mark.parametrize("root", HARNESS_ROOTS)
def test_sha_pins_need_containment_in_a_ref_fetched_from_upstream(root: str) -> None:
    body = " ".join(_skill(root, "dep-analysis").split())
    preflight = body.split("### 3. Tests", 1)[0]
    provenance = preflight.split("**Provenance.**", 1)[1].split("**First-party review evidence.**", 1)[0]
    assert (
        "Any of these is a provenance change. So is an Actions or submodule SHA pin whose upstream containment"
        " is not proven." in provenance
    )
    assert "a relative URL resolved against this repository's remote URL" in provenance
    assert "Before running any command below, require a URL that starts with `https://`, `ssh://` or `git@`" in provenance
    assert "a SHA of 40 or 64 hex digits, and only letters, digits and `._/:@~+-` in every value" in provenance
    assert "A value that fails is never run, and containment is unproven." in provenance
    assert "`.gitmodules` `branch` is `refs/heads/<branch>`, never a tag" in provenance
    assert "`branch = .` is `<base-branch>`, the superproject branch the pin lands on" in provenance
    assert "`git ls-remote -- <url> refs/heads/<name> refs/tags/<name>` prints exactly" in provenance
    assert (
        "A named ref printed under both or neither, or a `branch = .` whose base branch is unknown, is unidentified:"
        " containment is unproven, with no fallback." in provenance
    )
    assert "Record the object ID from the exact full ref in a successful `git ls-remote -- <url> <full-ref>` result" in provenance
    assert "Ignore suffix matches such as `refs/heads/refs/heads/v1`; without an exact match the ref is unidentified." in provenance
    assert (
        "In a new empty temporary repository, run `git fetch --no-tags -- <url> <full-ref>`, and require"
        " `git rev-parse FETCH_HEAD` to equal the recorded object ID before peeling any tag." in provenance
    )
    assert (
        "Only then run `git merge-base --is-ancestor <sha> FETCH_HEAD`; exit status 0 proves containment."
        " A failed command or a mismatch leaves containment unproven." in provenance
    )
    assert (
        "When the named ref is a tag and `git rev-parse 'FETCH_HEAD^{commit}'` is not `<sha>`, the label is unverified:"
        " say so in the report, and take from → to and what changed upstream from the commits between the old and new"
        " SHA, not from the label's release notes." in provenance
    )
    assert (
        "When the range replaces an old pin with a different SHA, establish the direction of the move after the"
        " checks above." in provenance
    )
    assert "fetch the old pin's validated ref first when `<old-sha>` is not in the temporary repository" in provenance
    assert "A newly added dependency, or an `<old-sha>` equal to `<sha>`, skips this check." in provenance
    assert "`git merge-base --is-ancestor <old-sha> <sha>` exits 0: a forward move." in provenance
    assert (
        "`git merge-base --is-ancestor <sha> <old-sha>` exits 0: a downgrade, which is a provenance change."
        in provenance
    )
    assert (
        "Both exit 1: the histories diverged, as separate release branches do. Compare the two version labels, each"
        " verified by its own tag peeling to its own SHA: a higher new version is a forward move, a lower one is a"
        " downgrade, and labels that are equal, missing, unverified or not comparable leave the direction unproven."
        in provenance
    )
    assert (
        "Any other result leaves the direction unproven. An unproven direction is also a provenance change."
        in provenance
    )
    assert (
        "A lookup by SHA through an API, `owner/repo@<sha>` or a commit page resolves across the fork network"
        in provenance
    )
    assert "`git ls-remote` lists ref tips only, so none of them is containment evidence" in provenance
    assert "reachable from the upstream tag or branch it names" not in body
    blocked = body.split("- `blocked` —", 1)[1].split("Post one PR comment", 1)[0]
    assert "a provenance change" in blocked
    assert (
        "a SHA pin with no proven upstream containment (including a pin that names no ref and is not on the upstream"
        " default branch), a downgrade, or a move whose direction is unproven" in blocked
    )


@pytest.mark.parametrize("root", HARNESS_ROOTS)
def test_a_pin_that_names_no_ref_is_checked_against_the_upstream_default_branch(root: str) -> None:
    body = " ".join(_skill(root, "dep-analysis").split())
    provenance = body.split("**Provenance.**", 1)[1].split("**First-party review evidence.**", 1)[0]
    assert (
        "A submodule with no `branch`, or an action with no version comment, is checked against the upstream default"
        " branch: the `refs/heads/<branch>` on the `ref: … HEAD` line of `git ls-remote --symref -- <url> HEAD`."
        " With no such line, containment is unproven." in provenance
    )
    assert (
        "A commit not contained in that branch, such as one that exists only in a fork, is unproven; the report says"
        " that naming the branch or version that contains it is the way to clear it." in provenance
    )
    assert "So is a pin with no version comment or `branch`." not in provenance


@pytest.mark.parametrize("root", HARNESS_ROOTS)
def test_first_party_review_evidence_accepts_an_explicit_human_acceptance(root: str) -> None:
    body = " ".join(_skill(root, "dep-analysis").split())
    evidence = body.split("**First-party review evidence.**", 1)[1].split("**Who consumes it.**", 1)[0]
    assert (
        "Prefer an independent approving review on the upstream change by a human with write access to the upstream"
        " or this repository, as the forge reports it; link it and its covered commits." in evidence
    )
    assert (
        "Otherwise link a separate, explicit acceptance naming the exact target by a human with write access to this"
        " repository, even one who wrote the pin change or the upstream commits." in evidence
    )
    assert (
        "Opening the PR or writing the commits is not acceptance, a bot's or agent's acceptance does not count, and a"
        " session never writes one on a person's behalf." in evidence
    )
    assert "self-supplied" not in evidence


@pytest.mark.parametrize("root", HARNESS_ROOTS)
def test_the_dependency_analysis_skill_records_a_verdict_at_the_head(root: str) -> None:
    body = " ".join(_skill(root, "dep-analysis").split())
    assert "disable-model-invocation" not in body
    for requirement in (
        "### 2. What could break",
        "### 3. Tests",
        "### 4. Telemetry",
        "### 5. Report",
        "<!-- dependency-analysis:v1 head=<head sha> verdict=<clear|gaps|broken|blocked> -->",
        "opens an issue documenting each gap, to close before merge.",
        "the repository's own gate commands",
        "No review chain on a dependency update",
        "No merge.",
        "It writes no ledger run, roster, tier marker, attestation, or review telemetry record.",
    ):
        assert requirement in body, requirement


def test_the_small_change_limit_matches_the_documented_figure() -> None:
    source = (ROOT / "packages/review-ledger/src/changeset.ts").read_text(encoding="utf-8")
    assert "export const SMALL_CHANGE_LINE_LIMIT = 20;" in source
    workflows = (ROOT / "docs/workflows.md").read_text(encoding="utf-8")
    assert "fewer than 20 lines of code or configuration" in workflows


@pytest.mark.parametrize("root", HARNESS_ROOTS)
def test_agent_loop_gates_on_skip_alone(root: str) -> None:
    script = (ROOT / root / "skills/agent-loop/scripts/agent-loop.sh").read_text(
        encoding="utf-8"
    )
    assert "smallChange" not in script


@pytest.mark.parametrize("root", HARNESS_ROOTS)
def test_agent_loop_stops_a_dependency_update_before_review(root: str) -> None:
    script = (ROOT / root / "skills/agent-loop/scripts/agent-loop.sh").read_text(
        encoding="utf-8"
    )
    gate = script.split("human_glance_gate() {", 1)[1].split("\n}\n", 1)[0]
    # The dependency route is checked before the skip check can fall through.
    assert gate.index(".dependencyUpdate // false") < gate.index(".skip // false")
    assert "Run the dependency analysis (dep-analysis)." in script


@pytest.mark.parametrize("root", HARNESS_ROOTS)
def test_invoking_a_review_is_not_trigger_6(root: str) -> None:
    body = " ".join((ROOT / root / "REVIEW_WORKFLOW.md").read_text(encoding="utf-8").split())
    gate = body.split("### Human glance", 1)[1].split("### What sets the tier", 1)[0]
    assert 'or asking to "review this PR" or "run the review chain", is not that request' in gate
    # A session never argues its way past "skip": false; the classifier rule is fixed instead.
    assert 'A session does not overrule `"skip": false`' in gate
    assert "without asking for Deep is not this trigger" in body
    assert "so it adds no engines, repeats no steps, and does not select the Deep order" in body


@pytest.mark.parametrize("root", HARNESS_ROOTS)
def test_no_workflow_still_emits_a_skipped_pass(root: str) -> None:
    body = (ROOT / root / "REVIEW_WORKFLOW.md").read_text(encoding="utf-8")
    assert "Docs/config-only skip" not in body
    assert "## Skip Path" not in body


def test_the_protocol_names_human_glance_as_the_first_step() -> None:
    body = (ROOT / "packages/review-ledger/protocol/local-review-ledger.md").read_text(
        encoding="utf-8"
    )
    assert "**human glance**" in body
    assert "Every cleanup and adversarial lane skips docs/config-only" not in body
    # The record writer stays backward compatible for stored records.
    assert "still accepts `status=skipped`" in body


@pytest.mark.parametrize("root", HARNESS_ROOTS)
def test_agent_loop_classifies_before_its_first_review_round(root: str) -> None:
    script = (ROOT / root / "skills/agent-loop/scripts/agent-loop.sh").read_text(
        encoding="utf-8"
    )
    gate = script.index("if human_glance_gate ")
    assert gate < script.index("\n    run_review_convergence 1"), (
        f"{root} agent-loop runs a review round before classifying the range"
    )
    assert script.index("open_draft_pr \"$SELECTED_ID\"") < gate, (
        f"{root} agent-loop must leave the human a draft PR to read"
    )
    # An unreadable classification reviews rather than silently merging.
    assert "classify-changeset" in script
    assert "HUMAN_GLANCE_FILES" in script


# --- the synced label workflow ----------------------------------------------

WORKFLOW_PATH = ROOT / ".github/workflows/review-glance-label.yml"


def _label_workflow() -> dict[str, Any]:
    value = yaml.load(WORKFLOW_PATH.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    assert isinstance(value, dict)
    return value


def _label_steps() -> list[dict[str, Any]]:
    steps = _label_workflow()["jobs"]["classify"]["steps"]
    assert isinstance(steps, list)
    return steps


def _label_script() -> str:
    script = next(step["run"] for step in _label_steps() if "run" in step)
    assert isinstance(script, str)
    return script


def test_label_workflow_runs_on_pull_request_target_events() -> None:
    triggers = _label_workflow()["on"]
    assert set(triggers) == {"pull_request_target"}
    assert triggers["pull_request_target"]["types"] == [
        "opened",
        "synchronize",
        "reopened",
    ]


def test_label_workflow_holds_only_the_permissions_it_uses() -> None:
    assert _label_workflow()["permissions"] == {
        "contents": "read",
        "pull-requests": "write",
    }


def test_label_workflow_checks_out_the_base_and_never_the_head() -> None:
    checkout = next(
        step for step in _label_steps() if step.get("uses", "").startswith("actions/checkout@")
    )
    assert checkout["with"]["ref"] == "${{ github.event.pull_request.base.sha }}"
    assert checkout["with"]["persist-credentials"] == "false"
    body = WORKFLOW_PATH.read_text(encoding="utf-8")
    assert "pull_request.head" not in body, (
        "a pull_request_target job holding a write token must never resolve the PR head ref"
    )


def test_label_workflow_pins_every_action_to_a_sha() -> None:
    # Read the file, not the parsed step: the version tag lives in a comment.
    uses_lines = [
        line.strip()
        for line in WORKFLOW_PATH.read_text(encoding="utf-8").splitlines()
        if "uses:" in line
    ]
    assert uses_lines
    for line in uses_lines:
        assert re.search(r"@[0-9a-f]{40} # \S", line), f"{line} is not SHA-pinned with its version"


def test_label_workflow_interpolates_no_pull_request_authored_text() -> None:
    """Expressions may reach the script only through env, and only trusted ones."""
    script = _label_script()
    assert "${{" not in script
    env = next(step for step in _label_steps() if "run" in step)["env"]
    for value in env.values():
        if "${{" not in value:
            continue
        assert re.fullmatch(
            r"\$\{\{ (secrets\.GITHUB_TOKEN|github\.repository|github\.event\.pull_request\.number) \}\}",
            value,
        ), f"{value} is not a trusted expression"


def test_label_workflow_probes_every_harness_classifier() -> None:
    script = _label_script()
    for root in HARNESS_ROOTS:
        assert f"{root}/skills/critique/scripts/review-ledger.js" in script


def test_label_workflow_fails_closed_on_every_unclassified_path() -> None:
    """A missing classifier, a failed diff fetch, and a failed run all unlabel."""
    script = _label_script()
    blocks = [
        block
        for block in script.split("\n\n")
        if "::notice::" in block and "exit 0" in block
    ]
    assert len(blocks) == 3, "expected the three fail-closed branches"
    for block in blocks:
        assert "remove_label" in block
        assert "add_label" not in block
    assert 'if [ "$skip" = true ] && [ "$files" -gt 0 ]; then' in script


def test_label_workflow_is_synced_to_consumers_with_an_opt_out() -> None:
    manifest = yaml.safe_load((ROOT / "scripts/sync-targets.yml").read_text(encoding="utf-8"))
    destinations = {target["destination"] for target in manifest["shared"]["targets"]}
    assert ".github/workflows/review-glance-label.yml" in destinations
