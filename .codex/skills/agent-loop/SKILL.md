---
name: agent-loop
description: Autonomous issue implementation loop with strict issue allowlisting, one linked worktree per issue, draft-PR-first local Codex and Claude review hooks, inline finding traceability, bounded convergence, and fresh-base validation. Use when Codex should implement a bounded GitHub issue queue without hosted AI reviewers.
---

# Agent Loop

Run isolated issue workers and open one draft pull request per issue before
local review starts. The wrapper owns selection, claiming, worktrees, base
integration, initial publication, review-head attestation, and readiness. A
worker only implements, validates, refactors, and commits locally.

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

## Cross-engine mode

Resolve `auto` or `handoff` from the user's request or repository instructions
before a mutating run. Contract-v4 auto mode requires `config_doctor = true`;
never bypass the doctor. Reviewer and worker model and effort come from the
developer's review profile (see Review Settings). Handoff mode must stop after
the Codex leg, post `local-review-handoff:v1`, and return control so the user can
start the Claude review in a new terminal. Do not silently change modes during
a round. Until the wrapper implements that pause point, refuse an `agent-loop`
handoff-mode mutating run and direct the user to the interactive review skills;
do not fall back to its automatic hook.

## Usage

```bash
.codex/skills/agent-loop/scripts/agent-loop.sh \
  --issues 5105,5106 --iterations 2

.codex/skills/agent-loop/scripts/agent-loop.sh \
  --issues 5105,5106 --dry-run
```

Options:

| Option                | Behavior                                                                                                                                                                      |
| --------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `--issues N,N,...`    | Restrict selection to exactly these issue numbers. Never fall through to unrelated ready work.                                                                                |
| `--iterations N`      | Process at most `N` issues. A legacy numeric first argument remains accepted.                                                                                                 |
| `--include-assigned`  | Include an eligible issue assigned only to the current user. The deprecated `--resume` spelling remains an alias.                                                             |
| `--resume-run FILE`   | Resume pre-publication, review, or finalization from a private contract-v3/v4 run-state file after re-attesting its issue, worktree, branch, PR, base, and head.              |
| `--resume-batch FILE` | Resume an ordered contract-v3/v4 allowlist from its private batch-state file. It cannot be combined with `--resume-run`, `--issues`, or `--dry-run`.                          |
| `--dry-run`           | Show selections, dependency decisions, worktree/branch paths, hooks, and publication without claiming, fetching, creating worktrees, running hooks, pushing, or creating PRs. |

Omitting `--issues` retains the ready-queue behavior for backward compatibility.
Use an allowlist for every scoped or retrospective-driven run.

Collection branches and worker-side publication are removed. Every selected
issue gets a unique `agent-loop/issue-<N>-<run>` branch and linked worktree.

## Isolated repository runs

For a new run alongside other work in the same repository, add
`--isolate <new-directory>`. The wrapper runs preflight, then creates an
independent clone under that owner-only directory and a linked `controller`
worktree. Issue worktrees belong to that clone, so unrelated branch-tracking
or ref changes in the original checkout do not change the batch's Git state.
`--dry-run --isolate <new-directory>` previews selection without creating it.

The launcher, isolation helper, consumer config, instructions, and optional
prompt must match committed files on the configured base. Commit and land
bootstrap changes before using isolation; local edits and untracked inputs are
not copied. Origin fetch/push destinations and repository-local operational
Git settings are preserved. Relative configuration paths and hooks resolve
from the isolated checkout; configure external paths explicitly when needed.
Hooks and `info/` files installed in the original checkout's Git directory are
not copied, so checks that live only there do not run in the isolated batch.

The clone, controller, and local branches are retained after completion or
failure. Keep them until their work and recovery state are no longer needed.
Resume with the `--resume-run` or `--resume-batch` command the isolated run
printed: it names the controller's runner and, where the runner needs it, the
controller checkout. Do not pass `--isolate` again or move an existing run into
a new clone.
This costs an additional repository copy per run. Global/system Git settings,
credentials, and installed tools remain shared and subject to existing checks;
this mode isolates repository metadata, not processes or credentials.

## Required Consumer Files

- `agent-loop-instructions.md`: repository conventions and worker safety rules.
- `.codex/skills/agent-loop/prompt.txt`: prompt containing `{ISSUE_ID}`. Require
  a local commit and forbid push/PR creation.
- `.codex/skills/agent-loop/agent-loop.config`: hook and base configuration.
- `.codex/skills/issues/scripts/ready.py`: ready-queue provider.
- At least one committed repository instruction file named `AGENTS.md` or
  `CLAUDE.md` in the root or a nested directory.
- The compatible Claude-native review bundle, managed and synced separately
  from `loomantix/claude-platform`:
  - `.claude/REVIEW_WORKFLOW.md`
  - `.claude/references/local-review-ledger.md`
  - `.claude/skills/deepcritique/SKILL.md`
  - `.claude/skills/critique/SKILL.md`
  - `.claude/skills/critique/scripts/package.json`
  - `.claude/skills/critique/scripts/review-ledger.js`
  - `.claude/skills/refactorpass/SKILL.md`

Codex platform sync does not install or overwrite `.claude/**`. Install or
advance the compatible Claude-platform bundle before advancing the Codex
agent-loop wrapper; a partial or out-of-order update fails closed before issue
selection or claim.

The config, instructions, and prompt are bootstrapped with
`create_if_missing: true`; merge template changes manually into existing
consumers. `ready.py` is upstream-owned and overwritten by sync.

## Config Interface

The config is parsed as literal `key = value` lines and is never sourced.
Unknown or duplicate keys fail closed. Hook values are shell commands executed
with the issue worktree as the current directory.

| Key                                              | Purpose                                                                                                                                           |
| ------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------- |
| `base_branch`                                    | Integration branch; env `AGENT_LOOP_BASE_BRANCH` overrides it.                                                                                    |
| `setup_hook`                                     | Isolated bootstrap, such as `pnpm install --frozen-lockfile`. It must not change HEAD or leave Git-visible worktree changes.                      |
| `validation_hook`                                | Required non-mutating validation after the worker, every review pass, and fresh-base integration.                                                 |
| `claude_review_hook`                             | Pinned trusted-launcher invocation for the fresh local Claude review. Consumer overrides are rejected.                                            |
| `codex_review_hook`                              | Pinned trusted-launcher invocation for the fresh local Codex review. Consumer overrides are rejected.                                             |
| `review_contract_version`                        | Required hook contract. New and migrated consumers use `4`; versions `2` and `3` remain accepted for staged migration.                            |
| `config_doctor`                                  | Run the consumer compatibility doctor after settings are pinned and before selection or claim. Contract-v3/v4 consumers set `true`.               |
| `claude_effort_policy`                           | Retired. The doctor refuses a non-empty value; remove the key from the config.                                                                    |
| `review_max_rounds`                              | Codex-then-Claude round cap from `1` through the hard ceiling `4`. Default `4`; cap exhaustion preserves the worktree and blocks publication.     |
| `review_timeout_seconds`                         | Positive active-execution budget for the entire review run, persisted across resume. Default `7200`; each pass is capped at the remaining budget. |
| `worker_hook`                                    | Optional worker command override. Default is `codex exec`.                                                                                        |
| `worker_model`, `worker_fallback_model`          | Retired. The default worker's settings come from the review profile; the doctor refuses a non-empty value, so remove the keys from the config.    |
| `worker_effort`                                  | Retired, like `worker_model`.                                                                                                                     |
| `worker_retries`                                 | Retries after clean capacity/timeout failures. Default `1`.                                                                                       |
| `worker_timeout_seconds`, `hook_timeout_seconds` | Positive bounded execution time; zero is rejected because GNU `timeout 0` disables the bound.                                                     |
| `retry_on_timeout`, `retry_delay_seconds`        | Timeout retry policy.                                                                                                                             |
| `dependency_gate`                                | `ready` (legacy) or `merged-to-base`.                                                                                                             |
| `branch_prefix`, `worktree_root`, `log_root`     | Isolated path/ref controls.                                                                                                                       |
| `log_max_kb`, `output_max_lines`                 | Bound captured logs and displayed failure tails.                                                                                                  |

Hooks receive `AGENT_LOOP_ISSUE_ID`, `AGENT_LOOP_ISSUE_TITLE`,
`AGENT_LOOP_ISSUE_BODY`, `AGENT_LOOP_BASE_BRANCH`, `AGENT_LOOP_BRANCH`,
`AGENT_LOOP_WORKTREE`, `AGENT_LOOP_LOG_DIR`, and `AGENT_LOOP_PROMPT`. Because
ordinary `gh` commands are masked inside hooks, the worker reads its issue from
`AGENT_LOOP_ISSUE_TITLE` and `AGENT_LOOP_ISSUE_BODY` rather than the API. Both
are byte-exact copies of the issue text, including trailing whitespace; the
pre-publication re-attestation compares them against the live issue, so a hook
that rewrites them in place will fail that check. Review
hooks also receive `AGENT_LOOP_PR_NUMBER`, `AGENT_LOOP_PR_URL`,
`AGENT_LOOP_PR_HEAD_SHA`, `AGENT_LOOP_REVIEW_BASE`, the fully qualified fetched remote
ref, the immutable `AGENT_LOOP_REVIEW_BASE_SHA` captured after the round's fresh
fetch, `AGENT_LOOP_REVIEW_ROUND`, `AGENT_LOOP_REVIEW_ENGINE`, and
`AGENT_LOOP_REVIEW_RESULT_FILE` and `AGENT_LOOP_REVIEW_PUSH_HELPER` for
contract v3 or v4. Both hooks must scope against the SHA so a
mid-round remote update cannot give the engines different bases. Every hook and
the default worker also receive `AGENT_LOOP_NONINTERACTIVE=1` and the pinned
settings described under Review Settings.

Contract v4 resolves both reviewers through the synced
`.codex/skills/agent-loop/scripts/run-codex-review.sh` launcher in the source
checkout. The wrapper authenticates its immutable base-commit blob, materializes
that blob into the controller-owned review-tool directory, re-verifies it, and
invokes that copy without a login shell or `eval`. The launcher materializes
`.codex` for Codex, `.claude` for
Claude, and applicable `AGENTS.md`/`CLAUDE.md` files from base-tree blobs into a
fresh empty session root. It passes absolute paths to that engine-native guidance and
starts Codex with user configuration ignored and Claude in safe mode, in addition
to disabling Claude's slash-command and Skill-tool loading, added-directory
instructions, and auto memory. The wrapper also fingerprints each resolved
reviewer install surface before worker execution and the launcher rechecks it
immediately before review. The launcher therefore names an
absolute path into the pinned snapshot rather than a skill name it would have
to resolve, so neither engine resolves review instructions from
worker-authored files in the issue worktree. The wrapper pins both hook
strings byte-for-byte; an existing consumer must migrate them before
contract-v4 auto mode will run. Contract v3 retains its configurable hook
semantics for staged migration.

The launcher passes each reviewer the run's pinned model and effort: Codex
gets `-m` and `-c model_reasoning_effort=`, Claude gets `--model` and
`--effort` plus `CLAUDE_CODE_EFFORT_LEVEL`. A model of `inherit` omits the model
flag; because Codex runs with user configuration ignored, that means the CLI's
built-in default model. A missing or malformed pinned value stops the launcher
before either CLI starts.

The wrapper treats the selected Codex and Claude reviewer processes as trusted
participants. Its command guards and review-push helper constrain cooperative
review execution; they are not credential or same-UID isolation. In particular,
they do not defend against a reviewer deliberately rewriting its own tools or a
hook delegating work to an unrelated pre-existing user service. That stronger
boundary requires the credential-isolation redesign tracked in platform issue
#37. Operator-configured Git extensions that execute external programs must also
remain trusted and immutable; the wrapper disables hooks and `core.fsmonitor`
for its own post-worker operations and for post-worker validation and review
execution. The Linux subreaper does fail closed and removes ordinary hook descendants,
including detached and double-forked children, before the next phase starts.

Every successfully completed clean or changed contract-v3/v4 review hook calls
`review-ledger.js write-result`; the helper derives the complete
same-engine/same-round fingerprint set, including fixed, deferred, and
dismissed dispositions, and atomically writes the structured result. A blocked
hook instead uses `review-ledger.js write-blocked-result` with an owner-only
blocker file and
must not claim a clean or changed pass. The wrapper validates the engine, round, pinned base, observed
before/after SHAs, classification, finding fingerprints, and final-lane status;
verifies changed fingerprints against resolved v3 dispositions; and posts the
canonical pass/completion marker itself. Material means any substantive
behavior, correctness, security/privacy, data-safety, compatibility,
deployment/sync, or review-integrity change; it is not inferred from file type.
Minor means low-risk, non-behavioral cleanup, clarity, or test/docs polish. Only
material fixes restart at Codex. A missing, invalid, or blocked result stops
clearly even if the hook process exits zero. Accepted result bytes remain
unchanged through final validation.

A blocked result beside a `<result-file>.recovery.json` sidecar is a completed
pass whose `write-result` verification was refused, such as a `minor`
classification on a behavioral range. After a zero-exit hook the wrapper pins
the sidecar's SHA-256, runs `review-ledger.js recover-result` with the pass's
identity arguments and its pre-pass comment snapshot, re-validates the result,
and continues with the ordinary validation and attestation steps. Recovery may
promote a saved `minor` to `material`; it launches no reviewer and spends no
round. A blocked result without a sidecar, a sidecar that changed after the
hook returned, or a failed recovery stops the run as blocked, unless the
blocked-round recovery below applies.

A blocked result whose fix the push helper already published is recovered when
the only reason it failed is a bookkeeping slip: a finding posted at the head
that published its fix, or a non-blocking finding fixed in a convergence round.
The wrapper runs `review-ledger.js check-blocked-round` for the pass. The ledger
must be otherwise complete, every thread resolved and disposed, with at least
one fixed same-round finding. The wrapper then keeps the published head,
validates it, and starts the next round at Codex. That round reviews the head
again and spends the round budget; the slipped round is never attested. A
published change with no fixed same-round finding, an incomplete ledger, or any
other refusal still stops.

A round whose first review hook never started does not consume a round. If the
base advances after a round's fresh-base merge is checkpointed but before Codex
starts, the wrapper integrates it and reviews in the same round. A resumed run
whose head moved past a Codex checkpoint only by that round's clean fresh-base
merge, with no pass files for the round, resumes that round rather than the
next.

When a round ends with no material fix from either engine but the base advanced
during it, the next round integrates the base and starts again at Codex. If the
PR's diff against the new base is byte-identical to the diff that clean round
reviewed, the wrapper exports `AGENT_LOOP_REVIEW_DIFF_UNCHANGED=1` to that
round's review hooks, so a Lean review past its two-round cap runs it as the
convergence round instead of stopping. Any other round, and a resumed run, leaves
it unset.

GitHub moves a PR's head shortly after a push, not with it, and its base with
it. After publishing a fresh-base merge, the wrapper reads the PR head up to
five times, two seconds apart, before it stops as `uncertain-mutation`. While
the head lags, a PR base that is an ancestor of the base just merged is the same
lag. Any other change to the PR stops it at once.

The wrapper pins `GH_REPO` from the current checkout before any
repository-scoped GitHub operation. Setup, worker, and validation hooks cannot
push or call ordinary `gh`; review hooks run only after draft PR creation and
are instructed to mutate that PR and publish a committed fix through
`$AGENT_LOOP_REVIEW_PUSH_HELPER`. The helper owns the exact fully qualified
destination and rejects arguments, force, stale remote heads, rewritten
history, and the wrong branch. After each review hook, the wrapper
requires exit 0, a clean attached issue branch, append-only ancestry, unchanged
origin identity, and identical local, remote, and PR head SHAs. At convergence
it queries GitHub review threads and fails if any local-review thread lacks a
disposition reply or remains unresolved.

## Review Settings

Reviewer and worker model and effort come from the per-user review profile,
never from this config. At startup, before any issue is selected or claimed,
the wrapper resolves the Codex and Claude reviewer settings and the Codex
worker settings through `.codex/skills/critique/scripts/review-settings.py`
(under contract v4, the copy in the pinned base commit), logs each pinned pair
once, and exports them to every hook and the default worker:

- `AGENT_LOOP_CODEX_MODEL`, `AGENT_LOOP_CODEX_EFFORT`
- `AGENT_LOOP_CLAUDE_MODEL`, `AGENT_LOOP_CLAUDE_EFFORT`
- `AGENT_LOOP_CODEX_WORKER_MODEL`, `AGENT_LOOP_CODEX_WORKER_EFFORT`

Each also has a `_SOURCE` variable naming where it came from. Inherited values
of these variables are discarded. The pins are recorded in each issue's run
state, and `--resume-run` launches with the recorded pins even after the
profile changes or is removed; a profile edit applies to the next run.

With no profile, a missing key, or a required engine marked `unavailable`, the
wrapper exits `4` before any issue mutation and prints one line naming the
missing keys and the next step: run the review-setup skill, then rerun
agent-loop.

The default worker runs `codex exec` with `-m` (omitted for `inherit`) and
`-c model_reasoning_effort=` from the pinned worker settings. A failed attempt
whose log matches the capacity patterns and left the worktree unchanged
switches the worker to its pinned fallback once per issue and retries within
`worker_retries`; a timeout retries on the settings in use. A `worker_hook`
reads the same values from `AGENT_LOOP_CODEX_WORKER_MODEL` and
`AGENT_LOOP_CODEX_WORKER_EFFORT`.

With `config_doctor = true`, the doctor refuses a contract-v3 review hook whose
model or effort flag (`--model`, `--effort`, `-m`, `-c model=`,
`-c model_reasoning_effort=`) names a literal that differs from the run's
pinned settings, and warns when the literal matches. Run it standalone to check
against the resolved review profile. It names every line to change; edit the
hooks to read the variables above and delete the retired keys by hand.

## Existing Consumer Migration

The wrapper is upstream-owned, but config, worker instructions, and the prompt
are `create_if_missing` consumer files. Existing consumers must therefore merge
the current templates manually before the synced wrapper can run:

1. Install the current compatible Claude-platform review bundle listed under
   Required Consumer Files and commit at least one applicable `AGENTS.md` or
   `CLAUDE.md`. Complete this separately managed sync before advancing the Codex
   wrapper; there is no partial-bundle compatibility mode.
2. Set `review_contract_version = 4` and both hooks to the dedicated trusted launcher exactly as shown in the
   current config template. Do not wrap, extend, or replace those commands; the
   launcher selects the engine, scopes the review to the immutable base and
   exact head, and owns the contract-v4 result path.
3. Configure a non-mutating `validation_hook`, retain `config_doctor = true`,
   remove the retired keys the doctor names, and optionally override
   `review_max_rounds = 4` with another value from 1 through 4. The launcher and reviewer
   skill own the result, push, and blocked-result contracts. Before issue
   selection or claim, the doctor requires the fetched base to contain the full
   Codex- and Claude-native review surfaces as regular blobs.
4. Merge the current local-only wording from the instruction and prompt
   templates, including the local bail-record/operator-handoff contract. Sync
   will not overwrite those consumer-owned files.

For a non-mutating consumer smoke test from an upstream development worktree,
set `AGENT_LOOP_PROJECT_DIR=/path/to/consumer` and pass `--dry-run`. Do not use
that override for a mutating run; execute the consumer's synced script instead.

Do not put secrets, credentials, PHI, customer identifiers, or user data in
config values or hook output. The wrapper deliberately uses a generic PR body
and never copies issue bodies, model logs, or findings into GitHub.

## Deterministic Phase Order

1. Select and dependency-gate an eligible issue.
2. Claim it, refetch title/body/eligibility, rerun ready/dependency gates, and
   detect assignment races. If eligibility changes, roll back only the
   assignment added by this run; a rollback failure stops before worktree
   creation for operator recovery.
3. Create a unique worktree and branch from `origin/<base>`.
4. Run the isolated setup hook.
5. Run the worker and require a clean local commit.
6. Integrate the fresh base, validate, push, and open a draft PR.
   When the repository commits `.review/invariants.json`, run the shared
   receipt check (`review-ledger.js invariants check`) at the draft head: the
   merge base's command rules run, the `review-invariants:v1` report is posted,
   and anything but a pass stops here with stop category `invariant-blocked`
   before any hook runs. Fix the reported rule failures, or have the operator
   approve a requested waiver (`invariants approve`, never run by an agent),
   then resume; resuming a `draft-open` checkpoint checks again.
7. Classify the reviewed range. A range with no review-significant file stops
   here: the draft PR is left for a human to read and merge, and no hook,
   checkpoint, or marker is spent on it.
8. Run a fresh Codex `deepcritique` followed by a fresh Claude review on that PR,
   validating and attesting the PR head after each pass.
9. Each reviewer may publish at most one committed candidate. The guarded push
   helper runs the configured validation before that publication and records the
   exact validated and published SHA; validation is not repeated afterward.
   If either reviewer commits a material fix, restart at Codex. Minor-only fixes
   are validated and retained without restarting. Convergence requires one
   entire Codex-then-Claude round with no material fixes. Exhausting
   `review_max_rounds` blocks publication and preserves the worktree.
10. If the base advances, integrate and push it on the draft PR before restarting
    at Codex. A non-fast-forward base move stops the loop.
11. Re-attest unchanged issue requirements/readiness while excluding only the
    wrapper-captured PR from the open-PR addressed check, require every marked
    review thread to contain a reply and be resolved, re-run
    `invariants check --ship` against the final head (stopping with
    `invariant-blocked` and leaving the PR in draft if it fails or the target
    contract drifted), then mark the PR ready.

For an ordered contract-v3/v4 allowlist, the wrapper also writes a private batch
checkpoint containing the allowlist, cursor, per-issue status, and child run
state path. Resume with `agent-loop.sh --resume-batch <batch-state.json>`. It
will not advance to the next issue until the current issue is safely finalized
or an operator explicitly records it as bailed; uncertain push, PR, or ledger
state always stops recovery.

Do not invoke Gemini, Copilot, `reviewit`, or any GitHub-hosted AI reviewer.

## Dependency Gate

With `dependency_gate = merged-to-base`, parse `Blocked by #N`,
`Depends on #N`, `Blocked by PR #N`, and `Depends on PR #N`. A PR dependency
passes only when GitHub reports it merged to the configured base and its merge
commit is an ancestor of the current `origin/<base>`. An issue dependency passes
only when one of its closing PRs meets the same condition. Closed issues alone
do not pass.

## Failure and Recovery

On any non-zero worker exit, inspect whether the worktree is dirty or contains
new commits. Preserve all changed or committed work and stop with recovery
commands. A worker that bails writes the consumer-defined local classification
record there; the operator applies any required GitHub labels/comments after
the guarded run exits. Retry capacity/timeouts only when the worktree is
unchanged. Review, setup, integration, validation mutation,
detached/wrong-branch state, review-thread failures, and review
non-convergence failures also preserve the worktree and draft PR. Never reset,
reuse, clean, or delete a dirty recovery worktree.

Contract v3/v4 creates an owner-only atomic `run-state.json` before worker
execution and checkpoints every review round plus convergence. On a
pre-publication, review, or finalization interruption, use the exact
`--resume-run <state-file>` command
printed by the wrapper. Recovery re-attests repository identity, issue
assignment and original requirement digests, worktree ancestry, branch, PR
identity, base, and head before it continues. The original run and every resume
hold one exclusive run-scoped lock through finalization; recovery never re-runs
the worker or blindly recreates a remote branch.

If a newly added claim cannot be rolled back before worktree creation, stop and
manually inspect/unassign it. Publication is not atomic: after a push succeeds,
an attestation, upstream-setting, or PR-creation failure can leave the captured
SHA on the remote issue branch, and a failed post-create attestation can leave
an open PR when automatic close also fails. Preserve the worktree and use the
printed `--resume-run`, which adopts only the recorded publication; do not
clean up its remote branch or draft PR by hand. Without a checkpoint, inspect
both remote branch and PR state, and retry or clean up only after explicit SHA
verification; a blind rerun will reject the existing remote branch.

Successful publication removes the clean linked worktree but retains the local
branch. Interrupted runs preserve the active worktree.

## Test Guidance

Use focused commands and bounded output. For Vitest 4, target a test with:

```bash
pnpm --filter frontend test:run TestName
```

Do not insert `--` before `TestName`; that can run the full suite.

## Source of Truth

This directory is upstream-owned and synced to consumers. Change reusable
mechanics here, not in a consumer's synced copy.

## Budget recovery

Legacy absolute-deadline checkpoints require explicit, bounded migration, even
when their deadline has expired. Follow the [budget recovery reference](https://github.com/loomantix/activeloom/blob/main/docs/agent-loop-budget-recovery.md).
Do not edit checkpoint fields or start a replacement run to reset the budget.
Neither `--resume-run` nor `--resume-batch` supports `--dry-run`.

## Generated outputs and pre-publication recovery

Configure `preparation_hook` for an idempotent refresh of ignored dependencies
and generated outputs. It runs inside each validation gate's existing timeout,
budget and command guards, including review-push validation. It must not change
HEAD or leave tracked or untracked changes. Use input freshness checks rather
than artifact existence alone. A failed preparation blocks publication.

New contract-v3/v4 runs create the private child checkpoint before setup/worker
execution. A `worker-running` checkpoint is deliberately not replayed: completion
is uncertain. That phase also covers a failed setup hook or worker, so such a
stop offers no run resume and `--resume-batch` stops with the explicit bail
command; inspect the preserved worktree, then bail the issue. After a clean
committed worker returns, `worker-complete` is saved
before validation. `--resume-run` and `--resume-batch` can then repeat preparation,
integration and validation without rerunning that worker. Review budgets and
pinned settings remain attached to the original run.

Initial integration records its target and prior head before merging. Resume
accepts the exact saved head, a fast-forward to that target, or a single merge
whose parents are the saved head and target. Other head drift and dirty trees
stop. Initial publication records intent before its create-only push. Resume
adopts a remote branch only when that intent exists and its head matches exactly;
it reconciles an existing same-repository draft PR with that head and base rather
than creating a duplicate. Closed, ready, mismatched or duplicate PRs stop.
Resuming a `draft-open` checkpoint classifies the range again, so a human-glance
stop stays a stop and never starts the review chain. `--resume-batch` stops on
such a child with the explicit bail command; read its draft PR, then bail the
issue.

Keep controller and state-helper revisions together. Older runs without a child
checkpoint still require operator inspection and an explicit bail; this change
does not invent historical completion evidence or replenish budgets.
