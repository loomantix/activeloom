---
name: auto-glance
description: Automated glance — one non-author model reads a pull request that the review workflow sent to human glance (docs/config only, or a small change), posts a structured result at the exact head, and marks the PR ready when the read is clean and CI is green. Opt-in per repository. Use when the user asks to run auto-glance on a PR, or when hreview dispatches an opted-in PR at the human-glance gate.
argument-hint: '<pr> [--author claude|codex|gemini]'
---

# /auto-glance — one peer read in place of a human glance

Usage: `/auto-glance <pr> [--author claude|codex|gemini]`

The review workflow's human-glance gate stops a PR that is docs/config only (`skip`) or under the small-change limit (`smallChange`) and asks a person to read the whole diff and merge. When the repository opts in, this skill puts one non-author model in that seat. It runs no review chain, writes no ledger run, roster, tier marker or attestation, and never edits the PR. Design: loomantix/activeloom#422.

This session is the **glancer**. It drives one reviewer pane; it never reads the diff as the reviewer itself. Mechanics: [`herdr.md`](../../references/herdr.md).

## Hard stops

- never merge, and never mark a PR ready except as [Decide](#steps) says;
- never push to the PR branch, and never let the reviewer push;
- never drop or downgrade a reviewer finding.

## Paths

Run from the repository's primary checkout.

- `L` = `.claude/skills/critique/scripts/review-ledger.js`
- `P` = `.claude/skills/review-setup/scripts/review-profile.py`
- `C` = `.claude/skills/hreview/scripts/herd-config.py`
- State and scratch: `python3 -I $C paths --repo <repo> --skill auto-glance --key pr-<n>`.

## Steps

1. **Preflight.** `test "${HERDR_ENV:-}" = 1`, or stop. `python3 -I $C repo`: if `glance.auto` is not `true`, say the repository has not opted in, hand back to a human glance, and stop. Read the PR: `gh pr view <n> --json state,isDraft,baseRefName,headRefName,headRefOid`. It must be open. Use full SHAs. `git fetch origin <base> <headRefName>`.
2. **Confirm it is a glance.** `node $L classify-changeset --base $(git merge-base origin/<base> <head>) --head <head>`. On `dependencyUpdate`, the PR gets a dependency analysis, not a glance: say so, hand back (`/dep-analysis <n>`), and stop. Continue only if `skip` or `smallChange` is true; otherwise the PR needs the chain: say so and hand back (`/hreview <n>`). If `.review/addendum.local.md` has a `## Review tier extensions` section and the diff touches a surface it lists as always-Deep, the PR is not a glance at any size: name the surface and hand back for a Deep chain. If the PR's comments already carry a `local-review-run:v1` marker, a chain owns it: stop. Read them with `node $L read-ledger --repo <repo> --pr <n>`, which also covers a silent PR.
3. **Pick the reviewer.** Author: `python3 -I $C resolve-author --repo <repo>`, adding `--author <engine>` when given (it wins over the trailers) and one `--trailer-engine <engine>` per distinct engine the PR commits' `Co-Authored-By` trailers name. Read every PR commit; a failed or incomplete read is a block, never "no trailers": alert and stop. With no flag and not exactly one trailer engine, it infers the author only under protected full auto without the `author` stop, from `builds.engines` or else the Lean order; keep its `author`, `author_source`, `independence` and `reviewers`. Exit 8 `[needs-author]`: alert and stop, asking for `--author`. Exit 8 `[no-worker]` or `[no-reviewer]`: hand back to a human glance with its message, and stop. Any other non-zero exit: alert and stop. Reviewer: the first engine in the helper's `reviewers` (the Lean order without the author and, under an inferred author, without any engine the trailers name), leaving out Gemini when it is not eligible for a read-only session (herdr.md, [Choosing engines under the agy policy](../../references/herdr.md#choosing-engines-under-the-agy-policy)); say so with the reason. Model and effort: `python3 -I $P launch-args --engine <reviewer> --repo <repo>`. No eligible non-author engine: hand back to a human glance, naming the reason, and stop.
4. **Start the reviewer** in a new pane below this one, in the PR's worktree (reuse the one on the PR branch; otherwise add one under the user's `worktree_root`), named `pr<n>-glance`, as a **read-only** session (herdr.md, Engines). It reads pull request content that anyone may have written, so it gets no permission-off flags; run the [permissions preflight](../../references/herdr.md#permissions-preflight) for its engine as a read-only one, with its [Claude auto-mode check](../../references/herdr.md#claude-auto-mode) run with `--read-only`. It posts nothing; this session posts its comment. A Gemini reviewer is a checked launch whose every prompt and key goes through `agy-input` (herdr.md, [agy panes](../../references/herdr.md#agy-panes)). When either refuses, the reviewer stays as picked: post nothing, alert with the reason, and leave the PR at the human glance; no other engine takes this glance.
5. **Prompt it**, then drive it to settled as `/hreview` does:

   ```text
   You are the one reviewer standing in for a human glance on <repo> PR #<n>,
   base <base sha>, exact head <head sha>. Read the whole diff
   (git diff <base>...<head>) and every file it touches as needed. Do not edit,
   commit, push, or run another review skill.
   Report every issue you believe is real, each with severity
   (blocking/major/minor/nit), confidence (high/medium/low), file:line, and one
   or two sentences. Do not filter by severity or confidence.
   Do not comment on GitHub. Reply with one PR comment for the orchestrator
   to post, under 400 words, between a line AUTO-GLANCE-BEGIN and a line
   AUTO-GLANCE-END. It starts with
   <!-- auto-glance:v1 engine=<reviewer> model=<model> head=<head sha> -->
   followed by a one-line verdict and the findings list (or "No findings.").
   ```

   Once it settles, copy the text between the two lines from `herdr agent read pr<n>-glance --source recent-unwrapped --lines 400` into a scratch file and check that its first line is that marker. If the first line is not the marker, ask the reviewer once to resend the whole comment as a single fenced block starting with the marker, copy the block's contents into the scratch file, re-check, and treat a second miss as a block. Once the check passes, post it with `gh pr comment <n> --body-file <file>`. When `node $L silent-status --repo <repo> --pr <n>` reports `"silent": true`, append the file to the scratchpad it names instead; this and the result line below are then kept there, and nothing goes to the PR.

6. **Decide.** Read the comment you posted (or its scratchpad copy); its marker must name the exact current head (re-read `headRefOid`; a moved head means start over from step 1).
   - **Clean:** no finding at `blocking` or `major` (minor and nit can stand, listed in the comment). Wait for every CI run at the head to complete (`gh run list --commit <head>`); all `success` or `skipped` and at least one run → `gh pr ready <n>`, then reply on the PR with `<!-- auto-glance-result:v1 head=<head sha> outcome=clean -->`, `Auto-glance clean at <head12> (<reviewer> <model>); ready to ship.` and the author line below.
   - **Not clean:** any `blocking` or `major`, red or absent CI, or a reviewer that could not finish after one relaunch. Post the result line with `outcome=findings` (or `outcome=blocked`) and the author line, leave the PR as it is, and alert.
   - **Author line**, in every result reply below its marker: `author=<author> author_source=<source>`; for `inferred`, add `independence=unverified` and use the helper's `evidence` to explain whether the trailers named no engine or multiple engines.
7. **End the reviewer session**, title its pane `done@<head12>`, and report under 150 words: outcome, reviewer engine and model, author and `author_source` (for `inferred`, that independence is unverified), head, findings by severity, CI.

## Alerts

Notify as herdr.md describes, with `--sound request`. Also send a `PushNotification` (one line under 200 characters, leading with the action needed) when the user's herd config has `push_notifications` on. For findings, the user's options are: fix and re-glance, or ask for the full chain (`/hreview <n>`).
