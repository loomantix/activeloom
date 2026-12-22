---
name: review-setup
description: Set up or change the per-user review profile — reviewer and worker model/effort pairs plus local review engine order. Use when a launcher, the runner, or an entry skill's preflight reports that the review profile is missing or incomplete, or when the user asks to change a reviewer or worker setting, mark an engine unavailable, or change the order engines review a pull request in.
<<FM_EXTRAS>>
---

# <<INVOKE>>review-setup — per-user review profile

The profile is a file outside every repository. Review launchers and the review-chain runner refuse to start without the reviewer settings and order they need. The profile also exposes a separate worker role to callers that explicitly resolve it.

Run the helper beside this file: `python3 -I <this skill's directory>/scripts/review-profile.py <command>`. It is the only writer of the profile — never edit the JSON directly. Report a helper error to the user verbatim; do not retry with a guessed value.

Model identifiers come only from the user or from the engine CLI's own model listing; never supply one from memory.

## Inline setup

An entry skill's review profile preflight sends the user here when `check` exits 3. Run this in the same conversation, then return to that skill and continue the user's original request without asking them to invoke it again.

1. Run `check`. If it reports `"configured": false`, follow [First run](#first-run) instead; it ends in the same state.
2. Run `show`, `detect`, and `defaults`. For each key in step 1's `missing`, show the value you propose: its entry in step 1's `suggested` (a worker setting pre-filled from that engine's reviewer setting), otherwise the value from `defaults`. Ask only about the keys in `missing`; every stored value stays as confirmed.
3. Ask the user to accept the proposals or name changes. For an engine whose CLI `detect` reports not installed, suggest declaring it unavailable. Accept "I don't have this plan" or "I don't use this engine" as that declaration: `ENGINE.availability=unavailable`, which also removes that engine's missing keys. An order may not name an unavailable engine, so use `show`'s stored orders to propose every required removal and write the order and availability changes in the same command once the user agrees. If the user mentions hosted review (`reviewit`), record `reviewit.availability=available` or `reviewit.availability=unavailable` accordingly.
4. Write the answers with one `set` command holding only the missing keys and any availability or order change the user agreed to (for example `set claude.worker.model=opus claude.worker.effort=medium gemini.availability=unavailable order.deep=claude,codex`).
5. Run `show` and present the stored values.

Inline setup is complete when `check` exits 0 and the user has seen the stored values.

## First run

When this skill is invoked as part of installation or repository onboarding, include [Repository auto-glance](#repository-auto-glance) even if the personal profile is already configured.

1. Run `show`. If it reports `"configured": true`, go to [Inline setup](#inline-setup) when it lists `missing` keys, otherwise to [Changing a setting](#changing-a-setting).
2. Run `detect` and `defaults`. Present one table — engine, CLI installed, recommended reviewer model and effort, recommended worker model and effort, note — then the recommended order for `lean` and `deep`. Say that each tier runs its order as listed (`fixed`) unless the user opts into `random` for that tier ([Order mode](#order-mode)).
3. Explain `inherit` where it appears: the engine CLI's own configured default model applies, so the model changes whenever that configuration does.
4. Ask the user to accept the recommendations or name changes, including declaring an engine unavailable (step 3 of [Inline setup](#inline-setup)). Also ask whether hosted review (`reviewit` — Gemini Flash + Copilot) is an option they want to have available when reviewing PRs. If the user does not want hosted review or uses only local review, record `reviewit.availability=unavailable`. If the user has both local and hosted review available, note that if a review request is ever in doubt (e.g. "review this PR" or "run review"), the agent must ask the user to specify which type to use rather than guessing or picking remote review. A worker setting the user leaves alone follows the reviewer setting they choose for that engine.
5. Write the profile: `init --accept-defaults`, followed on the same line by one assignment per change (for example `init --accept-defaults claude.effort=high gemini.availability=unavailable reviewit.availability=unavailable`, or `order_mode.deep=random` if the user opted in). The helper fits the proposal to those choices: unassigned worker values follow the engine's reviewer values, and unavailable engines leave the proposed orders.
6. Run `show` and present the stored values.

7. Follow [Repository auto-glance](#repository-auto-glance). This is a separate repository decision, not a key in the personal profile.
8. Follow [Herd sessions in auto mode](#herd-sessions-in-auto-mode).

Setup is complete when `show` reports `"configured": true` with an empty `missing` list, the user has seen the stored values, the auto-glance choice is recorded or explicitly deferred, and the auto-mode section was skipped, stopped at its first step, reported `ready`, or was deferred by the user.

## Repository auto-glance

Run this step during first-time setup, when `onboard` delegates here, or when the user asks to configure auto-glance. Routine profile repairs and model changes need not repeat it.

1. Establish the target repository. For personal-only setup outside a repository, explain the choice below and ask which repository to configure, or let the user defer it. `glance.auto` belongs only in the consumer-owned `.activeloom-herd.json`, never in the personal review profile or per-user `herd.json`.
2. Read any existing `.activeloom-herd.json` and validate it with `python3 -I <<SKILLS_ROOT>>/hreview/scripts/herd-config.py validate .activeloom-herd.json`. For personal installations, locate `hreview/scripts/herd-config.py` beside the installed skills instead. If the helper or `auto-glance` skill is missing, report the required installation and defer the write. Preserve an explicit existing `glance.auto` choice unless the user asks to change it; an absent key still needs the question even though its runtime default is `false`. Invalid configuration needs repair before proceeding, not replacement.
3. Explain: eligible changes classified `skip` (docs/config only) or `smallChange` get one local non-author reviewer through `<<INVOKE>>auto-glance` instead of waiting for a human glance. It requires herdr and an available non-author engine in the Lean review order. A clean read with green CI can mark the PR ready; auto-glance never merges. Always-Deep surfaces still need the full review chain.
4. Ask: **"Enable auto-glance for this repository? Yes (recommended for herdr workflows with an independent local reviewer), No (keep human glance), or defer."** Show the current value if present. Recommend No or deferral when the prerequisites are missing. Wait for an explicit answer; an unanswered prompt, non-interactive setup, or installer `--yes` is not consent.
5. Confirm the integration branch from repository guidance and existing configuration; do not assume the current feature branch or default branch is the integration branch. After Yes or No, create or update `.activeloom-herd.json` with `schema_version: 1`, the confirmed `integration_branch`, and `glance.auto` as a JSON boolean (`true` for Yes, `false` for No). Merge only those fields into the existing object, preserving all other fields, including other `glance` options. On deferral, leave the file untouched and report the effective default as `false` only when the key is absent.
6. Run `python3 -I <<SKILLS_ROOT>>/hreview/scripts/herd-config.py validate .activeloom-herd.json` (or the located personal helper), show the diff and validation result, and leave the change for the repository's normal PR process. A working-tree validation is not activation: `herd-config.py repo` reads the remote default branch first, then the named integration branch. When those branches differ, both must carry the configuration naming the same integration branch. The choice takes effect only after the required branch copies land; setup does not merge them or start a reviewer.

## Herd sessions in auto mode

Run this during first-time setup, or when the user asks how to run the herd skills (`hreview`, `horch`, `hloop`, `hgrill`, `hpromote`) without approval prompts. Skip it when the user does not drive the herd skills.

1. Explain that Claude editing panes default to auto mode while explicit `herd.json` opt-outs and custom modes are preserved. Ask whether the user's current Claude Code session also runs in auto mode; the helper detects pane defaults and overrides itself.
2. Run the [Claude auto-mode check](../../references/herdr.md#claude-auto-mode): `python3 -I <<SKILLS_ROOT>>/hreview/scripts/herd-config.py claude-settings --project-dir <primary checkout>`, with an `--engine` for each engine in the stored orders. Add `--session-mode auto` only when the user runs Claude Code in auto mode. If the helper is missing, report the required installation and defer.
3. Act on the report as that section says: when `ready` is false, show each missing entry and why, the draft path and the copy command, and let the user run the command. Rerun until `ready` is true or the user defers. Never edit Claude settings yourself.

## Changing a setting

Show the current values with `show` (add `--repo OWNER/REPO` for a repository-specific change), state the change, and write it once the user confirms.

| Request                                 | Command                                                             |
| --------------------------------------- | ------------------------------------------------------------------- |
| "use sonnet for Claude reviews"         | `set claude.model=sonnet`                                           |
| "run Codex reviews at max effort"       | `set codex.effort=max`                                              |
| "fall back to Sol at medium"            | `set codex.fallback.model=gpt-5.6-sol codex.fallback.effort=medium` |
| "disable the Codex fallback"            | `set codex.fallback=none`                                           |
| "set the Claude worker role to sonnet"  | `set claude.worker.model=sonnet`                                    |
| "run Claude builds in Claude Cloud"     | `set claude.worker.execution=cloud`                                 |
| "build on this machine again"           | `set claude.worker.execution=local`                                 |
| "I don't have a Gemini plan"            | `set gemini.availability=unavailable order.deep=claude,codex`       |
| "deep reviews go Codex, then Claude"    | `set order.deep=codex,claude`                                       |
| "randomize the deep review order"       | `set order_mode.deep=random`                                        |
| "back to the listed lean order"         | `set order_mode.lean=fixed`                                         |
| "in this repo, randomize lean order"    | `set --repo OWNER/REPO order_mode.lean=random`                      |
| "drop this repo's lean order mode"      | `unset --repo OWNER/REPO order_mode.lean`                           |
| "in this repo, add Gemini to lean runs" | `set --repo OWNER/REPO order.lean=claude,codex,gemini`              |
| "drop this repo's Codex model override" | `unset --repo OWNER/REPO codex.model`                               |
| "I'll launch Gemini reviews myself"     | `set gemini.reviewer.launch=user`                                   |
| "in this repo, herd Codex in a pane"    | `set --repo OWNER/REPO codex.reviewer.launch=pane`                  |
| "disable hosted review / reviewit"      | `set reviewit.availability=unavailable`                             |
| "enable hosted review / reviewit"       | `set reviewit.availability=available`                               |
| "keep reviews off this client's PRs"    | `silent --add OWNER/*` (or `OWNER/REPO`)                            |
| "post review comments on OWNER again"   | `silent --remove OWNER/*`                                           |
| "check invariants with a small Claude"  | `set checker.engine=claude checker.model=MODEL checker.effort=low`  |
| "stop using a checker model"            | `set checker=none`                                                  |

Availability is global; a repository override cannot change it. `unset --repo OWNER/REPO` with no keys removes that repository's whole override. The change is complete when `show` (with the same `--repo`) prints the new value.

Hosted review (`reviewit`) can be enabled or marked unavailable globally via `reviewit.availability=available` or `reviewit.availability=unavailable`. When marked unavailable, `reviewit` preflight refuses execution immediately. When both local review and hosted review are available, if a user's review request is ever in doubt (e.g. "review this PR" or "run review"), the agent must ask the user to specify whether to use local review (`critique` / `deepcritique`) or hosted review (`reviewit`).

`silent` lists the repositories whose reviews keep their ledger local: no finding, reply or marker reaches the PR, and at the end the user is asked whether to post one brief summary. `silent --repo OWNER/REPO` reports whether a repository is covered. A profile that lists any repository is stored with `min_reader_version` 5, so a checkout whose helper predates silent mode refuses the profile instead of posting; sync those checkouts. The behaviour is in the ledger protocol's Silent mode section.

Codex's optional reviewer fallback is a complete, explicit model-and-effort pair. No fallback is enabled by default. Set both values together; a repository override replaces the whole pair. The automatic runner switches once after a recognized capacity rejection only when code and review evidence are unchanged, then keeps that fallback for the remaining Codex passes. It preserves the failed attempt and round budget and reports the actual model and effort. Standalone launchers do not retry. Every engine's worker settings take the same kind of optional pair (`ENGINE.worker.fallback.model` with `ENGINE.worker.fallback.effort`, or `ENGINE.worker.fallback=none`).

`ENGINE.reviewer.launch` decides where a herd starts that engine's review passes: `pane` (the default when unset) in a herdr pane, or `user`, which hands each pass to the user to launch in their own terminal while the herder waits for its record (herdr.md, Session mode). It is placement only: model, effort, order and roster are unchanged. Any engine takes it, per repository too; `resolve --engine ENGINE` reports the effective value and `show` lists it per engine as `launch`. Storing it writes the profile at schema version 6; checkouts older than that read the profile, keep launching in a pane and refuse to write it until synced.

`checker` is the model that answers a repository's invariant classifier rules (`kind: classifier` in `.review/invariants.json`): `checker.engine` (`claude` or `codex`), `checker.model` and `checker.effort`, set together. It has no default and no recommended value, and `inherit` is refused: ask the user which model to use and take the identifier from them or the engine CLI's model listing. Set it only when the user asks for it or when `review-ledger invariants check` blocks a classifier rule for want of a checker. It is global; a repository override cannot change it. `check --need checker` reports whether it is set. Storing it writes the profile at schema version 8 with no reader floor: older checkouts still read the profile, set the checker aside and refuse to write it until synced, and their classifier rules block meanwhile.

`order_mode.TIER` (`order_mode.lean`, `order_mode.deep`) is described under [Order mode](#order-mode).

`claude.worker.execution` decides where `horch` and `hloop` builds and a `backlog-refinement` `refine` run on Claude: `local` (the default when unset) or `cloud`, which starts each one in Claude Cloud (`claude --cloud`) with the worker model and effort. Only Claude takes it, and it can be set per repository. Review passes, fixes, auto-glance and shipping always run locally, and other callers of the worker settings ignore it. `resolve --engine claude --role worker` reports the effective value.

## Order mode

`order_mode.lean` and `order_mode.deep` take `fixed` (the default) or `random`, globally or per repository. `order.TIER` stays the list of engines that take part; `random` lets a review controller that supports it draw the sequence those engines run in, once per pull request; one that does not runs the listed order. This skill only records the choice: it never draws, pins or stores an order, and `order --tier` keeps printing the listed order. Any other tier or value exits 2 without writing.

Each tier resolves separately: the repository's value, else the global value, else `fixed`. A global `fixed` is the default, so the helper drops it rather than storing it; a repository `fixed` is kept, because it overrides a global `random`. `unset --repo OWNER/REPO order_mode.TIER` removes a repository's value so the global one applies again.

`show`, `resolve` and `check` report the effective mode per tier as `order_mode`. When a tier is `random` they add `order_mode_note`, and `init` or `set` prints the same warning when it assigns an `order_mode` key; pass it on. Storing `order_mode` writes the profile at schema version 9 and adds no reader floor. Until they sync, checkouts on an older helper run the fixed order, record no order provenance and refuse to write the profile; a helper from before newer-schema support refuses to read it.

## Newer recommendations

When `show` reports a `defaults_version` older than `current_defaults_version`, tell the user the recommendations changed and show where `defaults` now differs from their stored values. Change nothing unless they choose to.

## A profile newer than this checkout

The profile is one file per machine, but this helper ships as a copy in every
repository, so a profile written by a newer copy is a normal state, not damage.
Reads still work: the settings this copy models resolve, and anything newer is
set aside.

Writes are refused, because saving would drop the settings this copy cannot
represent. The message says to sync this checkout. Do that — do not edit the
profile by hand to remove the unrecognized keys, and do not tell the user their
profile is corrupt. A refusal naming `min_reader_version` means the newer
format is not merely additive, so syncing is the only route.

When a write raises the stored `schema_version`, the helper prints what
that means for checkouts on an older copy. Pass that warning on as printed: the
setting is saved, and those checkouts need a sync to use it.

## Scope

- An automatic review run already in progress keeps the settings it started with; a change applies to the next run.
- A run with `AGENT_LOOP_NONINTERACTIVE=1` set, or one a launcher or runner started (`AGENT_LOOP_REVIEW_ENGINE` set), never comes here; it uses its pinned values.
- Current `agent-loop` implementations take worker settings from their consumer-owned config; this skill does not rewrite that config.
- This skill does not start reviews, resolve a review tier, install engine CLIs, or edit an engine CLI's own configuration.
