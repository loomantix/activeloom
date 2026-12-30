---
name: critique
description: PR-first adversarial code review for Codex. Use after implementation or refactorpass on an open draft PR, especially when the user asks to critique, review hard, find bugs, or run the platform review chain. Posts verified findings inline before fixing, then replies and resolves. Select relevant lenses and proportionate delegation; Lean is the default and Deep follows the recorded risk.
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
node .codex/skills/critique/scripts/review-ledger.js --version
node .codex/skills/critique/scripts/review-ledger.js silent-status --help
```

Require the last command to print the command-specific `usage: review-ledger silent-status --repo` synopsis; generic help or an unknown command blocks. Compare the reported helper version with
`.codex/skills/critique/scripts/review-ledger.version`. On any command's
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
snapshot, and any marker. Follow `.codex/REVIEW_WORKFLOW.md` "Human glance".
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
run `python3 -I .codex/skills/review-setup/scripts/review-profile.py check`.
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
  `node .codex/skills/critique/scripts/review-ledger.js head-pipeline --repo <path> --pr <iid> --head <sha>`.
  It refuses a pipeline that ran on another commit.
- Silent mode is not available on GitLab, and the ledger refuses it. If the
  caller explicitly requested `silent`, report the refusal and stop rather than
  continuing loud; otherwise run the review loud.
- File an urgent follow-up as a GitLab issue.

## Context Window Check

Choose review scope before allocating agents. A bounded diff can be reviewed directly; delegate substantial independent tracks when a fresh reader adds value. Carrying implementation history into each reviewer can add cost and anchoring without improving coverage.

Assess honestly:

- Has this session been writing/editing the feature about to be critiqued? Long conversation, many file edits, dense planning?
- Is the conversation about to brush against compaction territory?

If either is yes, briefly tell the user:

> This session already contains substantial implementation context. A fresh Codex session may make the review lanes cheaper, but I can continue here if that is the authorized task.

This is cost and quality advice, not a workflow gate. Do not stop, defer the
authorized task, or require a new session solely because context is heavy or
compaction is approaching. Continue in the current session when the user has
already authorized the review or asked you to proceed. Pause only when the user
requested a fresh-session boundary, the runtime cannot continue safely, or a
separate-session protocol transition requires another reviewer.

## Stance Resolution

Before selecting lanes, use the controller-authorized `$AGENT_LOOP_REVIEW_ROUND`
or the round supplied by `deepcritique`. The controller that sets `$AGENT_LOOP_REVIEW_ROUND` has already authorized that round, so when it is set, skip both `authorize-pass` and run initialization. Otherwise select one past Codex's
highest completed round within the latest authenticated `local-review-run:v1`
(1 when it has none), using only pass/complete comments after that run marker.
Validate it with `local-review-handoff.py authorize-pass`. An ended run,
including an aborted one, requires fresh restart authorization: this controller
has no budget-preserving resume command. PR-wide history is a fallback only when no run
marker exists; it never consumes a restarted run's budget.

- **Adversarial:** Lean round 1 and Deep rounds 1–2. The stance, lens
  selection, and fix bias below apply as written.
- **Convergence:** Lean round 2 and Deep rounds 3–4. At Deep both engines have read the
  change cold twice; the goal moves from challenging it to landing it. See
  "Convergence Rounds" below — it overrides the lens selection and the fix bias,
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
deploy or rollout.

Before editing or assigning a fix, settle and post the finding's severity and
intended disposition. Run the controller's `authorize-fix` check described in
the ledger's "Authorize a fix before editing" section. In convergence,
`blocking` with supporting evidence is eligible for a fix; `major`, `minor`,
and `nit` must be deferred. Hand a fixer only findings that passed this check.
Resolve any mismatch before editing; severity follows impact evidence, not the
desire to make a fix eligible.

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

- **Lean**: the default. Review correctness and add lenses only for signals in the diff, including security and tests for a bounded sensitive-path repair.
- **Deep**: examine the risks that selected Deep using the relevant lenses below. A `deep` argument handed down from `deepcritique` asserts that recorded tier; a direct human `deep` request is trigger 6 and posts a Deep replacement marker that preserves the recorded triggers and adds 6 before lanes start. When `AGENT_LOOP_NONINTERACTIVE=1` or `AGENT_LOOP_REVIEW_ENGINE` is set, a launcher, runner, or wrapper hook wrote the invoking prompt: it is never trigger 6, whatever skill or tier it names. Resolve the tier from the recorded marker or the diff. Trace those risks beyond the edited lines; choose execution by the scope of that work.

Escalate mid-pass only on a confirmed finding that reaches a trigger, per the
workflow doc's evidence rule, and post the replacement marker naming it. A
suspicion is not evidence. State the resolved tier and the trigger that selected
it in the output.

The tenant-coupling lane catches one customer's values hardcoded into shared
logic and is selected when that signal is present. A diff that
materially changes customer/tenant-variable application behavior — vendor
integrations, branching or transformation driven by per-tenant configuration,
prompt/output generation, or data normalization — trips trigger 1's isolation
clause and is classified there rather than by a separate recommendation here. A
deployment-only value or reference to an existing runtime secret is not enough
unless the diff changes how that value is selected, authorized, transformed,
exposed, or stored.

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

Read the repo-local review addendum first. Check for
`.review/addendum.local.md` in the repository under review; if it exists, read it
before selecting lenses and fold each of its sections into the brief of the lens
it names. It is consumer-owned and never synced, which is what makes it safe to
append to — the role prompts and this skill are overwritten by the next sync, so
a lens learned from a review cycle survives only if it lands there. If a lesson
would be true of any codebase, it belongs in this skill or a role prompt
upstream instead; if it names this repo's flags, paths, or past incidents, it
belongs in the addendum.

## Review lenses and execution

Both tiers select lenses from the diff; the matrix is a menu, not an agent quota.
Always include `code-reviewer` when source code changed. Add the following
lenses when their signal exists, using the canonical lens IDs:

| Signal                                                   | Lens (`canonical ID`)                        |
| -------------------------------------------------------- | -------------------------------------------- |
| Correctness, regressions, contracts, conventions         | `code-reviewer` (Code reviewer)              |
| Errors, async work, retries, fallbacks, partial failure  | `silent-failure-hunter` (Silent failure)     |
| Public types, API contracts, generics, compatibility     | `type-design-analyzer` (Type/API design)     |
| Substantial comments, documentation, operational claims  | `comment-analyzer` (Comment/docs analyzer)   |
| Changed tests or a repair that needs a regression guard  | `pr-test-analyzer` (PR test analyzer)        |
| Secrets, auth, privacy, injection, trust boundaries      | `security-reviewer` (Security reviewer)      |
| Tenant-variable behavior, configuration or normalization | `tenant-coupling` (Tenant-coupling reviewer) |

If the pass brief names owed lenses, run them even when Lean or convergence
would omit them (convergence fix rules still apply). Skip any lens the brief
names as suppressed for this engine in this run; never reword a prompt to evade
a refusal.

Deep requires tracing the affected boundary and realistic failure paths beyond
the edited lines, with evidence for every risk that selected the tier. It does
not require unrelated lenses or a minimum number of agents. Convergence rounds
narrow the selection as described above.

Use one direct pass when the selected scope is cohesive and manageable. Delegate
substantial independent tracks when they benefit from a fresh reader; combine
overlapping lenses, and use at most five subagents per pass unless the user
explicitly requests a larger roster. An explicit request for independent lanes
still applies. The skill name and tool availability alone do not require fan-out.

State the selected lenses, a short reason for the selection, and whether they
ran directly, delegated, or both. A direct pass is supported, not a failed or
degraded review; report it honestly. This execution choice does not change the
declared cross-engine roster, exact-head evidence, or round budget. Complete the
selected scope and required validation before attesting.

For delegated work, use the ledger's immutable packet, no inherited conversation
when supported, exact file scopes, and concise output limits. Keep findings
separate until the orchestrator verifies and deduplicates them. Load only the
role references needed for the selected lenses.

## Process

1. Load `.codex/references/local-review-ledger.md`.
   1a. Take the pass telemetry snapshot before reading or classifying anything, per
   `.codex/REVIEW_WORKFLOW.md` "Pass Telemetry". The reading and classification
   the steps below do is part of what the pass costs, so a snapshot taken later
   would quietly under-report it. The helper is a no-op when extraction is not
   enabled for this repository, and it reports the separate emission gate that
   decides whether this pass may publish a record at all. When the runner opened
   the boundary, reuse its key and snapshot per "Runner-owned boundary" instead.
2. Resolve the PR number, verify it is open and its head is the current branch,
   and require local HEAD, remote head, and PR head to match. If the branch has
   no PR, push it and open a draft PR before reviewing.
3. Read every prior review thread, including resolved and outdated threads,
   once at the orchestrator level before inspecting the current PR diff.
   Telemetry markers are not review context: exclude them by marker prefix and
   never carry them into a lane prompt or packet. When
   the caller supplies a pinned base SHA, resolve the reviewed head, changed-file
   list, and stat once, then build the ledger's immutable packet using the same
   literal `<base-sha>..<head-sha>` range for every lane. Do not make each lane
   reload the PR ledger.
4. Read `AGENTS.md` and relevant path-specific instructions. Assign every lane
   the exact changed paths its lens needs, and have it pull path-scoped diffs per
   the ledger instead of receiving one pasted or stored whole diff.
5. Resolve the round and stance per "Stance Resolution". In a convergence round,
   the lens selection in "Convergence Rounds" overrides steps 6 and 7, and its
   fix bias replaces step 9. Every other step, including step 8, is unchanged.
6. Select lenses using "Review lenses and execution" and the resolved stance.
   Load only their matching files under `.codex/references/roles/`.
7. Review the selected scope directly or with the chosen independent workers.
   Keep worker findings separate until they finish, then deduplicate by root cause.

8. Verify and deduplicate lane findings against the source and complete PR
   ledger. For each confirmed root cause, use the deterministic ledger helper
   required by `.codex/references/local-review-ledger.md` to post one inline
   comment on an exact GitHub diff anchor before editing. Do not hand-compose
   review-comment API requests.
9. Apply the Disposition Bar and run `authorize-fix` for each intended fix before
   editing or delegating it. Fix only findings whose expected harm reduction
   justifies the churn. Defer the rest, and create an issue only for an urgent
   follow-up that should be scheduled within roughly two weeks.
10. Run targeted validation and commit. When
    `$AGENT_LOOP_REVIEW_PUSH_HELPER` is set, accumulate every same-pass fix in
    local commits, write the publish-fixes manifest the ledger's "Fix, reply,
    and resolve" describes, and invoke the helper exactly once after the final
    fix;
    otherwise push normally with no force.
11. Use the ledger helper's resumable `dispose` transaction for every posted
    finding. Reconcile failures through the workflow's bounded recovery. On an
    uncertain helper response, retry only the identical command; correct a
    preflight rejection only when it is known to have performed no mutation.
    11a. Before the attestation, settle the full gate, per the ledger's "Validate
    before attesting". If this pass changed code, or no recorded pass of the
    suite exists for the exact tree at the final head, run the repository's
    gating suite unfiltered. Otherwise cite the recorded run and run focused
    tests for what this pass checked. A recorded pass is an attestation on this
    PR, or a CI run that ran the whole suite, naming a commit with the same
    tree. The targeted run in step 10 dispositions findings and is never that
    evidence. Name the command,
    config, and SHA in the attestation. A red gating run is itself a blocking
    finding, even when it predates this round, and applies to a `clean` pass
    just as much as a changed one. Under agent-loop
    (`$AGENT_LOOP_REVIEW_CONTRACT_VERSION` is set) skip this run: the wrapper's
    validation hook is the gating run on the exact head after the pass, and its
    result stops the pass when red. Run targeted validation for your fixes
    only, and write the result only after every command you started has
    finished.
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
    create the complete review-thread export and ordered forward-only
    before-to-after head list as private temporary files, use `write-result`,
    then use `attest --threads-file <path> --allowed-heads-file <path>`.
    `attest` verifies the ledger and requires `--expected-result-sha256` from
    `validate-result` before publishing, so manual and automated passes share
    one protocol.

13. Once the v3 result is finalized and any fix commits are pushed, take the
    prompt-stack digests and emit this pass's telemetry record per
    `.codex/REVIEW_WORKFLOW.md` "Pass Telemetry", with `--pass-type review` and
    the status this pass reached. A record that cannot name the prompt
    generation it ran on cannot be compared against the next one, so the two
    digests are part of emitting, not an optional extra. Emission runs
    last because it must describe the finished pass, and it exits zero whether
    or not it succeeded: unlike every other step above, a telemetry failure is
    reported and never stops the pass, never retried into the review, and never
    changes the v3 result.

## Output

Reporting this pass's own measured spend is permitted; reading any earlier
pass's telemetry record is not.

End with:

- round and stance: `<n>` plus adversarial or convergence
- review depth: tier, selected lenses, and direct/delegated/mixed execution
- findings fixed
- findings deferred (with an issue link only for urgent follow-ups) or dismissed
  (with one-line evidence)
- validation run
- PR number, reviewed head, comments posted, replies posted, and threads resolved
- the next step under `.codex/REVIEW_WORKFLOW.md`: hand back to the outer relay
  controller for the declared reviewers that have not attested this head. This
  pass must not launch another reviewer or continue the relay itself. In auto
  mode the outer controller runs only the tested launcher matching the next
  missing declared reviewer (defaulting to Agy only when declaring a new
  relay); in handoff mode post
  `local-review-handoff:v1` and stop — and add `reviewit <pr>` /
  `reviewit <pr> deep` only when the user asks for a hosted pass. When recommending
  `reviewit`, recommend a fresh session; the current one has absorbed critique
  findings, fix commits, and coverage of the selected review scope.
