# Review Workflow

This file is synced from `loomantix/activeloom` into consumer repos. Consumer edits
will be overwritten on the next sync.

## Automatic chain execution

For an explicitly requested automatic review chain, use the deterministic
`.codex/skills/critique/scripts/review-chain-runner.py` controller. Resolve the
tier and its triggers first — after the [human-glance gate](#human-glance),
which starts no run for a docs/config-only range or an unanswered small-change recommendation — then supply either an exact `--chain` or a repeating
`--cycle --until-converged`. Do not implement the outer loop in conversation.
Read [runner usage](../.codex/references/review-chain-runner.md) before starting;
it defines required validation commands, durable checkpoints, and recovery.
The Codex control surface must be installed even when another engine starts
the command. If it is absent, report the missing installation; do not substitute
a raw reviewer CLI or silently fall back to a conversational auto loop.

Reviewer model, effort, and engine order come from the user's review profile, a
file outside every repository that the `review-setup` skill creates and edits.
Before starting a run, read it with
`python3 -I .claude/skills/review-setup/scripts/review-profile.py show --repo <owner/repo>`.
When it reports `"configured": false`, run `review-setup` with the user first;
never start a run on settings the user has not confirmed. Unless the user names a
plan, read the tier's order from `review-profile.py order --tier <lean|deep> --repo <owner/repo>`.
Use `--chain` for a one-engine order and `--cycle --until-converged` for two or
three engines. Run the order as returned: a request to run "the review chain"
names the runner, not a plan, so it adds no engines, repeats no steps, and does
not select the Deep order. A one-engine chain reports plan completion; it cannot establish
independent convergence. The runner pins each engine's settings when the run
starts, so a profile change applies to the next run, not the one in progress.

In Claude Code, start the runner with the Bash tool's `run_in_background` and
wait for its completion notification instead of polling: a chain outlasts any
foreground command timeout. When it returns, read the exit status and final JSON
line and act on the outcome table in the runner usage.

Each worker owns one pass only. The runner owns launch order, result verification,
attestation, and bounded progression. Existing handoff sessions and the separate
issue-implementation `agent-loop` keep their own contracts. An active legacy run
is not silently converted to a new plan or granted a fresh budget.

## Starting the review chain

When a PR needs review and the session runs inside herdr (`HERDR_ENV=1`) with
the herd skills installed, the default entry point for every user is
`/hreview <pr-number>`, typed in a fresh session, or `/horch`,
which always starts review chains through `hreview`. Recommend that and nothing
else: `hreview` runs the review profile's engines in order, each pass in a
fresh pane, so the author session never reviews its own change. Otherwise,
run each pass yourself in a fresh session, in the profile's order.

This sets the default recommendation. It does not override an explicit request
for the automatic chain, the local-or-hosted question when a request names no
style ([Hosted Reviewers](#hosted-reviewers)), or a one-pass reviewer's return
to its controller: that session recommends no entry point.

`reviewit` is not a step of this chain. Never recommend it as the next step
after a local pass or a converged chain; offer it only when the user asks for
hosted review ([Hosted Reviewers](#hosted-reviewers)).

## PR-First Rule

Open a draft pull request before any local cleanup or adversarial review. Every
local pass, whichever engine runs it, uses GitHub review threads as durable
shared context: post each verified finding inline before editing, push the
correction, reply with the fix and validation, then resolve the thread. Every
pass reads resolved as well as unresolved threads before reviewing the current
head.

Load [the local review ledger](references/local-review-ledger.md) before running
`refactorpass`, `critique`, `deepcritique`, `codex-review`, or local review hooks.
That file is the engine-neutral protocol from ActiveLoom's
`packages/review-ledger` package, vendored verbatim into every harness root so
all engines read the same contract. The helper bundle beside it is built from
that package and pinned by `review-ledger.version` and `review-ledger.integrity`;
ActiveLoom CI rebuilds the bundle and fails when a vendored copy differs, so a
helper change belongs in the package source rather than here. Where the protocol writes
`<ledger-helper>`, this engine's path is:

```text
.claude/skills/critique/scripts/review-ledger.js
```

## Finding severity

Rate findings by the behavior and people affected, using the same four levels
in every engine and lens:

- **blocking**: ships materially wrong behavior, loses or corrupts data, exposes
  a credible security/privacy exploit, breaks a public contract, or breaks rollout.
- **major**: a reachable defect with a concrete user or operator consequence
  that does not meet the blocking bar.
- **minor**: a limited defect or improvement with no material behavioral consequence.
- **nit**: style or preference, with no defect.

Severity describes a finding; pass classification describes the effect of its
fix. Apply the classification rules in the packaged ledger protocol separately.
Instructions and tests can affect review integrity, so their file type alone
does not determine severity or classification.

## Review Tier

Resolve the tier **before the first reviewer runs**, on every path that passes
the [human-glance gate](#human-glance). An
unresolved tier is not a neutral state — it is how the expensive path becomes
the default. **Lean is the default; Deep is the exception you justify.**

State the resolved tier and the trigger that selected it — or `no trigger` — in
the pass output, and post the ledger's `local-review-tier:v1` marker once per
PR. Later rounds resolve the effective marker under the ledger's authenticated,
forward-only transition rule instead of reclassifying the unchanged range; a
tier re-derived from scratch each round drifts back to Deep.

### Human glance

A nonempty changeset with no review-significant file needs a human to read the diff and
merge, not a review chain. So does one whose code and configuration change is
short enough to read in full, unless a human asks for the chain. This outcome
sits below Lean and is decided first:
classification is the first step of `critique`, `deepcritique`, `refactorpass`, `reviewit`, `codex-review`,
and the review phase of `agent-loop`. It runs before a draft PR is
required or opened, before the context-window check, round, stance, and
telemetry snapshot, and before any ledger result, attestation, tier or refactor
marker, or telemetry record.

Classify the committed range against the open PR's base branch, or the
repository's default branch when the branch has no open PR:

```bash
git fetch origin <base-branch>
base_sha=$(git merge-base "origin/<base-branch>" HEAD)
node .claude/skills/critique/scripts/review-ledger.js classify-changeset \
  --base "$base_sha" --head "$(git rev-parse HEAD)"
```

**Verified zero-file comparison.** Before the glance routes, a successful,
complete classification with `"skip": true`, `classifications: []`,
`dependencyPaths: []`, `reviewSignificantFiles: 0`, and every `files` count zero
is a candidate for no AI content review. Confirm it against fresh Git evidence:
fetch the base and head refs successfully, resolve their full SHAs and merge
base, classify that exact committed range, and require
`git diff --name-status <merge-base sha> <head sha>` to exit 0 with empty stdout
and `git merge-tree --write-tree <base sha> <head sha>` to exit 0 with a tree
equal to `git rev-parse <base sha>^{tree}`: with several merge bases, an empty
diff against one of them does not show that the merge leaves the target unchanged.
`<base sha>` is the fetched base-branch tip, `git rev-parse origin/<base-branch>`,
never the `$base_sha` merge base used for classification above.
Zero line counts alone never qualify: binary, mode-only, rename and other
nonempty file diffs retain normal routing. Missing fields, malformed output,
failed commands, incomplete history or unavailable reads are blocks, never
empty results.

For an open PR, successfully read
`gh pr view <n> --json state,headRefOid,baseRefName,baseRefOid,changedFiles`
after the local checks. Require it open, `changedFiles: 0`, and head SHA, base
branch and base SHA equal to the fetched refs used above; local HEAD must equal
that head. A mismatch invalidates the evidence; fetch and classify again.
Without a PR, only the local no-content conclusion applies; it supplies no
shipping evidence. Before taking the PR route, read the common PR-wide
`run-state` through `local-review-handoff.py`: only `none` qualifies. A failed
inventory blocks; active runs stay with their controller, and foreign, ended or
transitioned runs keep their existing ownership, restart and scope restrictions.
Do not end, restart, replace or rewrite a run to obtain this exception.

Once verified, print and return without a chain, auto-glance, roster, review
result, attestation, tier/refactor marker or telemetry record:

```text
Verified zero-file diff at <head sha>: no AI content review needed. Normal shipping gates still apply.
```

This is not merge authority or an AI approval. Immediately before merge,
including after any CI wait, repeat the complete verification and require the
same head and base SHAs; changed refs invalidate the earlier conclusion. Keep
normal CI, mergeability, tests and repository-authority gates. Validate that the
prospective merge preserves the target/integration tree: record the target tree
and candidate merge tree, require equal trees, then validate the resulting tree
after merge. For an ancestry-only repair, also record the intended ancestor
commits, require them reachable from the candidate merge, and validate the
resulting ancestry after merge. List every commit the merge would introduce,
`git rev-list <base sha>..<head sha>`: each must be a merge commit, a commit that
changes no files against its first parent, or an intended ancestor of an
ancestry-only repair that the PR or the user names. A commit that changes files
and is undone later in the range still enters target history and can drop that
change from a later merge of its source branch, so any other commit blocks
shipping. Failure or unavailable evidence blocks
shipping. This route grants no restart, merge or deployment authority.

When the output has `"skip": true` and a non-empty `classifications` array,
print this line with N as that array's length, and stop:

```text
Human glance: N docs/config files, no review-significant changes — read the diff and merge. No review chain run.
```

When the output has `"smallChange": true`, the range is review-significant but
changes fewer than `smallChangeLimit` non-blank lines of application code,
configuration, or prompt surface, and touches no dependency manifest,
lockfile, submodule, or `.review/derived-artifacts.json`. Docs and generated lines do not count. Test lines do
not count toward the limit either, so a test-only range is small at any size
and the line below states them. A person reads a code change that size in
full, so the default is a recommendation, and the chain runs only when a
human asks for it. Read the diff against triggers 1–5 in
[What sets the tier](#what-sets-the-tier) so the recommendation says what a
missed defect would reach. Then print this line and stop the same way, with N
as `smallChangeLines`, T as `linesChanged.test`, M as
`reviewSignificantFiles`, and each matched trigger's number and name, or
`none`:

```text
Human glance recommended: N changed lines of code or config and T of tests in M files. Triggers: <matched triggers, or none>. Read the diff and merge, or ask for the review chain to run.
```

**Dependency updates.** When the output has `"dependencyUpdate": true`, every
review-significant file in the range is a dependency pin change: a lockfile, a
manifest or workspace-catalog version line, a GitHub Actions version or SHA pin,
a container image tag or digest, or a submodule gitlink. Beside the pins it may
carry only declared derived artifacts (`derivedPaths`): files the repository's
`.review/derived-artifacts.json` maps to a source and to a CI check that
rebuilds and compares them. The classifier accepts them only when no declared
source and not the manifest changed in the range, and the analysis gives
`clear` only when every check in `derivedChecks` passed at the exact head. No
review chain runs on it — not Lean, not Deep, not a human-glance recommendation, on any engine —
unless the dependency review override below applies. Its risk is upstream code this
repository does not contain, so it gets a dependency analysis instead: what
could break, the existing tests that exercise it (run), the signal that would
show a break after merge, and a verdict. Print this line, with N as the length
of `dependencyPaths`, stop with the same absence of review artifacts, and run
`/dep-analysis`:

```text
Dependency update: N dependency files, no review chain. Running the dependency analysis.
```

A range with a non-empty `dependencyPaths` and `"dependencyUpdate": false` is
**mixed**: a bump plus code. The code follows the normal route — this gate, then
the tier from triggers 1–5 — and the chain's reviewers leave the dependency
files to the analysis, except under the dependency review override. Once the
chain converges, the session that ends the run — the auto controller, the
herder, or the human who ran the last pass — runs `/dep-analysis` on
`dependencyPaths` at the converged head before marking the PR ready. A mixed PR
is ready to ship only with both the chain's convergence and a `clear` analysis
at the same head. Where the
bump can stand alone, a separate PR for it is the simpler route.

The analysis records its outcome as a PR comment whose first line is
`<!-- dependency-analysis:v1 head=<sha> verdict=<clear|gaps|broken|blocked> -->`.
Read the complete paginated PR comments through GraphQL, including `author`,
`body`, `createdAt` and `lastEditedAt`, and accept analysis markers only from
the authenticated GitHub actor (`gh api user --jq .login`), matching the review
ledger's actor boundary. Select that actor's latest analysis comment before
checking its exact first-line marker. The gate requires `verdict=clear` at the
exact current head; a newer non-clear or stale report must not fall back to an
older clear one. Comments
from other actors cannot authorize readiness or shipping or supersede that
actor's evidence. Require the selected comment's `lastEditedAt` to be null:
authorship does not authenticate edits by repository writers. An edited report
or missing edit metadata blocks the gate; never fall back to an older report.
Publish corrections as new comments, never edits. Re-fetch the selected report
and apply this rule immediately before readiness or shipping, including after
waiting for CI. Missing or malformed evidence blocks those gates.
`gaps` recommends a separate issue documenting the test and telemetry gaps, to
close before merge; re-run the analysis once it closes.

No human-glance recommendation authorizes a merge. When the repository's own
instructions gate merging the touched paths — a deploy on merge, an apply-before-merge order —
state that gate on the line after.

Otherwise continue the entry point unchanged. An unverified empty range or a
classifier that cannot run blocks the zero-file route; it is not human glance.
An empty merge-base diff that fails verification while the PR-wide lifecycle is
`none`, or with no PR, including one whose candidate merge tree differs from the
target tree, blocks this range's path: report the block and start no chain or
auto-glance, and do not ship. An empty range whose lifecycle is not `none` stays
on its run's existing lifecycle path.

- **Explicit request.** A human who directly asks for this change to be reviewed
  anyway overrides the gate; on a dependency update, that request is the
  dependency review override below. For a range with no review-significant file, that
  request is trigger 6: the chain runs and the tier marker records it. For a
  small change, the next rule sets the tier. Typing a review skill's name, or
  asking to "review this PR" or "run the review chain", is not that request:
  it invokes the entry point, which applies this gate and resolves the tier as
  usual. When `AGENT_LOOP_NONINTERACTIVE=1` or `AGENT_LOOP_REVIEW_ENGINE` is set,
  a launcher, runner, or wrapper hook wrote the invoking prompt: it is never
  trigger 6, whatever skill or tier it names.
- **Dependency review override.** Dependency recognition is a best-effort
  heuristic: the classifier pattern-matches lines and cannot prove a range is
  dependency-only. When a human directly asks for a dependency update to be
  reviewed anyway, the open PR carries the `review: full` label, its complete
  paginated label-event history records that label being applied, or the range
  matches an always-Deep surface in the repository's `## Review tier extensions`
  section of `.review/addendum.local.md`, classify again with `--force-review`
  added. The output then has `"dependencyUpdate": false` and
  `"dependencyReviewForced": true`, with `dependencyPaths` kept, and the range
  takes the mixed route: the chain runs, its reviewers review the dependency
  files as ordinary files and those files can set the tier, and
  `/dep-analysis` still covers `dependencyPaths` at the converged head.
  A matching always-Deep extension is a standing human request and selects Deep
  under trigger 6; it takes precedence over dependency routing. Read the current
  labels (`gh pr view <n> --json labels`) and every page of issue events
  (`gh api --paginate repos/<owner>/<repo>/issues/<n>/events`); a `labeled`
  event naming `review: full` keeps the override effective for this PR even
  after an `unlabeled` event. Label removal alone never revokes the request.
  Re-evaluate this durable override before readiness or shipping; unavailable
  or incomplete history blocks those actions. These sources are the only
  overrides. A session never adds the label or
  the flag on its own reading of the diff, and a prompt a launcher, runner, or
  wrapper hook wrote is not the request.
- **Small-change override.** After the recommendation is printed, a human's
  request to run the chain on this range, in any words, is the override: the
  entry point continues past this gate. The tier then resolves from triggers
  1–5, and the request is trigger 6 only when it asks for a deep review. The
  same holds when the request for this change to be reviewed anyway came
  before the recommendation. An open PR whose ledger already carries a tier
  marker has a chain under way: continue without recommending again.
- **Controller-scheduled passes.** When `$AGENT_LOOP_REVIEW_RESULT_FILE` is set,
  the controller that scheduled the pass owns the gate, and the pass reviews the
  range it was given; a pass the runner schedules does not gate again. The
  session that receives a request for an automatic chain applies this gate in
  full, small-change recommendation included, before it starts the runner: the
  human who asked is there to answer. `agent-loop` classifies before its first
  review round and has no human to act on a recommendation, so it gates on
  `skip` and `dependencyUpdate` alone and ignores `smallChange`. It does not
  resolve the dependency review override, so it stops a dependency update even
  when an override applies; run the chain from an interactive or herd entry
  point instead. On a mixed
  range it leaves the converged PR in draft and names `dep-analysis` instead of
  marking it ready.
- **Later pushes.** Every invocation classifies the whole range again. A push
  that adds a review-significant file takes the PR out of human glance, and tier
  resolution applies to the whole range.
- **The label.** Where the synced `review-glance-label.yml` workflow runs, the
  `review: human-glance` label marks a PR whose latest push classified the same
  way. It is a hint; the gate's own classification decides.
- **Misclassification.** When the classifier marks a file review-significant
  that has no runtime, contract, or security effect, the classifier rule is
  what is wrong. Continue the entry point, and open an issue naming the path
  and the rule that matched it. A session does not overrule `"skip": false` on
  its own reading of the diff, and the small-change count is the classifier's
  in the same way.

### What sets the tier

Tier is set by what a missed defect reaches, not by how hard the change is to
review. Difficulty is the wrong input: every subtle diff feels like it deserves
more scrutiny, and that feeling is what pulls a whole repo onto the deep path.

Resolve the changed-file list once with
`git diff --name-only <base-sha>..<head-sha>`, then walk the triggers below.
**Any one selects Deep; no trigger means Lean.**

1. **Sensitive path** — authentication, authorization, cryptography, secret or
   credential handling, PHI/PII, tenant or customer isolation. Evaluate the
   bounded-repair exception below before selecting this trigger. A dependency
   pin change never selects this trigger, except under the dependency review
   override; see "What does not set the tier".
2. **Irreversible in production data or a published artifact** — migration,
   backfill, a published package's API or version: anything a revert cannot
   undo.
3. **Fans out past this repo** — the synced `.claude/**` surface, the sync
   engine, a published package, a contract other repositories consume. One
   defect lands in every consumer.
4. **Non-obvious behaviour in deployed runtime code** — concurrency, retries or
   idempotency, cache invalidation, money or clinical calculation, state
   machines, partial-failure and rollback paths: correctness that is not
   readable from the diff.
5. **Recurring-incident area** — the touched paths produced a post-merge defect,
   revert, or hotfix in roughly the last 90 days. Evidence is a specific defect,
   revert, or hotfix commit you can name; ordinary commit traffic on an actively
   developed path is not evidence, and neither is the path being important.
6. **Explicitly requested** — a human directly asked for a deep review.
   Asking for a review, or for the automatic chain, without asking for Deep
   is not this trigger. Novelty alone does not select this trigger; assess the actual risk under
   triggers 1–5. An internal
   `deep` argument passed between tier-aware skills only asserts the recorded
   tier; it is not a new request.

### Bounded repairs

A narrow repair may remain Lean even on a sensitive path when it removes an
unsafe operation or restores an established invariant using existing controls,
without changing authorization, cryptography, tenant isolation, persistence,
public contracts, or the control's accepted value shapes. Verify the affected
call site and regression coverage; include the security and test lenses where
applicable. For example, replacing a sensitive log value with a constant or a
boolean passed through an existing type-restricted sanitizer can qualify.

This is an exception to trigger 1, not an exemption from risk review. Evaluate
triggers 2–6 independently. For trigger 5, the original defect being repaired is
not by itself evidence of repeated failed fixes; a recurring regression or a
separate recent defect in the same behavior still counts. A new sanitizer, a
broadened allowlist value shape, or an unproven boundary change remains Deep.
Record why the exception applies. Small line count alone is not that evidence.
The exception fails closed: when it is unclear whether a change stays inside
it, it does not, and trigger 1 stands.

### What does not set the tier

Subtlety does not: a change can be hard to reason about and still be Lean. Nor
does diff size — a large mechanical refactor is Lean unless it also trips
trigger 4. Nor does topic adjacency: code _about_ security that does not itself
enforce a sensitive boundary is not trigger 1.

**Dependency updates take no tier.** A dependency-only range takes the
dependency route in [Human glance](#human-glance) and never reaches tier
resolution. In a mixed range the dependency files do not set the tier either:
a package that handles authentication, cryptography, validation, networking, or
concurrency does not trip trigger 1 or 4 by being bumped. The tier comes from
the code changes alone, and the bump gets the dependency analysis. The one
exception is the [dependency review override](#human-glance): under it the
range takes the mixed route and the dependency files are reviewed, and can set
the tier, like any other file.

**The dominant rule: when the worst outcome of a missed defect is a red CI run,
a broken build, or a broken developer workflow, the change is Lean.** CI
scripts, lint rules, build tooling, developer utilities, fixtures, and test
harnesses land here even when they are subtle and even when a defect in them
fails open. That class of defect is caught by the next person the tool touches
and fixed by editing the tool.

Classify enforcement controls by the consequence of failure, not by their CI
location. A secret/privacy scanner, provenance gate, or release guard is Deep
when failing open can expose protected data, grant access, or compromise a
published artifact; that outcome trips trigger 1 or 2 rather than this rule.

**Precedence: walk triggers 1–6 first. The dominant rule only resolves a change
that matched no trigger.** It is dominant over the difficulty instinct, not over
the trigger list. Tooling that also fans out past this repo — the sync engine, a
shared CI action, anything under `.claude/` — is trigger 3 and therefore Deep,
because its blast radius is not confined to the developer who runs it.

### Round budget and stopping rule

A round is one complete pass per available engine at the same head.

- **Lean — cap 2.** Round 1 is adversarial. Round 2 runs only if round 1 made a
  material fix, and runs in convergence mode.
- **Deep — cap 4.** Rounds 1–2 adversarial, rounds 3–4 convergence.

**Stop as soon as every participant covers the current head and any material
fix has a later independent non-material pass.** A clean first cycle is enough;
the cap is a ceiling, not a target. Do not rerun an engine merely to replace its
material outcome when its final-lane attestation already covers that head.

A Lean change that reaches round 3 has either been mis-tiered — escalate it
deliberately, below — or is not converging, which is a signal about the change
rather than a licence for another round. Say which, and stop.

A round spent only on integrating the base is neither. When an engine already
attested the PR's diff against its base clean, and the current diff against the
current base is byte-identical, that engine runs the round as the convergence
round instead of stopping. Under agent-loop the runner makes this comparison
itself and sets `$AGENT_LOOP_REVIEW_DIFF_UNCHANGED=1` when it holds; an engine
that sees it set runs the convergence round without recomputing the diff.

### The run controller

Rounds are numbered inside an authenticated `local-review-run:v1` marker, not
across the PR's whole history. The script that owns those markers is the run
controller, and this repository has exactly one implementation of it, rendered
into every harness root. Invoke this root's copy:

```
.claude/skills/critique/scripts/local-review-handoff.py
```

Every root's copy is the same bytes, so an engine reviewing from another root
runs the same controller against the same markers. Its commands are `start-run`, `next-pass`,
`authorize-pass`, `recover-pass`, `decline-pass`, `finish-run`, `transition-run`, `post-handoff`, `show-handoff`,
and the read-only `authorize-fix`, `user-handoff`, `user-pass-status`, and `run-state`
(latest run state, restart and scope-decision requirements). It implements neither `status` nor `resume-run`. For legacy unsequenced runs, select one past this engine's highest completed round inside
the active run (1 when it has none), then confirm it with `authorize-pass`.
An aborted run is terminal in this controller. Preserve its evidence; a new
`start-run --restart` requires fresh explicit restart authorization (the
user's own words, a restart approval the user recorded, or in a herd chain, a policy-sourced restart record from a protected full-auto autonomy policy, claimed through `start-run --restart-approval-id`) and starts
at round 1 with a full cap. This is a new review, not a budget-preserving resume.

Lifecycle inventory is PR-wide, while evidence stays actor-owned. A foreign active
or ended run is never `none`: follow the ledger protocol's **Cross-actor lifecycle**
for exact user-approved abandonment/transition, then obtain separate restart and
scope approvals and declare a fresh roster. Never forge an old-actor terminal
marker, import its attestations or replace a pinned active runner's controls.

For a requested alternating chain, record its ordered participants with
`start-run --order-source explicit --cycle claude,codex` (or the user's chosen
order); a fresh sequenced start without `--order-source` is refused. The author
remains a required participant when named, separate from independent reviewer
coverage. Before each leg, call `next-pass --repo <owner/repo> --pr <number>
--head <exact-head-sha>` and authorize its returned engine and per-engine round.
Name each engine exactly once: the sequence must be two or three distinct
engines, and the controller repeats that cycle rather than taking a spelled-out
round trip. List the initiating engine first. A clean first cycle can converge
without a return pass when every participant holds evidence at the exact
current head. For literal
repeated steps, use the runner's finite `--chain` instead of `--cycle`.

`next-pass` can also return `owed_lenses` and `suppressed_lenses`. Put both in
the pass brief: the pass runs every owed lens, even in a Lean or convergence
round that would drop it, and does not ask for a suppressed lens again.

Convergence requires every participant's latest attestation on the current
head. Any material fix requires a later clean or minor pass by a different
engine; the fixing engine's post-fix attestation stays valid. Coverage alone
cannot complete a sequenced chain. `finish-run --outcome
converged` also runs `verify-ledger` and `verify-coverage`. On a silent PR,
every `finish-run` is followed by the protocol's
[end-of-loop summary](references/local-review-ledger.md#silent-mode).

In handoff mode, `post-handoff --to-engine` must name the engine `next-pass`
returned, not necessarily the originating engine, and the handoff's from-engine,
round, head, and outcome must describe the last completed pass. Preserve legacy
runs; adding a sequence requires an explicitly authorized restart, not an
implicit upgrade.

Preflight the sequence, tier, cap, mode, and tested launcher availability. A
missing launcher blocks that auto leg; it does not authorize substituting
same-engine subagents or shrinking the chain. Keep the existing auto-mode
capability rules below. At completion or handoff, report ordered
engine/round/head/outcome evidence, per-engine pass counts, validation, and the
actual terminal status. Count authenticated passes, not launches or subagent lanes.

When the target branch's effective GitHub rules require signed commits,
`start-run` verifies GitHub's signature status for every commit introduced by
the PR, not only its current head. `authorize-pass`, `post-handoff`, and a
converged `finish-run` repeat that check so a later unsigned fix cannot pass
through the relay. An unsigned or otherwise unverified commit stops before a
reviewer budget is spent. Prepare signed replacement commits in an isolated
worktree, prove their trees match, and obtain explicit approval for a
lease-protected force-push before rewriting published history. Repositories
whose effective target-branch rules accept unsigned commits are unchanged.

Before creating a new run, `start-run` also counts the PR's behaviour commits
(non-merge commits whose headline starts `feat`, `fix`, or `perf`) and its
changed files that GitHub returns without a patch. At six or more behaviour
commits, or any patchless file, it refuses until the caller records
`--scope-decision keep` or `--scope-decision split`. Decide whether the PR
bundles independent changes before round 1 is spent: an over-scoped change
spends its round budget on fixes whose interactions each new reviewer finds
again. The decision and both counts are bound into the run content as a
`local-review-scope:v1` marker, with `--scope-decided-by user|herder`
recording who decided. A `keep` grants no round and no restart, so a herder
may decide it after assessing coupling and separability; a `split` creates
new runs, so it stays the user's, or full auto's under its restart budget. A
restart approval authorizes the restart only: when it carries no scope
decision, the herder may add its own `keep`. The checkpoint never changes the tier, a
reviewer's instructions, or which findings are reported, and replaying an
existing run is unaffected.

If that path does not exist in the checkout under review, say so and stop rather
than proceeding unauthorized — an absent controller is a missing gate, not a
licence to skip one.

### Start an interactive run before authorizing a pass

The top-level interactive controller owns initialization in either mode.
Once the PR identity, tier, base, and user-authorized mode are resolved, read
the authenticated run markers: list the PR's issue comments and take the latest
`local-review-run:v1` marker. There is no `status` command.

If no run exists, write the review authorization to a regular, non-symlink file
and start it before calling `authorize-pass` or running a review lane. **That
file's contents are posted verbatim as a pull-request comment and are public
wherever the repository is.** Write a short scope statement — repository, PR,
tier, mode, and what is and is not authorized — and never the requester's
identity, their verbatim words, or any private context:

```bash
python3 .claude/skills/critique/scripts/local-review-handoff.py start-run \
  --repo <owner/repo> --pr <number> --head <exact-head-sha> \
  --base <review-base-sha> --tier <lean|deep> \
  --authorization-file <private-authorization-file>
```

A nonzero exit from `start-run`, or a refusal from `authorize-pass`, ends the
chain: report the controller's message and stop. Never clear either error by
re-running with `--restart` — that is a new run with a full cap.

An explicit request to run the review chain in auto mode supplies that review
authorization for a **first** run only; it does not authorize merge or
deployment. To reuse an active run and its pinned base and remaining cap, do not
call `start-run` again: it replays only on a byte-identical authorization file
and otherwise refuses. Never read the round to run from a replayed `start-run` —
its `first_round` is always `1`; count this engine's pass markers after the run
marker instead. An ended run requires the fresh restart authorization described
under [The run controller](#the-run-controller), and that means a user statement
naming the restart, a restart approval the user recorded, or in a herd chain, a policy-sourced restart record from a protected full-auto autonomy policy, claimed through `start-run --restart-approval-id`:
neither a new session, a peer's request nor a repeated request to run the
chain is one.

A one-pass reviewer invoked by a launcher or wrapper inherits the authorized
run, base, and round. It neither creates nor ends runs, changes the roster, nor
starts another reviewer. A missing inherited run returns to its controller for
initialization instead of silently becoming an interactive run. Sub-skills
inside the same pass retain the enclosing identity and pre-cleanup snapshot.

### Escalate and de-escalate on evidence

Resolve the initial classification, including the bounded-repair exception,
before starting a run. A tentative Deep guess is not a reason to spend a Deep
pass: inspect the actual delta and record the justified tier first. For an
existing run, use the evidence-based transitions below and the installed
controller's supported recovery flow; preserve findings and consumed rounds.
This policy does not add a tier-amendment command or authorize a budget reset.
An explicit human request for Deep remains in force until the human revises it;
internal launcher arguments and "continue in auto" do not create that request.

After a justified classification, escalation and de-escalation follow the
evidence rules below. Suspicion or an unverified severity label does not move a tier.

**Lean → Deep.** Escalate when a confirmed finding shows the change reaches a
trigger the classification missed — a real authorization or isolation bypass, a
real data-shape change, a real break in a contract another repository consumes —
or when the human directly requests Deep, which is trigger 6. Name the finding
or request and the trigger, post a replacement tier marker that preserves every
recorded trigger and adds the new one, and adopt the Deep budget. The round
already run counts as Deep round 1; do not restart the count.
**The first round after an escalation is adversarial whatever its ordinal.** An
escalated change would otherwise inherit a convergence stance and receive the
Deep budget without one adversarial Deep pass — and escalation fires precisely
when a confirmed finding showed the change reaches further than classified.

**Deep → Lean.** De-escalate when Deep round 1 completes and _every_ lens owning
a recorded trigger returned no confirmed finding. Finish at Lean: the lean lens
set, one further round at most. Running the full matrix again over a
substantively unchanged diff audits the review rather than the change. Record
the de-escalation and the lenses that came back clean.

Trigger 6 — an explicitly requested deep review — is never de-escalated by a reviewer alone. The
request is the evidence, and no clean lens overrides it. For the rest, a trigger
de-escalates only through the lens that owns it:

| Trigger                          | Owning lens                                 |
| -------------------------------- | ------------------------------------------- |
| 1 sensitive path                 | `security-reviewer`                         |
| 2 irreversible data or artifact  | `code-reviewer` (migration/compat pass)     |
| 3 fans out past this repo        | `code-reviewer` on the consumed contract    |
| 4 non-obvious deployed behaviour | `silent-failure-hunter` + `code-reviewer`   |
| 5 recurring-incident area        | `code-reviewer` scoped to the incident path |
| 6 explicitly requested           | not de-escalatable                          |

Tier selection narrows which lenses run and how many rounds are owed. It never
narrows what a lens may report, and it never relaxes the post-before-editing,
reply, or resolve contract.

## Review Relay

The relay is defined over **roles**, not engine names:

- **author** — the engine that wrote the change. Exactly one.
- **reviewer** — an engine that reads the change cold. Zero, one, or more.

Claude is the author role when Claude wrote the change and a reviewer role
otherwise. The rules below never name an engine, so adding a fourth changes
nothing here.

**One non-author reviewer is the recommended floor**, and covers the great
majority of changes. A second reviewer earns its cost mainly where a defect is
expensive and hard to see — the Deep triggers above are the same signals. Solo
review is permitted but must be declared with a reason; see step 2.

1. Make the change, validate it, create a clean commit, and open a draft PR.
2. Declare the roster with the ledger helper's `post-roster`, naming the author
   engine and the reviewer engines for this PR. List the author among the
   reviewers when it takes part; otherwise pass `--exclude-author`.
   Participation is declared, never inferred: an engine that has not attested is otherwise indistinguishable from
   one that was never going to run, so nothing downstream can tell an incomplete
   round from a finished one. A solo relay is `--reviewers none` with the reason
   in the content file, which puts the choice on the PR rather than in a
   session's memory.
3. Pin the exact base SHA for the round, resolve the tier, and give both to
   every reviewer. Apply the
   [run initialization](#start-an-interactive-run-before-authorizing-a-pass)
   before authorizing the first pass. Do not start a reviewer with the tier
   unresolved.
4. Run each declared reviewer against the current head, under the ledger's
   comment/fix/reply/resolve contract. Claude's lane is `critique <pr-number>`
   at Lean and `deepcritique <pr-number>` at Deep; other engines use their own
   equivalents. Reviewer order within a round is a scheduling choice, not a
   protocol rule — what matters is which commit each one read.

   How a non-author reviewer starts is a session choice, not a protocol rule.
   **Session mode** — the user starts each reviewer in a fresh terminal — is
   always available and is the only mode for an engine with no tested launcher.
   **Auto mode** lets the current session start a declared reviewer itself,
   through that engine's checked-in launcher and nothing else. Both modes carry
   the same contract and neither changes which commit an attestation names.

5. Classify fixes by effect, not path or finding severity. `material` includes
   substantive correctness, security/privacy, data-safety, compatibility,
   deployment/sync, or review-integrity changes, including tests or workflows
   needed to prevent a false green. `minor` is low-risk non-behavioral cleanup
   or polish.

   Severity and classification are separate axes and neither implies the other.
   Classify the effect of the fix under the packaged protocol, including changes
   to instructions or tests that affect review integrity. Rate the finding
   separately using [Finding severity](#finding-severity).

   **The chain gets cheaper as it repeats.** Three rules make that happen, and
   all are enforced from the ledger rather than from session memory:
   - **The refactor pass runs once per engine per PR.** A second cleanup pass over
     an already-simplified diff returns naming and shape churn, which moves the
     head and invalidates the other engines' attestations for nothing that ships.
     Each engine's cleanup lane latches on a `local-review-refactor:v1` marker.
   - **A fix invalidates by head, not by position.** An attestation is evidence
     for the exact commit it names. A material fix does not restart the round at
     some first engine; it moves the head, which invalidates precisely those
     attestations that named the old head. An engine that already attested the
     post-fix commit stays valid and does not re-run. This is what keeps a
     second reviewer from costing a full extra round every time anything
     changes.
   - **At Deep, rounds 1–2 are adversarial and round 3 and later are
     convergence rounds; at Lean the cap is 2 and round 2 is the convergence
     round.** The stance follows the tier's schedule above, not the ordinal
     alone. A reviewer holding no pass or completion attestation in the
     current run runs adversarially on its first cold read whatever the round
     ordinal: the stance tracks how many times that reviewer has read the
     change, not how many rounds elapsed before it joined. `authorize-pass`
     reports that stance and the ledger enforces it; history it cannot
     attribute counts as a read.
     Once every declared reviewer has read the change cold twice, the remaining
     findings are mostly about the review's own artifacts. A convergence round
     runs only the lenses that can find a reason not to deploy, changes the PR
     only for a realistically reachable blocking defect, defers everything else,
     creates an issue only for an urgent high-impact follow-up, and ends the
     loop as soon as it finds no blocker. Lenses still report everything they
     find — the narrowing is a disposition rule applied by the orchestrator,
     never an instruction to a review agent to withhold by severity or
     confidence.

6. Converge when `verify-coverage` passes at the exact current head — a roster
   is declared and every declared reviewer holds an attestation naming that
   head — any material fix has a later independent non-material pass, and
   every local-review thread has a disposition reply and is
   resolved. A minor A-to-B transition can complete the round without pretending
   an earlier reviewer read B; its exact-head attestation remains historical
   evidence, and `verify-coverage` is the authority on what has been read at the
   head that will actually merge.
7. The wrapper, not review hooks, posts canonical pass/completion attestations
   after validating structured results and the GitHub ledger.
8. Stop at the tier's round cap — two at Lean, four at Deep — or earlier under
   the stopping rule above. Leave the PR draft and report non-convergence
   instead of continuing an unbounded cycle.

### Auto mode

Resolve mode and launcher availability before spending a reviewer pass. A
top-level request for auto mode makes the current session the controller; a
launcher's request for exactly one pass takes precedence inside its child.
The child returns its result, and the parent schedules remaining reviewers.

A top-level auto request starts the deterministic runner under
[Automatic chain execution](#automatic-chain-execution). The runner launches
Claude, Codex, and Gemini passes through their tested launchers, so a roster
naming any of them is supported wherever the Codex control surface is
installed. `codex-review` stays a read-only second opinion and never stands in
for a declared Codex relay pass. When the control surface, the review profile,
or a roster engine's CLI is missing, report that gap at preflight and offer the
exact session handoff or `review-setup`. Preserve the roster and mode; do not
silently substitute an engine or use a raw CLI.

The fresh-context gate applies to a session performing review, not merely
coordinating it. An authoring session may prepare the run and invoke a supported
independent reviewer; it must not count that orchestration as its own review
pass. If the requested route also requires a fresh author-engine pass without
a supported launcher, that leg still needs a fresh session or an explicit
in-process override under the context rule.

Auto mode is available for the `gemini` reviewer, launched through
[`skills/critique/scripts/run-agy-review.sh`](skills/critique/scripts/run-agy-review.sh).
The launcher takes its model and effort from the review profile (recommended:
`gemini-3.7-flash-high` at `high`) and pins accept-edits mode, unattended
permissions, and structured JSON output. A pass defaults to a
60-minute bound through `LOCAL_REVIEW_PASS_TIMEOUT_SECONDS`; values above the
hard 3600-second ceiling are rejected. Under agent-loop the wrapper sets that
variable itself, to the smallest of what remains of the run's
`review_timeout_seconds` budget, the configured `hook_timeout_seconds`, and that
same 3600-second ceiling — less a margin, so the reviewer CLI reaches its own
timeout and writes a structured result before the wrapper's bound kills it. On
the shipped defaults the remaining budget is not the binding constraint until
more than half of it is gone.
A caller supplies only the repository, PR, base, head, and round. It
refuses to start unless the current repository, the PR's ownership and head
repository, local HEAD, PR head, and remote head all match the requested exact
head over a clean worktree, and unless the reviewer CLI resolves exactly one
live `deepcritique` skill backed by a clean `loomantix/activeloom`
checkout at the launcher's pinned commit that vendors this engine's
`review-ledger` version. Hand-composing the CLI command instead is outside the
tested contract.

Honour the effective roster exactly: run the declared reviewers that lack an
attestation at the current head, and treat `gemini` as a default only when
declaring a new relay. Replacing a reviewer already in flight takes an explicit
superseding declaration.

**A returning launcher is not a completed review.** Accept the round only when
the launcher exits zero — it requires structured `status == SUCCESS` and a
non-blank response — _and_ `verify-coverage` shows that engine's authenticated
attestation at the exact reviewed head. The two disagree in both directions: the
Antigravity CLI reports a turn-level `ERROR` when any single tool call in the
turn failed, so a review that finished and posted its ledger evidence can still
exit nonzero; and a reviewer can narrate completion, or post a comment, without
publishing a result at the head that will merge. Read the ledger rather than the
narration. Preserve valid evidence and use the supported recovery flow below
before spending another pass; report the launcher error separately.

The launcher starts a fresh one-shot by omitting every continuation flag. The
Antigravity CLI has no equivalent of Claude's `--no-session-persistence`, so it
still records a local conversation; use session mode where local conversation
persistence is prohibited.

The `agent-loop` wrapper drives its own fixed engine slots and is not part of
this lane.

By default (`review.exclude_author: false`), a fresh independent review session
by the PR author engine participates in the roster and can cover declined lenses
as long as it was not the `lastMaterialFixer`. When strict author exclusion is
enabled (`review.exclude_author: true`, or on legacy rosters without
`exclude-author=`), the author engine is excluded from the roster and cannot
cover declined lenses. Only `hreview` reads that setting, for a PR without a
roster; an existing roster keeps its mode, and a manual `post-roster` needs
`--exclude-author`. In both modes, `coverage` reports the author's own
attestation as `authorAttested` and reports `nonAuthorAttested` separately so
cross-engine coverage stays visible.

## Recover a blocked pass

Before interrupting a running reviewer for an apparent posting-order violation,
read the installed skill for its active phase. A local cleanup commit ahead of
the PR, or a latch not yet posted, can be expected before the enclosing pass's
single publication. Older skills also allowed cleanup without inline findings;
that instruction mismatch is not proof that the reviewer ignored its contract.
Reconcile at the phase's publication/result boundary. Current cleanup must have
fixed finding evidence; neither a commit title nor a latch can replace it.
If evidence is genuinely missing, preserve the work and use supported recovery;
never fabricate a prior finding or certify an incomplete pass.

Treat a blocked reviewer result as a hand-back to the auto controller. It
certifies no clean review. Read the reason before deciding whether the relay
itself is blocked: a code defect the controller can fix is different from a
launcher or ledger integrity failure.

The controller reconciles the three heads and the finding thread, then takes
the smallest authorized action. For an actionable defect, fix, validate, push,
and dispose the existing finding; the remaining exact-head reviewers still
run within the original cap. For unfinished bookkeeping, use the supported
[ledger recovery](references/local-review-ledger.md#recover-interrupted-reviews)
with the original result and snapshot. An incomplete or blocked result cannot
be finalized as a successful pass.

Rate a finding after verifying its reachability and deciding its disposition,
before posting it. `blocking` means this PR cannot proceed until the defect
is fixed or disproved. If the plan is an independent follow-up, settle scope
and severity first. A mistaken claim can be dismissed with evidence through
the helper; a real deferred defect cannot be disguised as a dismissal or
removed by editing its marker. Prefer an authorized fix to seeking approval
merely to re-rate a fixable blocker.

Unknown write outcomes require idempotent reconciliation. A rejected preflight
that wrote nothing can be corrected; it does not require a new model pass.
Identity conflicts, unsupported recovery, and failed launchers retain their
existing boundaries. Never substitute a raw CLI or fabricate an attestation.

Return to the user only for missing authority or information, unresolved risk
acceptance, exhausted budget, or a failure recovery cannot clear. Keep a
recoverable run open while doing that work, and preserve its budget. This
recovery is the outer controller's job; a one-pass reviewer returns its result
without launching another engine.

## Hosted Reviewers

Hosted AI reviewers — the Gemini Flash and Copilot passes `reviewit` drives on
the PR itself — are a **different style of review**, not a fallback and not a
later phase. Run one whenever it is useful: before the relay, between rounds,
after convergence, or as the only review on a change that does not warrant a
local relay.

Start the hosted lane only when the user asks for it. When a review request does
not say which style to run and the review profile leaves hosted review available,
ask the user whether to run the local chain (`critique` / `deepcritique`) or
`reviewit` rather than choosing one.

**The local relay is the default path here.** Coverage is expected to come from
declared roster engines reading the change cold, and that is what
`verify-coverage` measures. The hosted lane is an extension on top of that.

It stays fully supported because it is the primary path for a consumer whose
developers have no local agent engine — a repository with no local CLI and no
declared roster still gets real review from a hosted pass. That is the case the
lane exists for; it is not the case these defaults are tuned for.

A repository with no local engine has no roster, so `verify-coverage` does not
apply to it. There, convergence is the hosted lane's own contract: every hosted
finding disposed and resolved, and a final iteration that produced no fix. A
roster-less PR converges on that rule and must not claim relay coverage.

A hosted pass **invalidates nothing on its own.** Only a commit invalidates, and
only by the head rule in step 5, which treats a hosted-review fix exactly like
any other:

- a minor fix leaves attestations at the old head stale for the ordinary reason,
  and the affected engines re-run when the relay next needs them;
- a material fix means the round had a material transition and does not
  converge, the same as if a local reviewer had made it.

Classify a hosted-review fix by its effect on the code, with the same
material/minor rule as everything else. "A hosted reviewer touched this" is not
a category.

Hosted reviewers are not roster participants. They post under their own
identities, so their comments are context rather than actor-owned ledger
evidence, and they do not attest. Coverage counts local engines only — a hosted
pass does not turn a solo relay into a cross-model one.

Invocation, only when the user asks for hosted review:

- **Lean** — `reviewit <pr-number>` for the bounded Gemini Flash and Copilot
  loop, after `refactorpass <pr-number>` and `critique <pr-number>`.
- **Deep** — `reviewit <pr-number> deep`; its final local `deepcritique`
  receives the same PR number and ledger, and skips the refactor pass when this
  engine's cleanup latch is already spent on the PR.

`reviewit`'s iteration cap is the tier's round cap: two at Lean, four at Deep.

## Pass Telemetry

The ledger reads its destination, `LOOM_REVIEW_TELEMETRY_STORE`, from the synced
`review-telemetry.json` beside its bundle: `pr` until the repository sets
`telemetry.store: issue`.
In issue mode, a maintainer runs `metrics-setup` before the repository switches.
Never create a store during a review, open its history as reviewer context, or
fall back to a PR comment. If emission returns `recoveryRecord`, save that object
in the pass's private directory as `metrics-recovery.json` and report the path
locally. A person can retry it with `replay-telemetry --repo <owner/repo> --file
<path>` after repairing the store. Never paste recovery records into a PR.

At the pass boundary, create and save this pass's idempotency key:

```bash
node .claude/skills/critique/scripts/telemetry-pass-key.js \
  <owner/repo> <pr> <controller-run-id-or-standalone> <authenticated-actor> \
  <engine> <review-or-refactor-or-hosted> <round> <reviewed-head>
```

Use the controller's authenticated run ID when present. `standalone` creates
a fresh attempt identity; invoke it once and retain its returned key in the
pass's private working files. Pass `--idempotency-key <returned-key>` to every
emission, reusing it on a retry. Different actors and restarted runs must not
share keys. Never regenerate a standalone key to retry publication. If key
creation fails, report telemetry failure rather than falling back to a key
that may identify a different pass. This works with existing ledger bundles.

Every pass records what it cost, as a `local-review-telemetry:v1` marker in its
configured store. The record carries token buckets per exact model, classified
line churn, finding dispositions, and the pass identity needed to ask whether
Deep earns its cost. It carries no prose, no file paths, no finding titles, and
no money: rates move and a subscription's marginal cost is zero, so a stored
dollar figure is wrong when written and unverifiable later. Counts keep the
whole series re-priceable.

### Runner-owned boundary

When `$AGENT_LOOP_TELEMETRY_DIR` is set, the review-chain runner that launched
this pass has already opened the review pass's boundary there. Reuse it rather
than opening another: take the idempotency key from the `idempotencyKey` field
of `pass-key.json`, and when `usage-start.json` exists, pass it as `--start` to
`delta`, with `--session-log` set to the `sessionLog` path it names, instead of
taking a snapshot of your own. That log never exists, so the delta reports
`unavailable` rather than discovering another session's log. Keep every other
working file where Pass Telemetry puts it, and never write into that directory.
When either file is absent, open that part of the boundary as Pass Telemetry
describes.

The boundary belongs to the `review` pass only. A cleanup lane in the same
worker is a separate `refactor` pass and keeps its own key and snapshot.

The runner's key is the one Pass Telemetry would mint, and the runner publishes
the record itself when a pass it launched returns without one, so a pass that
cannot emit reports that and moves on.

### Two gates: measuring and publishing

Repository defaults come from the synced sibling `review-telemetry.json` beside
this harness's usage helper. Non-empty process environment values override
those defaults. Missing configuration enables publication and extraction; malformed
configuration disables both gates with an error. See `docs/sync.md` upstream
for the required sync destinations.

Extraction and emission are separate decisions and have separate gates. Both
are read by the usage helper and nowhere else; both are environment
configuration set once, never an interactive prompt during a pass, because a
prompt would block an autonomous run.

| Variable                        | Governs                        | Default           |
| ------------------------------- | ------------------------------ | ----------------- |
| `LOOM_REVIEW_TELEMETRY`         | emitting a record to its store | on                |
| `LOOM_REVIEW_TELEMETRY_EXTRACT` | measuring this pass at all     | the emission gate |

Each accepts exactly `on` or `off`, ignoring surrounding whitespace and case.
Any other non-empty value is neither: the helper stays disabled and reports an
error, so a typo reads as a misconfiguration rather than as a deliberate
opt-out.

Publication defaults on for every review pass. Set `telemetry.emit: off` in the
consumer's sync configuration — not in the rendered `review-telemetry.json`,
whose only keys are those two variables and `LOOM_REVIEW_TELEMETRY_STORE` — or set
`LOOM_REVIEW_TELEMETRY=off` in the process environment to opt out. Extraction inherits emission unless explicitly set,
so an emission opt-out also disables extraction by default. For local-only
measurement, set `LOOM_REVIEW_TELEMETRY_EXTRACT=on` with emission off.

The helper reports `enabled` for extraction and `emit` for emission on every
payload, in every mode and on every failure path. **Invoke `emit-telemetry`
only when `emit` is true**, and never derive that from anything else.

### Never read a telemetry marker

A pass must not read prior telemetry: not into a finder prompt, not into a
review packet, not into context assembly, not into a summary of the PR. An
agent that can see its own measured cost and a readable trend has been handed a
target, and the thing it can most easily optimise is the review rather than the
spend. Reporting **this** pass's own numbers at the end, after findings are
posted, is fine — a single figure with no baseline is not a trend.

Filter by the `local-review-telemetry:` prefix rather than by a list of known
markers, so a record type added later is excluded by default instead of leaking
into reviewer context until someone teaches the filter about it.

### Snapshot before, delta after

`<usage-helper>` is `.claude/skills/critique/scripts/usage-snapshot.js`, beside
the vendored ledger helper and invoked the same way. It reads this engine's own
session log; the ledger helper never does, and never may.

Write telemetry working files to `$AGENT_LOOP_LOG_DIR/telemetry/` when that
variable is set, or to another owner-only directory outside the Git worktree.

After the pre-flight has resolved the mandatory repository, PR, base, head,
round, and stance identity, but before it reads review threads, classifies the
changeset, or invokes the first reviewer or cleanup agent:

```bash
node <usage-helper> snapshot --out "<telemetry-dir>/usage-start.json"
```

The skill and identity-resolution pre-flight necessarily precede this boundary
and are not included in the record. A failure before the boundary reports
`telemetry not emitted: boundary unresolved`; it cannot truthfully construct the
PR-bound record that `emit-telemetry` requires. A failure after the snapshot has
all mandatory identity fields and emits `status=blocked`. Compare pass records
only on this shared boundary.

After the pass has finalized its v3 result, and after any fix commits:

```bash
node <usage-helper> delta \
  --start "<telemetry-dir>/usage-start.json" --out-dir "<telemetry-dir>"
```

`delta` prints `enabled`, `emit`, `tokenSource`, `reason`, `engineVersion`,
`durationSeconds`, and the paths it wrote. When `emit` is false, do not invoke
`emit-telemetry` at all. When `emit` is true but `enabled` is false — extraction
switched off on a repository that still publishes — the helper reports
`tokenSource: unavailable` itself and the record carries no usage; pass that
through like any other value rather than repairing the gap by hand. Otherwise
pass non-null values through verbatim, except `reason`: it is diagnostic only,
names why a measurement was downgraded or abandoned, is not an `emit-telemetry`
argument, and never upgrades provenance.
Report it in the pass output so a telemetry outage can be told apart from
telemetry being switched off. A failed `snapshot` reports `scoped: false` and no
`snapshotFile`; treat the start file it did not write as stale and do not pass
it to `delta`. `tokenSource` is the provenance of the numbers and must never be
upgraded by hand:

- `session-log-delta` — measured, scoped to this pass.
- `unscoped-session` — an unattributed session total. It may include or omit
  work relative to this pass and must not be used in pass-cost comparisons. A
  standalone pass with no usable start snapshot lands here.
- `unavailable` — no usable data, and the record carries **no** token buckets.

**A pass with no usable usage data must never emit zero tokens.** A zero makes
the engine look free and skews every average in its favour, and it is the kind
of defect that survives a year because the dashboard still looks plausible.
Aggregation excludes a missing measurement; nothing zero-fills it. The rule is
about absence versus measured zero, so it holds for every count the helper
reports, not only the token buckets, and an `unavailable` record reports no
engine version, duration, or turn count at all — a record that has declared its
own inputs unusable may not go on to quote values drawn from them.

### Identify the prompt stack

A record that says what a pass cost but not what it was running cannot answer
"did that prompt change help" — findings-per-token is a property of the prompt
as much as of the model. `<hash-helper>` is
`.claude/skills/critique/scripts/prompt-stack-hash.js`. Run it once per pass,
any time after the boundary and before emission:

```bash
node <hash-helper> --repo-root "<repository root>"
```

It reads only files already checked into the repository — no session log, no
path under a home directory — so it is ungated and safe to run anywhere. It
always exits 0 and always prints one JSON object carrying `promptStackSha256`,
`promptStackVersion`, `repoInstructionsSha256`, and `hashInputVersion`. Pass the
two digests and the version through verbatim — `--prompt-stack-sha256`,
`--repo-instructions-sha256`, `--prompt-stack-version` — and omit the
corresponding flag when one is null. Nothing else it prints is an
`emit-telemetry` argument.

A null `promptStackVersion` alongside a null `promptStackSha256` is the helper
saying it could not read the stack declaration, and `error` says why. Do not
substitute a version from anywhere else: the point of the field is that it came
from the prompts the pass actually loaded.

**The two digests are never collapsed into one.** The synced stack is
fleet-wide and moves when upstream moves; repo-local instructions are per
repository. A combined digest would make every repository look like a different
prompt generation forever, which destroys the cross-repository correlation the
hash exists to enable.

#### Hash input, version 2

The digest input is a definition, not an implementation detail. Two engines
that hashed the same stack in different orders would mint two identities for
one prompt generation, which reads downstream as a real difference and is worse
than having no hash. Version 2 is:

- **Prompt stack** — the files named by `.claude/prompt-stack.json`, the manifest
  synced in beside this harness's prompts. It is a build output of the
  repository that owns them, which knows exactly what it shipped; a declaration
  naming a file that repository does not have fails its render rather than
  reading here as an absent file. This is still an enumerated declaration and
  still not a glob — what changed in version 2 is who writes it down. Version 1
  carried the list in the helper, so two engine copies of one script had to keep
  agreeing on its membership and its byte order forever, enforced by nothing.
  Which files a harness declares, and why scripts and unloaded roles are
  excluded, is documented with the declaration upstream. The manifest is read
  only when it declares this harness's own root and a schema this helper
  recognises; anything else abstains, because a digest computed over a misread
  declaration is a different stack's digest wearing this one's name.
- **Repo instructions** — root `AGENTS.md` and root `CLAUDE.md`, both declared
  for both engines so the same repository state yields the same digest whichever
  engine emitted the record. Nested instruction files are out of scope: their
  discovery depends on which directories a pass happened to touch.
- **Order** — paths sorted byte-wise, computed from the set rather than taken
  from the order the list is written in.
- **Normalisation** — a leading UTF-8 BOM is stripped and CRLF and lone CR
  become LF, so a checkout with `core.autocrlf` on holds the same prompt
  generation as one without. Nothing else is normalised: trailing whitespace
  and blank-line changes are real edits to a prompt and must move the digest.
- **Framing** — the digest is taken over per-file digests, each record carrying
  its path, prefixed by a domain string that names the hash-input version and
  which set it is. A rename is a change, a file moved between the two sets
  cannot collide, and no byte can be shifted across a file boundary unnoticed.
- **Absence** — a declared file that is absent is recorded as absent rather than
  skipped, so a consumer that opted out or drifted has a visibly different
  identity. A set with nothing present at all yields null, not the digest of
  "everything absent".
- **Failure** — a declared file that exists and cannot be read yields null for
  that whole digest. Never a partial hash: one covering part of the stack is
  indistinguishable from one covering all of it.

The version is mixed into the digest rather than reported beside it, so a later
redefinition cannot silently rewrite the meaning of records already emitted —
version 3 would produce different digests by construction. Changing where the
file list comes from, the order, the normalisation, or the framing **is** a
redefinition and bumps it. Changing the _contents_ of the declared list is not:
that is a prompt-stack change, which is what the digest exists to report.

**Reading the series across the version 1 → 2 boundary.** By construction, an
unchanged prompt stack has a different digest either side of a redefinition, so
a consumer comparing digests over time sees one discontinuity that is not a
prompt change. The record carries no field naming which definition produced a
digest, so for this boundary use the one already in the data:
`promptStackVersion` is null in every record emitted before version 2 — nothing
computed it — and a `MAJOR.MINOR.PATCH` string accompanies every successfully
computed digest after. For a record carrying `promptStackSha256`, a null version
therefore means a version 1 digest; null version plus null digest is an
abstention whose `error` states the reason. Version 1 and version 2 digests are
never comparable.
This discriminator is specific to this boundary and is not a general mechanism:
a third definition would need the ledger to carry the hash-input version
itself.

`hashInputVersion` is not `promptStackVersion`. The first versions _how the
digest was taken_; the second versions _the prompts_, is set upstream in
`PROMPT_STACK_VERSION`, and travels in the manifest. Both are needed and neither
substitutes for the other: a digest identifies a prompt generation exactly but
does not order two of them, so "did findings-per-token improve after that prompt
change" needs the version to say which generation came first. The version is
reported beside the digest and never mixed into it — a version bump that changed
no prompt must not move the digest, and a prompt edit must move it whether or not
anyone remembered to bump the version.

The sync protocol pin (`sync-v2`) is not this version either. That tag is
force-moved whenever content changes, so two consumers "on sync-v2" at different
times are running different prompts and the tag carries no content identity.

### Count the findings

Before every emission attempt, including `clean`, `changed`, and `blocked`
exits, write this pass's complete findings object to an owner-only
regular file and pass its path as `--findings-file`. This step also applies to
early returns before the normal end-of-pass sequence and to a spent cleanup
latch. Never omit the file or reuse a previous pass's measurements.

Use the all-zero object below only when this pass is known to have posted or
dispositioned no findings and introduced no chain-induced regressions. Status
alone does not establish zero: a blocked pass may have posted findings before
it failed, and a clean pass may have deferred or dismissed findings. Preserve
those actual counts. Include posted threads whose disposition is still pending
in `posted`; count only completed dispositions in the outcome buckets. Do not
invent a `validDeferred` disposition to make the totals equal.

If any required finding count is unknown, re-derive it from this pass's own
finding threads and dispositions on the pull request before doing anything
else. That ledger is the source of truth for `posted` and for the completed
outcome buckets, so "unknown" is a property of a failed query, not of what the
pass happens to remember. Declaring the measurement unavailable without
attempting it is the cheapest exit from this section and the one that costs the
record, so it is not available.

Only when that re-derivation itself fails: do not fabricate zeros or send an
incomplete file. Report `telemetry not emitted: findings measurement
unavailable`, naming which count could not be established, do not invoke
`emit-telemetry`, and return through the existing nonfatal telemetry path.
Missing token usage is separate: it does not prevent emission when findings
counts are known.

Write this pass's own dispositions to a regular file with the active
file-editing tool — never a heredoc or command substitution:

```json
{
  "posted": 0,
  "bySeverityAndOutcome": {
    "blocking": { "validFixed": 0, "validDeferred": 0, "invalidDismissed": 0 },
    "major": { "validFixed": 0, "validDeferred": 0, "invalidDismissed": 0 },
    "minor": { "validFixed": 0, "validDeferred": 0, "invalidDismissed": 0 },
    "nit": { "validFixed": 0, "validDeferred": 0, "invalidDismissed": 0 }
  },
  "chainInducedRegressions": 0
}
```

For this schema, `posted` is the number of unique finding threads this pass
handled: the union of roots it newly posted and inherited occurrences it
dispositioned. Count each thread once even when both happened in this pass; this
keeps `posted` greater than or equal to the summed outcomes the helper validates.
`chainInducedRegressions`
counts new fingerprints whose diff anchor traces via `git blame` to a commit
recorded as a fix SHA in an earlier disposition **on this PR** — rework the
chain caused itself, which is far more expensive than either a finding or a
clean pass. A `reopen-occurrence` is not one of these: that is the same defect
still present, not a new one the chain introduced.

### Emit the record

```bash
node <ledger-helper> emit-telemetry \
  --repo <owner/repo> --pr <number> --engine claude \
  --base <full-base-sha> --head <full-head-sha> \
  --pass-type <review|refactor> --review-tier <lean|deep> \
  --trigger <autonomous|interactive> --round <n> \
  --stance <adversarial|convergence> --status <clean|changed|blocked> \
  --token-source <from delta> --engine-version <from delta> \
  --duration-seconds <from delta> \
  --tokens-file <from delta> --lanes-file <from delta> \
  --prompt-stack-sha256 <from hash helper> \
  --prompt-stack-version <from hash helper> \
  --repo-instructions-sha256 <from hash helper> \
  --findings-file <path>
```

For a finished v4 result, also pass `--completed-lens <id>` for each entry of its
`completedLenses`, `--model-id <id>` when the model is known, and
`--declined-lenses-file <file>` holding its `declinedLenses` array as JSON
(`jq .declinedLenses <result-file>`). Omit all three for a cleanup, a blocked
pass or a v3 result.

Omit `--review-tier`, `--engine-version`, `--duration-seconds`, `--tokens-file`,
`--lanes-file`, `--prompt-stack-sha256`, `--prompt-stack-version`, and
`--repo-instructions-sha256` whenever the corresponding value is null. A cleanup lane
can legitimately have no resolved review tier, and unavailable usage can
legitimately have no engine version or duration; the omitted options serialize
as null without inventing a value or failing the emission.

`--stance` is the one value on this list's other side: it is mandatory and
cannot be omitted, yet it follows the tier's schedule, and the two schedules
diverge from round 2. A branch that emits before a tier is resolved — a
cleanup lane that resolves no tier at all — must
therefore derive it rather than reaching for the tier it does not have. Read the
effective tier marker already on the PR, without classifying or posting one, and
fall back to `adversarial` when none exists: a PR carrying no tier marker has
had no prior round, and both schedules make round 1 adversarial. Resolve this
before the first branch that can emit, not at the point of emission.
Omit `--changeset-file` and the classifier runs over `<base>..<head>` itself.
Add `--truncated` when a lane silently truncated the diff it was given: a lane
that reviewed less than it was asked to produces cheap, bad findings, which is
the exact pattern that otherwise reads as efficiency.

`trigger` is `autonomous` when a runner set the `AGENT_LOOP_*` variables and
`interactive` otherwise.

### What each pass emits

| Pass                                  | `--pass-type` | `--status` |
| ------------------------------------- | ------------- | ---------- |
| Adversarial pass, nothing to fix      | `review`      | `clean`    |
| Adversarial pass that committed a fix | `review`      | `changed`  |
| Pass that could not complete          | `review`      | `blocked`  |
| Cleanup pass that committed           | `refactor`    | `changed`  |
| Cleanup pass that found nothing       | `refactor`    | `clean`    |
| Cleanup skipped on a spent latch      | `refactor`    | `clean`    |
| Cleanup that could not complete       | `refactor`    | `blocked`  |

A human-glance range emits no record: it stops before the telemetry snapshot.
A cleanup pass that stopped on a spent latch reports `clean`. Its changeset was
reviewable; this engine had simply already spent its one pass. The record writer
still accepts `skipped`, and rejects it for a changeset carrying
review-significant files, so existing records stay valid; no pass emits it.

### Emission failure is never fatal

`emit-telemetry` exits zero either way and prints `emitted` with the reason on
failure. Report that outcome and move on. Never retry it into the review, never
let it change the v3 result, and never let it delay marking the PR ready. This
is why the record is a separate marker in a separate comment rather than an
extension of the attestation, whose body is byte-verified and hash-checked: a
telemetry defect must not fail a review that found real defects.

## Review Principles

- Treat generated findings as hypotheses; verify against source before posting.
- **A pass that cannot name its tier and the trigger that selected it has not
  started correctly.** Tier is resolved before the first reviewer, not inferred
  from which skill someone happened to type.
- **No Claude finder lane pre-filters by severity or confidence.** A `critique`
  sub-agent or inline `Agent(...)` prompt reports everything with severity and
  confidence attached; filtering happens one level up, where every lens is
  visible and each claim can be checked against the diff. The bounded
  `codex-review` cross-check is the documented vendor-specific exception: its
  terse material-finding filter remains per [`MODEL_NOTES.md`](MODEL_NOTES.md)
  §1 and must not be copied into Claude finder prompts.
- The agent matrix is a ceiling, not a floor. Run only the lenses whose signals
  appear in the diff, and never add an agent to re-check another agent's work.
  See [`MODEL_NOTES.md`](MODEL_NOTES.md) §2–§3.
- Fix a confirmed finding only when likely user harm or a credible security
  exploit justifies the fix's churn and regression risk.
- **A round that only finds non-material test, fixture, comment, or docs polish
  is the signal to ship, not to keep going.** It means the product converged and
  the review has turned to auditing its own artifacts. A test or workflow fix
  needed to prevent a false green remains material and moves the head under
  step 5, invalidating the attestations that named the old commit. Defer
  non-material polish without growing the backlog.
- Create a tracking issue only for a concrete, high-impact follow-up that should
  be scheduled within roughly two weeks.
- A fix without a preceding inline finding, a finding without a reply, or a
  resolved thread without a visible disposition is a failed pass.
- Never copy sensitive source, credentials, private data, or model logs into PR
  metadata.
- Stop at the configured cap and preserve the draft PR on non-convergence.

## Cross-references

- [`MODEL_NOTES.md`](MODEL_NOTES.md) — prompt-authoring deltas for the current
  default model; read before editing any skill or agent.
- [`references/local-review-ledger.md`](references/local-review-ledger.md) — the
  PR-thread ledger contract, including the shared changeset classification
  behind the human-glance gate.
- `skills/critique/scripts/usage-snapshot.js` — this engine's pass-scoped usage
  extractor. It reads the session log, which the vendored ledger helper never
  does; see "Pass Telemetry" above.
- `skills/critique/scripts/prompt-stack-hash.js` — the prompt-generation
  identity for a telemetry record. Reads only checked-in repository files; see
  "Identify the prompt stack" above.
- `prompt-stack.json` — the stack declaration that helper reads: which prompt
  files this harness's identity covers, and the prompt stack's semantic version.
  Generated upstream; a hand-edit here changes what the digest claims to cover.
- [`skills/critique/scripts/run-agy-review.sh`](skills/critique/scripts/run-agy-review.sh)
  — the auto-mode launcher for the `gemini` reviewer.
- [`skills/refactorpass/SKILL.md`](skills/refactorpass/SKILL.md) ·
  [`skills/critique/SKILL.md`](skills/critique/SKILL.md) ·
  [`skills/deepcritique/SKILL.md`](skills/deepcritique/SKILL.md) ·
  [`skills/codex-review/SKILL.md`](skills/codex-review/SKILL.md) — the local
  relay lanes.
- [`skills/reviewit/SKILL.md`](skills/reviewit/SKILL.md) — the hosted-reviewer
  lane, including the `tier=flash` cost rule.
- [`skills/review-accessibility/SKILL.md`](skills/review-accessibility/SKILL.md)
  — optional, human-triggered a11y pass; opens its own PR and is not part of
  the relay or the hosted lane.
- `/pushit` and `/review-cycle` are retired; their stubs are gone, so old
  invocations resolve to nothing.
