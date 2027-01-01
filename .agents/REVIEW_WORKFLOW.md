# Review Workflow

This file is synced from `loomantix/activeloom` into consumer repos. Consumer-specific
edits will be overwritten on the next sync.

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
`python3 -I .agents/skills/review-setup/scripts/review-profile.py show --repo <owner/repo>`.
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
`hreview <pr-number>`, typed in a fresh session, or `horch`,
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

Open a draft pull request before any structured review cleanup such as
`refactorpass`, or adversarial review. Review passes use GitHub review threads
as durable shared context: post each verified finding inline before editing, push
the correction, reply with the fix and validation, then resolve the thread. Every
pass must read resolved as well as unresolved threads before reviewing the current head.

Load [the local review ledger](references/local-review-ledger.md) before running
`refactorpass`, `critique`, `deepcritique`, `pr-critique`, or local review hooks.
That file is the engine-neutral protocol from ActiveLoom's
`packages/review-ledger` package, vendored verbatim into every harness root so
all engines read the same contract. The helper bundle beside it is built from
that package and pinned by `review-ledger.version` and `review-ledger.integrity`;
ActiveLoom CI rebuilds the bundle and fails when a vendored copy differs, so a
helper change belongs in the package source rather than here. Where the protocol writes
`<ledger-helper>`, this engine's path is:

```text
.agents/skills/critique/scripts/review-ledger.js
```

## Roles, Not Engine Names

The relay is defined over two roles:

- **author** — the engine that wrote the change. Exactly one.
- **reviewer** — an engine that reads the change cold. Zero, one, or more.

Antigravity/Gemini is the author role when it wrote the change and a reviewer
role otherwise. No rule below names a specific engine, so adding a fourth
changes nothing here.

**One non-author reviewer is the recommended floor** and covers the great
majority of changes. A second earns its cost mainly where a defect is expensive
and hard to see: auth, crypto, secret handling, schema and data-shape work,
release and sync tooling, or a change whose blast radius crosses repositories.
Solo review is permitted but must be declared with a recorded reason.

## Review Relay

1. Make the change, run focused validation, and create a clean local commit.
2. Push the feature branch and open or reuse its draft PR. Record the PR number,
   head SHA, and all existing review threads before any reviewer runs.
3. Declare the roster with the ledger helper's `post-roster`, naming the author
   engine and this PR's reviewer engines. List the author among the
   reviewers when it takes part; otherwise pass `--exclude-author`.
   Participation is declared, never inferred: an engine that has not attested is otherwise indistinguishable from
   one that was never going to run, so nothing downstream can tell an incomplete
   round from a finished one. A solo relay is `--reviewers none` with the reason
   in the content file.
4. Fetch the target base, record its immutable commit SHA, and give that exact
   SHA to every reviewer for the round. No reviewer may re-resolve a mutable
   remote-tracking ref independently.
5. Run each declared reviewer in a fresh session against the current head. Read
   the PR ledger, post every confirmed finding inline before editing, fix,
   validate, commit, push, reply, and resolve. This engine's lane is
   `deepcritique <pr-number>` when it is the author engine and
   `pr-critique <pr-number>` when it is reviewing another engine's change; other
   engines use their own equivalents. Reviewer order within a round is a
   scheduling choice, not a protocol rule — what matters is which commit each
   one read.
6. Classify committed review fixes as `material` or `minor`. A material fix
   affects behavior, correctness, security/privacy, data safety, compatibility,
   deployment/sync integrity, or another substantive contract. Minor-only fixes
   are validated and kept.

   **The chain gets cheaper as it repeats:**
   - **The refactor pass runs once per engine per PR.** A second cleanup pass over
     an already-simplified diff returns naming and shape churn, which moves the
     head and invalidates the other engines' attestations for nothing that ships.
   - **A fix invalidates by head, not by position.** An attestation is evidence
     for the exact commit it names. A material fix does not restart the round at
     some first engine; it moves the head, which invalidates precisely those
     attestations that named the old head. An engine that already attested the
     post-fix commit stays valid and does not re-run. This is what keeps a
     second reviewer from costing a full extra round every time anything
     changes.
   - **Use the resolved tier's stance:** Lean round 1 is adversarial and round 2
     converges; Deep rounds 1–2 are adversarial and rounds 3–4 converge.
     The first pass after escalation remains adversarial regardless of ordinal.
     A reviewer holding no pass or completion attestation in the current run
     runs adversarially on its first cold read whatever the round ordinal: the
     stance tracks how many times that reviewer has read the change, not how
     many rounds elapsed before it joined. `authorize-pass` reports that
     stance and the ledger enforces it; history it cannot attribute counts as
     a read.
     After the tier's adversarial passes, the remaining
     findings are mostly about the review's own artifacts. A convergence round
     runs only the lanes that can find a reason not to deploy, changes the PR
     only for a realistically reachable blocking defect, defers everything else,
     creates an issue only for an urgent high-impact follow-up, and returns to
     the controller when clean so it can verify all required exact-head coverage.

7. Cap the loop at four rounds unless the consumer explicitly configures a
   different positive bound. At cap exhaustion, stop, preserve the branch,
   worktree, and draft PR, and report non-convergence. Do not mark it ready.
8. Converge when `verify-coverage` passes at the exact current head — a roster
   is declared and every declared reviewer holds an attestation naming that
   head — any material fix has a later independent non-material pass, and
   every local-review thread contains a disposition reply and is resolved.
   Revalidate the exact PR head, then mark the PR ready.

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
PR. The marker is per-PR and shared across engines: later rounds resolve the
effective marker under the ledger's authenticated, forward-only transition rule
instead of reclassifying the unchanged range. A tier re-derived from scratch
each round, or re-derived against a different list in each engine, drifts back
to Deep.

### Human glance

A nonempty changeset with no review-significant file needs a human to read the diff and
merge, not a review chain. So does one whose code and configuration change is
short enough to read in full, unless a human asks for the chain. This outcome
sits below Lean and is decided first:
classification is the first step of `critique`, `deepcritique`, `pr-critique`, `refactorpass`, `reviewit`,
and the review phase of `agent-loop`. It runs before a draft PR is
required or opened, before the context-window check, round, stance, and
telemetry snapshot, and before any ledger result, attestation, tier or refactor
marker, or telemetry record.

Classify the committed range against the open PR's base branch, or the
repository's default branch when the branch has no open PR:

```bash
git fetch origin <base-branch>
base_sha=$(git merge-base "origin/<base-branch>" HEAD)
node .agents/skills/critique/scripts/review-ledger.js classify-changeset \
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
`dep-analysis`:

```text
Dependency update: N dependency files, no review chain. Running the dependency analysis.
```

A range with a non-empty `dependencyPaths` and `"dependencyUpdate": false` is
**mixed**: a bump plus code. The code follows the normal route — this gate, then
the tier from triggers 1–5 — and the chain's reviewers leave the dependency
files to the analysis, except under the dependency review override. Once the
chain converges, the session that ends the run — the auto controller, the
herder, or the human who ran the last pass — runs `dep-analysis` on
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
  `dep-analysis` still covers `dependencyPaths` at the converged head.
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
3. **Fans out past this repo** — the synced `.agents/**` surface, the sync
   engine, a published package, a contract other repositories consume. One
   defect lands in every consumer.
4. **Non-obvious behaviour in deployed runtime code** — concurrency, retries or
   idempotency, cache invalidation, money or clinical calculation, state
   machines, partial-failure and rollback paths: correctness that is not
   readable from the diff.
5. **Recurring-incident area** — the touched paths produced a post-merge defect,
   revert, or hotfix in roughly the last 90 days. Evidence is a specific defect,
   revert, or hotfix commit you can name; an active path with ordinary commit
   traffic is not evidence.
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
shared CI action, anything under `.agents/` — is trigger 3 and therefore Deep,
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
.agents/skills/critique/scripts/local-review-handoff.py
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
`start-run --order-source explicit --cycle gemini,claude` (or the user's chosen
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
**The first round after an escalation is adversarial whatever its ordinal.**

**Deep → Lean.** De-escalate when Deep round 1 completes and _every_ lane owning
a recorded trigger returned no confirmed finding. Finish at Lean: the lean lane
set, one further round at most. Running the full matrix again over a
substantively unchanged diff audits the review rather than the change. Record
the de-escalation and the lanes that came back clean.

Trigger 6 — an explicitly requested deep review — is never de-escalated by a reviewer alone. The
request is the evidence, and no clean lane overrides it. For the rest, a trigger
de-escalates only through the lane that owns it:

| Trigger                          | Owning lane                               |
| -------------------------------- | ----------------------------------------- |
| 1 sensitive path                 | security reviewer                         |
| 2 irreversible data or artifact  | code reviewer (migration/compat pass)     |
| 3 fans out past this repo        | code reviewer on the consumed contract    |
| 4 non-obvious deployed behaviour | silent failure hunter + code reviewer     |
| 5 recurring-incident area        | code reviewer scoped to the incident path |
| 6 explicitly requested           | not de-escalatable                        |

Tier selection narrows which lanes run and how many rounds are owed. It never
narrows what a lane may report, and it never relaxes the post-before-editing,
reply, or resolve contract.

`deepcritique` runs only on a resolved Deep tier and hands a Lean changeset back
to `critique`; typing the deep skill does not select the deep path. `reviewit`'s
iteration cap matches the tier's round cap numerically — two at Lean, four at
Deep.

### Read the prior pass before every review

Before running any lane, read what earlier reviewers left on the PR, as
"Rebuild context from GitHub" in `.agents/references/local-review-ledger.md`
lists. This does not depend on the session mode or on the user asking to
continue. The attestations are the authority: a `local-review-handoff:v1`
comment only adds to them, and a missing one never stops a pass. Where one
exists, `local-review-handoff.py show-handoff` verifies it. A handoff that
targets another engine is a stop.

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

A reviewer returns one pass; the auto controller owns the remaining authorized
work. A valid blocked result is not a clean attestation, but it is not by itself
a failed launcher or a reason to end the whole run.

Read the blocker and reconcile local, remote, and PR heads plus the complete
thread ledger. Then choose the next action from evidence:

- For a reachable code defect with an authorized fix, apply the smallest
  correction, validate, push, and dispose its existing finding. Continue only
  the missing exact-head reviewers within the remaining run budget.
- For incomplete bookkeeping, use the installed helper's supported recovery
  flow in [Recover interrupted reviews](references/local-review-ledger.md#recover-interrupted-reviews).
  Preserve the original result and pre-pass snapshot. Finalization cannot turn
  a blocked result into completed review evidence.
- For identity conflicts, unknown mutation outcomes, unsupported recovery, or
  a launcher failure, reconcile or report the precise unresolved boundary.
  Retry uncertain writes only with the same idempotent operation. A known
  preflight rejection that performed no write may be corrected and retried.
  Keep the tested launcher and ledger invariants intact.

Decide finding severity and intended disposition before posting. Reserve
`blocking` for a defect that must be fixed or disproved before this PR can
proceed. A planned follow-up is not a blocking disposition; evaluate its
reachability, scope, and severity first. If an existing blocker was mistaken,
record the evidence through the helper's supported disposition path. Dismiss
only an invalid claim; never edit a marker or use dismissal to hide a real
deferred blocker. An unavailable severity-amendment operation is not needed
when the authorized code fix can resolve the finding instead.

Ask for a decision only when the next action needs authority, information, or
risk acceptance the user has not supplied. Keep the run active while recovery
can progress; close it when it actually converges, exhausts its cap, or reaches
an unresolved terminal boundary. Recovery does not reset the round budget.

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

Note that a hosted Gemini Flash pass and this engine's local lane are different
reviewers despite the shared model family: the hosted pass posts under its own
identity and reviews from GitHub, while the local lane runs as the authenticated
actor with the repository and ledger in hand.

A hosted pass **invalidates nothing on its own.** Only a commit invalidates, and
only by the head rule in step 6, which treats a hosted-review fix exactly like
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

A repository with no local engine has no roster, so `verify-coverage` does not
apply to it. There, convergence is the hosted lane's own contract: every hosted
finding disposed and resolved, and a final iteration that produced no fix. A
roster-less PR converges on that rule and must not claim relay coverage.

Invocation, only when the user asks for hosted review:

- **Lean** — `reviewit <pr-number>` for the bounded Gemini Flash and Copilot
  loop. It verifies and deduplicates their findings, fixes confirmed issues,
  pushes, replies, and loops within its cap.
- **Deep** — `reviewit <pr-number> deep`, with the larger cap and early-exit
  rules, and a final local `deepcritique` on the same PR number and ledger.

## Review Principles

- Treat every generated finding as a hypothesis. Verify it against code, tests,
  and documented constraints before posting or changing anything.
- Fix a confirmed finding only when the likelihood and impact of real user harm,
  or a credible path to security exploitation, justify the fix's churn and
  regression risk.
- Create a follow-up issue only for a concrete, high-impact defect that should
  be scheduled within roughly two weeks. Record ordinary deferrals without an
  issue; do not turn speculative hardening, cleanup, or low-likelihood edge cases
  into backlog.
- A review fix without a preceding inline finding, a finding without a reply,
  or a resolved thread without a visible disposition is a failed review pass.
- Never copy sensitive source, credentials, private data, or model logs into PR
  metadata. Only the concise verified finding and its disposition belong there.
- Stop at the configured cap and preserve recovery state when reviewers do not
  converge.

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
node .agents/skills/critique/scripts/telemetry-pass-key.js \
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

Every review and cleanup pass attempts one `local-review-telemetry:v1` record
in the configured store after finalizing its review result, including blocked
passes. Telemetry is best-effort: report failure and continue without changing
the review outcome. Never read prior telemetry into reviewer context; filter
all comments carrying the `local-review-telemetry:` prefix.

Before reading or classifying the diff, resolve the repository, PR, literal
base/head SHAs, engine, pass type, round, and stance. Resolve the engine from
the runtime actually running the pass — `gemini` or `antigravity` — the same
way the skills do; never hardcode it. A misattributed record is counted against
the wrong engine and skews both series, which is worse than the absent
measurement this distribution already reports. Then invoke:

```bash
node .agents/skills/critique/scripts/usage-snapshot.js snapshot
```

The helper reads repository gates from its synced `review-telemetry.json` and
non-empty environment overrides. `LOOM_REVIEW_TELEMETRY` governs publication;
`LOOM_REVIEW_TELEMETRY_EXTRACT` governs measurement and inherits publication
when unset. Missing gates default on. Set `telemetry.emit: off` in the
consumer's sync configuration — not in the rendered `review-telemetry.json`,
whose only keys are those two variables and `LOOM_REVIEW_TELEMETRY_STORE` — or set
`LOOM_REVIEW_TELEMETRY=off` to opt out; extraction also turns off unless
explicitly enabled. An invalid value is not an opt-out: it disables the gate
and reports an error, so a typo reads as a misconfiguration rather than as a
deliberate `off`.
Never infer permission from anything except the helper's `emit` field.

This distribution has no pass-scoped usage adapter. The helper truthfully reports
`tokenSource: unavailable` and no token buckets; do not guess counts from
context size, another engine's log, or a whole-session estimate. At the end of
each pass run the helper with `delta` and retain this unavailable provenance.
Record elapsed wall time only when a start/end clock was actually captured.

When `emit` is true, invoke the ledger's `emit-telemetry` command with:

- `--repo`, `--pr`, `--engine` (the engine resolved at the pass boundary),
  `--base`, and `--head` from the pass boundary;
- `--pass-type review` or `refactor`, `--round`, and `--stance`;
- `--review-tier lean` or `deep` when resolved;
- `--trigger autonomous` for a runner invocation, otherwise `interactive`;
- `--status clean`, `changed`, or `blocked` as actually observed;
- `--token-source unavailable`, omitting token/model/version arguments;
- `--findings-file` pointing to an explicit numeric findings object below.

For a finished v4 result, also pass `--completed-lens <id>` for each entry of its
`completedLenses`, `--model-id <id>` when the model is known, and
`--declined-lenses-file <file>` holding its `declinedLenses` array as JSON
(`jq .declinedLenses <result-file>`). Omit all three for a cleanup, a blocked
pass or a v3 result.

Omit `--changeset-file` to use the package's changeset classifier. A cleanup
that stops at its previously spent latch reports `clean`. Pass the original
boundary even when fixes moved the head; do not silently attribute the pass
to a different diff. Omit prompt hashes until this harness has a hasher.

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
unavailable`, naming which count could not be established. Do not invoke
`emit-telemetry` on this branch, do not retry it, and do not let the omission
change the pass result or its reported findings — this harness defines no other
nonfatal telemetry path, so the reporting is the whole of it. Missing token
usage is separate: it does not prevent emission when findings counts are known.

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

The findings file contains `posted`, `chainInducedRegressions`, and
`bySeverityAndOutcome`. The latter has one object for each of `blocking`,
`major`, `minor`, and `nit`, each containing `validFixed`, `validDeferred`, and
`invalidDismissed` integer counts. Derive these from findings and dispositions
this pass actually posted, including dispositions of older findings in
`posted`. Count a chain-induced regression only when its new fingerprint's
anchor traces to an earlier fix on this PR. Explicit zeros mean measured zero;
never omit the file and assume the package knows what happened. Carry no
finding titles, paths, transcript text, or other prose into telemetry.

If the pass fails before its mandatory identity is resolved, report
`telemetry not emitted: boundary unresolved`. Otherwise blocked passes follow
the same emission path. Report the returned `emitted` result and reason;
never retry a telemetry failure into a review or treat missing usage as zero.
