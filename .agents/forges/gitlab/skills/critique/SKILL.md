---
name: critique
description: PR-first adversarial code review for Antigravity or Gemini CLI. Use after implementation or refactorpass on an open draft PR, especially when the user asks to critique, review hard, find bugs, or run the platform review chain. Posts verified findings inline before fixing, then replies and resolves. Lean mode runs the two highest-signal lanes; the deep matrix runs only when the resolved review tier is Deep.
---

# Critique

## Reviewer environment preflight — hard stop

When hreview supplies a binding, run the controller-supplied absolute `reviewer-entry.py enter`
command before following this skill and follow its bound skill from the candidate cwd, unless you are
already following that skill's entered text. Each nested lane gets its own `enter` with `--skill` set
to that lane; after a pushed fix, set `--head` to the new Git-derived HEAD and keep the base, run,
round and receipt. A failed entry ends the pass before any evidence operation.

This preflight precedes all other entry gates, including instructions below to
classify or check context first. Before profile setup, GitHub reads, telemetry,
classification or any ledger write,
run these commands separately in the supplied review worktree:

```bash
git rev-parse HEAD
node .agents/skills/critique/scripts/review-ledger.js --version
node .agents/skills/critique/scripts/review-ledger.js silent-status --help
```

Require the last command to print the command-specific `usage: review-ledger silent-status --repo` synopsis; generic help or an unknown command blocks. Compare the reported helper version with
`.agents/skills/critique/scripts/review-ledger.version`. On any command's
nonzero exit, a missing pin or a version mismatch, stop and report the failing
command, exit status and exact stdout/stderr (or both versions for a mismatch).
Post nothing. Do not simulate a ledger write, hand-write markers, create a
worktree, re-clone, change settings or start a launcher to escape the failure.
Agy's sandbox can hide the primary checkout's Git metadata and user configuration
(including gh authentication and activeloom profiles); missing paths inside it
do not prove the host worktree or configuration is broken. Report this possible
cause to the controller or user, who owns relaunching with the approved settings.

Pass full SHAs directly from Git output; never retype or expand an abbreviated SHA.
After publishing, record the full SHA captured after this pass's successful push;
a pass that publishes nothing records its Git-derived reviewed head instead.
Before each `dispose`, capture a complete pre-call ledger snapshot and verify the
local HEAD, the pushed remote branch and the live PR head all equal that recorded SHA.

The missing-argument exception applies after this preflight: when the pinned ledger CLI returns a
missing-required-argument diagnostic followed by that subcommand's `usage:` synopsis,
and its required-argument guard rejected the invocation before any write, the
reviewer may make one corrected invocation. Read that subcommand's `--help`;
use only its documented flags and fill missing values from the pinned review
context, preserving all supplied identity arguments. Confirm that the
local and live PR heads are unchanged since the failed invocation, that the
live PR head still equals any `--head` it named, and that
previously captured ledger evidence is unchanged. Continue in the
same run, round and budget; do not relaunch a worker or rewrite a result.
A second failure stops the pass. This exception never covers a controller
refusal, stale-head, authorization, lifecycle or integrity refusal, a
partial or uncertain write, or an error whose pre-write status is unproven.

A separate head-transcription exception applies only to `dispose` rejected with
`PR head mismatch`. The supplied `--head` must differ from that recorded SHA,
and must not be a previously valid pass head.
Require the local HEAD, pushed remote branch and live PR head to still match that
recorded SHA, and require the complete pre-call ledger snapshot to be
unchanged after the refusal. Also verify from the pinned implementation that the
failed call stopped before any write; the error text alone is insufficient,
because a post-write head check can report the same mismatch. Then change only
`--head` to the Git-derived recorded SHA and retry once, preserving every other
argument and the content file. Do not replace a previously valid head with a newer head.
Missing evidence, a real head move or a partial/uncertain write stops the pass.
Both exceptions share one correction attempt per pass, within the same run,
round and budget; they never revive an already-blocked result or relaunch a worker.

At any other later ledger or controller refusal, including `transition-run`, stop and
report the exact command and error to the controller or user. Never retry the
same transition, invent flags or scripts, simulate its write, or use another
tool, worktree or launcher to obtain the refused effect. This overrides generic
retry or recovery instructions for this reviewer pass. It does not cancel the
protocol's own steps after a refusal: still finalize a `blocked` result through
the helper, preserve any recovery sidecar, and re-run an identical idempotent
helper command (such as `dispose`) where the ledger prescribes it.

## Step 0: Human-glance gate

After the reviewer environment preflight, when present, classify the range
before every other step in this skill — before the
context-window check, the PR boundary, round and stance, the telemetry
snapshot, and any marker. Follow `.agents/REVIEW_WORKFLOW.md` "Human glance".
Apply that section's **Verified zero-file comparison** first: when
verified, print its no-content line and return without a chain or auto-glance
and with no draft PR, ledger result, attestation, tier or refactor marker, or
telemetry record. Its PR-wide lifecycle check
still applies; an existing run is not bypassed by an empty diff. Failed or
unavailable reads block this route. An empty range that fails verification
with no existing run reports the block and stops the same way.

On `skip: true` with at least one classified file, print that section's one-line
message and stop with the same absence of review artifacts.
On `smallChange: true`, print that section's small-change
recommendation and stop the same way.

On `dependencyUpdate: true`, print the workflow's dependency-update line, stop
the same way, and run `dep-analysis` instead: no review chain runs on a
dependency update, whatever the tier marker or skill name, unless the
workflow's dependency review override applies — a direct human request, a
current or previously applied `review: full` label, or a matching always-Deep
repository tier extension. Resolve it using the workflow's complete label-event
history rule; label removal alone does not cancel it. Then classify again with
`--force-review` and continue as for a mixed range. When
`dependencyPaths` is non-empty and `dependencyUpdate` is false, the range is
mixed: continue for the code, and follow the workflow's "Dependency updates"
rule for the dependency files.

Continue when the range carries a review-significant file and is neither a
small change nor a dependency update, when a human
explicitly asked for this change to be reviewed anyway or
overrode a small-change recommendation, when a small change's open PR already
carries a tier marker, or when
`$AGENT_LOOP_REVIEW_RESULT_FILE` is set and the controller that scheduled this
pass owns the gate.

## Review profile preflight

Run this before launching any reviewer, worker, or runner. When
`AGENT_LOOP_NONINTERACTIVE=1` or `AGENT_LOOP_REVIEW_ENGINE` is set (a launcher or
runner started this pass), skip it: the run uses its pinned values,
and a launcher that reports missing settings is the blocker to report. Otherwise
run `python3 -I .agents/skills/review-setup/scripts/review-profile.py check`.
Exit 0 means continue. Exit 3 with `"configured": true` and only `ENGINE.worker.*`
keys in `missing` also means continue: no review run reads worker settings, and
storing them rewrites the shared profile in a schema older helper copies refuse.
Any other exit 3 means settings are missing: follow
`review-setup` "Inline setup" in this conversation, then continue this request
from where it paused. Report any other exit verbatim and stop.

## Silent mode

A PR is silent when `$ARGUMENTS` holds the word `silent`, or when the ledger
helper's `silent-status --repo <owner/repo> --pr <number>` reports
`"silent": true`. A failed or malformed status read blocks every evidence write. For an argument-requested PR, run `silent-pin` before the
first ledger read. A refused pin ends the pass: report the refusal to the user
and never continue the review loud. A silent PR keeps its ledger local: follow
[Silent mode](../../references/local-review-ledger.md#silent-mode) for every
ledger read and for the end-of-loop summary. Every posting step below that
uses the ledger helper still runs exactly as written, and the helper keeps the
post local. A step that posts with raw `gh` is not intercepted: write that text
into the scratchpad that `silent-status` names instead. Where a step below
replies to a hosted reviewer, write that reply into the scratchpad, then
resolve the thread with `gh`. The helper's `local-gh` subcommand is internal
to the run controller; never call it yourself, and on a PR that is not silent it
refuses every write.

## Findings before telemetry emission

Before every telemetry emission attempt, including an early `blocked` or
spent-latch return, follow [Count the findings](../../REVIEW_WORKFLOW.md#count-the-findings):
write the complete measured findings file and supply `--findings-file`.
Preserve findings posted before an interruption; unknown counts are not zeros.
If counts cannot be established, report `telemetry not emitted: findings measurement unavailable`
and follow the existing nonfatal telemetry path.

## Invariant report audit

When the PR carries a `review-invariants:v1` report for the head under review
(on a silent PR, read it with `read-ledger`), audit what it hands to reviewers
rather than re-running passing rules. For each override request, check that the
reason is true and that waiving the rule is right for this change. For each
contract change, which stays pending until it merges, check that an added or
edited rule enforces what it claims and that a removal or edit gives up no
guarantee the repository still needs. A weak waiver or a weakening contract
change is a finding like any other.

Review an open draft PR adversarially. The goal is to catch bugs, missing tests,
security issues, and convention violations while preserving every verified
finding and disposition in the PR.

## GitLab merge requests

This repository is on GitLab. Read this skill (including the preflight and gate sections above) with these mappings:

- A pull request (PR) is a merge request (MR), written `!N`; issues stay `#N`.
  Pass the MR IID as `--pr` and the full project path
  (`group[/subgroup]/project`) as `--repo`.
- A review thread is a resolvable diff discussion, and a PR conversation comment
  is an MR note. System and internal notes are never ledger evidence.
- The ledger finds the forge from `forge:` and `forge_host:` in
  `.activeloom-config.yml` and reaches GitLab through `glab api`. Confirm
  `glab auth status` (with `--hostname` for a custom `forge_host`) before the
  first ledger command. Never write a ledger record through the GitLab API or
  web UI directly.
- Never edit a note that carries a ledger marker. GitLab records every body
  edit, and the ledger refuses to read an MR on which one of your marker notes
  was edited. Correct a record with the ledger's own commands. Resolving a
  discussion is not an edit, so a resolved finding stays valid.
- Inline findings anchor on the MR's current diff. When `post-finding` reports
  that the MR diff is not at the head, wait for GitLab to refresh the diff after
  the push and retry the same anchor.
- A suggestion is a ` ```suggestion ` block, as on GitHub; GitLab applies it to
  the anchored line.
- Read CI at the reviewed head with
  `node .agents/skills/critique/scripts/review-ledger.js head-pipeline --repo <path> --pr <iid> --head <sha>`.
  It refuses a pipeline that ran on another commit.
- Silent mode is not available on GitLab, and the ledger refuses it. If the
  caller explicitly requested `silent`, report the refusal and stop rather than
  continuing loud; otherwise run the review loud.
- File an urgent follow-up as a GitLab issue.

## Pass measurement

Only measure passes that continue past Step 0. Follow "Pass Telemetry" in
`.agents/REVIEW_WORKFLOW.md`. Resolve the mandatory pass identity, then run
`node .agents/skills/critique/scripts/usage-snapshot.js snapshot`, or reuse the
runner's key and snapshot per "Runner-owned boundary" when it opened the
boundary. On every terminal path of that pass, including blocked, finalize the
review result first, then run
`node .agents/skills/critique/scripts/usage-snapshot.js delta` and, when `emit`
is true, invoke
`node .agents/skills/critique/scripts/review-ledger.js emit-telemetry`. Report
publication failures and unavailable usage explicitly. A failure before identity
resolution reports `telemetry not emitted: boundary unresolved`.

## Context Window Check

Run this check before anything else. `critique` runs adversarial review lanes—two in lean mode, six core lanes in deep mode, plus a conditional tenant-coupling lane—each of which reads the diff, reads changed files, and produces structured findings. When subagents/delegation are available the lanes run in parallel, and each subagent inherits cache state from this session; when subagents are not available the lanes run as serial local passes that compete for the same context. Either way, if the current Antigravity or Gemini session has already been heavily used for feature implementation, the lanes start with sharply reduced working windows and `critique` (especially `critique deep`) runs slower and more expensively.

Assess honestly:

- Has this session been writing/editing the feature about to be critiqued? Long conversation, many file edits, dense planning?
- Is the conversation about to brush against compaction territory?

If either is yes, stop and tell the user:

> Your context is heavy from the implementation work. Start a new Antigravity or Gemini session and run `critique` (or `deepcritique`) there. `critique deep`'s full matrix especially needs cache headroom and a fresh session makes the chain materially cheaper.

Do not proceed in the current session unless the user explicitly overrides.

## Stance Resolution

Before selecting lanes, use the controller-authorized `$AGENT_LOOP_REVIEW_ROUND`
or the round supplied by `deepcritique`. The controller that sets `$AGENT_LOOP_REVIEW_ROUND` has already authorized that round, so when it is set, skip both `authorize-pass` and run initialization. Otherwise select one past the active
engine's highest completed round within the latest authenticated
`local-review-run:v1` (1 when it has none), using only pass/complete comments after
that run marker. Resolve Agy as `gemini`, including historical `antigravity`
aliases in its evidence; use `codex` only for a Codex pass. Honor the run's cap and
confirm the round with this root's copy of the run controller at
`.agents/skills/critique/scripts/local-review-handoff.py` (`authorize-pass`). If
it is absent from the checkout, report that and stop rather than running
unauthorized.
An ended run, including an aborted one, requires fresh restart authorization:
this controller has no budget-preserving resume command. PR-wide history is a
fallback only when no run marker exists. Use the same engine for every helper
call and result.

- **Adversarial:** Lean round 1 and Deep rounds 1–2. The stance, matrices,
  and fix bias below apply as written.
- **Convergence:** Lean round 2 and Deep rounds 3–4. At Deep both engines have read the
  change cold twice; the goal moves from challenging it to landing it. See
  "Convergence Rounds" below — it overrides the lane selection and the fix bias,
  and nothing else. The post-before-editing, reply, and resolve contract is
  unchanged, and the round cap does not move.

The first pass after escalation remains adversarial regardless of ordinal. A
late joiner's first read is also adversarial whatever its ordinal: an engine
holding no earlier pass or completion attestation in the current run reads
adversarially; an unparseable attestation in the current run counts as an
earlier read by every engine, and with no run marker the round number decides.
When `$AGENT_LOOP_REVIEW_ROUND` is set, derive the stance from this schedule; otherwise take it from `authorize-pass`'s `stance` field. State the round and
stance in the output. The ledger refuses a convergence result that fixed a
non-blocking finding.

## Adversarial Stance

Assume there are problems to find. Treat the diff as guilty until each risk is
disproved by code, tests, or documented constraints. Actively look for the
highest-impact failure modes first: data loss, security exposure, silent
failure, broken public contracts, rollout breakage, and missing validation.
Do not soften the search into a general quality pass.

Explicitly audit claims about un-diffed plumbing: when a PR description or comment
claims existing background plumbing already handles a new event, field, or state
transition ("already re-polls", "already listened to", "existing pipe handles this"),
treat the claim as an unverified hypothesis. Open and inspect the referenced producer
or consumer directly to verify its dirty-checking, filtering, and propagation logic.

Still keep the reporting bar high: only report specific, actionable findings
with file/line evidence. If a suspected issue cannot be supported, dismiss it
privately or list it as dismissed with the evidence that disproved it.

## Disposition Bar

Before posting, settle the finding's severity and intended disposition using
[Recover a blocked pass](../../REVIEW_WORKFLOW.md#recover-a-blocked-pass).
A planned follow-up must not be published as a blocking deferral.

Treat validity and actionability as separate decisions. A technically real
concern is not automatically worth changing the PR or growing the backlog.

Fix a confirmed finding only when the expected harm avoided clearly outweighs
the churn and regression risk of the fix. Judge that from concrete evidence:

- how likely a user is to reach the failing path in normal or reasonably
  foreseeable use;
- the impact when they do, the number of users or systems exposed, and whether
  recovery is possible;
- confidence in the root cause and in the proposed correction; and
- the size, complexity, compatibility cost, and regression risk of the change.

For security findings, require a credible exploit path: identify the reachable
boundary, attacker capability and preconditions, missing or bypassable control,
and resulting impact. A theoretical weakness, generic hardening opportunity, or
severity label without a plausible path to discovery and exploitation does not
by itself justify churn.

Create a GitHub issue only for an urgent follow-up: a concrete, high-impact
defect that is important enough to schedule within roughly the next two weeks,
but whose safe fix should not land in this PR. Do not create issues for ordinary
deferred backlog, speculative hardening, cleanup, or low-likelihood edge cases;
record those as `outcome=deferred` with the no-issue rationale if already posted,
or keep them out of the PR ledger when they do not clear the actionable finding
bar.

## Convergence Rounds

When the resolved stance is convergence, run only the lanes that can find a reason not to deploy:
the code reviewer, the silent failure hunter, and the security reviewer when its
signal is present, plus any lens the pass brief names as owed. Drop the other
type/API design, comment/docs, PR test, and tenant-coupling lanes. The preceding adversarial passes covered them, and
they audit a surface that regenerates every time it is hardened — guaranteed to
return work, guaranteed not to change what ships.

Brief those lanes exactly as an adversarial round does. They still report every
evidence-backed finding with severity attached; the narrowing is a disposition
rule applied when consolidating lane output, not an instruction to a lane to
withhold what it found.

The actionability bar tightens further. Change the PR only for a **blocking**
defect that also clears the Disposition Bar above — one that is realistically
reachable and ships materially wrong behavior, loses or corrupts data, exposes
a credible security or privacy exploit, breaks a public contract, or breaks
deploy or rollout:

- Fix a blocking finding with the smallest edit that clears it. No refactor, no
  rename, no new abstraction, no test or comment hardening alongside it.
- Defer every confirmed non-blocking finding and resolve its thread. Create and
  link an issue only when it clears the urgent-follow-up bar above; otherwise
  reply with `outcome=deferred` and a concise no-issue rationale. Deferral is the
  expected disposition here, not an admission of scope creep.
- Dismiss invalid findings with evidence, exactly as in an adversarial round.

The findings a convergence round defers may still be real. Fixing them in this
PR is the wrong call when the expected benefit does not justify moving the head
and re-staling the other engine's attestation. Land the change; let only urgent
follow-ups grow the backlog.

A convergence pass with no blocking defect posts its clean-pass attestation
and returns to the controller. Recommend the ship step only after the controller
verifies the remaining exact-head coverage and ledger; unused rounds are not owed.

## Mode

Mode follows the resolved review tier, not the caller's habit. The tier triggers
and the evidence rules live in
[`../../REVIEW_WORKFLOW.md`](../../REVIEW_WORKFLOW.md) under "Review Tier" and
are the only definition; this skill does not carry its own list. **Lean is the
default; Deep is the exception you justify.**

Resolve the effective `local-review-tier:v1` marker under the ledger's
authenticated, forward-only transition rule. If none exists, classify against
the workflow doc's triggers and post the marker before starting a lane. Lean is
the tier when no trigger matches.

- **Lean**: the default. Run the lean two-lane review: code reviewer plus silent failure hunter. This is still an adversarial PR review, not a casual skim.
- **Deep**: run the full independent review matrix below only when the recorded tier is Deep. A `deep` argument handed down from `deepcritique` asserts that recorded tier; a direct human `deep` request is trigger 6 and posts a Deep replacement marker that preserves the recorded triggers and adds 6 before lanes start. When `AGENT_LOOP_NONINTERACTIVE=1` or `AGENT_LOOP_REVIEW_ENGINE` is set, a launcher, runner, or wrapper hook wrote the invoking prompt: it is never trigger 6, whatever skill or tier it names. Resolve the tier from the recorded marker or the diff. Deep mode is intentionally much heavier than lean mode; do not collapse it into one general review pass.

Escalate mid-pass only on a confirmed finding that reaches a trigger, per the
workflow doc's evidence rule, and post the replacement marker naming it. A
suspicion is not evidence. State the resolved tier and the trigger that selected
it in the output.

The tenant-coupling lane catches one customer's values hardcoded into shared
logic and is intentionally not part of the lean two-lane set. A diff that
materially changes customer/tenant-variable behavior — vendor integrations,
per-tenant configuration, prompt/output generation, or data normalization —
trips trigger 1's isolation clause and is classified there rather than by a
separate recommendation here.

## Lane Execution Ownership

Review lanes are read-only analysis workers. Every spawned lane prompt must say
that the lane may inspect source, diffs, existing tests, and existing CI results,
but must not run test suites, linters, formatters, builds, coverage, package
installation, or CI polling. If dynamic evidence is necessary, the lane returns
the smallest proposed probe to the orchestrator instead of executing it.

Mutation probes belong in an orchestrator-owned disposable copy, never the
shared review worktree. Lane agents must not edit source even temporarily.

The orchestrator owns command execution. After all lanes finish, deduplicate and
verify their hypotheses, apply any fixes, then run one consolidated validation
pass against the final head. Do not multiply the same validation across parallel
lanes.

In an Agy print-mode pass or automated review pass, do not spawn subagents or
background review lanes. Execute the review lanes sequentially in series within
the primary session. In each lane pass, inspect the assigned scope, post verified
findings inline to the PR ledger, apply justified fixes, and validate before
proceeding to the next lane. Subsequent lanes review the updated code along with
prior lane findings and fixes, avoiding redundant analysis of resolved defects.
Run all shell commands and test suites synchronously in the foreground; never leave
background tasks running. Write the canonical result and end the turn only after all
lanes and validation are complete. Report review depth using the appropriate local
multi-pass fallback label.

Read the repo-local review addendum first. Check for
`.review/addendum.local.md` in the repository under review; if it exists, read it
before selecting lenses and fold each of its sections into the brief of the lens
it names. It is consumer-owned and never synced, which is what makes it safe to
append to — the role prompts and this skill are overwritten by the next sync, so
a lens learned from a review cycle survives only if it lands there. If a lesson
would be true of any codebase, it belongs in this skill or a role prompt
upstream instead; if it names this repo's flags, paths, or past incidents, it
belongs in the addendum.

## Lean Review Matrix

Lean mode must cover two independent lanes:

1. **Code reviewer** — correctness bugs, regressions, edge cases, broken contracts, project conventions, and meaningful test gaps.
2. **Silent failure hunter** — swallowed errors, partial failures, async races, retries, timeouts, idempotency, and missing observability for critical paths.

Run these lanes as independently as the active runtime permits:

- If subagents/delegation are available and permitted by the active instructions, spawn independent reviewers for both lanes using the ledger's immutable review packet and scoped diff-delivery contract. Keep the packet prefix byte-identical, append only the lens and exact file scope, use no inherited conversation history when supported, and impose a concise output ceiling. Tell each reviewer to return only actionable findings with file/line evidence and avoid relying on conclusions from the other lane.
- If subagents are unavailable or not permitted, perform two separate local passes using the lane prompts above. Do not present that as equivalent to independent subagents.
- If lean mode was requested but independent subagents could not be used, explicitly say so in the output under `review depth`.

## Deep Review Matrix

Deep mode must cover six core independent lanes, plus the conditional tenant-coupling lane when its signal is present, using the canonical lens IDs:

1. **`code-reviewer` (Code reviewer)** — correctness bugs, regressions, edge cases, and broken contracts. Required whenever source code changed; never declinable.
2. **`silent-failure-hunter` (Silent failure hunter)** — swallowed errors, partial failures, async races, retries, timeouts, idempotency, and observability gaps.
3. **`type-design-analyzer` (Type/API design analyzer)** — public API shape, type soundness, compatibility, dependency boundaries, and versioning drift.
4. **`comment-analyzer` (Comment/docs analyzer)** — misleading comments, stale docs, migration instructions, public/private information leaks, and docs that overpromise behavior.
5. **`pr-test-analyzer` (PR test analyzer)** — missing tests, weak assertions, CI gaps, fixture realism, and whether validation actually exercises the risk.
6. **`security-reviewer` (Security reviewer)** — auth, secrets, injection, supply-chain, workflow permissions, sensitive-data exposure, and fail-closed behavior.
7. **`tenant-coupling` (Tenant-coupling reviewer, conditional)** — literals or branches that encode one customer's data, configuration, or vocabulary into shared logic. For every suspicious value ask: _would this still be correct for a second customer with different values?_ If not, move the value to configuration/data with a safe default. Ignore genuinely universal protocol constants, standard enums, and framework keys.

If the pass brief names owed lenses, run them even when Lean or convergence
would omit them (convergence fix rules still apply). Skip any lens the brief
names as suppressed for this engine in this run; never reword a prompt to evade
a refusal.

Run these lanes as independently as the active runtime permits:

- Invoking `critique deep` is an explicit request to use independent subagents for
  every applicable lane whenever the active runtime exposes subagent/delegation tools.
  Do not require the user to separately say "use subagents" before spawning
  those lane reviewers.
- If subagents/delegation are available and permitted by the active instructions, spawn independent reviewers using the ledger's immutable review packet and scoped diff-delivery contract. Keep the packet prefix byte-identical, append only the disjoint lens and exact file scope, use no inherited conversation history when supported, and impose a concise output ceiling. Tell each reviewer to return only actionable findings with file/line evidence and avoid relying on conclusions from other lanes.
- If subagents are unavailable or not permitted, perform a separate local pass for every applicable lane using the prompts above. Do not present that as equivalent to independent subagents.
- If deep mode was requested but independent subagents could not be used, explicitly say so in the output under `review depth`.
- Run the tenant-coupling lane as a separate use of the code-reviewer role with the narrow prompt above; do not dilute it into the general correctness lane.

## Process

1. Load `.agents/references/local-review-ledger.md`.
   1a. After Step 0 and identity resolution, take the snapshot once before
   reviewing the diff. If you have not already done so, run
   `node .agents/skills/critique/scripts/usage-snapshot.js snapshot`, per
   `.agents/REVIEW_WORKFLOW.md` "Pass Telemetry" (or reuse the runner's key and
   snapshot per "Runner-owned boundary" when `$AGENT_LOOP_TELEMETRY_DIR` is set).
   The helper is a no-op when extraction is not enabled for this repository, and
   it reports the separate emission gate that decides whether this pass may
   publish a record at all.
2. Resolve the PR number, verify it is open and its head is the current branch,
   and require local HEAD, remote head, and PR head to match. If the branch has
   no PR, push it and open a draft PR before reviewing.
3. Read every prior review thread, including resolved and outdated threads,
   once at the orchestrator level before inspecting the current PR diff. When
   the caller supplies a pinned base SHA, resolve the reviewed head, changed-file
   list, and stat once, then build the ledger's immutable packet using the same
   literal `<base-sha>..<head-sha>` range for every lane. Do not make each lane
   reload the PR ledger.
4. Read `AGENTS.md` and relevant path-specific instructions. Assign every lane
   the exact changed paths its lens needs, and have it pull path-scoped diffs per
   the ledger instead of receiving one pasted or stored whole diff.
5. Resolve the round and stance per "Stance Resolution". In a convergence round,
   the lane list in "Convergence Rounds" replaces steps 6 and 7, and its inverted
   fix bias replaces step 9. Every other step, including step 8, is unchanged.
6. In lean mode, execute every lane in the Lean Review Matrix. Load these role references for lane prompts:
   - `.agents/references/roles/code-reviewer.md`
   - `.agents/references/roles/silent-failure-hunter.md`
     Keep lane findings separated until both lanes complete, then deduplicate by root cause.
7. In deep mode, execute every lane in the Deep Review Matrix. Load these role references for lane prompts:
   - `.agents/references/roles/code-reviewer.md`
   - `.agents/references/roles/silent-failure-hunter.md`
   - `.agents/references/roles/type-design-analyzer.md`
   - `.agents/references/roles/comment-analyzer.md`
   - `.agents/references/roles/pr-test-analyzer.md`
   - `.agents/references/roles/security-reviewer.md`
     When the tenant-coupling signal is present, load `.agents/references/roles/code-reviewer.md` again for the dedicated conditional pass. Keep lane findings separated until all lanes complete, then deduplicate by root cause.
8. Verify and deduplicate lane findings against the source and complete PR
   ledger. For each confirmed root cause, post one inline comment on an exact
   GitHub diff anchor before editing, with `post-finding` as written in
   [Ledger commands](#ledger-commands).
9. Apply the Disposition Bar. Fix only findings whose expected harm reduction
   justifies the churn. Defer the rest, and create an issue only for an urgent
   follow-up that should be scheduled within roughly two weeks.
10. Run targeted validation and commit. When
    `$AGENT_LOOP_REVIEW_PUSH_HELPER` is set, accumulate every local fix commit
    across the wrapper pass, write the publish-fixes manifest the ledger's
    "Fix, reply, and resolve" describes, and invoke the helper exactly once
    after the final fix; a second publication fails closed. Otherwise push normally with no
    force.
11. Use the ledger helper's resumable `dispose` transaction, as written in
    [Ledger commands](#ledger-commands), for every posted finding. Reconcile failures through the workflow's bounded recovery. On an
    uncertain helper response, retry only the identical command; correct a
    preflight rejection only when it is known to have performed no mutation.
    11a. Before the attestation, settle the full gate, per the ledger's "Validate
    before attesting". If this pass changed code, or no recorded pass of the
    suite exists for the exact tree at the final head, run the repository's
    gating suite unfiltered. Otherwise cite the recorded run and run focused
    tests for what this pass checked. A recorded pass is an attestation on this
    PR, or a CI run that ran the whole suite, naming a commit with the same
    tree. The targeted run in step 10 dispositions findings and is never that
    evidence. Name the command, config, and SHA in the attestation. A red gating
    run is itself a blocking finding, even when it predates this round. Under
    agent-loop (`$AGENT_LOOP_REVIEW_CONTRACT_VERSION` is set) skip this run: the
    wrapper's validation hook is the gating run on the exact head after the
    pass, and its result stops the pass when red. Run targeted validation for
    your fixes only, and write the result only after every command you started
    has finished.
12. Always use the ledger helper's `write-result` command to create the v4
    structured result at `$AGENT_LOOP_REVIEW_RESULT_FILE` when set, passing
    `--completed-lens <id>` for every completed canonical lens (and
    `--declined-lens <id>=<private-refusal-file>` plus `--model <id>` for any
    non-`code-reviewer` lens first refused on policy grounds in this pass; the
    helper adds earlier refusals itself and rejects a repeat). At least one lens
    must complete, and `code-reviewer` is required whenever source code changed and
    cannot be declined; if `code-reviewer` is refused or zero lenses complete,
    stop via whole-pass refusal or block. The outer wrapper validates it and
    owns the pass/completion attestation. Inside agent-loop, omit thread and
    transition files so the helper fetches and derives them. If finalization
    preserves `<result-file>.recovery.json`, keep it and the helper-written
    blocked result for the outer controller; report the failure without
    overwriting either file. For unfinished review work, call
    `write-blocked-result` with an owner-only blocker file. Outside agent-loop,
    publish the result with `write-result`, `validate-result`,
    `export-threads` and `attest`, in that order, exactly as
    [Ledger commands](#ledger-commands) writes them, so manual and automated
    passes share one protocol.
13. Once the v3 result is finalized and any fix commits are pushed, run
    `node .agents/skills/critique/scripts/usage-snapshot.js delta` and, when
    `emit` is true, invoke
    `node .agents/skills/critique/scripts/review-ledger.js emit-telemetry` per
    `.agents/REVIEW_WORKFLOW.md` "Pass Telemetry", with `--pass-type review` and
    the status this pass reached (`clean`, `changed`, or `blocked`). Skip
    emission when the helper reports `emit: false`. Emission runs last because
    it must describe the finished pass, and it exits zero whether or not it
    succeeded: report the outcome and move on without changing the v3 result.

## Ledger commands

Record every ledger item with these commands, run as written with the
bracketed values filled in. `node .agents/skills/critique/scripts/review-ledger.js <subcommand> --help`
prints a subcommand's complete flags. A refused argument prints the same
synopsis: correct the command to match it and run it again. When the launcher
names a relay surface root, resolve each `.agents/...` path below under that
root. `<dir>` is an owner-only directory outside the worktree; write each
prose file there with the file-editing tool.

Confirm the pass, once, before any lane. Skip this when
`$AGENT_LOOP_REVIEW_ROUND` is set:

```bash
python3 -I .agents/skills/critique/scripts/local-review-handoff.py \
  authorize-pass --repo <owner/repo> --pr <number> --head <pr-head> \
  --base <review-base-sha> --engine gemini --round <n>
```

It prints the `run_id` the run-scoped commands below take.

Post each verified finding before editing anything for it. The content file
holds the finding prose only; the helper writes the marker and its hash:

```bash
node .agents/skills/critique/scripts/review-ledger.js \
  post-finding --repo <owner/repo> --pr <number> --head <pr-head> \
  --path <repository-relative-path> --line <right-side-line> \
  --engine gemini --round <n> --fingerprint <stable-id> \
  --occurrence 1 --severity <blocking|major|minor|nit> --lens <lens> \
  --content-file <dir>/finding-<stable-id>.md
```

For a pass in an authenticated local-review run, authorize the fix with that
run's pinned ID, then edit. Use the ID returned by `authorize-pass`, or the
controller-supplied `ACTIVELOOM_RUN_ID` when the controller authorized the round:

```bash
python3 -I .agents/skills/critique/scripts/local-review-handoff.py \
  authorize-fix --run-id <run_id> --repo <owner/repo> --pr <number> \
  --head <pr-head> --base <review-base-sha> --engine gemini --round <n> \
  --fingerprint <stable-id> --occurrence 1
```

For an agent-loop pass that supplies `AGENT_LOOP_REVIEW_ROUND` without an
authenticated local-review run, check the posted finding directly instead:

```bash
node .agents/skills/critique/scripts/review-ledger.js \
  preflight-fix --repo <owner/repo> --pr <number> --head <pr-head> \
  --engine gemini --round <n> --fingerprint <stable-id> --occurrence 1
```

Keep the controller's round and publication flow. A refused run authorization
is a blocker; it does not authorize falling back to the agent-loop command.

After the fix is pushed, read the thread with
`node .agents/skills/critique/scripts/review-ledger.js reconcile --repo <owner/repo> --pr <number> --head <pushed-head> --fingerprint <stable-id>`,
then dispose the finding exactly once. On an uncertain response, retry the
identical command; the helper replays it instead of adding a second reply:

```bash
node .agents/skills/critique/scripts/review-ledger.js \
  dispose --repo <owner/repo> --pr <number> --head <pushed-head> \
  --engine gemini --round <n> --fingerprint <stable-id> --occurrence 1 \
  --outcome <fixed|dismissed|deferred> \
  --comment-id <root-comment-id> --thread-id <thread-id> \
  --content-file <dir>/disposition-<stable-id>.md
```

Record the result. `<before>` is the PR head this pass started from and
`<head>` the PR head it ends on. Add `--classification <minor|material>` to
`write-result` only when `<head>` differs from `<before>`. Repeat
`--completed-lens` for each finished lens, and add
`--declined-lens <lens-id>=<refusal-file> --model <id>` for a lens first refused
in this pass. With
`$AGENT_LOOP_REVIEW_RESULT_FILE` set, write the result to that file and stop
there: the wrapper attests. Otherwise write it to `<dir>/result.json` and publish it with the three
commands that follow `write-result`:

```bash
node .agents/skills/critique/scripts/review-ledger.js \
  write-result --repo <owner/repo> --pr <number> --head <head> \
  --engine gemini --round <n> --base <review-base-sha> --before <before> \
  --completed-lens <lens-id> --result-file <dir>/result.json

node .agents/skills/critique/scripts/review-ledger.js \
  validate-result --head <head> --engine gemini --round <n> \
  --base <review-base-sha> --before <before> --result-file <dir>/result.json

node .agents/skills/critique/scripts/review-ledger.js \
  export-threads --repo <owner/repo> --pr <number> \
  --threads-file <dir>/threads.json

node .agents/skills/critique/scripts/review-ledger.js \
  attest --repo <owner/repo> --pr <number> --head <head> \
  --engine gemini --round <n> --base <review-base-sha> --before <before> \
  --result-file <dir>/result.json --expected-result-sha256 <resultSha256> \
  --threads-file <dir>/threads.json --expected-threads-sha256 <sha256> \
  --allowed-heads-file <dir>/heads.json
```

`validate-result` prints `resultSha256` and `export-threads` prints `sha256`.
`export-threads` refuses an existing file: before every `attest` attempt,
export to a new path, such as `<dir>/threads-2.json`, and pass that path and
its `sha256`. `<dir>/heads.json` is a JSON array of full SHAs from `<before>`
through each head this pass pushed to `<head>`, in push order, each SHA once:
a pass that pushed nothing writes `["<before>"]`. The pass is complete when
`attest` prints `verified: true`. For unfinished review work, write one short
blocker to `<dir>/blocker.txt` and run `write-blocked-result` with the same
`--head`, `--engine`, `--round`, `--base`, `--before` and `--result-file`, plus
`--blocker-file <dir>/blocker.txt`.

## Output

End with:

- round and stance: `<n>` plus adversarial or convergence
- review depth: lean with independent subagents, lean local two-pass fallback, deep with independent subagents, or deep local multi-pass fallback
- findings fixed
- findings deferred (with an issue link only for urgent follow-ups) or dismissed
  (with one-line evidence)
- validation run
- PR number, reviewed head, comments posted, replies posted, and threads resolved
- the next step under `.agents/REVIEW_WORKFLOW.md`: hand back to the relay for
  the declared reviewers that have not attested this head, and add
  `reviewit <pr>` / `reviewit <pr> deep` only when the user asks for a hosted pass. When
  recommending `reviewit`, recommend a fresh session; the current one has
  absorbed critique findings, fix commits, and (in deep mode) the full review
  matrix.
