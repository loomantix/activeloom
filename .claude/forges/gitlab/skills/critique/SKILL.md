---
name: critique
description: PR-first adversarial review. Lean mode runs the highest-signal local Claude lenses; `deep` selects the full relevant matrix. Verified findings are posted inline before fixes, then replied to and resolved after a pushed fix.
argument-hint: (optional PR number and/or "deep"; "silent" keeps the review off the PR)
---

# /critique — PR-first adversarial review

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

Run a bounded local Claude review against an open draft PR. GitHub review
threads are the durable context ledger: later reviewers must see what earlier
reviewers found, how it was fixed, and why a thread was resolved.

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
  `node .claude/skills/critique/scripts/review-ledger.js head-pipeline --repo <path> --pr <iid> --head <sha>`.
  It refuses a pipeline that ran on another commit.
- Silent mode is not available on GitLab, and the ledger refuses it. If the
  caller explicitly requested `silent`, report the refusal and stop rather than
  continuing loud; otherwise run the review loud.
- File an urgent follow-up as a GitLab issue.

## Mode resolution

Mode follows the resolved review tier, not the caller's habit. Parse
`$ARGUMENTS` for an optional PR number and the word `deep`; `deep` asserts that
the tier resolved to Deep, and Phase 0 checks it against the PR's tier marker.

- Lean mode runs `code-reviewer` and, when the diff contains error/async
  signals, `silent-failure-hunter`.
- Deep mode selects only the relevant lenses from `code-reviewer`,
  `silent-failure-hunter`, `type-design-analyzer`, `comment-analyzer`,
  `pr-test-analyzer`, `security-reviewer`, and the tenant-coupling pass.
- Five agents is the maximum for one pass. The matrix is a ceiling, not a
  target.

## Stance resolution

Before selecting lenses, use the controller-authorized `$AGENT_LOOP_REVIEW_ROUND`
or the round supplied by `/deepcritique`. The controller that sets `$AGENT_LOOP_REVIEW_ROUND` has already authorized that round, so when it is set, skip both `authorize-pass` and run initialization. Otherwise select one past Claude's
highest completed round within the latest authenticated `local-review-run:v1`
(1 when it has none), using only its pass/complete comments after that run marker.
Honor the run's cap and confirm the round with the run controller at
`.claude/skills/critique/scripts/local-review-handoff.py` (`authorize-pass`);
every root ships the same bytes. If it is absent from the checkout,
report that and stop rather than running unauthorized. Follow the workflow's
[run initialization](../../REVIEW_WORKFLOW.md#start-an-interactive-run-before-authorizing-a-pass)
when no run exists. An ended run, including an aborted one, requires fresh
restart authorization: this controller has no budget-preserving resume command.
Earlier runs never consume a new run's budget, and PR-wide history cannot
substitute for the authenticated run required by `authorize-pass`.

The stance follows the tier's schedule, not the round ordinal alone:

- **At Deep, rounds 1–2 run adversarially and round 3 and later run in
  convergence mode.**
- **At Lean the cap is two rounds: round 1 is adversarial and round 2 is the
  convergence round.** A Lean PR arriving at round 3 is mis-tiered or not
  converging; report which and stop rather than opening it. The exception is a
  round spent only on integrating the base. When
  `$AGENT_LOOP_REVIEW_DIFF_UNCHANGED` is `1`, the runner has already found the
  PR's diff byte-identical to one both engines reported clean: run the round as
  the convergence round without recomputing it. Without the runner, check it
  yourself: when Claude's latest `local-review-pass:v3` or `v4` marker names
  `base=B head=H` and `git diff B H` is byte-identical to `git diff` from the
  recorded PR base to the recorded head, the change has already converged. Run
  the round as the convergence round.
- **The first round after an escalation is adversarial whatever its ordinal**,
  per the workflow doc's escalation rule.
- **A late joiner's first read is adversarial whatever its ordinal.** An engine
  holding no earlier pass or completion attestation in the current run reads
  adversarially; an unparseable attestation in the current run counts as an
  earlier read by every engine, and with no run marker the round number decides.

In an adversarial round the matrix and dispositions below apply as written. In a
convergence round both engines have already read the change cold; the goal moves
from challenging it to landing it. Convergence mode overrides the lens table and
the fix bias, as set out under "Convergence rounds" below. It does not change the
post-before-editing, reply, or resolve contract, and it does not raise the round
cap.

When `$AGENT_LOOP_REVIEW_ROUND` is set, derive the stance from this schedule; otherwise take it from `authorize-pass`'s `stance` field. State the round and
stance in the output. The ledger refuses a convergence result that fixed a
non-blocking finding.

## Phase 0: Fresh context and PR boundary

### Context-window check

If this session authored the change or carries dense implementation context,
stop and recommend a fresh Claude session. Continue only after an explicit
override. Fresh eyes and prompt-cache headroom are part of the review quality
contract; see [`../../MODEL_NOTES.md`](../../MODEL_NOTES.md) §8.

Cleanup and fixes made inside this same already-fresh review pass do not make
it an authoring session. Continue from refactorpass with the enclosing identity
and snapshot; do not demand a new session between those phases. This exception
does not admit a session that implemented the feature before review started.

### PR-first pre-flight

1. Load [`../../references/local-review-ledger.md`](../../references/local-review-ledger.md).
2. Require a clean, committed feature branch, not `main`, `master`, or
   `staging`.
3. Reuse the branch's open PR. If none exists, push normally and open a draft
   PR before starting a reviewer.
4. Require local HEAD, remote head, and PR head to match.
   When continuing the same wrapper pass after refactorpass, instead require
   remote and PR heads to equal the recorded pre-pass head and local HEAD to
   equal its recorded cleanup commit, a descendant of that head. Retain the
   original before SHA; any unrelated head movement goes to reconciliation.
5. Record the exact PR base and head SHAs. Read the actor-owned issue comments
   needed to resolve the tier, round, and stance, excluding every comment whose
   marker begins `local-review-telemetry:`.
6. Resolve the round and stance now, before the telemetry boundary or any branch
   that can emit. Read the effective tier marker already on the PR — reading it
   only — and fall back to `adversarial` when none exists, which is correct
   because a PR carrying no tier marker has had no prior round and both schedules
   make round 1 adversarial. `emit-telemetry` requires `--stance` and offers no
   way to omit it.
7. Take the pass telemetry snapshot now that its mandatory repository, PR,
   base, head, round, and stance identity exists, per
   [`../../REVIEW_WORKFLOW.md`](../../REVIEW_WORKFLOW.md) "Pass Telemetry". The
   helper is a no-op when extraction is not enabled for this repository, and it
   reports the separate emission gate that decides whether this pass may publish
   a record at all. The skill and identity-resolution setup above is outside the
   measurement boundary. When the runner opened the boundary, reuse its key and
   snapshot per "Runner-owned boundary" instead.
8. Read every prior review thread, including resolved and outdated threads.
   Telemetry markers are not review context: exclude them by marker prefix and
   never carry one into a finder prompt or packet. Where any remaining thread
   carries a v3 finding or disposition record, write its comment IDs before
   running a lane to an owner-only regular file as a JSON array of unique
   positive integers (for example `[123, 456]`, or `[]` when none exist): that
   snapshot is the ledger's `--historical-comment-ids-file`, and it is the one
   attestation input that cannot be reconstructed once this pass has posted its
   own findings.
   An enclosing deepcritique already captured this snapshot before cleanup:
   reuse it unchanged so this pass's cleanup findings remain current-pass
   evidence, rather than taking a new snapshot that marks them historical.
9. If a failure terminates this pass after the snapshot boundary, emit
   `status=blocked` before returning. This applies from here on, not only at
   Phase 4 — a pass that dies in Phase 1 through 3 never reaches the output
   phase, and that is exactly the pass the `blocked` record describes.
   A failure in steps 1–6 reports `telemetry not emitted: boundary unresolved`
   instead; it does not yet have the mandatory identity needed to emit.

Do not begin a reviewer until the PR ledger is available. Do not use a
force-push to establish or update the review branch.

### Tier resolution

Resolve the effective `local-review-tier:v1` marker under the ledger's
authenticated, forward-only transition rule. If none exists, classify against
the tier triggers in [`../../REVIEW_WORKFLOW.md`](../../REVIEW_WORKFLOW.md) and
post the marker before starting a lane; Lean is the tier when no trigger
matches. Run the lens set for the recorded tier. A `deep` argument from an
internal `/deepcritique` handoff only asserts that tier; a direct human `deep`
request is trigger 6 and posts a Deep replacement that preserves recorded
triggers and adds 6 before lanes start. When `AGENT_LOOP_NONINTERACTIVE=1` or
`AGENT_LOOP_REVIEW_ENGINE` is set, a launcher, runner, or wrapper hook wrote the
invoking prompt: it is never trigger 6, whatever skill or tier it names. Resolve
the tier from the recorded marker or the diff. Escalate mid-pass only on a
confirmed finding that reaches a trigger, per the workflow doc's evidence rule,
and post the replacement marker naming it. State the resolved tier and trigger
alongside the round and stance.

## Phase 1: Select the review lenses

Always include `code-reviewer` (`pr-review-toolkit:code-reviewer`) when source
code changed. Add only lenses whose signal exists, using the canonical lens IDs:

| Diff signal                                                    | Lens (`canonical ID`)                                    |
| -------------------------------------------------------------- | -------------------------------------------------------- |
| correctness, regressions, contracts, conventions               | `code-reviewer`                                          |
| try/catch, fallback, async, error propagation                  | `silent-failure-hunter`                                  |
| new or changed public types/generics                           | `type-design-analyzer`                                   |
| substantial comments or docstrings                             | `comment-analyzer`                                       |
| new/changed tests                                              | `pr-test-analyzer`                                       |
| auth, crypto, secrets, sensitive data, input or SQL boundaries | `security-reviewer`                                      |
| tenant/customer-variable behaviour or data normalization       | `tenant-coupling` (dedicated `code-reviewer` scope pass) |

If the pass brief names owed lenses, run them even when Lean or convergence
would omit them (convergence fix rules still apply). Skip any lens the brief
names as suppressed for this engine in this run; never reword a prompt to evade
a refusal.

Every finder prompt must identify the exact head and diff, ask the agent to
read the source, request every plausible finding with severity and `file:line`,
and impose a concise output ceiling. Name the four-rung ladder from
`../../REVIEW_WORKFLOW.md#finding-severity` in the prompt —
`blocking`, `major`, `minor`, `nit`, rated on blast
radius — so lenses do not each invent their own scale. Do not ask finders to
suppress findings by confidence. Run selected agents in parallel; the
orchestrator verifies them.

Finders inspect the pinned source and return hypotheses. Every finder brief
must make that read-only ownership explicit: no source edits, mutation tests,
test-suite runs, builds, installs, or CI polling. A needed dynamic probe comes
back as a proposed command. The orchestrator runs mutation probes only in a
disposable copy, so a fail-open test edit cannot escape into the review branch.

Explicitly audit claims about un-diffed plumbing: when a PR description or comment
claims existing background plumbing already handles a new event, field, or state
transition ("already re-polls", "already listened to", "existing pipe handles this"),
treat the claim as an unverified hypothesis. Open and inspect the referenced producer
or consumer directly to verify its dirty-checking, filtering, and propagation logic.

Read the repo-local review addendum first. Check for
`.review/addendum.local.md` in the repository under review; if it exists, read it
before selecting lenses and fold each of its sections into the brief of the lens
it names. It is consumer-owned and never synced, which is what makes it safe to
append to — the role prompts and this skill are overwritten by the next sync, so
a lens learned from a review cycle survives only if it lands there. If a lesson
would be true of any codebase, it belongs in this skill or a role prompt
upstream instead; if it names this repo's flags, paths, or past incidents, it
belongs in the addendum.

Fold each heuristic below into the brief of every selected lens it names,
alongside the addendum. Each names the diff signal that triggers it; it adds a
place to look and changes neither lens selection nor the report-everything
contract.

- `silent-failure-hunter` — when the diff adds or changes a retry, fallback, or
  circuit-breaker wrapper, trace whether the error it raises or logs loses the
  last diagnostic cause: a synthetic "circuit open" or generic wrapper error in
  place of the timeout, network, or upstream failure that tripped it. A
  sanitized public error that keeps a correlatable internal cause preserves
  diagnostic value.
- `code-reviewer` and `type-design-analyzer` — when the diff adds a type that
  implements a trait, interface, or base class with default methods, trace each
  inherited default the type leaves as an omitted override (a numeric coercion
  returning `0`, a predicate returning `false`) to the domain result it
  produces, and report one that yields a wrong result for the new type.
- `pr-test-analyzer` — when the diff adds or changes tests, fixtures, or runner
  configuration, check whether a required assertion disappears: a silent skip
  or early return on missing setup, a fixture or config loader that ignores
  unknown keys so a misspelled check never runs, or a path that evaluates no
  assertion. Assertions in helpers count.
- `pr-test-analyzer` — when the PR or its linked issue identifies a bug fix and
  the diff adds or changes its regression test, check the PR body for
  red-before-green evidence: the pre-fix failing command and the failure it
  showed, a strict expected-failure marker removed in the fix commit with an
  earlier run or record identifying the intended failure, or a recorded seam
  limitation with the reproduction evidence available. Report a missing record; the
  expectation is advisory, because some fixes have no suitable test seam.
- `silent-failure-hunter` and `pr-test-analyzer` — judge what the code does
  independently of comments that rationalize a swallowed error, a fallback, or
  a skipped test.

Brief each finder per the ledger's diff-delivery rules: resolve the changed-file
list once, name the paths that lens owns, and prefer `git diff <base-sha>..HEAD
-- <path>` over handing every agent one whole-diff artifact. Scope a lens by the
files it reviews, never by the findings it may report.

### Convergence rounds (any round whose stance is convergence)

Run only `code-reviewer`, `silent-failure-hunter`, and `security-reviewer` when
its signal is present, plus any lens the brief names as owed. Drop `type-design-analyzer`, `comment-analyzer`,
`pr-test-analyzer`, and the tenant-coupling pass: they found what they were going
to find in rounds 1–2, and they audit a surface that regenerates every time it is
hardened, so they are guaranteed to return work and guaranteed not to change what
ships.

Brief those finders exactly as an adversarial round does. They still report
everything they find with severity attached — a reviewer instructed to withhold
by severity or confidence drops real defects, and this narrowing is a disposition
rule enforced one level up, not a reporting rule pushed into the agent. See
[`../../MODEL_NOTES.md`](../../MODEL_NOTES.md) §1.

## Phase 2: Verify and deduplicate

Combine the outputs, inspect the code, and reject false positives,
pre-existing issues outside the diff, and unsupported style preferences.

Before presenting or editing a surviving finding:

Settle reachability, severity, and intended disposition first, using
[Recover a blocked pass](../../REVIEW_WORKFLOW.md#recover-a-blocked-pass).
Keep finder hypotheses separate from the final posted severity: a scheduled
follow-up cannot also be a blocking deferral.

1. derive its stable fingerprint;
2. search all prior local-review threads for that fingerprint or defect;
3. reuse the existing thread when present;
4. otherwise post one inline comment on the right-side diff line using the
   marker and content contract from the ledger.

The inline comment must exist before the corresponding edit. If no defensible
diff anchor exists, keep it out of the automated fix loop. Track it separately
only when it clears the urgent-follow-up bar in Phase 3.

If no new confirmed finding survives and the enclosing review hook did not move
the head, finalize a `clean` v3 result per the ledger. When deepcritique's earlier
refactorpass committed, continue through Phase 3 to publish and dispose any
pending cleanup even when this lane found nothing new. Preserve the enclosing
hook's original before SHA and finalize `changed` with classification `minor`
and the fixed cleanup finding set after validation. The informational refactor
latch does not supply result evidence. Under agent-loop the wrapper
owns the canonical pass attestation; a standalone pass must attest through the
helper before reporting completion. The helper's snapshot flags are optional
inputs — omit them and it reads the threads live — so a pass that did not seal
one still attests. Never report a pass complete on a write-up that only names
the marker in prose; if the helper refuses, finalize `blocked` with its
diagnostic instead. Return that result to the outer controller for the
workflow's bounded recovery; it does not by itself end the controller's run.

## Phase 3: Disposition and fixes

Treat validity and actionability as separate decisions. A technically real
concern is not automatically worth changing the PR or growing the backlog.

Fix a confirmed finding only when the expected harm avoided clearly outweighs
the churn and regression risk of the fix. Judge that from how likely a user is
to reach the path, the impact and breadth when they do, recoverability,
confidence in the root cause and correction, and the change's size, complexity,
compatibility cost, and regression risk.

For security findings, require a credible exploit path: identify the reachable
boundary, attacker capability and preconditions, missing or bypassable control,
and resulting impact. A theoretical weakness, generic hardening opportunity, or
severity label without a plausible path to discovery and exploitation does not
by itself justify churn.

Create a GitHub issue only for an urgent follow-up: a concrete, high-impact
defect that is important enough to schedule within roughly the next two weeks,
but whose safe fix should not land in this PR. Ordinary deferred backlog,
speculative hardening, cleanup, and low-likelihood edge cases get no issue. If
already posted, reply with `outcome=deferred` and the no-issue rationale; keep a
concern that does not clear the actionable finding bar out of the PR ledger.

In a convergence round, the bar tightens further toward landing the change.
Change the PR only for a realistically reachable `blocking` defect, as the
workflow's Finding severity section defines it, that also clears the bar above.
Judge the behavioral consequence rather than the file type:

- Fix a blocking finding with the smallest edit that clears it. No refactor, no
  rename, no new abstraction, no test or comment hardening alongside it.
- Defer every confirmed non-blocking finding and resolve its thread. Create and
  link an issue only when it clears the urgent-follow-up bar above; otherwise
  reply with `outcome=deferred` and a concise no-issue rationale. Deferral here
  is the expected disposition, not an admission of scope creep.
- Dismiss false positives or suggestions that would make the code worse with
  concrete evidence and resolve the thread without editing.

The findings a convergence round defers may still be real. Fixing them in this
PR is the wrong call when the expected benefit does not justify moving the head
and re-staling the other engine's attestation. Land the change; let only urgent
follow-ups grow the backlog.

For confirmed fixes, including cleanup inherited from refactorpass:

1. make the smallest safe edit;
2. run focused tests for what the fix changes;
3. commit all corrections locally, then publish once for the enclosing pass.
   When `$AGENT_LOOP_REVIEW_PUSH_HELPER` is set, write the publish-fixes
   manifest the ledger's "Fix, reply, and resolve" describes, then invoke the
   helper exactly once after the last fix; otherwise push normally. Include inherited cleanup commits
   even when this lane found no new defect. Skip publication only when the
   entire enclosing pass made no new commits;
4. require local HEAD, remote head, and PR head to match;
5. use the deterministic helper's resumable `dispose` transaction with the fix
   SHA, validation result, fingerprint, and occurrence for every pending
   finding, including cleanup. Then post any pending cleanup latch using the
   current published head;
6. before the attestation, settle the full gate, per the ledger's "Validate
   before attesting". If this pass changed code, or no recorded pass of the
   suite exists for the exact tree at the final head, run the repository's
   gating suite unfiltered. Otherwise cite the recorded run and run focused
   tests for what this pass checked. A recorded pass is an attestation on this
   PR, or a CI run that ran the whole suite, naming a commit with the same tree.
   The focused run in step 2 dispositions the finding and is never that
   evidence. Name the command, config, and SHA in the attestation. A red gating run is itself a blocking finding, even
   when it predates this round, and applies to a `clean` pass just as much as a
   changed one. Under agent-loop (`$AGENT_LOOP_REVIEW_CONTRACT_VERSION` is set)
   skip this run: the wrapper's validation hook is the gating run on the exact
   head after the pass, and its result stops the pass when red. Run focused
   validation for your fixes only, and write the result only after every
   command you started has finished;
7. after the final lane, write the v4 structured result with `write-result`,
   passing `--completed-lens <id>` for every completed canonical lens (and
   `--declined-lens <id>=<private-refusal-file>` plus `--model <id>` for any
   non-`code-reviewer` lens first refused on policy grounds in this pass; the
   helper adds earlier refusals itself and rejects a repeat). At least one lens
   must complete, and `code-reviewer` is required whenever source code changed and
   cannot be declined; if `code-reviewer` is refused or zero lenses complete,
   stop via whole-pass refusal or block. Under agent-loop the wrapper owns the
   committed-pass marker.

Never resolve a finding merely because code changed. A marked thread requires
both a response and an explicit resolution. Never batch unrelated findings
into one ambiguous thread.

Material fixes invalidate prior clean-pass attestations and require the next
local engine to review the new exact head. Minor-only fixes do not by
themselves start an unbounded new round.

Classify by effect, not path or finding severity. `material` includes any
substantive correctness, security/privacy, data-safety, compatibility,
deployment/sync, or review-integrity change, including a test or workflow
change needed to prevent a false green. `minor` is low-risk non-behavioral
cleanup, clarity, or test/docs polish.

Severity is a property of the finding, classification a property of this pass's
diff, and neither implies the other. A non-behavioral clarification may be a
`minor` pass; a test change that prevents a false green remains `material`.
Never restate a severity
to reach a classification: the thread's severity is fixed evidence, and the
classification is read off the diff. See "Finding severity" in
`REVIEW_WORKFLOW.md`.

Every engine attestation remains exact to the head it reviewed. A later minor
fix does not rewrite that evidence or claim the other engine reviewed the new
head. The outer round may still converge through an explicit minor transition;
a material transition moves the head, which invalidates precisely those
attestations that named the superseded commit.

## Phase 4: Output

Once the v3 result is finalized and any fix commits are pushed, take the
prompt-stack digests and emit this pass's telemetry record per
[`../../REVIEW_WORKFLOW.md`](../../REVIEW_WORKFLOW.md) "Pass Telemetry", with
`--pass-type review` and the status this pass reached. A record that cannot name
the prompt generation it ran on cannot be compared against the next one, so the
two digests are part of emitting, not an optional extra.
Emission runs last because it must describe the finished pass, and it exits zero
whether or not it succeeded: a telemetry failure is reported and never retried
into the review, never changes the v3 result, and never delays marking the PR
ready.

Report the PR and reviewed head, the resolved tier and its trigger, the round
and stance, mode and lenses, disposition/thread counts, validation, fix SHAs,
and whether material fixes require another local-engine pass. Reporting this
pass's own measured spend here is permitted; reading any earlier pass's record
is not.

A clean convergence pass ends Claude's work at this head. Record the result
and hand it to the controller, which verifies every owed exact-head attestation
and the ledger before recommending shipment. Unused rounds are not owed.

If this Claude pass made a material fix, it moved the head: every declared
reviewer whose attestation named the superseded commit re-runs against the new
head, and a reviewer that already attested this head does not. In session mode
that re-run is a fresh terminal; in auto mode it is that engine's checked-in
launcher — `.claude/skills/critique/scripts/run-agy-review.sh` for `gemini` — followed by a
`verify-coverage` check at the exact reviewed head, per
[`../../REVIEW_WORKFLOW.md`](../../REVIEW_WORKFLOW.md). Otherwise it completes Claude's part of the current round. Always finalize
`clean`, `changed`, or `blocked` per the ledger's wrapper/standalone ownership
rule before returning. A one-pass invocation leaves reviewer scheduling to its
outer controller. Use `write-result` for `clean` or `changed`, and use
`write-blocked-result` with an owner-only blocker file for `blocked`.
If finalization preserves `<result-file>.recovery.json`, keep it and the
helper-written blocked result for the outer controller; report the failure
without overwriting either file. Use a new blocker only for unfinished review
work.

## Boundaries

- Do not force-push or merge.
- Do not invoke hosted reviewers; they are a separate lane the caller runs, not a side effect of this skill.
- Do not print raw model logs in the PR.
- Do not mark the PR ready while marked threads are unanswered or unresolved.

## Source of truth

This skill lives upstream at `.claude/skills/critique/` and is synced to consumer
repositories.
