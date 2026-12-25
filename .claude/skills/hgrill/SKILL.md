---
name: hgrill
description: Automated grill chain on herdr — one tab per issue runs grill or product-grill on each configured engine in turn, preserving owner calls, then reconciles disputed calls and posts the biggest product calls and assumptions to the top of the issue for a human check.
disable-model-invocation: true
argument-hint: '<issue> [<issue> ...] | next <k> [--kind grill|product-grill]'
---

# /hgrill — automated multi-engine grill chain

Usage:

- `/hgrill <n> [<m> ...] [--kind grill|product-grill] [--rechain] [--ignore-reentry]` — chain each named issue. `--rechain` is the explicit request to chain again an issue whose block the owner already accepted (Dispatch step 2); give it `--kind`, because sign-off removed the `needs:` label step 3 reads. Chain again when facts or scope have changed, not to get more votes on a call: in a small sample, replicates repeated earlier positions and added peripheral disputes, and their independence is unproven ([variance study](https://github.com/loomantix/activeloom/blob/main/docs/grill-variance.md)). `--ignore-reentry` chains an issue although its [re-entry rule](#re-entry-rules) still waits on open issues; `next` never takes it.
- `/hgrill next <k> [--kind grill|product-grill]` — chain the top `k` issues of the grill queue.
- `/hgrill run <n> --kind <kind>` — internal: the driver inside one issue's tab. The dispatcher sends it.
- `/hgrill run <n> --kind <kind> --from correction --owner <file>` — internal: the owner's sign-off rejected or amended some calls; `<file>` holds the corrections. Run [Correction pass](#correction-pass) with those corrections as its input, introduced as "The issue owner reviewed the assumptions block and made these corrections; they are decisions, not proposals", then redo [Assumptions](#assumptions) and post with the hold still on. Its engines come from [Owner corrections](#owner-corrections). The pass applies the owner's corrections and works out their consequences; it does not re-argue them.

Two roles:

- **Dispatcher** (the session the user invoked, or `/horch`): picks issues, opens one tab per issue, keeps at most **3** chain tabs running, and starts the next queued issue when a tab finishes.
- **Driver** (the session in each tab's first pane): runs that issue's chain. It answers as the issue owner, never runs a grill itself, and never counts as one of the passes.

Mechanics: [`herdr.md`](../../references/herdr.md). Design: loomantix/activeloom#422.

## Hard stop

Touch only the chained issue and its own children: the children an earlier pass or this chain's handbacks create.

## Standing authorization

Invoking this skill, or an instruction that schedules it under `/horch`, is the user's standing approval for each chained issue to:

- accept recommendations that preserve every owner call in the brief;
- confirm challenged summaries and approve handback previews that preserve those calls, including closes and split children;
- post decision comments and let refinement apply its plan after every pass;
- reopen an issue that a later pass reaches a build outcome on;
- edit the top of the issue body with the assumptions block, and add the hold label.

The driver relays this approval to the engine sessions; that relay is the design. Nothing else is authorized: no other issue, no code, branches, PRs or merges, and no label change beyond adding the hold and removing the configured verify-first label.

## Settings

- `C` = `.claude/skills/hreview/scripts/herd-config.py`; `P` = `.claude/skills/review-setup/scripts/review-profile.py`.
- Engines and order: `grill-assign` ([The driver's chain](#the-drivers-chain)) derives them; the driver never filters or orders engines itself. It reads `grill.engines` and `grill.order` from the integration branch and leaves out each engine `python3 -I $P show` marks unavailable (`unavailable`) and Gemini when the agy policy does not allow an editing session (`policy-ineligible`, its agy reason in `detail`; herdr.md, [Choosing engines under the agy policy](../../references/herdr.md#choosing-engines-under-the-agy-policy)). `grill.order: fixed` (the default) keeps the configured order of the rest; `random` draws one uniform permutation of them per chain (policy `uniform-v1`). Say each exclusion with its reason. Fewer than two left, or an agy check that fails, is a block. A `/grill` the user runs in their own agy session is not a pass of any chain.
- Model and effort per engine: `python3 -I $P launch-args --engine <e> --repo <repo>`; extra arguments from `python3 -I $C user-args --engine <e>`.
- Interviewee: `grill.persona`, or `the issue owner` when it is null.
- Hold label: `grill.hold_label`. Verify-first label: `grill.verify_first_label` (skip that step when null).
- `S` = `.claude/skills/hgrill/scripts/signoff.py`; `R` = `.claude/skills/hgrill/scripts/reentry.py`.

A grill is not a review-chain pass: no ledger, no launcher, interactive sessions on every engine.

## Dispatch

1. `test "${HERDR_ENV:-}" = 1`, or stop. `repo=$(gh repo view --json nameWithOwner -q .nameWithOwner)`. `python3 -I $C repo` failing is a block. Then the permissions preflight and its Claude auto-mode check (herdr.md) for this session's engine and every grill engine.
2. Pick issues.
   - Named: use them as given.
   - `next <k>`: `python3 .claude/skills/backlog-refinement/scripts/candidates.py --grill --json`, highest priority first, filtered by `--kind` if given. Walk that list and take the first `k` issues no skip below removes, or fewer when it runs out.
   - Resolve each candidate's kind (step 3) before its skips. Report every skip as `#<n> skipped: <reason>`.
   - Check sign-off before applying the hold-label skip. Run `python3 -I $S state <n> --repo $repo --hold-label "<hold label>"` for each candidate. A non-zero exit skips the issue with its error.
     - `accepted`: the owner signed it off on `accepted_on`. Skip it whatever `needs:` labels remain, and report `#<n> skipped: signed off on <accepted_on>; chain it again with hgrill <n> --rechain --kind <kind>`. Only a named issue with `--rechain` passes this skip; `next` never does.
     - `waiting`: the owner signed off a decision that waits on other issues. When the issue's kind is one of its `reentry` kinds, this is no skip: the re-entry check below decides. For any other kind, treat it as `accepted`.
     - `half-recorded` or `unrecognised`: the callout and the hold label disagree, the callout is in neither template form, or an accepted block's re-entry rule cannot be read. Skip it, `--rechain` included, and report `#<n> skipped: sign-off needs repair: <repair>`.
     - Skip `held` and any `none` issue with the hold label. They wait on the user.
   - Skip, and say why, any issue that is closed, assigned, or has a held lock (step 4). These skips apply even with `--rechain`.
   - Re-entry check: `python3 -I $R check <n> --repo $repo --kind <kind>`, with `--ignore-reentry` only for a named issue whose invocation carries it. Exit 0 passes; when it prints a `report`, the override was used, so repeat that line. Exit 3 (a listed issue is still open) and exit 4 (the rule or a lookup cannot be read) skip the issue with the printed `report`, `--rechain` included; any other exit skips it with its error.
   - Skip any issue that `python3 .claude/skills/backlog-refinement/scripts/apply-plan.py --preflight-parent <n>` refuses, and report its one remediation line. It refuses a split parent carrying `agent-bail: epic` plus another bail, which no existing-child handback can repair. This runs before the lock, so a refused issue takes no lock and spends no pass.
3. Kind per issue: `--kind` if given; else `needs: product-grill` → `product-grill`, `needs: grill` → `grill`; else `grill`. A `--rechain` issue with no `--kind` and no `needs:` grill label is skipped with `#<n> skipped: give --kind to re-chain a signed-off issue`. The kind is fixed for the whole chain, so every engine stress-tests the same interview.
4. Lock: `python3 -I $C lock --repo $repo --skill hgrill --key issue-<n>`. Exit 3 means the issue is chained or was left mid-chain: skip it and report the lock path. The driver releases the lock when its chain ends cleanly; a block leaves it for the user.
5. Open a `G<n>` tab with the primary checkout as `--cwd` (grills read the repo and write nothing to it), start the driver there as `g<n>-driver` on this session's engine (`claude`, with its profile model and effort; in an agy session, the engine herdr.md's agy driver rule gives, or, when that rule leaves none, release the issue's lock with `python3 -I $C unlock --repo $repo --skill hgrill --key issue-<n>`, open no tab, and report the issue as blocked with the reason), and prompt it `run <n> --kind <kind>` through this skill, addressed the way herdr.md's Engines table gives for that engine. At most 3 chain tabs at once.
6. Watch each tab's **label**, not its driver's state: a driver ends its turn whenever it waits in the background, so `idle` or `done` mid-chain is normal. Poll the tab list until the label is `G<n> ✓` or `G<n> ⚠`, then start the next queued issue. Report a short table at the end: issue, kind, outcome per pass, final state, tab.

## The driver's chain

State: `python3 -I $C paths --repo <repo> --skill hgrill --key issue-<n>`; `state.md` there holds identifiers only (pane IDs, pass outcomes, comment URLs, timestamps).

Before the first pass, pin the chain's engines and order while holding the issue lock. `grill-*` refusals exit 9 with `grill order refused [<reason>]`; each is a block.

- A fresh `run <n>`, replicates included: `python3 -I $C grill-assign --repo <repo> --issue <n> --kind <kind>`. It writes the pin before printing it. `active-chain` means an earlier chain of this issue is unfinished: the user resumes it or discards it (Blocks).
- A resume the user asked for, or a driver restarted for this chain: `python3 -I $C grill-lookup --repo <repo> --issue <n>` and use its `chain` as recorded. A restarted driver that finds `chain: null` assigns as above; a resume that finds none is a block.

Mirror the pin into `state.md` as printed: `chain_id`, `configured`, `excluded` with reasons, `mode`, `policy` and `order`, below any earlier chain's entries, which stay as history. `order` is the chain's pinned pass order: pass `<k>` runs on its `<k>`th engine and `<total>` is its length. Every pass, a resumed chain included, uses it even when the configuration or availability has changed since; each launch still passes the current checks (Each pass step 1). A refused pass pauses the chain; no other engine takes its slot.

Also before the first pass, run `python3 -I $R check <n> --repo <repo> --kind <kind> --ignore-reentry` and read the comment at `prior_decision`, if any. When its prose, not a rule line, says when to chain the issue again, tell the user the condition with that URL in the driver pane, record the URL in `state.md`, and give the condition on the Done banner's `Re-chain condition` line. It is advice only: run the chain. On a non-zero exit, retry once, then say in the pane that the earlier decision could not be read, and run the chain.

**Owner calls.** Before the first pass, list each product call of the issue's assumptions block when its callout records the owner's acceptance ([Sign-off](#sign-off)). From a held block, carry forward only entries marked `your call of <yyyy-mm-dd>` from a prior acceptance or correction. For a call with options, use the applied option. A wait lapses when all its blockers close.

In a `--from correction --owner` run, add each correction in `<file>`. A newer owner correction supersedes the earlier call. Put each active call in every pass's brief under `Owner calls` with its source and date. Record their count in `state.md`. An owner call stays applied for the whole chain: a pass may propose reversing one, and the proposal goes to the owner (Each pass step 3, [Assumptions](#assumptions)).

### Re-entry rules

A decision that needs another issue closed first carries one line directly above its marker, so that Dispatch does not chain the issue again until then:

```markdown
<!-- hgrill-reentry blocked-by: #<a>, #<b> -->
<!-- grill-decision kind: <kind>; outcome: provisional; next: <kind> -->
```

- It holds while any listed issue is open and lapses when all are closed. It lists other issues of this repository, never PRs, and it can express no other condition.
- It is valid only on `provisional` with `next` the same kind. The comment says what input is missing and why each listed issue blocks it.
- The newest decision of the kind governs, so a later one without the line clears it. A later pass, Reconcile and a correction pass each carry the line forward while a listed issue is open, or say in the comment why it goes. Only a decision that is being recorded sets a rule: the driver adds or changes one only in its Reconcile decision.
- It stops new chains only. Every pass of the current chain still runs and stress-tests the blocked call.
- Check each draft decision that carries or removes the line before posting it: `python3 -I $R validate --issue <n> --repo <repo> --kind <kind> --file <draft>`. Exit 0 with the intended `blocked_by` is valid; fix any other result first.

### Layout

Split one row below the driver's pane with one pane per engine, titled by engine. A running pass is `<engine> ▶`, a landed one `<engine> ✓ <outcome>`.

### Each pass (strictly in order)

1. **Start** the engine in its pane, named `g<n>-<engine>`. Before every pass after the first, run the same `apply-plan.py --preflight-parent <n>`; a refusal is a block that names its remediation line, and this pass does not start. A Gemini pass is a checked launch, and every prompt and key to it goes through `agy-input` (herdr.md, [agy panes](../../references/herdr.md#agy-panes)). When the check or the gate refuses, the chain pauses at this pass: report `pass <k> (gemini) blocked: agy <reason>` with the refusal's next step, start no later pass, and follow [Blocks](#blocks), keeping the lock. No other engine takes the pass, and it counts as no pass. Before the first pass, record `git -C <primary checkout> status --porcelain` and `git worktree list` in `state.md` as the debris baseline.
2. **Prompt.** The invocation is the `<kind>` skill for issue `#<n>`, addressed the way the engine expects; the brief below goes with it as herdr.md's Prompting gives (on Claude and agy: brief first as its own prompt, then the bare `/<kind> <n>`; on Codex: one prompt, invocation first). The brief:

   ```text
   Automated grill chain for <repo>#<n>, pass <k> of <total> (<engine>), kind <kind>. An orchestrator answers for the issue owner under their standing approval.
   - Interviewee: <persona>. Do not save an interviewee profile.
   - Earlier passes in this chain: <decision comment URLs, or "none">. Treat them as proposals to stress-test, not settled decisions. A newer decision does not settle the agenda; reopen any call you disagree with, other than an owner call below, and put it in a round.
   - Owner calls: <each owner call, one line each with its source, or "none">. The issue owner made these; they are binding inputs, not proposals. Keep each one. Recommend reversing one only on a fact that is new since the owner's call and is not already a reconcile's strongest case for the option the owner rejected; cite the fact and its source in that round. A reversal never enters this pass's decision: record it in your decision comment as `Owner call kept; reversal proposed: <call> — new fact: <fact> (<source>)`. Record any other disagreement with an owner call as a note there.
   - Before each summary is confirmed, the orchestrator asks for this session's most controversial calls. Your decision comment carries one line: `Controversy challenge: ran <k> time(s), changed <c> call(s)`, placed above any re-entry line and the trailing `grill-decision` marker.
   - Children an earlier pass created: <issue numbers, or "none">. If you change a decision they carry, your handback updates their bodies too, except an epic, open-decision or spec-gap child with a pending `needs: grill` or `needs: product-grill` label: it keeps its label, verdict and body, you do not start its interview, and the parent's decision comment records each change as `Owed to #<child>: <change>`, which tells a reader that body may be out of date until its interview runs.
   - A split moves the parent's exclusion to its children: the parent keeps exactly agent-bail: epic and each child inherits the parent's prior bail unless your decision says otherwise. That satisfies any instruction to preserve the exclusion; never re-add the parent's pre-split bail.
   - Existing children use refinement's explicit existing_children/handback_parent plan (preserving each child's existing ready or excluded verdict, including agent-bail: epic, open-decision and spec-gap; one of those you do not change, and every one of those with that pending label, is carried with a null body and comment; any other child you do not change is left out of existing_children, as is one with a permanent bail and a needs: label, whose change goes under the heading below), not a duplicate split. Keep the original split plan/private child recovery and pass --existing-child-plan. Preview current body hashes and full replacements; confirm this handback even in auto mode. Missing proof, a pending parent interview, assignment or drift blocks this pass without altering its lock or starting another engine.
   - End every message that waits for an answer with exactly one final line:
     HGRILL-WAIT: round <r>   (a question round)
     HGRILL-WAIT: summary     (the summary, awaiting confirmation)
     HGRILL-WAIT: handback    (the handback preview, awaiting approval)
     HGRILL-WAIT: other       (anything else)
   - After the handback is applied, end with one line: HGRILL-DONE: outcome=<outcome> next=<next> comment=<decision comment URL>. If it cannot complete, end with: HGRILL-FAILED: <reason>.
   - If the interview cannot settle until other issues of this repository close, record `outcome: provisional; next: <kind>`, say in the comment what input is missing and why each issue blocks it, and put `<!-- hgrill-reentry blocked-by: #<a>, #<b> -->` (issues only, not #<n> and not PRs) on its own line directly above the grill-decision marker. If the latest <kind> decision by an owner, member or collaborator carries that line, carry it forward while a listed issue is open, or say why it goes. Before posting a decision that carries or removes the line, run `python3 -I <absolute path of R> validate --issue <n> --repo <repo> --kind <kind> --file <draft>` and fix the draft until it exits 0 with the `blocked_by` you intend.
   - Work another issue needs (a constraint, a correction, a follow-up) goes under an `### Owed to other issues` heading in your decision comment, one line each with the issue number. A carried child's change uses its own `Owed to #<child>: <change>` line instead. Do not edit those issues.
   - Touch only #<n>, the children listed above, and children your handback creates. No code, branches, worktrees, or PRs; read the repo where it is. Do not launch another engine.
   ```

3. **Answer** each time the session settles (`herdr agent wait g<n>-<engine> --until idle --until done --until blocked --timeout 600000`). Read the last ~120 lines and act on the final sentinel line:
   - `round` → if all recommendations preserve owner calls, reply `Accept all recommendations as given. Continue to the next round.` A recommendation that would reverse an owner call is never accepted this way. In one reply, list every reversal by question number, using the matching response for each:
     - with no fact new since the owner's call, or only the strongest case a reconcile already recorded for the option the owner rejected → `Keep the owner's call on <call>; record your disagreement as a note in the decision comment.`
     - citing such a new fact with its source → `Keep the owner's call on <call>; record the reversal and its new fact as proposed to the owner in the decision comment.`
     - End that reply with `Accept only the remaining recommendations that preserve all owner calls. Continue to the next round.`
   - `summary` with no challenge open → the **controversy challenge**: `Before I confirm: what are the most controversial calls made in this session? Give a recommendation for each in the same question format, then show the revised summary.` This opens a challenge; count it for the pass.
   - `summary` while a challenge is open → it is the revised summary answering that challenge, after any rounds the challenge raised. If it reverses an owner call, keep the challenge open and reply with the matching `round` response above plus `Revise the summary without that reversal and show it again.` Confirm it without another challenge, which closes the challenge, only when it preserves every owner call: `Confirmed: the understanding is shared. Proceed to the record and handback.` This is the only way a summary is confirmed, so every confirmed summary answers its own challenge, and a challenge ends at the summary that answers it.
   - `handback` → require a confirmed summary for the current decisions and no open challenge. Otherwise request the outstanding revised summary or a fresh summary and follow the summary rules above. Only then reply `Approved as previewed, including any close and any split children.` If the preview reverses an owner call, answer instead `Keep the owner's call on <call>; revise the handback without that reversal and show the preview again.`
   - `other` → answer it if this skill or the grill skill's contract decides it; otherwise it is a block.
   - No sentinel → prompt `End your last message with the HGRILL line the chain asked for.` Twice with no sentinel is a block.
   - Never pick an answer that drops scope the session recommended keeping, or that edits an issue other than #<n> and this chain's children.
4. **Stalls and crashes** per herdr.md. The recovery line: `An earlier session for this pass exited. Read the issue's comments first and do not re-post a decision comment.`
5. **Landed** only when both hold:
   - the session printed `HGRILL-DONE`;
   - `gh issue view <n> --json comments,state,labels` shows a new comment carrying `grill-decision kind: <kind>`, posted after this pass started.

   Block if the driver cannot establish at least one completed challenge, confirmation of the latest summary and no open challenge, or if the landed decision reversed an owner call. A comment edit cannot repair a skipped challenge.

   That comment is complete only when it carries `Controversy challenge: ran <k> time(s), changed <c> call(s)` above any re-entry line and the trailing `grill-decision` marker, still ends with `grill-decision kind: <kind>`, with `<k>` the number of challenges the driver sent this pass and `<c>` the number of distinct calls changed by those challenges (zero allowed). Otherwise prompt the session `Your decision comment needs the line "Controversy challenge: ran <k> time(s), changed <c> call(s)", where <k> is <sent>, placed above any re-entry line and the trailing grill-decision marker. Edit that comment; do not post a new decision.` and read it again; still incomplete is a block.

   Record the outcome, next, comment URL, challenge count and changed count, issue state and labels in `state.md`. `HGRILL-FAILED`, or a done line with no matching comment, is a block.

   Then read the decision back while its session is open: `python3 -I $R check <n> --repo <repo> --kind <kind> --ignore-reentry`. On exit 4, retry a failed lookup; for an unreadable rule, prompt the session with the `report` and ask for a new decision comment that passes `validate`. Still exit 4 after that is a block. If `prior_decision` is not this comment, hgrill will not read a rule in it: say so in the final report. For a replacement decision, repeat the owner-call preservation and challenge evidence checks on that comment and update its outcome, next, URL and counts in `state.md` before advancing.

6. **Reopen** only to overturn a don't-build: if an earlier pass in this chain closed the issue as `not planned` (outcome `dont-build`) and this pass reaches a build outcome, `gh issue reopen <n>` and say in one comment that pass <k> (<engine>) reached `<outcome>`, linking its decision. A close the handback made for any other reason stands.
7. **Debris.** Compare `git status --porcelain` and `git worktree list` with the baseline. Remove new `__pycache__` directories. Anything else new is not yours to delete: note it in `state.md` and the final report.
8. End the session, retitle the pane, notify `<engine>: <outcome>`, and start the next pass.

A closed issue does not end the chain: later passes still grill it and may overturn a don't-build.

### Reconcile

After the last pass, the driver does this itself. Accepting all recommendations on open calls means the last pass wins every disagreement by position, not merit; this step re-decides those.

1. Read, fresh: the issue body, labels and state, every pass's decision comment, and what each handback changed (labels, body rewrites, closes, children).
2. List the **disputes**: every call where a later pass reversed, widened or narrowed an earlier one. Agreed calls are not reopened. An owner call is not a dispute and stays applied: each reversal a pass proposed for one goes to Assumptions as a ⚠ product call, and a disagreement noted without a new fact goes nowhere. For each dispute, record its **positions** now, one per original pass in pinned order ([agreement pattern](#agreement-pattern)); this step's result does not change them.
3. Sort each into technical or product (the product-call test in Assumptions step 2).
4. **Technical dispute** — re-decide it on its merits. If it turns on a checkable fact, check it first under Assumptions step 3's rules. Which engine took a position, and whether it came first or last, count for nothing; when the reasons are equal, prefer the position that keeps more safety margin and is easier to reverse. Record `kept <position>` or `changed to <position>`, with a one-line reason.
5. **Product dispute** — do not decide it. Record the options, the one currently applied, and your recommendation with its reason, judged as if none were applied. Give the strongest case for the option you do not recommend in one line. The owner chooses at sign-off.
6. Collect every `Owed to other issues` line and every `Owed to #<child>:` line from the decisions and from step 4, deduplicated.
7. If no dispute exists, skip to Assumptions. Otherwise post one decision comment, `## Reconcile — disputed calls (<yyyy-mm-dd>)`, listing each dispute, its positions in pass order and its result, with an `Owed to #<child>: <change>` line for each change a child with a pending interview carries, ending with the marker (same kind; outcome and next as the last pass's unless a changed call changes them). Carry the last pass's [re-entry line](#re-entry-rules) forward above it; whether the issue is blocked, and on what, is a technical call you may re-decide in step 4. Read the posted comment back as in Each pass step 5, and fix it yourself with a new decision comment. If any technical call changed, run refinement's handback with it (`assess <n> --decision <comment file>`, then apply), confirming under the standing authorization. A product dispute changes nothing on GitHub until the owner picks.

### Assumptions

After reconcile, the driver does this itself.

1. Read, fresh: the issue body, labels and state, every decision comment, and what each handback changed.
2. Answer two questions separately, drafting every candidate, most consequential first:
   - **What were the biggest product calls made in these passes?** A product call decides what users get or don't get: who it is for, what is in or out of scope, what a user can do where, what they see, what is deferred. It is the owner's call however a pass framed it, including product calls made inside a technical `grill`. No lookup settles one; it goes to the human.
   - **What were the biggest assumptions made in these passes?** Beliefs about facts the decisions rest on: how the code, a vendor, a policy or the world behaves.

   A call can be both. List it once, as a product call, and name the belief in its evidence line.

3. **Check the easy assumptions before posting.** For each candidate, ask whether a read-only lookup settles it now: the repo's code, config or docs; git history; issue and PR threads; a vendor's public documentation; or a read-only query the repository's agent guide documents. Spend a few tool calls on each, not a research project. Never call a paid or mutating API, write to any environment, or put customer data in scratch.
   - **Confirmed** → move it to the checked list with its source.
   - **Refuted** → a decision rests on a false premise. Note the false belief, the fact with its source, and the decision it affects, and go to [Correction pass](#correction-pass) before posting.
   - **Not checkable now** → it stays an assumption.

   When the governing decision carries a re-entry line, list it as a product call: the issue stays blocked until those issues close, and accepting the block keeps its `needs:` label so the next `hgrill next` run can pick it up once they close.

   Every active owner call is a mandatory product entry, even without a reversal. Keep its original `your call of <yyyy-mm-dd>` attribution after the title, using the acceptance or correction date on first carry-forward. Reserve that wording for owner decisions.

   Include every proposed owner reversal, including technical calls and proposals from correction passes. Group proposals by owner call under one `New fact:` label (semicolon-separated) and retain each new fact and source. Reserve places for all owner calls and any required re-entry call before filling the limit of 5 product calls and 7 assumptions. Mark an entry ⚠ only when it was a dispute or a proposed reversal of an owner call.
   Keep the whole block under 500 words. Exceed the product-call and word limits only as needed to show all mandatory entries.

   Consequence selects the entries; every entry keeps its full text. Within each section, order them by [agreement pattern](#agreement-pattern): ⚠ `split`, ⚠ `alone`, ⚠ `returned`, ⚠ `converged`, `added`, then entries with no pattern, most consequential first within each.
   - Product call: the call in one sentence, from the user's side; which passes made it; its **evidence** (a source, or `none — the passes' judgment`); and what users get instead if the owner reverses it. A ⚠ product call lists its options, marks the one applied, and gives the reconcile recommendation. A proposed reversal of an owner call marks the owner's call as applied, names the passes that proposed the reversal, and gives the new fact with its source in place of a recommendation.
   - Assumption: one sentence, which passes made or relied on it, and what changes if it is wrong. A ⚠ technical call names the reconcile result and its reason.

   #### Agreement pattern

   Label each product call and assumption by how the chain's original passes stated it. Only original passes vote: Reconcile, correction passes and owner calls do not.
   - **Positions**: one per original pass in pinned order, a short lowercase label per distinct position and `-` where that pass was silent on the call. You judge which positions are the same; a substantive merge is a new label. For a dispute, use the positions Reconcile recorded.
   - `python3 -I $S pattern --positions <p1>,<p2>,…` prints `{"pattern", "disputed"}`. Put a non-null pattern in a tag directly after the bold title: `**<title>** [hgrill: <pattern>]`. `added` goes on an entry without ⚠; `split`, `alone`, `returned` and `converged` go on a ⚠ entry. An owner call, a proposed reversal of one, refuted and checked entries take no pattern.
   - A pattern is fixed once the original passes have spoken; a redo of this block keeps it. A call a correction pass changed keeps its pattern and adds that pass: `[hgrill: <pattern>; corrected=<k>]`, several as `corrected=4,5`. A call a correction pass introduced carries `[hgrill: corrected=<k>]` only.
   - A pattern says what happened, not that a call is right or uncertain. `signoff.py` refuses a malformed, repeated or misplaced tag.

4. Prepend it to the body, re-reading the body right before the edit. Replace an existing block between the markers; never stack a second one. Leave out empty sections:

   ```markdown
   <!-- hgrill-assumptions:start -->

   > [!IMPORTANT]
   > **Automated grill — needs a human check.** For decisions left open by the owner, <engines with model and effort, in pinned order> grilled this issue on <yyyy-mm-dd> and accepted every recommendation. Check the product calls first: your prior calls stay applied unless you change them. Once you have checked this block, tell any session you accept it, which records the sign-off (hgrill, Sign-off); removing `<hold label>` by hand leaves it half recorded.

   **Refuted and not resolved — a decision still rests on this:**

   - ❌ **<what the passes assumed>** is false: <fact> (<source>). Affects: <decision>.

   **Product calls — yours to confirm:**

   1. ⚠ **<the question, as the user experiences it>** [hgrill: <pattern>] — the passes disagreed. Options: (a) <option> — <passes>; (b) <option> — <passes>. Applied now: (<x>). Recommended: (<y>), because <reason>. Evidence: <source, or none — the passes' judgment>.
   2. **<call, as the user experiences it>** [hgrill: added] — <passes>. Evidence: <source, or none — the passes' judgment>. If reversed: <what users get instead>.
   3. ⚠ **<owner call, as the user experiences it>** — your call of <yyyy-mm-dd>; <passes> propose reversing it. Options: (a) <your call>; (b) <reversal>. Applied now: (a). New fact: <fact> (<source>).

   **Assumptions:**

   1. ⚠ **<assumption behind a disputed technical call>** [hgrill: <pattern>; corrected=<k>] — <passes>. Reconciled: <kept / changed to> <position>, because <reason>. If wrong: <consequence>.
   2. **<assumption>** — <passes>. If wrong: <consequence>.

   **Checked, no longer assumptions:**

   - ✅ <fact> (<source>).

   **Owed to other issues — not yet done there:**

   - #<m>: <what it needs, one line>.

   Passes: [<engine>](url) · … · [Reconcile](url) · [Correction](url) | Order: <fixed | random (uniform-v1)>; excluded: <engine> (<reason>), …

   <!-- hgrill-assumptions:end -->
   ```

   The engine links are the original passes in pinned order; Reconcile and Correction links follow them and are not passes of the sample. The suffix gives the pin's `mode` with its `policy` and, when `excluded` is not empty, each exclusion with its `reason`. A redo of this block keeps the original pass links as they stand, and a legacy chain's line keeps the suffix it had.

   `gh issue edit <n> --body-file <scratch file>`.

5. Add the hold label, whatever state the chain ended in, closed issues included: `gh issue edit <n> --add-label "<hold label>"`. Create it first if missing (`gh label create "<hold label>" --description "Automated grill done; a human must check the assumptions block"`). Keep `dev: agent` if the last handback set it: sign-off removes only the hold and the `needs:` grill labels, and keeps a `needs:` label whose kind has a re-entry rule.
6. If `grill.verify_first_label` is set and the issue carries it, remove it: the passes are the verification it asked for. This is the one label removal the chain makes.

### Correction pass

A refuted premise means a decision was made on a false fact. Fix it here; never hand it to the owner as a finding.

1. Run one more pass on the first engine of the pinned `order`, same kind, invocation and brief (`pass <k> of <k>`, where `<k>` is one more than the chain's last pass so far, earlier correction passes included, so numbers run on across owner reviews), with this appended to the brief:

   ```text
   This is a correction pass. A read-only check after the last pass refuted these premises:
   - <false belief> — fact: <fact> (<source>). Affects: <decision, with its comment URL>.
   Re-decide every decision that rests on them, and anything that follows from those. Keep every other decision as it stands; do not reopen agreed calls. Your decision comment supersedes only the decisions you change, and names them.
   If your handback plan excludes the issue, add_labels names its exclusion label: the current one unless this pass changes it, never <hold label>. After a split that label is agent-bail: epic; the parent's pre-split bail lives on its children and is not put back. Leave <hold label> out of add_labels and remove_labels; the applier keeps it whenever it is on the issue.
   ```

   Answer it as any other pass.

2. Re-run Assumptions from step 1. A corrected premise goes to the checked list as `✅ <fact> (<source>; corrected in pass <k>)`. A refuted premise that affects only an active owner call is resolved for the chain by surfacing the proposed reversal with that refuted fact in Assumptions, rather than running another correction pass or blocking.
3. If a new check refutes something again, run a second correction pass the same way on the second engine of the pinned `order`. After that, any premise still refuted is a block: post the block with the `Refuted and not resolved` section, add the hold label, and follow [Blocks](#blocks).

### Owner corrections

A `--from correction --owner` run uses the order of the chain the owner signed off and never assigns or draws.

1. Take the issue lock (Dispatch step 4; exit 3 is a block) and leave the hold label on.
2. `python3 -I $C grill-lookup --repo <repo> --issue <n> --completed --pass-url <url> …`, one `--pass-url` per engine link of the assumptions block's `Passes:` line, in its order (not Reconcile or Correction). It takes the latest chain this host completed and checks those links against the ones `grill-complete` recorded.
3. Use its `chain.order` for [Correction pass](#correction-pass). `legacy: true` marks a chain from before pins, read from `state.md`: use its order and claim nothing about mode or exclusions. Any refusal (`no-chain`, `active-chain`, `url-mismatch`, `ambiguous`, `corrupt`) is a block that names it; the order never comes from the configuration or the issue text.
4. After posting, release the lock. This run has no active pin, so it skips `grill-complete`.

### Done

While holding the issue lock, record the chain's pass links once with `python3 -I $C grill-complete --repo <repo> --issue <n> --pass-url <url> …`. Supply one decision-comment URL per pass from `state.md` in pinned order, excluding Reconcile and Correction. A refusal is a block. Owner corrections skip this step and follow [Owner corrections](#owner-corrections).

After completion succeeds, release the lock, rename the tab `G<n> ✓`, notify `grill chain done; assumptions need your check`, and leave the tab open. Print this verbatim in the driver pane, without the `Re-chain condition` line when there is none, then stop:

```text
════════════════════════════════════════════════════════════
 GRILL CHAIN DONE: <repo>#<n> <title> (<kind>)
 <engine>: <outcome> · <engine>: <outcome> · … · issue <open|closed>
 Reconcile: <k> technical re-decided (<c> changed), <p> product calls left to you.
 Correction: <none | pass <k> fixed <r> refuted premise(s) | blocked>.
 Re-chain condition: <condition in an earlier decision's prose> (<url>).
 Product calls and assumptions posted to the top of the issue; held with <hold label>.
 THIS TAB IS INFORMATION ONLY. Do not type here; nothing is running.
════════════════════════════════════════════════════════════
```

## Sign-off

When the user says they have checked an issue and accept it, any session may record it in one step: `python3 -I $S record <n> --repo <repo> --hold-label "<hold label>"`. It replaces the block's `> [!IMPORTANT]` callout with `> [!NOTE]` and `**Automated grill — checked and accepted by the issue owner on <yyyy-mm-dd>.**` followed by the same sentence about the passes, keeps the lists, removes the hold label and `needs: grill` / `needs: product-grill`, then re-reads the issue. It keeps the `needs:` label of a kind whose governing decision carries a [re-entry rule](#re-entry-rules) and reports `waiting`: tell the user which issues it waits for, and that `hgrill next` picks it up again once they close. Exit 0 means callout, hold and `needs:` labels agree. On failure, check that the block still matches what the owner accepted before retrying `record`. If it changed or the retry fails, report the issue as needing repair. Do not make these edits by hand, except a `gh issue edit --add-label` command the error itself gives: run it before retrying. If the user rejects some calls, leave the hold and the callout and start a correction run with `--owner`.

## Blocks

A block stops this chain only; other tabs keep going. Leave GitHub as it stands and the lock in place, rename the tab `G<n> ⚠`, and follow herdr.md, Blocks. Also send a `PushNotification` (one line under 200 characters, leading with the action needed) when the user's herd config has `push_notifications` on. Resuming is the user's call: they name the pass to rerun, and the driver starts there with the earlier passes' comment URLs and the pin from `grill-lookup`. To discard an unfinished chain instead, the user holds the issue lock and runs `python3 -I $C grill-complete --repo <repo> --issue <n> --abandoned`, then releases the lock.
