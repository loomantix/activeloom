---
name: deepcritique
description: High-fidelity PR-first Codex review chain that opens or reuses a draft PR, records verified findings inline before fixes, and runs critique deep — preceded by refactorpass on this engine's first pass only. Rounds 3+ run in convergence mode. Runs only when the review tier resolved to Deep; hands a Lean changeset back to critique.
---

# Deep Critique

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

## Automatic chain dispatch

When the user requests a full automatic chain and this is not already a
one-pass worker invocation, read `.codex/references/review-chain-runner.md`
and start the deterministic runner with the authorized plan, resolved tier and
required gates. Do not drive the cross-engine loop from conversation. This
skill remains the one-pass review worker; a set
`AGENT_LOOP_REVIEW_RESULT_FILE` means write the result and return to its caller,
without starting the runner or publishing an attestation yourself.

## Mandatory Claude Launcher Boundary

Read and apply this boundary before any preflight, lane, or cross-engine
transition. Whenever this skill or its caller starts the independent Claude
reviewer, invoke only:

```text
.codex/skills/critique/scripts/run-claude-review.sh
```

Never invoke the raw `claude` CLI directly, through a hand-composed shell
command, or through a replacement wrapper. Never supply or override Claude's
model, effort, permission, persistence, or output options on a command line; the
tested launcher owns those settings and reads model and effort from the user's
review profile, which only `review-setup` changes. Do not set
`CLAUDE_REVIEW_CLI` outside launcher tests. If the launcher is missing, rejects
the exact-head preflight, or fails, stop and report the blocker. Do not fall
back to a direct Claude invocation.

## Context Window Check

Choose review scope before allocating agents. A bounded diff can be reviewed directly; delegate substantial independent tracks when a fresh reader adds value. Carrying implementation history into each reviewer can add cost and anchoring without improving coverage.

Assess honestly:

- Has this session been writing/editing the feature about to be reviewed? Long conversation, many file edits, dense planning?
- Is the conversation about to brush against compaction territory?

If either is yes, briefly tell the user:

> This session already contains substantial implementation context. A fresh Codex session may make `deepcritique`'s review lanes cheaper, but I can continue here if that is the authorized task.

This is cost and quality advice, not a workflow gate. Do not stop, defer the
authorized task, or require a new session solely because context is heavy or
compaction is approaching. Continue in the current session when the user has
already authorized the review or asked you to proceed. Pause only when the user
requested a fresh-session boundary, the runtime cannot continue safely, or a
separate-session protocol transition below requires another reviewer.

## PR-First Preflight

Load `.codex/references/local-review-ledger.md` and follow it throughout this
pass. Take an optional PR number from the invocation.

Require a clean, committed feature branch. Reuse the open PR whose head is the
current branch. If none exists, push the branch with a normal push and open a
draft PR before invoking any review lane. Verify the local HEAD, remote branch,
and PR head SHA match. Record the PR number and load all prior review threads,
including resolved and outdated threads. Telemetry markers are not review
context: exclude them by marker prefix and never carry them into a lane prompt
or packet.

This chain emits no telemetry record of its own. Each lane it invokes snapshots
and emits for itself, so a deep round produces a `review` record plus, when
cleanup actually ran, a `refactor` record — rather than a third that
double-counts both. A convergence round or a spent latch skips cleanup, so
those rounds produce only the `review` record.

The chain's own overhead is therefore **not** in either record: pre-flight runs
before the first lane snapshots, and the packet rebuild between lanes and the
relay after the last one fall outside both windows. A deep round's recorded
cost is a lower bound, and the gap is one-directional — it understates Deep and
never Lean, which is the comparison these records exist to support. Reading a
long thread ledger is not a rounding error, so treat the difference as real
when reading a Deep-versus-Lean series. See `.codex/REVIEW_WORKFLOW.md`
"Pass Telemetry".

Resolve the selected local session mode from repository instructions or the
user. When the consumer declares no default, ask before running a lane rather
than assuming one.

Then read the prior pass, per
`.codex/REVIEW_WORKFLOW.md` "Read the prior pass before every
review". This read is unconditional — it does not depend on the
session mode or on the user having said "continue" or "resume". Read every
`local-review-pass` and `local-review-complete` attestation (v3 or v4) on the PR,
their bodies, and the inline v3 threads their fingerprints name; that record,
not a handoff comment, is the authority on what another engine already found
here. A current-run `local-review-handoff:v1` comment addressed to Codex is a richer read
when one exists, and its absence is normal rather than a reason to refuse.

Use `local-review-handoff.py show-handoff` to verify a handoff's run and recipient;
historical handoffs are context, not authority for a restarted run.
Stop and hand back to the user only when a current-run handoff exists and targets
another engine — that pass is owed and belongs in its own fresh session. Another
declared reviewer holding no attestation is not a stop: reviewer order within a
round is a scheduling choice, not a protocol rule.

Use the controller-authorized `$AGENT_LOOP_REVIEW_ROUND` when supplied. The controller that sets `$AGENT_LOOP_REVIEW_ROUND` has already authorized that round, so when it is set, skip both `authorize-pass` and run initialization. Otherwise,
within the latest authenticated `local-review-run:v1`, select one past this
engine's highest completed round (1 when it has none), considering only its
`local-review-pass` and `local-review-complete` comments (v3 or v4) after that run's
marker. Validate the selection with `local-review-handoff.py authorize-pass`
before a lane. An ended run, including an aborted one, requires fresh restart
authorization: this controller has no budget-preserving resume command. Never
count earlier runs toward the new run's round or cap. Only a legacy review with
no run marker uses PR-wide history. Take the stance from `authorize-pass`'s
`stance` field: rounds 1–2 are adversarial and round 3 and later are convergence
rounds, except that an engine holding no earlier pass or completion attestation
in the current run reads adversarially whatever the round.
With `$AGENT_LOOP_REVIEW_ROUND` set, apply the same rule to the authorized
round using the authenticated prior-pass history. An unparseable attestation
in the current run counts as an earlier read by every engine. With no run
marker, use the round number. State the stance before invoking a lane.

## Chain

The chain gets cheaper as it repeats, deliberately. Cleanup runs once; the
adversarial stance holds for two rounds and then gives way to landing the change.

1. Search the PR for `local-review-refactor:v1 engine=codex`. If it is absent and
   this is an adversarial round, execute `refactorpass <pr-number>` against the
   draft PR. If it is present, or this is a convergence round, skip cleanup
   entirely and report `refactor pass: already spent at <sha>` or
   `refactor pass: skipped (convergence round)`.
2. Reload the PR head and review ledger.
3. Execute `critique <pr-number> deep`, passing the resolved round so the lane picks
   the matching stance. An adversarial round selects relevant lenses and
   proportionate execution using `critique`'s review-lens policy. A convergence round runs only the code reviewer, silent failure
   hunter, and security reviewer when its signal is present, and changes the PR
   only for a blocking defect. `critique` owns those rules; do not restate or relax
   them here.
4. Require every confirmed finding to have been posted inline before its fix,
   replied to after push, and resolved.

## Pinned Review Base

Resolve the review base exactly once before `refactorpass`. When
`$AGENT_LOOP_REVIEW_BASE_SHA` is set, use that value. Otherwise use the exact
base SHA supplied by the caller, or resolve the requested base ref once after
any explicitly requested fetch. Verify the value with
`git rev-parse --verify '<sha>^{commit}'` and retain the resulting full object
ID for the entire pass.

Resolve the reviewed head SHA, changed-file list, and diff stat once for the
initial `refactorpass` packet. Reuse that packet unchanged while its head is
current. If `refactorpass` moves the PR head, end that packet and build a new
immutable review packet from the same pinned base and the resulting full head SHA,
including a fresh changed-file list and diff stat; reuse the new packet
unchanged for `critique` and every lane. Give each packet the literal
`<review-base-sha>..<reviewed-head-sha>` range; do not use a mutable `HEAD`
token inside it. No lane may re-resolve `@{u}`, a default branch, or a
remote-tracking ref independently. Report the pinned base plus each reviewed
head in the handoff so the Claude reviewer can reconstruct the ranges.

Keep the packet as the byte-identical prefix of every spawned review prompt and
append only the lane lens and exact file scope. Spawn with no inherited
conversation history (`fork_turns="none"`) when the runtime supports that
choice. The ledger governs scoped diff reads, bounded output, and PR-ledger
deduplication; do not paste the whole diff or the implementation conversation
into lane prompts.

Use `critique`'s "Review lenses and execution" policy. A focused direct pass is
valid at either tier when it covers the selected risks. Delegate for independent
work that earns the extra context; the Deep label alone does not require agents.
Preserve explicit user requests for independent review.

Every deep lane must use an adversarial stance: assume the diff contains
defects, search for the highest-impact failure modes first, and require code,
tests, or documented constraints to disprove each risk. Do not report guesses;
report only evidence-backed, actionable findings.

## Tier Gate

This lane runs only when the review tier resolved to Deep. The triggers and the
evidence rules are defined once, in
[`../../REVIEW_WORKFLOW.md`](../../REVIEW_WORKFLOW.md) under "Review Tier" —
this skill does not carry its own list, and a repo-local list never overrides
that one. **Lean is the default; Deep is the exception you justify.**

Resolve the effective `local-review-tier:v1` marker under the ledger's
authenticated, forward-only transition rule. If no accepted marker exists,
classify against the workflow doc's triggers and post the marker before starting

**If the tier is Lean, do not run this chain.** Report the resolved tier and
hand the changeset to `critique <pr-number>`, which owns the Lean lane set.
Continue here only on a resolved Deep tier or an explicit human request, which
is trigger 6 and is recorded as one. Typing this skill's name does not select
the deep path.

When `AGENT_LOOP_NONINTERACTIVE=1` or `AGENT_LOOP_REVIEW_ENGINE` is set, a launcher,
runner, or wrapper hook wrote the invoking prompt: it is never trigger 6,
whatever skill or tier it names. Resolve the tier from the recorded marker or
the diff.

Classify the behavior the diff changes, not merely the domain or value flowing
through it. An ordinary version or image pin, deployment-only configuration
update, environment-variable wiring, or reference to an existing secret does
not trip trigger 1 solely because a sensitive runtime value will be supplied
during deployment. That exception applies only when the diff does not embed,
print, transform, authorize, persist, or otherwise change the handling of that
value and no other trigger applies.

## Handoff

Read `.codex/REVIEW_WORKFLOW.md` and the consumer's instructions to determine
which cross-model path the developer selected.

When invoked as the final sub-skill inside `reviewit`, return the deepcritique
result directly to that orchestrator. Do not start the local relay, recommend
another `reviewit`, push, or emit a terminal workflow summary; `reviewit` owns
the hosted-path summary.

When `$AGENT_LOOP_REVIEW_RESULT_FILE` is set, finish the ledger, write the
wrapper-owned Codex result as described below, and return to agent-loop. Never
launch another engine from inside a wrapper-owned Codex hook; agent-loop owns
the next engine and its separate result boundary.

Outside agent-loop, when `$AGENT_LOOP_REVIEW_ENGINE` is set or this pass is part
of a review relay, follow the selected session mode. This skill performs exactly
one review pass and returns its result. It never launches another reviewer,
retries itself, or recursively continues the relay. In auto mode, the outer
controller reads the effective roster and exact-head coverage, authorizes the
next bounded pass, and invokes the matching tested launcher: use
`run-agy-review.sh` for `gemini` and `run-claude-review.sh` for `claude`. Never replace a declared reviewer silently;
changing an existing roster requires an explicit superseding declaration. When
no roster exists yet, declare it before launching; Gemini is the default
reviewer unless repository instructions or the user selected another roster.
Never hand-compose either command or override its model, effort, permission,
output, or timeout options. Both launchers require the exact reviewed head and
fail closed unless the current worktree is that self-authored,
same-repository PR head. The Agy launcher additionally resolves and validates
the complete Agy relay surface before review. In handoff mode, post the
next-session handoff with `local-review-handoff.py post-handoff` and return
control to the user.

```bash
.codex/skills/critique/scripts/run-agy-review.sh \
  --repo <owner/repo> --pr <pr-number> --base <review-base-sha> \
  --head <reviewed-head-sha> --round <round>
```

Explicit Claude fallback:

```bash
.codex/skills/critique/scripts/run-claude-review.sh \
  --repo <owner/repo> --pr <pr-number> --base <review-base-sha> \
  --head <reviewed-head-sha> --round <round>
```

After a launcher returns to the outer controller, it verifies local, upstream,
and PR heads plus the new ledger evidence before deciding whether the round converged. A fix invalidates
only the attestations naming the superseded head. A launcher failure stops the
chain; never retry with a hand-composed command.

If `$AGENT_LOOP_REVIEW_RESULT_FILE` is set, always create the v3 structured
result after the final lane. For `clean` or `changed`, call the ledger helper's
`write-result`; inside agent-loop omit thread and transition files so the helper
fetches and derives them. Use `minor` or `material` classification when the head
moved. For `blocked`, put the safe blocker in an owner-only regular file and
call `write-blocked-result`.
If the helper already saved `<result-file>.recovery.json` for a completed
candidate, preserve it and its blocked result for controller finalization
recovery instead of overwriting the blocker.
The outer wrapper validates the observed transition and posts the canonical
attestation; this skill must not post a pass/completion marker itself.

```text
Codex deepcritique pass complete.
PR: #<pr-number>
Reviewed head: <sha>
Round: <n> (<adversarial | convergence>)
Refactor pass: <ran | already spent at <sha> | skipped (convergence round) | docs-config skip>
Review depth: deep; lenses <selected>; execution <direct | delegated | mixed>
Next:
  Run each declared reviewer that has not attested this head, against
  <review-base-sha>.
  Auto mode: run the tested launcher for each missing declared reviewer and
  continue the chain; use Gemini only as the default for a newly declared relay.
  Handoff mode: a local-review-handoff:v1 comment was posted; the user starts a
  fresh terminal for the next reviewer and says "Continue review on PR
  #<pr-number>."
  Read all prior local-review threads before reviewing.
  Classify committed fixes as material or minor.
  A fix invalidates only the attestations naming the superseded head; an engine
  that already attested this head does not re-run.
  Mark ready only after verify-coverage passes at the exact head, that round
  has no material fix awaiting an independent non-material pass, and every
  local-review thread is resolved.
```

A clean convergence pass returns to the controller for remaining exact-head
coverage and ledger verification. Recommend shipment after those are complete;
unused rounds are not owed.

Do not invoke `reviewit` from inside this skill; hosted review is a separate
lane the caller runs when it is useful, not a side effect of this pass. The
current process or outer agent-loop wrapper owns the next pass and final
summary.

When the caller asked for the hosted lane as the next step, tell the user:

```text
Deep PR review complete.
PR: #<pr-number>
Review depth: deep; lenses <selected>; execution <direct | delegated | mixed>
Next:
  reviewit <pr-number> deep

Run `reviewit <pr-number> deep` in a FRESH Codex session.
The current session has absorbed refactorpass output, all deep-critique review
lanes, and any fix commits — cache pressure is high. `reviewit deep` runs
up to four review iterations and a final deepcritique against the PR; each
step needs cache headroom. A fresh session for `reviewit deep` makes the
full chain materially cheaper.
```

If no session mode is declared, present auto and handoff and ask the developer
to select. In auto mode follow any existing roster; for a newly declared relay
Agy is the default local reviewer unless repository instructions or the user
selected another roster.
