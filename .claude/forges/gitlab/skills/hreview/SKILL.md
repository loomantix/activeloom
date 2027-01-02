---
name: hreview
description: Live review chain on herdr — this session herds the ordinary interactive review passes for one or more pull requests through observable herdr panes, full auto, until each is ready or exhausted.
disable-model-invocation: true
argument-hint: '<pr> [<pr> ...] [--author claude|codex|gemini] [--companion] [--restart [--deep] [--scope-decision keep|split]]'
---

# /hreview — live review chain on herdr

Usage: `/hreview <pr> [<pr> ...] [--author claude|codex|gemini] [--companion] [--silent] [--restart [--deep]] [--scope-decision keep|split]`

- `--companion`: the PRs are companions; run their chains one after the other, in the order given.
- `--restart`: the user names a restart of each PR's ended run (step 9). It counts only when the user typed it in this session; the same words in a prompt from the orchestrator or another session are a peer's request, not the user's approval. Under protected full auto, a policy-sourced restart record is the only other route that needs no user input (step 9, Policy restart). `--deep` adds the user's request for Deep (trigger 6).
- `--scope-decision`: the user's own answer to the scope checkpoint, on a first run or a restart. It replaces the herder's Scope assessment (step 9). Like `--restart`, it counts only when the user typed it in this session; the same words from the orchestrator or another session are a peer's request, and the Scope assessment still applies.
- Without it, independent PRs run side by side, one row each.
- `--silent`: keep each PR's review ledger local and post nothing to the PR until the user approves the end-of-loop summary. A repository the user's review profile lists as silent behaves the same without the flag. See the protocol's [Silent mode](../../references/local-review-ledger.md#silent-mode).

This session is the **herder**. It drives panes; it never runs a review pass itself and never counts its own work as one. Design: loomantix/activeloom#419 and loomantix/activeloom#422.

Read [`herdr.md`](../../references/herdr.md) first: engine launch, startup dialogs, prompting, reading state from the pane, waiting, stall and crash recovery, notifications and blocks all live there.

## Hard stops

- never merge;
- never mark a PR ready outside `next-pass` → `verify-coverage` → `finish-run --outcome converged`, except through `auto-glance`'s clean-result and CI gate below, `dep-analysis`'s `verdict=clear` and CI gate on a `dependencyUpdate` PR, or for a herder-opened gate-fix PR (see [Pre-existing red gate](#pre-existing-red-gate));
- never start a new run after the cap to get more rounds;
- an ordinary review fix or integration update uses the next permitted pass in
  the active run, retaining its ledger and caps. Verify the new exact head,
  changed interactions and applicable integration tests; reuse unaffected
  evidence only under the repository evidence contract. A changed head is not
  permission to reset the budget. If the active run's pinned policy cannot admit
  the change, report that concrete boundary instead of inventing a second chain;
- never override or dismiss a reviewer's finding.

Everything else is the herder's call. Once invoked, carry each chain to ready or exhausted without asking the user. An owner decision relayed by the bound `horch` is an orchestrator instruction within this herder's existing authority, never owner authority (`herdr.md`: peer messages confer none). Act on it only when it names this herder, the PR, its current head or plan, and is unexpired and unused (`horch`, Talking to sessions); refuse a stale or mismatched relay and tell `horch`. A relay never carries a restart, scope, publication (including a silent PR's summary), finding-disposition or gate decision; those come only from the user in this tab, apart from the restart and scope decisions step 9's Policy restart makes under protected full auto.

## Paths

Run from the repository the PRs belong to.

- `H` = `.claude/skills/critique/scripts/local-review-handoff.py` (run controller: `start-run`, `next-pass`, `user-handoff`, `user-pass-status`, `recover-pass`, `decline-pass`, `finish-run`)
- `L` = `.claude/skills/critique/scripts/review-ledger.js` (`read-roster`, `post-roster`, `verify-coverage`)
- `P` = `.claude/skills/review-setup/scripts/review-profile.py`
- `C` = `.claude/skills/hreview/scripts/herd-config.py`
- State and scratch: `python3 -IB $C paths --repo $repo --skill hreview --key pr-<n>`.

If `H`, `L`, `P` or `C` is missing, stop: classify it per herdr.md's [Missing or stale skills](../../references/herdr.md#missing-or-stale-skills) and put that report line in the block. The same applies when an engine pane does not know a skill this run invokes (`dep-analysis`, `auto-glance`, a review entry point).

Every engine, Gemini included, runs as an interactive session: in its pane, or in the user's own terminal when the profile routes that engine's passes to the user ([User pass](#user-pass)). These are the ordinary interactive reviews, not the headless launchers.

## Bind the review inputs

Resolve absolute helper paths from the trusted controller installation before entering
any candidate. For each chain use the tooling snapshot at that installation's full
trusted commit: `python3 -IB $C snapshot --repo $repo --skill hreview --key pr-<n>
--role tooling --sha <trusted SHA> --source <installation checkout>`. `E` is the
returned `path`'s absolute `.claude/skills/hreview/scripts/reviewer-entry.py`. Use
its adjacent H, L, P and C throughout (run Python with `-IB` to keep these inputs clean).

At step 5, pin the live target branch tip with
`git ls-remote --exit-code origin refs/heads/<baseRefName>` and take the policy
snapshot at that SHA from the PR repository's checkout: the same command with
`--role policy --sha <target SHA> --source <primary checkout>`. It fetches a missing
commit. Verify origin belongs to the PR repository. Snapshots are shared, read-only
and outside the candidate (herdr.md, [Scratch storage](../../references/herdr.md#scratch-storage)):
never write into one, copy one, or check one out again per round or restart. Keep the
policy and tooling SHAs and returned paths in private run state. On resume use the saved pins and supply `--receipt <saved receipt>` on check and context; an active run
whose original policy cannot be established is blocked. The target tip governs policy;
the merge base remains the ledger's review-range base. For each command below,
`<binding>` means `--policy-tree <detached path> --policy-revision <target SHA>
--tool-revision <trusted tool SHA> --repo <repo> --pr <n> --head <exact head>
--engine <engine>`. Run it in the candidate root.

Before classification, run `python3 -IB "$E" check <binding>` for the herder engine.
Set `classifier` to the returned absolute path. Use the reported base classification and the detached base's workflow, review skills,
addendum and gate definitions for every policy decision in steps 2, 6–9 and the
pass. Use the base classifier for any repeated classification. Apply routing rules
only when the pinned base defines them; the candidate's changes to these rules
are review subjects. The current controller supplies lifecycle, authorization and
evidence transport. A disagreement with a required base gate, budget or capability
blocks the chain. Never use the old ledger for evidence or substitute a different
tool after a refusal.

After resolving the order, check each assigned engine's binding before step 9
and before any restart reservation, approval claim, roster write or round.
For an active run read its order from the verified lifecycle with the bound controller; keep its original review base and budget. Only after all checks pass, apply any
requested silent pin. Run `python3 -IB "$E" context <binding>` for each engine;
require all receipts and destinations to agree, and require silent for an explicit
silent request. Save the receipt privately with the run pins. Run these checks with the effective reviewer environment (including actor, profile and silent store); if pane visibility is uncertain, preflight it in the pane before startup. A missing command,
unreadable owner or destination, unsupported base, or different receipt blocks
before startup. Never infer ordinary mode from an error. Keep all lifecycle,
foreign-owner, restart and round guards below.

For an explicit `--silent`, the first invariant report in step 6 already needs
the local destination. After the verified zero-file exit, use the read-only
classification to identify the route and its assigned engines. For a chain,
resolve its order as in step 7 (use the saved order for an active run). Complete
the binding checks above for the assigned engines, then run
`node $L silent-pin --repo $repo --pr <n>` and verify `silent: true` with
`silent-status` before invoking the step-6 invariant gate on any route.
A refused pin, failed check or unverified destination stops before the report.

## Preflight (per PR)

1. `test "${HERDR_ENV:-}" = 1`, or say this session is not inside herdr and stop. Then the permissions preflight and its Claude auto-mode check (herdr.md) for every engine in the review order.
2. Read the pinned target's workflow and the bound tooling's ledger protocol after resolving the checkouts in step 5. They govern tier, rounds, roster, recovery and telemetry; this skill adds only the herding.
3. `repo=$(gh repo view --json nameWithOwner -q .nameWithOwner)`; `gh pr view <n> --json headRefName,headRefOid,baseRefName,isDraft,state,author`. The PR must be open. Full SHAs only.
4. Config: `python3 -IB $C repo` and `python3 -IB $C user`. Either failing is a block.
5. Worktree: reuse the one already on the PR branch (`git worktree list --porcelain`); otherwise `git worktree add <worktree_root>/<name>-pr<n> <branch>`. Defer bootstrap until after step 6. Never switch a primary checkout. Require it clean with local HEAD = PR head = remote head.
6. Tier extensions first: before tier or glance routing, apply the workflow's **Verified zero-file comparison** at the fresh head and base, including its common PR-wide `run-state` inventory. Only `none` permits this route; active, foreign, ended and transitioned runs retain step 9's lifecycle restrictions and cannot be bypassed. Failed or incomplete classification, Git or remote reads block; `skip` alone is insufficient. An empty merge-base diff with lifecycle `none` that does not verify, such as one whose candidate merge tree differs from the target tree, blocks this PR's path: notify the block and start no chain or auto-glance. When verified, print the workflow's no-content line, report the exact head and base, and return for this PR without a chain or auto-glance, bootstrap, roster, review artifacts or ready flip. Continue independent/companion ordering. Otherwise, for a nonempty diff or an empty one whose lifecycle is not `none`: first pass herdr.md's [Invariant gate](../../references/herdr.md#invariant-gate) at this head with `$L`; a block stops this PR as step 9 describes, before any glance, auto-glance, dependency or chain routing. Then, if `.review/addendum.local.md` has a `## Review tier extensions` section and the diff touches a surface it lists as always-Deep, skip the glance gate and resolve Deep under trigger 6 (the standing request recorded there), naming the extension in the trigger. Otherwise apply the workflow's human-glance gate, unless the PR already carries a tier marker, a `local-review-run:v1` marker, or the invocation explicitly asked for this change to be reviewed anyway. Classify the current head with `node "$classifier" classify-changeset --base <merge-base sha> --head <head>`. On `dependencyUpdate`, resolve the workflow's durable dependency review override first: direct human requests, current or previously applied `review: full` labels from the complete label-event history, and matching always-Deep tier extensions. A matching extension takes precedence and selects Deep under trigger 6. Label removal alone does not revoke the override; incomplete history blocks the path. Under the override, classify again with `--force-review` and continue as a mixed range whose dependency files the chain also reviews. Otherwise run `/dep-analysis <n>` yourself in this herder session, following that skill in full, report its verdict, and end this PR's path there. When it opens a fix PR, notify `<repo>#<fix>` with `--sound request` and end this PR's final report with its `DEP-FIX-PR` line. Start no chain for the fix PR in this invocation: the orchestrator, or the user, starts one. On a non-empty `dependencyPaths` without `dependencyUpdate`, continue for the code, and run `/dep-analysis <n>` once the chain converges. On `skip` or `smallChange`:
   - **`glance.auto` is `false`** in `herd-config.py repo`: print the workflow's line, notify, and stop that PR for a human glance.
   - **`glance.auto` is `true`**: run `/auto-glance <n>` yourself in this herder session, adding `--author <author>` only when `--author` was given, following that skill in full, and wait for its result. The glance resolves the author with step 8's helper (`--author` wins over commit trailers; missing or ambiguous authorship blocks unless full auto infers it). Do not wait for `horch` to route it. The auto-glance skill owns the reviewer pane, exact-head result and ready flip; it rechecks eligibility and configuration. Report its clean, findings, or blocked outcome, then end this PR's path here without creating a chain run or roster or falling through to step 7. Continue other PRs under the invocation's independent/companion ordering. A declined or blocked glance is not permission to start a chain.

   For a path continuing to the chain with non-empty `dependencyPaths`, first perform `/dep-analysis` step 2's provenance and first-party review evidence checks at this head, before bootstrap, installation or reviewer execution. A provenance change or an incomplete check blocks this PR's path; report it for human acceptance. This preflight does not replace the full analysis after convergence. Once cleared, run each `worktree.bootstrap` command for a newly created worktree; dependency-only paths have already handed installation to `dep-analysis` and ended above.

7. Settings — reference them, do not restate them:
   - order: `python3 -IB $P order --tier <tier> --repo $repo`
   - per engine model and effort: `python3 -IB $P launch-args --engine <e> --repo $repo`. Record each engine's pair in this PR's state the first time this run resolves it, and launch that engine with the recorded pair for the rest of the run, in a pane or in a user handoff.
   - per engine launch placement: `launch` from `python3 -IB $P resolve --engine <e> --repo $repo` (`pane` or `user`). Read it again before each pass; it moves passes between a pane and the user's terminal and changes nothing else about the run. For Gemini, the agy policy's `manual` resolves to `user` with a `launch_reason`, over `launch=pane` set globally or for this repository: Gemini keeps its place in the order and roster, and its passes become user passes with the recorded model and effort.
   - cap: the tier's round budget in the workflow; `start-run` records it as the run's `max_rounds`.

   `python3 -IB $P check` exiting non-zero for anything other than worker-only keys is a block.

8. Author: read `node $L read-roster --repo $repo --pr <n>` first; a failed read is a block. With `present: true` (a resumed or restarted chain) the roster's `author` stands, because reviewer fix commits can add trailers. An `--author` naming another engine blocks this PR here, before any run. Its `excludeAuthor` stands too, whatever the configuration says now: pass the roster's author as `--author` below, with `--exclude-author` when `excludeAuthor` is `true` and `--no-exclude-author` when it is `false`, only to get the reviewers, and record the `author_source` and `independence` written in the roster comment (`commentId`, in `read-ledger`'s `issue_comments`), or `author_source=unrecorded` when it has none. Without a roster, read every PR commit's trailers; a failed or incomplete read is a block, never "no trailers". Then `python3 -IB $C resolve-author --repo $repo --tier <tier>` (use the review tier from step 7), adding `--author <engine>` when given and one `--trailer-engine <engine>` per distinct engine the PR commits' `Co-Authored-By` trailers name (none when they name none). `--author` wins over the trailers; exactly one trailer engine wins over inference. With neither, the helper infers the author only when the protected policy reads full auto with launches unblocked and no `author` stop: the first engine in `builds.engines`, else in the Lean review order, that the review profile resolves as an available worker. Record its `author`, `author_source` (`flag`, `trailer` or `inferred`), `independence`, and `exclude_author` in this PR's state. By default (`review.exclude_author: false`), all configured engines remain in `reviewers` (including a fresh independent pass by the author engine family); when `review.exclude_author: true`, the author is left out of the reviewers whatever its source. Exit 8 with `[needs-author]` (manual or unprotected policy, blocked launches or the `author` stop): notify and stop that PR, asking for `--author`. `[no-worker]` or `[no-reviewer]`: notify and stop that PR with its message. Any other non-zero exit is a block. An inferred author is a best guess whose independence is unverified: the roster, any glance result and the final report say `author_source=inferred`.
9. Run — with `--silent`, first `node $L silent-pin --repo $repo --pr <n>`; a refusal is a block. Then `node $L silent-status --repo $repo --pr <n>` records whether this PR is silent. Then pass herdr.md's [Invariant gate](../../references/herdr.md#invariant-gate) at this head with `$L`, against the pinned target tip. A block stops this PR before any run starts or resumes: notify with `--sound request` and report the blockers. A standalone herder sends no repair; under `horch` the orchestrator routes it. Read `python3 -IB $H run-state --repo $repo --pr <n>` for the common PR-wide lifecycle. Never infer `none` from actor-filtered comments. A failed inventory blocks the run.
   - **Foreign active/ended or foreign transition:** stop. Follow the protocol's [Cross-actor lifecycle](../../references/local-review-ledger.md#cross-actor-lifecycle). A general takeover request is not a terminal marker or a restart approval. Never use `finish-run` to impersonate the old actor, change authentication or edit old evidence. Never run `approve-transition` or write an approval yourself. The user must approve the exact repository, PR, current head, old actor, old run comment ID and digest, and new actor. An authorized worker can consume that separate approval with `transition-run`; uncertain publication retries the identical saved command.
   - **Transitioned:** the old run is abandoned by a distinct authenticated actor, not ended by its original author and not converged. Require a separate explicit restart; `start-run` always asks for a scope `keep` here, which the user's `--scope-decision` or the Scope assessment below supplies. Follow the Ended authorization procedure below, adding `--owner-transition-id <id>` from the verified lifecycle receipt. If the live head differs from the transition's head and no superseding approval exists, stop: only the user can approve a superseding transition at the new head against `run-state`'s pending transition id (protocol, Cross-actor lifecycle); never reset the branch to the old head. With that approval, an authorized worker consumes it with `transition-run --supersedes <pending id>` at the live head, and the restart binds the new transition id. A split happens first and invalidates the old head binding. Preserve original history and pinned settings; declare a fresh roster and collect fresh actor-owned coverage. Do not reuse foreign attestations or alter the author engine because ownership changed.
   - **None:** resolve the tier and trigger per the workflow's "What sets the tier" (bounded-repair exception included). Write `<scratch>/authorization.txt`: one public-safe paragraph — repository, PR, tier, mode `live chain (hreview)`, authorized: local review passes in this run only; not authorized: merge, deployment, restart. No names, no quoted user words. Then
     `python3 -IB $H start-run --repo $repo --pr <n> --head <head> --base <merge-base sha> --tier <tier> --trigger <trigger|none> --order-source profile --cycle <order> --authorization-file <file>`.
     `<order>` is step 7's order without the engines this run leaves out; add one `--exclude <engine>:<reason>` (`unavailable`, `policy-ineligible`, or `authorship-ineligible` when `exclude_author` is `true`) for each. The controller reads the tier's order and `order_mode` itself and refuses any other omission or reordering. When the user named the plan in this tab, pass `--order-source explicit` with their `--cycle` or `--chain` instead. The returned `sequence` is the run's realized order. A random draw can match `<order>`. Use it, never `<order>` or `requested`, for the roster, panes and announcements; `next-pass` reads the same pinned order, and any disagreement between them is a block. A refusal naming a drawn order, a changed roster or a competing run is a block: never retry to get another order.
     When `run-state` reports `scope_decision_required`, add the user's `--scope-decision keep` with `--scope-decided-by user`, or apply the Scope assessment below first. The user's `--scope-decision split` takes the user split route under Ended. A scope-checkpoint refusal after that is a block.
   - **Active:** reuse it as-is. Do not call `start-run` again.
   - **Ended** (converged, exhausted or aborted): a new run needs a restart the user names in this session, a restart the user recorded with `approve-restart`, or a policy-sourced restart record under protected full auto. Read `python3 -IB $H run-state --repo $repo --pr <n>` for the outcome and `scope_decision_required`; a failed read is a block.
     - **`--restart` typed by the user:** if the user typed `--scope-decision split` (on this or a first run), never call `start-run` on this PR. Run `split-status` as in Policy restart and honor existing plans and errors. On `[no-record]`, rule out replacements with `split-origin` as in step 10. Block on a replacement or an unreadable result.
       - On a first or transitioned run, or when `check-restart` finds a live approval for this head, give the user proposed partitions with their files and tests for a manual split. Stop without calling `split-plan`, consuming the approval, starting builds or reporting `SPLIT PLANNED`. A pending restart transaction still requires recovery in the original session.
       - Only an ended run with no pending restart can persist the plan as Policy restart step 2 describes but with `--chosen-by user`: a split the user chose passes no full-auto guard and draws nothing from the automatic budget. `[scope-mismatch]` rebuilds the plan once, and `[replacement]` or any other refusal goes back to the user as a block. Then stop this PR with the `SPLIT PLANNED` block, its reason line saying the user chose split, and notify with `--sound request`. Each replacement PR gets its own first run; continuing this PR needs a new restart the user names.

       For a restart without a split, resolve the tier and trigger as for None (`--deep` adds trigger 6). The authorization paragraph says: authorized, a restarted run the user named in this session and the local review passes in it; not authorized, merge, deployment, another restart. Then `start-run` as above with `--restart`, plus `--scope-decision keep --scope-decided-by user` when the user gave it, otherwise the Scope assessment below when `scope_decision_required` is true.

     - **A restart approval the user recorded:** otherwise, read it with `python3 -IB $C check-restart --repo $repo --pr <n> --head <head>`, `<head>` being the PR's full current head SHA. Exit 4 means none matches this PR at this exact head, unexpired and unused: fall through. Exit 0 returns the record without using it. Proceed as for `--restart`, taking `deep` from the record. A record's `scope_decision` is passed as recorded, with `--scope-decided-by user` for a user approval and `--scope-decided-by herder` for an `autonomy-policy` record; a null one, with `scope_decision_required` true, takes the Scope assessment below before the claim. The approval authorizes the restart only: beside a null record the controller admits a `keep`, the herder's or the user's own typed answer, and never a split. Let the authorization paragraph cite `user restart approval <id>, recorded <created>` in place of "named in this session". A record whose `source` is `autonomy-policy` (minted by `horch` or by Policy restart below) is cited instead as `autonomy policy restart <id>, policy <policy_sha256 first 12>, automatic restart <budget_used>/<restart_budget>`; it never sets `deep`. Save the exact startup argv and authorization file in this run's private scratch. Call `start-run` with `--restart --restart-approval-id <id>` instead of calling `claim-restart` separately. Startup validates the request before reserving a deterministic run; approval is consumed only after publication is verified. A pre-publication validation failure leaves the approval available. If publication is uncertain or startup was interrupted, resume the identical saved command and authorization file: the transaction reconciles the existing run, never creates another budget. Do not change its head, base, scope, tier or engine plan. A pending transaction reported by `check-restart` is a recovery instruction, not missing user authorization: recover in the original herder using its saved command; do not request another approval merely because the transport failed. An expired transaction can only reconcile an already-created run. Different arguments, a different active run, an ended successor, unreadable evidence or an unsafe approval record remain blocks. Never run `approve-restart` or write a user-approval record; only the user does that, in their own terminal. The only record an agent creates is a policy-sourced one, through `record-policy-restart` under Policy restart below.
     - **Policy restart** (no user restart and `check-restart` exit 4): first run `python3 -IB $C split-status --repo $repo --pr <n> --head <head>`. Only a refusal with reason `[no-record]` continues here. A recorded split (exit 0) or `[head-changed]` means this PR is already split: never restart it or decide its scope again; stop it with the `SPLIT PLANNED` block, its reason line saying the split is already recorded (with `superseded` set, say the original is superseded and its closing is the user's). For `[head-changed]`, its reason line instead says the original head moved since the plan, names the record path and its recorded head, and says reconciling the record is the user's before `horch` can continue. Any other exit is a block. Then read `python3 -IB $C policy --repo $repo --pr <n>`. Full auto applies only when the report shows `protected` true, `mode` `full` and `launch_blocked` false (every worker/reviewer engine's containment preflight passes, or the policy explicitly sets `network.mode: open`), `restart` is not in `stops`, and this PR's budget reads `status: verified` with `used` below `limit`. An exhausted run also needs a head other than the exhausted one and no `restart-after-exhausted` stop. A failed read, `used: null` or any other value is a failed guard: stop with the `RESTART NEEDS YOU` block, giving the report's `reason`. A spent budget uses the spent-budget block. Otherwise:
       1. **Scope checkpoint**, when `scope_decision_required` is true: apply the Scope assessment below. Its `split` continues at step 2, its `keep` at step 3.
       2. **`split`:** do not call `record-policy-restart` or `start-run` on this PR. Write the partition plan (`{"paths": [...], "partitions": [{"id": <slug>, "paths": [...]}, ...]}`, `paths` being every path printed by `gh api --paginate repos/$repo/pulls/<n>/files --jq '.[] | .filename, (select(.status == "renamed") | .previous_filename // empty)'`, which adds a renamed file's old path (never a copied file's source); `gh pr view --json files` stops at 100 files, each path in exactly one partition) to scratch and run `python3 -IB $C split-plan --repo $repo --pr <n> --head <head> --plan-file <file> --chosen-by policy`; it checks the plan against the live PR's head and changed files and, for a split full auto chose, rechecks the guards above and the `scope-decision` stop. `[replacement]` returns to step 1's `keep` rule; `[budget-spent]` (a split full auto chose is charged as one automatic restart of the original) uses the spent-budget block; `[policy-denied]` is a failed guard: stop with the `RESTART NEEDS YOU` block and its stderr; `[scope-mismatch]` means rebuild the plan from a fresh read once; `[restart-pending]` means a restart for this head is recorded or its run is live again, so drop the split and resume that restart or run; any other exit 5 is a block. Under `horch` this never happens here: `horch` decides the split before it starts a herder. Standalone, stop this PR after persisting the plan, print the `SPLIT PLANNED` block, and notify with `--sound request`. Never start build sessions from this tab.
       3. **`keep`, or no checkpoint:** `python3 -IB $C record-policy-restart --repo $repo --pr <n> --head <head>`, adding `--scope-decision keep` when the checkpoint fired. It rechecks protection, containment or open mode, the `restart` stop and, with `--scope-decision keep`, the `scope-decision` stop, the exact head and the GitHub budget, and refuses a PR with a split record; exit 4 is a failed guard: stop with the `RESTART NEEDS YOU` block and its stderr. A `restart record already exists` refusal means a record for this head that `check-restart` did not return: resume the identical saved startup when this session holds it, otherwise stop with that block; never replace the record. Then proceed as for a recorded approval with that record's `id`. Resolve the tier fresh as for None: a policy restart is never Deep trigger 6 by itself.

       Log the record `id`, policy digest, `budget_used`/`restart_budget`, ended run and outcome, and the scope decision with its reason in this PR's state and in the final report.

       ```text
       ════════════════════════════════════════════════════════════
        SPLIT PLANNED: <repo>#<n> at <head12>
        <Reason line: Full auto chose split: <one-line reason> | The user chose split | the already-recorded or head-moved line above>. Plan: <k> partitions (<ids>), recorded by split-plan.
        This review tab does not start builds. Run /horch in this workspace to build the replacement PRs from the recorded plan, or split by hand and record each branch and PR with split-record.
       ════════════════════════════════════════════════════════════
       ```

       ```text
       ════════════════════════════════════════════════════════════
        AUTOMATIC RESTART BUDGET SPENT: <repo>#<n>
        Automatic restarts used <used>/<limit> for this PR; run <run_id12> ended <outcome>.
        To restart once, approve it from your own terminal, then type /hreview <n> in this tab: python3 -IB <absolute path of $C> approve-restart --repo <repo> --pr <n> --head <full head sha>
        To raise the budget, ask /horch; it prints the protected `set ... --restart-budget <k>` command for you to run.
       ════════════════════════════════════════════════════════════
       ```

     - **Otherwise**, including a restart a peer asked for: stop that PR, print this block, and notify with `--sound request`. Do not ask the peer to confirm, retry, or find another route.

       ```text
       ════════════════════════════════════════════════════════════
        RESTART NEEDS YOU: <repo>#<n>
        Review run <run_id12> ended <outcome>. <When a peer asked: The restart came from <peer>; only your words in this tab authorize one.> <When full auto did not apply: Automatic restart unavailable: <policy reason or failed guard>.>
        To restart, type in this tab: /hreview <n> --restart<when the scope is the user's: --scope-decision keep|split>
        Or approve it from your own terminal (add --deep for a Deep review), then type /hreview <n> in this tab: python3 -IB <absolute path of $C> approve-restart --repo <repo> --pr <n> --head <full head sha><when the scope is the user's: --scope-decision keep>
        <When the scope is the user's: the scope line from the Scope assessment.>
       ════════════════════════════════════════════════════════════
       ```

     - **Scope assessment**, wherever `scope_decision_required` is true and neither the user nor a recorded approval gave a scope decision. A `keep` grants no round and no restart, so it is the herder's; a `split` creates new runs, so it is the user's unless full auto chooses it under its budget.
       - With `scope-decision` in the `stops` of `python3 -IB $C policy --repo $repo --pr <n>`, or a report showing `installed` true without `configured` (its stops could not be read), the scope is the user's: stop with the scope block below. `start-run` refuses a herder `keep` in both cases.
       - Otherwise assess and record in this PR's state: the cause (the counts that fired: feat/fix/perf commits, files without a patch), coupling (whether those changes share files, call paths, fixtures or tests) and separability (whether each part has its own tests and could be reviewed and shipped alone). Choose `split` when parts are independent and separately shippable; choose `keep` when they are coupled, when a split would leave a part without its tests, or when the files without a patch are generated or vendored output. Never pick `keep` without the assessment.
       - `keep`: pass `--scope-decision keep --scope-decided-by herder` to `start-run` and log the reason with the run.
       - `split`: under Policy restart, continue at its step 2. On any other path the scope is the user's: stop this PR with the scope block giving the one-line reason, and notify with `--sound request`.
       - A PR that `split-plan` refuses with reason `[replacement]`, or that `split-origin` reports as a split replacement, is never split again: choose `keep` when the assessment can defend it, otherwise stop with the scope block.

       The scope block is `RESTART NEEDS YOU` on a restart, with this scope line, and on a first run:

       ```text
       ════════════════════════════════════════════════════════════
        SCOPE NEEDS YOU: <repo>#<n> at <head12>
        <Scope line: This PR has <k> feat/fix/perf commits and <m> files GitHub shows without a patch (name only the counts that fired the checkpoint). <The herder recommends split: <one-line reason> | Your autonomy policy reserves scope decisions for you.>>
        To review it as one, type in this tab: /hreview <n> --scope-decision keep
        For a proposed partition to split manually, type: /hreview <n> --scope-decision split
       ════════════════════════════════════════════════════════════
       ```

     With no ended or explicitly transitioned run, `--restart` changes nothing.

10. Carried findings: `python3 -IB $C split-origin --repo $repo --pr <n>`. Exit 5 with reason `[no-record]`: this PR is no split replacement and carries none. Exit 0: read every review thread on the reported `original_pr` (`gh api graphql` `reviewThreads`, paginated), and keep the URL of each unresolved thread whose path is in the reported `paths` or that has no path. Record them in this PR's state. Any other exit or a failed read is a block.
11. Roster: `node $L read-roster --repo $repo --pr <n>`. Absent → `post-roster --head <head> --author <author> --reviewers <sequence reviewers> --content-file <scratch file>`, adding `--exclude-author` only when `exclude_author` is `true` (when `exclude_author` is `true`, `<sequence reviewers>` omits `<author>`; when `false`, it includes all engines in `sequence`); an empty reviewer list is a block. The content file holds one line `author=<author> author_source=<source>`; for `inferred`, append `inferred_from=<basis> independence=unverified` and use the helper's `evidence` to explain whether the trailers named no engine or multiple engines. Present but different → block, except after a restart without a declined engine ([Engine declined](#engine-declined), step 4).

## Layout

One tab: this herder pane, plus one row per PR and one pane per engine in the order.

- Add a PR row below this pane with the worktree as `--cwd`; that pane is the row's first engine. Add the remaining engines to its right.
- Title idle panes `waiting`, a running pass `<engine> r<round>`, a finished one `done@<head12>`. Label the tab with the PR numbers.

## The loop (per PR, strictly sequential)

Repeat until the PR reaches an end state.

1. `head=$(gh pr view <n> --json headRefOid -q .headRefOid)`; `python3 -IB $H next-pass --repo $repo --pr <n> --head $head`.
   - `status: converged` → **Converged**.
   - `status: exhausted`, or `plan-complete` (a one-engine plan has run) → **Exhausted**.
   - `status: declined` → [Engine declined](#engine-declined), step 3.
   - `status: next` → take `engine` and `round`, then run `python3 -IB "$E" context <binding> --receipt <saved receipt>` at the fresh `$head` for `engine` before opening the round (a mismatch blocks). For Gemini, run `python3 -IB $C user-args --engine gemini` first for both placements: exit 6 with reason `manual` means follow User pass; any other exit 6 reason follows [Agy setup wait](#agy-setup-wait). After a successful check, use the configured placement. For any engine placed in the user’s terminal, follow [User pass](#user-pass) instead of steps 2–5.
   - A non-zero exit is a block, with the controller's message.
2. **Start a fresh session** in the engine's pane, named `pr<n>-<engine>`, with the profile's model and effort and the user's `user-args` for that engine (herdr.md, Starting a session). End any earlier session in the pane first. A Gemini session is a checked launch: pane check, start and session record as herdr.md's [agy panes](../../references/herdr.md#agy-panes) describes, and every prompt and key in steps 3–5 goes through its `agy-input` with that record. A blocked pane check starts nothing and is routed as the loop's Gemini check routes its refusal: `manual` follows User pass, any other reason Agy setup wait. When `agy-session` or `agy-input` refuses, follow [Agy input stopped](#agy-input-stopped).
3. **Prompt.**
   - Skill: Lean uses `critique`; Deep uses `deepcritique`. On this engine's first pass in the PR at Lean, run `refactorpass` first; its ledger latch decides whether it runs. For each named skill, including nested lanes, enter the verified skill explicitly with the command below.
   - Text: one plain prompt with no slash command, so herdr.md's Prompting brief step does not apply. First give the literal command `python3 -IB "<absolute E>" enter <binding> --receipt <saved receipt> --skill <skill> --base <run base> --run-id <run id> --round <round>` with all values filled in. For a nested lane following an authorized fix, refresh its exact head and keep the original base, run, round and receipt. Tell the reviewer to execute it in the candidate and follow the emitted skill, including its absolute helper paths, then give `Review pass for <repo> PR #<n>, run <run_id>, round <round>, pinned base <base>, exact head <head>. Post verified findings inline before edits; validate, commit, push, reply and resolve; publish the normal review result.<for a silent PR: This PR is silent: keep the ledger local per the protocol's Silent mode.><when next-pass returns owed_lenses: Owed lenses for this pass (must run even in Lean or convergence rounds; convergence fix rules still apply): <owed_lenses>.><when next-pass returns suppressed_lenses: Suppressed lenses for this pass (previously declined by this engine in this run; do not run or re-request them): <suppressed_lenses>.><with carried findings: This PR carries partition <partition> of #<original_pr>, which was split with these findings unresolved: <thread URLs>. Read each; any that still applies at this head is a finding of this pass.> This session owns exactly this one pass: do not launch another engine, start or finish the run, mark the PR ready, merge, or force-push.`
   - Send each prompt with `herdr agent prompt <name> "<text>" --wait --timeout 600000`.
4. **Drive until the pass lands.** Loop on `herdr agent wait <name> --timeout 600000`:
   - `blocked`: read the pane and answer with `send-keys` or `prompt`. Choose the answer that continues the pass within its skill's contract. Accept a tier recommendation. Never pick an option that dismisses, downgrades or overrides a finding; if that is the only way forward, it is a block.
   - `done` or `idle`: read the pane (herdr.md, Status is a hint). If it finished, check the ledger (step 5). If the pass has not landed: answer a prose question with `agent prompt`; prompt `Finish and publish this pass's result per your skill.` if it stopped early; apply the workflow's "Recover a blocked pass" if it reports blocked.
   - Blocked only by a bookkeeping slip: the pass published a fix, then `write-result` refused with `fixed finding was not posted before its disposition head` (a finding posted at its fix head) or with `convergence review results cannot fix non-blocking findings` (a convergence round fixed a non-blocking finding). Have the pass write its blocked result naming the refusal, then run `python3 -IB $H recover-pass --repo $repo --pr <n> --head <published head> --base <base> --before <pass before head> --engine <engine> --round <round> --run-id <run_id> --result-file <blocked result>`. Its `check-blocked-round` requires an otherwise complete ledger with a fixed same-round finding; it keeps the published head, and `next-pass` reviews it again in the next round, spending budget. Any other refusal, or a failed `recover-pass`, is a block. Never edit ledger records to clear the slip, and never restart the run for it.
   - The session refuses the pass on policy grounds: follow [Engine declined](#engine-declined). Send it nothing more.
   - `timeout` while working: stall check (herdr.md).
   - Crash: relaunch per herdr.md with the recovery line `An earlier session for this pass exited. Read the ledger first and finish the pass without re-posting existing findings.`
   - Helper-contract violation: the session calls helper subcommands, flags or markers the shipped helpers reject, or writes ledger records by hand, and does not settle on the contract after one correcting prompt. It is a block. In the block, offer the user one choice: run this pass in their own terminal. Only the user's words in this tab select it, for this pass or persistently through `/review-setup` (`<engine>.reviewer.launch=user`); a relayed request does not. On their yes, end the pane session and follow [User pass](#user-pass) for the pass `next-pass` reports.
5. **Handoff.** The pass has landed only when both hold:
   - the pane shows the session finished;
   - `next-pass` at the new PR head lists a pass for this `engine` and `round`.

   Then end the session, title the pane `done@<head12>`, notify (`<repo>#<n> <engine> r<round>: <classification>`), and loop.

## User pass

The user launches this pass in their own terminal; the herder renders the handoff, waits and continues. herdr.md, [Session mode](../../references/herdr.md#session-mode), describes the mode.

1. Before rendering any Gemini handoff, repeat the loop’s Gemini check. Continue only on success or `manual`; any other policy refusal returns to Agy setup wait. End any session in this engine's pane; an agy session ends only through `agy-input`. If it refuses, follow [Agy input stopped](#agy-input-stopped) and render nothing until that session is closed and no record has landed. Allocate a fresh, never-reused owner-only (`0700` parent) result path outside the PR worktree under this PR's private scratch directory, encoding the run ID and a monotonically increasing attempt number (for example `<scratch>/user-pass/<run_id12>-<engine>-r<round>-a<attempt>/result.json`, creating the `0700` parent directory first and never reusing an earlier attempt's path). Record the attempt's starting head (`$head`), attempt number and result path in this PR's state. Render the block: `python3 -IB $H user-handoff --repo $repo --pr <n> --head $head --engine <engine> --worktree <absolute PR worktree> --model <recorded model> --effort <recorded effort> --result-file <attempt result path>`, with one `--launch-arg=<arg>` per element of the JSON array `python3 -IB $C user-args --engine <engine> --for-user` prints (this step is the only place hreview passes `--for-user`), one `--env=<entry>` per entry `pane-env` prints (herdr.md, Tabs and panes), and `--context-file <scratch file>` holding the carried-findings sentence from step 3 when this PR carries findings. For a bound pass, supply `--bound-entry-file <scratch file>` containing step 3's literal entry command and instructions for each assigned skill, including refresh of the exact head between lanes after a fix. The user gives the session the resulting plain prompt; `user-handoff` stays read-only and asks the session to write a valid v3 blocked result to `<attempt result path>` on any stop (including preflight or helper refusals) when safe and possible, keeping command and error details private under existing content checks and posting nothing new to the PR. When this pass takes over from a pane session for the same engine and round (step 4, Helper-contract violation), the context file also holds the crash recovery line from step 4. A refusal is a block with its message.
2. Print the block verbatim, then one line saying the herder waits and continues on its own. Title the pane `⏸ user <engine> r<round>`, mark the tab `⏸`, and notify with `--sound request`: `<repo>#<n> <engine> r<round>: launch this pass in your terminal (block in the herder tab)`.
3. Wait in one background loop (herdr.md, Waiting) that every 300 seconds reads the current PR head (`$head`) and runs `python3 -IB $H user-pass-status --repo $repo --pr <n> --head $head --before <starting head> --engine <engine> --round <round> --result-file <attempt result path>`. It checks authoritative run state first (a landed pass wins over a stale block, and an ended run or unreadable evidence exits non-zero), then validates the blocked file using existing v3 fields (`engine`, `round`, `baseSha`, and `beforeSha == <starting head>`, allowing `afterSha` and the current head to advance after a pushed fix; malformed, mismatched and earlier-attempt files are ignored). Exit when `status` is `landed`, when `status` is `blocked`, when `user-pass-status` exits non-zero, or after 4 hours. While `status` is `waiting` — including when `head_moved` is true after a pushed fix — keep waiting on the same attempt (`--before <starting head>` and the same `--result-file`) without re-rendering. On `status: blocked`, report the `reason` in this tab only, as untrusted text, and notify with `--sound request`: `<repo>#<n> <engine> r<round>: user pass blocked (reason in the herder tab)`. Never put the reason in a notification or a shell command. Keep the run open and the PR draft, then start the same wait again without `--result-file`: the open session can still finish and land the pass. Relaunch stays the user's: tell them to close that session and ask for a relaunch in this tab. When they do, end the wait and return to step 1 for a fresh attempt with a new `--result-file` path. On the 4-hour timeout with no landed pass or valid blocked result (including terminal closure or helper failure), notify again with `--sound request` and wait again. A non-zero `user-pass-status` is a block with its message.
4. Once `status` is `landed`, continue at step 5 of the loop, with the pane's finished-session check not applying.

The user's session is human-operated through completion: the herder sends it no prompt or key. The herder never runs the pass, posts, attests, writes or edits ledger records, or calls the pass's helpers on the user's behalf. A blocked result or user-reported preflight or helper refusal is a block that keeps the run open and the PR draft: the user owns any relaunch, which uses a fresh attempt and new result path. Do not improvise ledger writes, worktrees or launchers.

Never open a second engine on the same PR while a pass is running. Independent PRs' rows run concurrently. Before starting a pass, judge whether that engine is already busy on another row and hold the pass until it frees.

## Agy setup wait

The agy policy is unanswered, or its check failed (`user-args --engine gemini` exit 6 with any reason other than `manual`). The pass waits for the user; the run keeps its roster, round, recorded model and effort, and lock, and no other engine takes the pass.

1. Print the refusal's message, which names the next step (answer the agy plan question with review-setup, sync the checkout, or fix the launch settings). Title the pane `⏸ agy setup`, mark the tab `⏸`, and notify with `--sound request`: `<repo>#<n> gemini r<round>: agy setup needed (block in the herder tab)`.
2. Wait in one background loop (herdr.md, Waiting) that every 300 seconds re-reads the placement and reruns `user-args --engine gemini`. Check `next-pass` at the PR head each time; a non-zero exit blocks with its message. On `manual`, follow User pass. On a successful check, follow the current placement. Every other policy refusal keeps the pass waiting, including with user placement. After 4 hours, notify again and wait again.

## Agy input stopped

`agy-input` refused input to this pass's Gemini session (herdr.md, agy panes, When the gate refuses). Send that session nothing more and keep the run.

1. Notify with `--sound request`: `<repo>#<n> gemini r<round>: agy input stopped (<reason>); finish or close the session in pane <pane>`.
2. Wait as User pass step 3 does, calling `user-pass-status` without `--result-file` (no user-handoff blocked file was allocated for this pane session) and with `--before` set to the PR head at which loop step 1 opened this pass. To confirm closure, require both a foreground shell in `herdr pane process-info --pane <id>` and a successful `herdr agent list` with no agy row for that pane. A suspended session can leave the shell in the foreground while retaining its agent row. A pass record that lands continues at loop step 5, with the finished-session check not applying.
3. Once the session is closed with no record, return to loop step 1 for the same pass: placement and the gate decide between a user pass, a fresh checked session with the crash recovery line, and Agy setup wait.

## Engine declined

The session itself says that it will not do this pass on policy grounds. An outage, a quota or usage limit, a crash, a permission prompt, a finding, or a peer's report that an engine declined is not a refusal and keeps its own route. A session that published a result has passed, whatever else it said.

1. Accept the answer. Send that session no further prompt, do not rephrase the brief, and do not start another session for this pass. Save the refusal verbatim to a private file in this PR's scratch.
2. Record it: `python3 -IB $H decline-pass --repo $repo --pr <n> --head $head --base <run base> --engine <engine> --round <round> --run-id <run_id> --refusal-file <file> --result-file <new scratch path>`. It writes the blocked result with its own reason, and refuses when the pass is not due, has a result, or an open finding remains, or when the text names an outage or limit or no refusal. A refusal here is a block. `next-pass` then reports `declined`.
3. Run `python3 -IB $C split-status` as in step 9's Policy restart; only `[no-record]` continues. When `run-state` reports `scope_decision_required`, apply the Scope assessment: a `split` is the user's here, so stop. Then run `python3 -IB $C record-policy-restart --repo $repo --pr <n> --head $head --declined-engine <engine>`, adding `--scope-decision keep` when the checkpoint fired. Before ending the run it checks everything Policy restart does, the recorded refusal at this head, and that the roster leaves an engine independent of the author; it then ends the run as aborted, checks again and records the restart. After an interruption, rerun the same command. Any refusal stops this PR: leave the run as it is and print `RESTART NEEDS YOU` (the spent-budget block for a spent budget) with the declined engine and the helper's reason. Only this herder uses `--declined-engine`, and only for a refusal it read itself.
4. Claim the record as step 9 does for a policy record, but pass `start-run` no `--cycle`, `--chain`, `--order-source` or `--exclude`: the controller inherits the ended run's plan without that engine and names it in the new run. Later restarts on this PR also omit the plan flags. Declare the roster again with `post-roster`, same author, reviewers from the returned `sequence` (omitting the author and adding `--exclude-author` only when `exclude_author` is `true`), its content line adding `declined=<engine>`. Close the declined engine's pane and continue the loop.

One remaining engine runs a single pass and cannot converge alone: the PR ends **Exhausted**, as a draft. The final report names the engine left out, that it declined on policy grounds, and the restart's `budget_used`/`restart_budget`.

## Pre-existing red gate

A pass that returns blocked only because the local gate is red on code the PR does not touch (red at the base too, or caused by the host and not the diff) is the one case where the herder writes code. It is never a review pass.

1. If the repository config's `gate_fix` is not enabled, it is a block: notify with the failing check and its state on the base branch.
2. Reproduce the failure in the PR worktree and find the root cause.
3. Fix it in a **separate** PR: `git worktree add <worktree_root>/<name>-<topic> -b fix/<topic> origin/<PR base>`, bootstrap, fix, prove the failing check passes and that the new or changed test fails against the old code, format and lint, commit (conventional, closing keyword in the message), push, `gh pr create --draft --base <PR base>`. Never put the fix on the PR under review.
4. **Eligibility (fail closed).** Every condition must hold, or it is a block: open nothing, notify with the cause and the proposed fix, and stop that PR.
   - `python3 -IB $C gate-fix-paths --base <fix base> --head <fix head>` reports `eligible: true`. The repository's globs are the only source of what a gate fix may touch.
   - `node "$classifier" classify-changeset` over the fix range reports `smallChange: true`.
   - Nothing the ActiveLoom sync delivers; fix that upstream instead.
   - The script's contract is unchanged: exit codes, refusals, assertions and outputs stay the same, and the PR body says so.
   - The gate is not weakened: never skip, delete, loosen or `.todo` a failing test, add an environment guard that skips it, or widen a timeout to get green.
   - Any change to tooling comes with a test that fails against the old code.
5. Mark the fix PR ready and notify with `--sound request`: `<repo>#<fix> gate fix (test/tooling only) for the red gate on #<n> — merge to resume`. Merging stays the user's.
6. Wait for `gh pr view <fix> --json state` to read `MERGED` (herdr.md, Waiting). Then merge `origin/<PR base>` into the PR branch in its worktree with a merge commit (never rebase or force-push), run each `gate_fix.extra_checks` command and the failing check, push, re-post the roster at the new head (`post-roster` derives `--supersedes` and keeps the exclusion mode), and re-run the blocked pass from step 1 of the loop. Its brief carries one extra line naming the earlier blocked result and the fix PR, and telling it to read the ledger first.

At most one gate fix per PR per run. A second red gate of this kind is a block.

## End states

**Converged** (`next-pass` says `converged`):

1. `node $L verify-coverage --repo $repo --pr <n> --head $head` must pass.
2. `python3 -IB $H finish-run --repo $repo --pr <n> --head $head --outcome converged` must exit 0. A failure at either step is a block; the PR stays draft.
3. The pinned workflow requires mixed-range dependency analysis when its Human glance section defines the mixed range (a non-empty `dependencyPaths` with `dependencyUpdate` false). If it defines no mixed range, proceed to step 4; when unsure, treat the gate as required. When it requires the gate, run `node "$classifier" classify-changeset --base <merge-base sha> --head $head`. A failed classification or a missing or malformed `dependencyPaths` array leaves the PR draft. For a non-empty array, run `/dep-analysis <n>` at `$head`. Apply the pinned workflow's Dependency updates evidence rule to select the authenticated GitHub actor's latest analysis comment. Require its `dependency-analysis:v1` comment at `head=$head` to record `verdict=clear`. Any failure, including missing or malformed evidence or another verdict (`gaps`, `broken`, `blocked`), leaves the PR draft, notifies with the reason or verdict, and stops before `gh pr ready`.
4. CI at the exact head: `gh run list --commit $head --json name,status,conclusion,databaseId,workflowName`. Wait until every run has completed; an absent run is not a passing one.
   - **All green:** when step 3 ran `/dep-analysis`, re-fetch the latest analysis and re-apply the workflow's evidence rule (including null `lastEditedAt`); invalid evidence leaves the PR draft. When the pinned workflow defines a durable dependency review override, re-evaluate it and require the corresponding chain coverage. Then re-read `headRefOid` immediately before readiness and require it to equal `$head`. If it moved, leave the PR draft, notify that the new head needs review and dependency analysis, and stop. Otherwise pass herdr.md's [Invariant gate](../../references/herdr.md#invariant-gate) with `--ship` at `$head`, because review fixes moved the head since step 9's check; a block leaves the PR draft, notifies with `--sound request` and its blockers, and stops. Then run `gh pr ready <n>`, then re-read the head; on a mismatch, restore draft status and notify instead of reporting success. Notify with `--sound request` only for the unchanged head: `<repo>#<n> converged, CI green — ready for final review and merge`.
   - **Any red:** leave the PR draft. Find the failing job (`gh run view <id> --json jobs`) and that workflow's latest result on the base branch (`gh run list --branch <base> --workflow <workflow> -L 1`). Notify with both. Do not fix it.

**Exhausted** (`next-pass` says `exhausted` or `plan-complete`): `python3 -IB $H finish-run --repo $repo --pr <n> --head $head --outcome exhausted`. Leave the PR draft and notify (naming any uncovered declined lenses; exhausted runs with uncovered lenses refuse automatic/policy restart even after head movement and require explicit user approval).

**Silent PR**, after `finish-run` in either end state above: follow the protocol's [end-of-loop summary](../../references/local-review-ledger.md#silent-mode). Show the summary, ask the user whether to post it, and post only on yes. This is the one question the herder asks, so notify with `--sound request` while it waits. Notifications stay local and are unaffected.

**Block**: leave the run open and the PR draft, then follow herdr.md, Blocks. Continue any other independent rows.

For companion PRs, start the next PR's chain only after the previous one reaches an end state.

## Notifications

Routine and needs-the-user notifications as herdr.md describes. Also send a `PushNotification` (one line under 200 characters, leading with the action needed) when the user's herd config has `push_notifications` on.

## Metrics

Each pass emits its ordinary per-pass record; marking live passes waits on loomantix/activeloom#420.

## Final report

Per PR, under 200 words: end state, PR state (ready or draft), run ID, the author and its `author_source` (for `inferred`, its basis and that independence is unverified), any policy restart (record ID, policy digest, budget used, reason) or recorded split plan, any declined lenses (engine, model, and which engine covered each at the final head — or that it remained uncovered), then an ordered list of engine, round, head and classification. For a verified zero-file comparison, report no AI content review needed, the verified head and base, and that normal shipping gates remain; no run or glance was started. For auto-glance, report its outcome, reviewer, exact head and CI result instead of a run ID or rounds; no chain was started. For a dependency update, report the analysis verdict and head, and end with the `DEP-FIX-PR` line when the analysis printed one. Also list relaunches, blocks, gate fixes and the CI result.

## GitLab merge requests

This repository is on GitLab. Run this skill (preflight, loop, gates and readiness above) with these mappings. Where a step above names a `gh` command, use the GitLab command here; where no mapping exists, the step blocks rather than improvising one.

- A pull request (PR) is a merge request (MR), written `<path>!<iid>`; issues stay `#N`. `$repo` is the full project path. This skill's herd state takes a top-level `group/project` path only: a subgroup project blocks at `paths`, and nothing runs. Pass the MR IID as `<n>`.
- The ledger and run controller find the forge from `forge:` and `forge_host:` in `.activeloom-config.yml` and reach GitLab through `glab api`. Confirm `glab auth status` (with `--hostname` for a custom `forge_host`) before the first pass. Never write a ledger record, run marker or handoff note through the GitLab API or web UI.
- **Preflight step 3:** set `repo` to the project path, then read `node $L mr-view --repo $repo --pr <n>` in place of `gh pr view`, here and wherever the skill reads `headRefOid` (the loop's first step and both readiness re-reads): use `mr-view`'s `head`. It reports `state` (`OPEN`, `CLOSED`, `MERGED`, `LOCKED`), `draft`, `head`, `headRef`, `baseRef`, `author`, `labels` and `crossProject`. The MR must be `OPEN`; full SHAs only.
- **Labels and history:** `review: human-glance` and `review: full` are plain GitLab labels. Wherever this skill reads the complete label-event history, read `node $L mr-label-history --repo $repo --pr <n>`. `everApplied` lists every label the MR carries now or ever carried. The command fails when the history cannot be proven complete, and a failed read blocks that path exactly as incomplete history does above.
- **Changed paths for a split plan:** read `node $L mr-scope-inputs --repo $repo --pr <n>` and take each file's `path`, plus `previousPath` when present.
- **Carried findings:** read the original MR with `node $L read-ledger --repo $repo --pr <original>` in place of the GraphQL `reviewThreads` read. Its `threads` carry no path or URL. Take each unresolved thread's path from the `review_comments` row whose `id` equals the thread's `comments.nodes[0].databaseId`. A thread with no such row has no path. Record the thread's URL as `https://` followed by `<host>/$repo/-/merge_requests/<original>#note_<that id>`, where `<host>` is the `host` that `node $L forge` reports.
- **Commit signatures:** GitLab applies its signed-commit push rule when a commit is pushed, so the run controller does not verify the MR's commit history again.
- **Readiness:** never use the web UI or edit the title by hand. Mark ready with `node $L mr-set-draft --repo $repo --pr <n> --head $head --state ready` in place of `gh pr ready`. It rewrites the `Draft:` title prefix, reads the flip back at the same head, and puts the MR back to draft before failing when the head moved. To restore draft status, use `--state draft`. On failure stop and read `mr-view`. Report the actual head and draft status, or report that restoration is unconfirmed if the read fails. If the MR is still open and ready after a failed ready flip, restore draft with its current head and report the result.
- **CI at the exact head:** read `node $L pipeline-gate --repo $repo --pr <n> --head $head` in place of `gh run list --commit`. Pass no `--job`: as in the base gate, the whole head pipeline decides. Act on `verdict`. Only `green` passes. Treat `pending` and `stale` (the head pipeline ran on another commit) as not yet complete and wait as herdr.md's Waiting describes, never polling faster than once a minute. `none` means no pipeline ran at the head, which is not a passing result. On `red`, name the failing jobs from `pipeline.jobs` and the base branch's latest pipeline (`glab api --hostname <host> "projects/<url-encoded path>/pipelines?ref=<url-encoded base>&per_page=1"`, where `<host>` is `node $L forge`'s `host`), and leave the MR draft.
- **Pre-existing red gate:** open the fix as `glab mr create --draft --target-branch <PR base>` from the fix worktree. Wait for `node $L mr-view --repo $repo --pr <fix>` to report `MERGED`. Read the gate after the merge-back with `pipeline-gate` as above.
- **Not on GitLab yet:** a Deep tier, `auto-glance` (treat `glance.auto` as false) and `dep-analysis` have no GitLab path. When a route above needs one of them, notify the block and stop that MR. If readiness needs dependency-analysis evidence, the MR stays draft. Silent mode is refused on GitLab: report an explicit `--silent` as a block.
- Notifications name the MR as `<path>!<iid>`.
