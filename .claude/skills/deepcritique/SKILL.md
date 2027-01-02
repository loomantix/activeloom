---
name: deepcritique
description: High-fidelity PR-first review chain that opens or reuses a draft PR, posts verified findings inline before fixes, and runs /critique deep — preceded by /refactorpass on this engine's first pass only. Rounds 3+ run in convergence mode. Runs only when the review tier resolved to Deep; hands a Lean changeset back to /critique.
argument-hint: (optional PR number; "silent" keeps the review off the PR)
---

# /deepcritique — PR-first deep chain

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
node .claude/skills/critique/scripts/review-ledger.js --version
node .claude/skills/critique/scripts/review-ledger.js silent-status --help
```

Require the last command to print the command-specific `usage: review-ledger silent-status --repo` synopsis; generic help or an unknown command blocks. Compare the reported helper version with
`.claude/skills/critique/scripts/review-ledger.version`. On any command's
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

Run `/critique deep` against an open draft PR and its durable local-review ledger,
preceded by `/refactorpass` only on this engine's first pass over that PR.

The chain gets cheaper as it repeats, deliberately. Cleanup runs once; the
adversarial stance holds for two rounds and then gives way to landing the change.

This lane runs only when the review tier resolved to Deep. The triggers and the
Lean-by-default rule live in [`../../REVIEW_WORKFLOW.md`](../../REVIEW_WORKFLOW.md);
this skill reads that decision rather than making its own.

## Step 0: Human-glance gate

After the reviewer environment preflight, when present, classify the range
before every other step in this skill — before the
context-window check, the PR boundary, round and stance, the telemetry
snapshot, and any marker. Follow [`../../REVIEW_WORKFLOW.md`](../../REVIEW_WORKFLOW.md) "Human glance".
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
the same way, and run `/dep-analysis` instead: no review chain runs on a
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
run `python3 -I .claude/skills/review-setup/scripts/review-profile.py check`.
Exit 0 means continue. Exit 3 with `"configured": true` and only `ENGINE.worker.*`
keys in `missing` also means continue: no review run reads worker settings, and
storing them rewrites the shared profile in a schema older helper copies refuse.
Any other exit 3 means settings are missing: follow
`/review-setup` "Inline setup" in this conversation, then continue this request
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

## Phase 0: Pre-flight

### Controller or one-pass reviewer

A top-level auto request makes this session the controller. Follow the workflow's
[automatic chain execution](../../REVIEW_WORKFLOW.md#automatic-chain-execution)
and [auto-mode preflight](../../REVIEW_WORKFLOW.md#auto-mode): confirm the review
profile and the roster's launchers, start the runner in the background, and report
its outcome when it returns. The runner initializes the run itself; do not also
call `start-run`. Coordinating the runner is not this session's review pass. A launcher or
wrapper invocation that requests exactly one pass inherits that run and returns
to its caller after finalizing the result; it skips Phase 3 and never schedules
another engine, even when the enclosing run is automatic.

### Context-window check

This chain invokes cleanup analysis and up to six adversarial sub-agents. If this
session authored the change or carries dense implementation context, stop and
recommend a fresh Claude session. A larger context window does not relax this
gate: authoring rationale anchors the reviewer and is expensive to fan out. See
[`../../MODEL_NOTES.md`](../../MODEL_NOTES.md) §8.

Proceed in the current session only after an explicit override.

This gate applies before this session performs review. An authoring session
may still coordinate supported independent reviewers as the auto controller.
Cleanup and fixes within an already-fresh review do not require another fresh
session when moving between its sub-skills. This exception does not admit a
session that implemented the feature before review started.

### PR-first boundary

1. Load [`../../references/local-review-ledger.md`](../../references/local-review-ledger.md).
2. Require a clean, committed feature branch, not `main`, `master`, or
   `staging`.
3. Reuse the open PR whose head is the branch. If none exists, push normally
   and open a draft PR before invoking a review lane.
4. Require local HEAD, remote head, and PR head to match.
5. Record the PR number and exact base SHA. Read every prior review thread,
   including resolved and outdated threads. Telemetry markers are not review
   context: exclude them by marker prefix and never carry them into a lane's
   prompt or packet. Where any remaining thread carries a v3 finding or
   disposition record, write its comment IDs before running a lane to an
   owner-only regular file as a JSON array of unique positive integers (for
   example `[123, 456]`, or `[]` when none exist): that snapshot is the ledger's
   `--historical-comment-ids-file`, and it is the one attestation input that
   cannot be reconstructed once this pass has posted its own findings.

This chain emits no telemetry record of its own. Each sub-skill it actually
invokes snapshots and emits for itself, so the wrapper never adds a third record
that double-counts their work. A skipped refactor phase is not an invoked pass
and emits no refactor record. See
[`../../REVIEW_WORKFLOW.md`](../../REVIEW_WORKFLOW.md) "Pass Telemetry".

That is deliberately not complete attribution, and the gap runs one way. This
wrapper's own pre-flight — reading the ledger reference and every prior thread,
classifying the changeset, building the packet, resolving the round, and any
tier marker it posts — happens before the first sub-skill takes its snapshot, so
no record covers it. The two handoff branches below are the extreme case: the
whole wrapper pass precedes the single record the receiving lane emits. Deep
records therefore understate the chain, and a `session-log-delta` emitted under
this wrapper is scoped to its lane rather than to the chain. Do not read the
Deep-versus-Lean comparison as if the two were measured on the same boundary.

6. Resolve the changed-file list once for the initial packet. If refactorpass
   commits, that packet ends with its reviewed head: resolve the new local head and
   build a new immutable packet before deep critique. If refactorpass is a no-op,
   both lanes may reuse the initial packet. The ledger's diff-delivery rules
   govern both.
7. Use the controller-authorized `$AGENT_LOOP_REVIEW_ROUND` when supplied. The controller that sets `$AGENT_LOOP_REVIEW_ROUND` has already authorized that round, so when it is set, skip both `authorize-pass` and run initialization.
   Otherwise select one past Claude's highest completed round within the latest
   authenticated `local-review-run:v1` (1 when it has none), using only its
   pass/complete comments after that run marker. Honor the run's cap and use
   `.claude/skills/critique/scripts/local-review-handoff.py authorize-pass`, this
   root's copy of the run controller. If it is absent, report that and stop.
   Follow the workflow's run initialization when no run exists. An ended run,
   including an aborted one, needs fresh restart authorization; this controller
   has no budget-preserving resume command. Earlier runs do not consume a new
   run's budget, and PR-wide history cannot substitute for an authenticated run.
   Take the stance from `authorize-pass`'s `stance` field: rounds 1–2 are
   adversarial and round 3 and later are convergence rounds, except that an
   engine holding no earlier pass or completion attestation in the current run
   reads adversarially whatever the round.
   With `$AGENT_LOOP_REVIEW_ROUND` set, apply the same rule to the authorized
   round using the authenticated prior-pass history. An unparseable attestation
   in the current run counts as an earlier read by every engine. With no run
   marker, use the round number. State the stance before invoking a lane.

### Tier gate

Runs after the PR boundary: the marker lives on the PR.

Resolve the effective `local-review-tier:v1` marker under the ledger's
authenticated, forward-only transition rule; if none exists, classify against
the tier triggers in [`../../REVIEW_WORKFLOW.md`](../../REVIEW_WORKFLOW.md) and
post the marker.

**If the tier is Lean, do not run this chain.** Report the tier and the missing
trigger and hand off to `Skill(skill="critique", args="<pr-number>")`. That lane
owns the v3 structured result for the transition, so do not exit before it
finalizes one. Continue here only on a Deep tier or an explicit user override —
itself trigger 6, recorded in the marker.

When `AGENT_LOOP_NONINTERACTIVE=1` or `AGENT_LOOP_REVIEW_ENGINE` is set, a launcher,
runner, or wrapper hook wrote the invoking prompt: it is never trigger 6,
whatever skill or tier it names. Resolve the tier from the recorded marker or
the diff.

If Deep round 1 completes with no confirmed finding from **all owning lenses for
every recorded trigger**, de-escalate: post the replacement marker naming every
clean lens and send the remaining rounds to `/critique` at Lean. Never
de-escalate when trigger 6 is present.

## Phase 1: Refactor pass — first Claude pass only

Search the PR for `local-review-refactor:v1 engine=claude`. If it is present,
skip this phase entirely, report `refactor pass: already spent at <sha>`, and go
to Phase 2. A convergence round never runs cleanup, marker or not.

Otherwise invoke `Skill(skill="refactorpass", args="<pr-number>")` and wait for
it to return. Do not stop when the sub-skill returns.

## Phase 2: Deep critique

Reload the PR head and ledger. When refactorpass moved the head, rebuild the
immutable review packet from the same pinned base through the new local head.
Inside a wrapper whose `$AGENT_LOOP_REVIEW_PUSH_HELPER` is set, cleanup
remains unpublished until critique's single final
push: retain the original PR head and pre-pass snapshot, and carry forward
the pending cleanup finding identities and latch. Do not re-enter a fresh-pass
head-equality gate or replace the enclosing before SHA. Finding anchors still
use GitHub's current published patch; local cleanup lines are not new anchors.
Then
`Skill(skill="critique", args="<pr-number> deep")`, passing the resolved round so
the lane selects the matching stance.

In an adversarial round the deep matrix uses the relevant lenses from code
review, silent failures, type/API design, comments/docs, tests, security, and
conditional tenant-coupling. Keep the matrix bounded per `MODEL_NOTES.md`.

In a convergence round the matrix narrows to correctness, silent failure, and
security when its signal is present, and the PR changes only for a blocking
defect. `/critique` owns those rules; do not restate or relax them here.

Every confirmed finding must be posted inline before editing. A completed fix
must be pushed, replied to with its SHA, validation, and structured disposition,
then resolved through the deterministic helper. The final `/critique` lane always
finalizes the v3 structured result: under agent-loop the wrapper posts the
completion attestation after validating it, while a standalone pass attests
through the helper before reporting completion.

The final result covers the entire enclosing deepcritique transition, beginning
at the head recorded before refactorpass. If refactorpass committed and critique made
no later fix, serialize `changed` with classification `minor`, the fixed
refactor finding set, and that original before SHA. A changed result without at
least one fixed finding fails closed. Do not emit `clean` for a cleanup-moved enclosing hook.
For a blocked pass, put the safe blocker in an owner-only
regular file and call `write-blocked-result`.
If the helper already saved `<result-file>.recovery.json` for a completed
candidate, preserve it and its blocked result for controller finalization
recovery instead of overwriting the blocker.

## Phase 3: Auto-mode relay

Only the top-level auto controller enters this phase. Skip it in session mode,
where the user starts the next reviewer in a fresh terminal, and in a one-pass
launcher or wrapper invocation, which returns its result to its caller.

In auto mode, read the effective roster and exact-head coverage from the ledger,
then start each declared reviewer that holds no attestation at the current head.
Honour the roster as declared; treat `gemini` as a default only when declaring a
new relay, and supersede an existing declaration explicitly rather than swapping
a reviewer already in flight.

Start the `gemini` reviewer only through its launcher, which owns the model,
effort, permission, output, and timeout contract:

```bash
.claude/skills/critique/scripts/run-agy-review.sh \
  --repo <owner/repo> --pr <pr-number> --base <review-base-sha> \
  --head <reviewed-head-sha> --round <round>
```

An engine with no checked-in launcher runs in session mode.

The launcher exiting zero is necessary and not sufficient. After it returns,
confirm that engine's authenticated attestation at the exact reviewed head with
the ledger helper's `verify-coverage`. A nonzero exit with attestation present
means the reviewer's CLI reported a turn-level error over work that landed —
report it and follow the workflow's bounded recovery without changing the
launcher or discarding valid evidence. A zero exit
with no attestation at that head means the round is not covered. State the
launcher exit, the structured status, and the coverage result. A valid blocked
result returns to the outer controller's
[recovery decision](../../REVIEW_WORKFLOW.md#recover-a-blocked-pass); it is not
automatically a terminal failure of the whole run.

## Phase 4: Handoff

Print:

```text
✅ /deepcritique complete on PR #<pr-number>.
- Reviewed head: <sha>
- Tier: deep (trigger: <trigger>)
- Round: <n> (<adversarial | convergence>)
- Relay: <auto: engines launched and their coverage | session>
- Refactor pass: <ran | already spent at <sha> | docs-config skip>
- Findings: <posted/replied/resolved counts>
- Review depth: <agents run>
- Classification: <clean | minor | material>

Next local step:
  Run each declared reviewer that has not attested this head — through its
  launcher in auto mode, or in a fresh terminal in session mode.
  A fix invalidates only the attestations naming the superseded head; a
  reviewer that already attested this head does not re-run.
  The outer runner decides convergence from the exact-head v3 results.
```

A clean convergence pass returns to the controller for remaining exact-head
coverage and ledger verification. Recommend shipment after those are complete;
do not spend unused rounds merely because they remain.

Classify by effect, not path or finding severity. A correctness, security,
deployment/sync, or review-integrity fix may be material even when it touches a
test or workflow. A non-behavioral clarification may be `minor`, but a test fix
that prevents false success is `material` — the severity of the finding never sets the
classification of the pass. Minor means low-risk non-behavioral cleanup or
polish. Every attestation stays exact to its reviewed head; the outer round owns
any explicit minor-transition convergence decision.

When the caller wants the hosted lane as the next step, hand off to
`/reviewit <pr-number> deep`.

## Boundaries

- Do not force-push or merge.
- Do not invoke hosted reviewers; they are a separate lane the caller runs, not a side effect of this skill.
- Do not silently override the user's finding dispositions.

## Source of truth

This skill lives upstream at `.claude/skills/deepcritique/` and is synced to
consumer repos.
