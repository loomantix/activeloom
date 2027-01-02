# Herd orchestration on herdr

The herd skills let one agent session drive other agent sessions in visible terminal panes. You watch every review pass, grill interview and build as it happens, and you can type into any pane to step in. The driving session carries the work to a defined stopping point without asking you, and it stops for you at the decisions that are yours: merging to production, product calls, and anything it cannot do safely.

They run on [herdr](https://herdr.dev), a terminal workspace manager for coding agents. Any of the three harnesses (Claude Code, Codex, Gemini/Agy) can drive, and any of them can be driven.

**herdr with `horch` is the recommended way to run ActiveLoom's herd workflow.** Run one `horch` per workspace and let it start review chains, builds, grills and promotions in tabs beside it. Set up herdr as described in [Recommended herdr setup](#recommended-herdr-setup) below. herdr is needed only for the herd skills. The ordinary review skills (`critique`, `deepcritique`, the [automatic review chain](workflows.md#the-automatic-review-chain)) and the other everyday skills run without it.

| Skill         | What it does                                                                                                            | Stops for you when                                                                   |
| ------------- | ----------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------ |
| `hreview`     | Runs the ordinary review chain on a PR, one engine per pane, until it converges or runs out of rounds.                  | It converged (merge is yours), or it is blocked                                      |
| `auto-glance` | Puts one non-author model in the seat of the human glance for small or docs-only PRs. Opt-in per repository.            | The read found something, or CI is red                                               |
| `hgrill`      | Grills an issue on each configured engine in turn, then posts the biggest product calls and assumptions for a check.    | Always: the assumptions block waits for your sign-off                                |
| `horch`       | Orchestrates a whole workspace: starts chains, builds, grills and promotions in tabs and ships converged work.          | A ship gate fails, a chain blocks, or a call is yours                                |
| `hloop`       | Runs a batch of agent-ready issues: a build tab per issue, then a review chain, then a ship through `horch`'s gate.     | An issue's design is open, a gate fails, or a chain blocks                           |
| `hpromote`    | Runs your repository's promotion recipe across at most six visible panes, with a read-only risk review and fix lanes.   | The promotion PR is ready: approving and merging it                                  |
| `hred-team`   | Red-teams a reviewed PR in a read-only pane; the author engine fixes blocker and high findings, the rest become issues. | It pushed fixes (the review chain needs a restart), or a high finding stayed unfixed |

These are orchestration tools, not a second evidence system. Each review pass is the engine's ordinary interactive review, recorded in the PR ledger exactly as if you had run it yourself. Tiers, round caps, convergence and attestations are unchanged; for runner-owned, attested chains keep using the [automatic review chain](workflows.md#the-automatic-review-chain). The design records are loomantix/activeloom#419 (the live review chain) and loomantix/activeloom#422 (these skills).

## Before you start

You need:

- **herdr 0.9.0 or later** (0.9.5 or later for the [recommended setup](#recommended-herdr-setup)), and to run the driving session inside it. Every herd skill checks `HERDR_ENV=1` first and stops if it is not set.
- **ActiveLoom installed in the repository** with the harnesses you use, plus the **Codex harness** even if you never drive from Codex: the review run controller lives at `.codex/skills/critique/scripts/local-review-handoff.py`, the path the review workflow already names. See [Getting started](getting-started.md).
- **The review profile** set up (`review-setup`). The herd skills take every model, effort and engine order from it.
- **An authenticated `gh`**, plus `git`, `jq` and Python 3.
- If you run Claude Code in **auto mode**, or start Claude herd panes in it (the default for editing panes unless you opt out): a few entries in your Claude settings. The skills check for them before the first launch and draft them for you; see [Claude settings for auto mode](#claude-settings-for-auto-mode).
- For `horch` to merge anything: the `ship-staging` skill installed (today it ships in the Codex and Gemini/Agy roots; a Claude-driven `horch` reads the Codex copy) and a `ship` section in the repository's config. Without both, `horch` stops at "ready to ship" and merges nothing.

Check what is installed:

```bash
herdr --version
ls .claude/skills .codex/skills .agents/skills 2>/dev/null | grep -E '^(hreview|auto-glance|hgrill|horch|hloop|hpromote|hred-team)$'
python3 -I .codex/skills/hreview/scripts/herd-config.py repo
```

Herd sessions also invoke skills from your personal skills directories, so those must be complete too. With a clone install, run `scripts/install-skills.sh --check` in the clone after every pull; with `activeloom add`, install the herd skill you drive and its required skills come with it (`npx activeloom add hreview horch --harness claude`).

## Recommended herdr setup

Set up two things in herdr before your first `horch`:

- **The `activeloom.pin-horch` plugin.** It keeps each workspace's `horch` session at the top of the Agents list. Without it the orchestrators get mixed in with their workers.
- **The `$horch_waiting` badge in your Agents rows.** `horch` puts the number of decisions waiting on you on its own pane (for example `⏳2`). herdr shows a custom pane token only when a sidebar row names it with a `$` prefix. A row without `$horch_waiting` hides the badge even though it is set.

**Let setup do it.** `npx activeloom add` (when you install a herd skill), `npx activeloom init` and `scripts/install-skills.sh` offer this on a terminal when herdr is installed:

```text
Strongly recommended: pin horch sessions in herdr and add the waiting-decisions badge to each session row. Set that up now? [Y/n]
```

On yes, setup installs the plugin at the same release ref as the skills (a clone links it from the checkout). It backs up herdr's `config.toml` with a timestamp and adds `$horch_waiting` to the first row of `[ui.sidebar.agents]`, keeping the rest of each row. It then runs `herdr config check` and `herdr server reload-config` and reports the result. If the check fails, setup restores the backup. Setup stops asking once both pieces are in place. Until then, each run offers again, so pass `--no-herdr-setup` to skip it. It never writes herdr config without a yes. `init --yes`, a session without a terminal and `--no-herdr-setup` all skip it with a one-line hint. To run the offer again later, run `python3 -I herdr/recommended-setup.py` from a clone, with `--ref <release tag>` to install from GitHub instead of linking. In that helper, `--yes` accepts the offer without asking.

Automatic setup requires Python 3.11 or later. It uses `HERDR_CONFIG_PATH` when set, otherwise `~/.config/herdr/config.toml`. If validation fails on a newly created file, setup removes it. If you edit the file during setup, check the result before retrying. Setup leaves a disabled plugin disabled.

**Or do it by hand.** Use the same ref you installed the skills from (the CLI defaults to `sync-v2`). In the editor, add `"$horch_waiting"` to your existing Agents row or insert the two example lines below without the leading comment signs. Save and close the editor to validate and reload.

```bash
ref=sync-v2
config="${HERDR_CONFIG_PATH:-$HOME/.config/herdr/config.toml}"
#   [ui.sidebar.agents]
#   rows = [["state_icon", "workspace", { token = "tab", fg = "#A6D8FF", dim = false }, "$horch_waiting"]]
herdr plugin install loomantix/activeloom/herdr/plugins/pin-horch --ref "$ref" &&
  mkdir -p "$(dirname "$config")" &&
  "${EDITOR:-vi}" "$config" &&
  herdr config check && herdr server reload-config &&
  herdr plugin action invoke sync --plugin activeloom.pin-horch
```

The example row keeps each agent on one compact line, so the sidebar doesn't crowd or truncate tab names when several workspaces are running. It shows the status icon, workspace, tab name and badge. Change `fg` to suit your theme, or replace the inline table with `"tab"` to use your theme's default colour. If an attached client does not refresh, reload its config with `Ctrl+B`, then `Shift+R`. Label each orchestrator's tab `horch` so the plugin recognises it. See [Pinning horch: the pin-horch plugin](#pinning-horch-the-pin-horch-plugin) for requirements, recognition rules, manual pins and turning it off, and [the cross-workspace inbox](#waiting-on-you-the-cross-workspace-inbox) for what the badge counts.

## Three layers of configuration

| Layer          | Where                                                            | Holds                                                                                          |
| -------------- | ---------------------------------------------------------------- | ---------------------------------------------------------------------------------------------- |
| Per repository | `.activeloom-herd.json`, committed, consumer-owned, never synced | Integration branch, worktree bootstrap, gate-fix rules, glance, ship, builds, grill, promotion |
| Per user       | The review profile, plus `~/.config/activeloom/herd.json`        | Models, efforts and order (profile); launch arguments, worktree root, push preference (herd)   |
| Per push       | The `horch` instruction file, local and never committed          | What this orchestration session covers, its sequencing and the decisions reserved for you      |

Repositories also keep their always-Deep review surfaces where they already are: `.review/addendum.local.md`, under `## Review tier extensions`.

### Per-user settings: `~/.config/activeloom/herd.json`

Optional. With no file, the defaults below apply. `ACTIVELOOM_HERD_USER_CONFIG` points at a different file.

```json
{
  "schema_version": 1,
  "worktree_root": "~/wt",
  "push_notifications": true,
  "engines": {
    "claude": {
      "launch_args": [],
      "permission_off_args": ["--permission-mode", "auto"]
    },
    "codex": { "launch_args": [], "permission_off_args": ["--approve-for-me"] },
    "gemini": { "launch_args": [], "permission_off_args": [] }
  },
  "promotion": { "offer_manual_tests": false },
  "storage": { "root": "~/.cache/activeloom-herd", "snapshot_ttl_days": 7 }
}
```

| Key                               | Default                                                            | Meaning                                                                                                                                                                                                                                                  |
| --------------------------------- | ------------------------------------------------------------------ | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `worktree_root`                   | `~/wt`                                                             | Where the skills create worktrees. Keep it outside your primary checkouts.                                                                                                                                                                               |
| `push_notifications`              | `true`                                                             | Whether the driver also sends its harness's push notification (Claude Code has one) for events that need you. herdr's own notification is always shown.                                                                                                  |
| `engines.<e>.launch_args`         | `[]`                                                               | Added to every launch of that engine.                                                                                                                                                                                                                    |
| `engines.<e>.permission_off_args` | Claude: `--permission-mode auto`; others: `[]`                     | Added to sessions that edit (review passes, builds, fixes); left out of read-only sessions such as the promotion risk review. Claude's default applies only under the conditions below.                                                                  |
| `promotion.offer_manual_tests`    | `false`                                                            | When `true`, `hpromote` offers a [manual test hold](#manual-test-plans) once the integration branch is healthy. A personal choice, so there is no repository switch.                                                                                     |
| `storage.root`                    | `$XDG_CACHE_HOME/activeloom-herd`, else `~/.cache/activeloom-herd` | Where runs keep scratch and the shared review-input snapshots ([Scratch and snapshot storage](#scratch-and-snapshot-storage)). Absolute or `~`-relative, letters, digits, `_`, `.`, `-` and `/` only. Keep it off an inode-bounded tmpfs such as `/tmp`. |
| `storage.snapshot_ttl_days`       | `7`                                                                | `gc` removes a snapshot no run has leased for this many days.                                                                                                                                                                                            |

Claude editing panes default to `--permission-mode auto` only when `permission_off_args` is omitted and `launch_args` contains neither `--permission-mode` (separate or `=value` form) nor `--dangerously-skip-permissions`. Explicit arrays, including `"permission_off_args": []` to opt out, are preserved. Resolving this default never writes your settings file. Read-only panes omit the default.

Permission-off flags belong here, not in a shell alias. The skills can see an alias but not what a shell function adds, and a flag passed twice makes the Codex CLI exit, so an alias plus this file breaks every Codex launch. The helper rejects a flag that appears in both lists of one engine. Without permission-off flags, panes stop at every permission prompt and the driver has to answer them. That is slow, and it can fail: the driver's own harness may refuse to approve another agent's command it cannot inspect, which blocks the run partway through.

Before its first launch, each herd skill runs a permissions preflight (`herd-config.py permissions`). For every engine the run will start in a session that edits, it tells you whether those panes will stop at prompts and offers settings to add here, narrowest first: Claude `--permission-mode auto` or Codex `--approve-for-me`, which end the prompts but keep a check, then the full bypass. An explicit Claude opt-out or custom mode is preserved; a change is offered only when you ask to change that choice. It writes one only if you choose it. When flags are set, it names what each one turns off, such as approval prompts or the sandbox, and warns about any such flag in `launch_args`, where it reaches read-only sessions too. It makes no offer for an engine whose flags it cannot classify, since an added flag could repeat one of them. Read [Running unattended safely](#running-unattended-safely) before choosing.

The preflight reads this file and, for aliases, your shell. Settings in an engine's own config, such as `approval_policy` or `sandbox_mode` in `~/.codex/config.toml` or `permissions.defaultMode` in Claude settings, apply to herd panes too and do not show in its report (`defaultMode` applies to Claude editing panes only when you opt out of the `--permission-mode auto` default, since a command-line mode overrides it); Claude settings are checked separately when auto mode is in use (below). Writing this file only on your choice is a rule the skills follow; no code enforces it.

The preflight also runs `type` for each engine's CLI in your interactive shell. An alias that adds a flag the herd also passes blocks that engine, and an alias that turns a check off is reported, since it reaches read-only sessions too.

Models and efforts do not go here. They stay in the review profile, which `review-setup` manages.

### Claude settings for auto mode

Claude Code's auto mode puts a classifier in front of every action. Out of the box it refuses two things the herd does all the time: starting a Codex or Agy session with the permission-off flags from `herd.json` (it reads as creating an unsafe agent), and reading or answering a pane's startup dialog (it reads as bypassing auto mode). The chain then stops partway through a run.

Before the first launch, each herd skill runs `herd-config.py claude-settings`. It counts auto mode as in use when the driving session runs in it, when Claude editing panes start with `--permission-mode auto` from `herd.json` or the default (those panes drive sessions of their own), or when your settings set `permissions.defaultMode` to `auto`. It then reads your user settings (`~/.claude/settings.json`, or `$CLAUDE_CONFIG_DIR/settings.json`) and the checkout's `.claude/settings.json` and `.claude/settings.local.json`. `autoMode` counts only from user and local settings, because Claude Code ignores it in shared project settings. The entries it needs:

| Setting             | Entry                                                                                                                                                                                                                                          |
| ------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `permissions.allow` | `Bash(herdr agent read:*)`                                                                                                                                                                                                                     |
| `autoMode.allow`    | A sentence saying that, while a herd skill runs, starting sessions with `herdr agent start` and the permission-off flags resolved from `herd.json` (in either list) or the Claude default is expected, naming each flag. Only when some apply. |
| `autoMode.allow`    | A sentence saying that reading a pane the session started and answering its startup dialog with `herdr agent send-keys` is expected. It excludes approving another session's permission prompts.                                               |

A broader allow rule you already have, such as `Bash(herdr:*)`, counts. Launches are deliberately not pre-allowed: a `Bash(herdr agent start:*)` rule would approve any command line after `--`, in every session, without the classifier, so the launch sentence leaves each launch to the classifier instead. A deny or ask rule on a `herdr agent` command the herd runs also blocks the run; a deny rule blocks it in every permission mode, so the check reports one even when auto mode is off. A rule that matches only some invocations, such as `Bash(herdr agent start * --yolo*)`, is listed separately as one that may block the run. Those rules are yours to change, and the draft never removes them. When something is missing, the skill stops before launching anything and shows you what is missing and why. It writes a draft of your user settings file with only those entries added, and gives you one command that backs up your settings file, validates the draft with `jq -e`, then copies it into place. Read the draft, run the command yourself, and rerun the skill. The skills never edit your Claude settings. A new `autoMode.allow` list starts with `"$defaults"` so Claude's built-in rules stay on; if your list already leaves `$defaults` out, the draft keeps it that way. The settings apply without a restart.

The launch sentence names your current permission-off flags, so set up `herd.json` first. If you change those flags later, the check fails again and drafts a new sentence.

Run it yourself at any time:

```bash
python3 -I .codex/skills/hreview/scripts/herd-config.py claude-settings \
  --engine claude --engine codex --engine gemini --session-mode auto --project-dir .
```

### Per-repository settings: `.activeloom-herd.json`

Commit it at the repository root. It is consumer-owned: sync never writes it. Every section is optional, and an absent section means disabled or the most conservative choice.

The skills read this file **from the integration branch at `origin`, never from a PR head**, the same rule `.activeloom-review.json` follows. A pull request cannot loosen its own gate-fix, glance or ship rules by editing the file; a change takes effect once it is merged. The helper reads the default branch first; if that copy names a different `integration_branch`, the copy on that branch is the one that counts, and it must name the same branch.

A complete example for a fictional `acme/widgets` that works on `staging` and promotes to `main`:

```json
{
  "schema_version": 1,
  "integration_branch": "staging",
  "worktree": { "bootstrap": [["pnpm", "install", "--frozen-lockfile"]] },
  "gate_fix": {
    "product_globs": ["apps/**", "packages/*/src/**"],
    "tooling_globs": ["scripts/**", ".github/scripts/**"],
    "test_globs": ["**/*.test.ts", "**/fixtures/**"],
    "off_limits_globs": [
      ".github/workflows/**",
      "infra/**",
      "**/package.json",
      "pnpm-lock.yaml"
    ],
    "extra_checks": [["pnpm", "db:check"]]
  },
  "glance": { "auto": true },
  "ship": {
    "on_ship": "label",
    "label": "status: on-staging",
    "checks": "all-runs",
    "post_ship_checks": []
  },
  "builds": { "engines": ["claude", "codex"] },
  "grill": {
    "engines": ["claude", "codex", "gemini"],
    "hold_label": "agent-bail: grill-review",
    "verify_first_label": null,
    "persona": "Product lead for a small team."
  },
  "production_lanes": [
    {
      "name": "docs-video",
      "engine": "codex",
      "skill": "record-walkthrough",
      "brief": "docs/video-plan.md"
    }
  ],
  "promotion": {
    "skill": "promote",
    "production_branch": "main",
    "deploy_trigger": "merge",
    "risk_engine": "gemini",
    "preflight": [["pnpm", "typecheck"]],
    "deploy_workflows": ["Deploy"],
    "post_merge": []
  },
  "manual_tests": { "ux_globs": ["apps/web/src/**", "apps/mobile/**"] }
}
```

Every command is an argv array, never a shell string: `["pnpm", "install"]`, not `"pnpm install"`. The helper rejects a one-element command containing a space.

#### Section reference

| Key                        | Default when absent                | Meaning                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| -------------------------- | ---------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `schema_version`           | required, `1`                      | Unknown keys anywhere are errors, so a typo cannot silently disable a rule.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| `integration_branch`       | the remote's default branch        | Where converged work ships and where this file is read from.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| `worktree.bootstrap`       | none                               | Commands run in each new worktree before a session starts in it.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `gate_fix`                 | absent: disabled                   | When a pass is blocked by a red gate the PR did not cause, `hreview` may open a separate, small, test-or-tooling-only fix PR for you to merge. Paths are classified off-limits first, then test, product, tooling; a fix touching off-limits, product or unclassified paths is refused. There are no built-in globs.                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `gate_fix.extra_checks`    | none                               | Run in the PR worktree after the fix is merged in, before the pass reruns.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| `glance.auto`              | `false`                            | When `true`, `hreview` runs `auto-glance` itself at the human-glance gate. When `false`, it stops for a human glance.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `review.exclude_author`    | `false`                            | When `false` (default), all configured review engines participate in the review roster, including a fresh independent review pass by the PR author engine family (`lastMaterialFixer` independence still applies). When `true`, the PR author engine is excluded from the review roster and declined-lens cover. Only `hreview` reads this setting, and only for a PR without a roster: an existing roster keeps its recorded mode, and the chain runner always posts strict rosters.                                                                                                                                                                                                                                                                |
| `ship`                     | absent: `horch` never merges       | Present: `horch` ships converged work to the integration branch through `ship-staging`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `ship.on_ship`             | `none`                             | After the merge: `label` adds `ship.label` to linked open issues, `close` closes them with a comment naming the merge commit, `none` leaves them.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `ship.checks`              | `all-runs`                         | `required`: the branch's required checks must pass, and an empty required set fails the gate. `all-runs`: required checks must pass and every workflow run at the head must have completed green, with at least one run.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `ship.post_ship_checks`    | none                               | Run in the primary checkout after a ship. A failure is reported; the PR stays shipped.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `ship.merge_methods`       | absent: any the branch allows      | Methods `ship-staging` may merge or queue by: `merge`, `squash`, `rebase`. A plan with any other method is refused. See [allowed merge methods](#allowed-merge-methods).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `builds.engines`           | the orchestrator's own engine      | Engines `horch` may start builds on.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `grill.engines`            | `claude`, `codex`, `gemini`        | Grill chain engines, and their order under `grill.order: fixed`. Engines your review profile marks unavailable, and Gemini when the agy policy does not allow it, are skipped; fewer than two is a block.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `grill.order`              | `fixed`                            | `fixed` runs passes in `grill.engines` order. `random` gives each new chain, replicates included, one uniform random order of the eligible engines (`uniform-v1`), pinned before the first pass and kept on resume. Read only from the integration branch; there is no per-user setting. See [Rotating the grill order](#rotating-the-grill-order).                                                                                                                                                                                                                                                                                                                                                                                                  |
| `grill.hold_label`         | `agent-bail: grill-review`         | Added when a chain finishes, so the issue waits for your check and stays out of the agent queues.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `grill.verify_first_label` | none                               | Removed after a chain, which counts as the verification it asked for.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `grill.persona`            | "the issue owner"                  | One line describing who the driver answers as.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `production_lanes`         | none                               | Token-heavy production work (videos, long documents) that `horch` may hand to a named engine and skill. It stops at a local artifact for your approval.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `promotion`                | absent: `hpromote` refuses         | `production_branch` is required. `skill` defaults to the generic `promote`; name your own skill to override its step rules (keep `skill` explicit while older checkouts, which still require it, read this file). `risk_engine` defaults to the first engine in your deep review order that is not the driver's. Without a [promotion recipe](#the-promotion-recipe), `preflight`, `deploy_workflows` and `post_merge` become one.                                                                                                                                                                                                                                                                                                                   |
| `promotion.deploy_trigger` | required without a recipe          | `merge` or `manual`, no default; see [the promotion recipe](#the-promotion-recipe). `promotion.deploy_runbook` names the manual deploy.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `telemetry.store`          | absent or `null`: the synced value | `pr` or `issue`. Herd sets `LOOM_REVIEW_TELEMETRY_STORE` to it on every pane it opens, for every engine, so review metrics from herd sessions go where the repository says whichever harness runs them. It overrides a value the engine's own config or a synced `review-telemetry.json` would give. When it is absent or `null`, herd uses the store in the `review-telemetry.json` files committed on the integration branch, and sets nothing when none names one. An unreadable, invalid or conflicting file stops `pane-env`; setting this key bypasses those files. Read only by herd: a session you start yourself is unaffected. Helpers older than this key reject the file, so update the herd skills wherever they run before you set it. |

| `manual_tests.ux_globs` | none | Paths whose changes need a person to test by hand. `horch` offers a [manual test plan](#manual-test-plans) when a converged PR touches one, and `manual-tests` uses them to decide which changes get cases. A PR body's `Manual checks` section counts with or without globs. |

Validate a draft before you commit it:

```bash
python3 -I .codex/skills/hreview/scripts/herd-config.py validate .activeloom-herd.json
```

The JSON schemas ship beside the helper (`herd-config.schema.json`, `herd-user.schema.json`) for editor completion. The helper is the gate; it also rejects shell strings and escaping globs, which a schema cannot express.

#### Allowed merge methods

`ship.merge_methods` limits how `ship-staging` may merge, whoever starts it. It is read from the PR's base branch on GitHub, never from the PR. The planner still prefers a merge commit and otherwise follows the branch rules; the setting only refuses the result, it does not make the planner try another method. A queue's method counts too. An unreadable file, an unknown key in `ship`, or an invalid list refuses the ship.

Update every installed copy before you add the key, because older helpers do not agree on it:

- an older `herd-config.py` rejects the whole file as having an unknown key, so the herd skills stop until they are updated;
- an older `ship-staging` never reads the file, so it ignores the setting and can still merge by a method you forbade.

## The skills, one by one

Examples use Claude Code's `/skill` form. In Codex and Gemini/Agy, name the skill instead: "use hreview on PR 42". See [driving from each harness](#driving-from-each-harness).

### `hreview <pr>` — live review chain

What you type: `/hreview 42`, or `/hreview 42 43 --companion` for PRs that must be reviewed in order. Add `--author codex` when the PR's commits do not name exactly one authoring engine. Under [full auto](#full-auto) without the `author` stop, the herder infers the author instead: the first engine in `builds.engines`, else in your Lean order, that your review profile resolves as an available worker. By default (`review.exclude_author: false`), all configured review engines remain in the roster; setting `review.exclude_author: true` in `.activeloom-herd.json` excludes the author engine from the reviewers. An inferred author reports `author_source=inferred` with unverified independence in the roster, glance result and final report. A PR that already has a review roster keeps the author and exclusion mode recorded there.

What appears: the session you typed into becomes the **herder**. It splits one row below itself per PR, with one pane per reviewing engine in your review profile's order. Idle panes read `waiting`, the running pane `claude r1`, finished ones `done@<head>`.

What it does: resolves the tier and round cap from the review workflow, starts or resumes the PR's review run, posts the roster, then starts each engine's ordinary review skill in its pane, one at a time. Each pass reviews everything the earlier passes fixed. It answers the reviewers' prompts, accepts tier recommendations, restarts stalled sessions and relaunches crashed ones.

Where it stops:

- **Converged and CI green:** it marks the PR ready and tells you it is ready for final review and merge.
- **Converged, CI red:** the PR stays draft; you get the failing job and the same job's latest result on the base branch. It does not fix CI.
- **Out of rounds:** the run ends exhausted and the PR stays draft.
- **Dependency update:** it runs `dep-analysis` in the same herder session instead of a chain, and reports the verdict. `dep-analysis` marks it ready once CI is green, and `horch` ships it on a `dependency-analysis:v1` comment at `verdict=clear` at the exact head: the authenticated actor's latest report, unedited. A dependency review override (a `review: full` label, even one since removed, or an always-Deep extension) sends it down the chain instead. On `gaps` it relays the analysis's draft fix PR, the dependency update plus the missing tests, as a `DEP-FIX-PR` line; `horch` starts that PR's own review chain.
- **Glance-sized PR:** with `glance.auto: true`, it runs `auto-glance` in the same herder session and reports its result; the glance resolves the author with the same helper (`--author` takes precedence). With `false`, it stops for a human glance. Always-Deep surfaces and existing review runs stay on the chain path.
- **Run already ended:** a PR whose latest review run converged, exhausted or aborted needs a restart you name in the herder's own tab. It stops with a `RESTART NEEDS YOU` block giving the words to type, `/hreview 42 --restart`. Add `--deep` to ask for a Deep review. A restart relayed by the orchestrator or another session does not count, and the block says so. Instead of typing, you can record a [restart approval](#restart-approvals) from your own terminal and then invoke `/hreview 42` again in that tab; the herder claims the approval before restarting. Under [full auto](#full-auto) it restarts or plans a split itself, within the policy's budget.
- **Scope checkpoint:** the run controller asks for a scope decision before a new run on a PR with six or more feat/fix/perf commits, or with a changed file GitHub shows without a patch. The herder decides it: it assesses the cause, the coupling between the changes and whether each part could be reviewed and shipped alone, and records `keep` with its reason. A `keep` grants no extra round and no restart. It stops with a `SCOPE NEEDS YOU` block (or the scope line of `RESTART NEEDS YOU`) only when it recommends a split, or when your [autonomy policy](autonomy-policy.md) lists the `scope-decision` stop. Type `--scope-decision keep|split` yourself to decide in its place.
- **Blocked:** anything it cannot decide within the rules.

It never merges, marks a PR ready only through the converged path, the auto-glance clean-result and CI gate, or a `clear` dependency analysis and CI gate (plus the documented gate-fix exception), never starts a new run to get more rounds, and never overrides or dismisses a reviewer's finding.

#### Session mode: passes you launch yourself

Some engines review better in a plain terminal than in a herdr pane. Route one engine's passes to your own terminal with your review profile:

```bash
python3 .claude/skills/review-setup/scripts/review-profile.py set gemini.reviewer.launch=user
```

Add `--repo OWNER/REPO` to scope it to one repository; `pane` (the default) undoes it. When that engine's pass is next, the herder prints a `USER PASS` block rendered by the run controller: the `cd <worktree> && <cli> …` line with the run's model, effort and your launch arguments, two preflight checks to run first (the exact head and the ledger helper's version), and the skill invocation and prompt. It notifies you, then waits on its own until the pass's record lands, and continues the chain. `horch` alerts you with the same block. The herder posts and records nothing for your pass, and the round, coverage, independence and restart rules are unchanged.

When a pane pass keeps calling helper commands that do not exist, the herder blocks and offers this route for that pass; only your answer in the herder tab selects it.

#### Silent mode

A normal run leaves a lot on the PR. In a sample of 50 reviewed PRs, the chain averaged about 19 comments per reviewed PR: one comment per finding, one reply per fix, plus 10–17 bookkeeping markers even when nothing was found. Silent mode keeps all of it on your machine.

Add `--silent` (`/hreview 42 --silent`), or list the repository once in your review profile so every review there is silent:

```bash
python3 .claude/skills/review-setup/scripts/review-profile.py silent --add client-org/*
```

`/critique`, `/deepcritique`, `/refactorpass` and `/reviewit` also accept `silent`. On a silent PR:

- Every finding, reply, resolution and marker goes to a local store under `<git-common-dir>/activeloom-review/<owner>-<repo>-<pr>/silent/` instead of the PR. `scratchpad.md` in that directory is a running log you can read at any time.
- The ledger helper refuses any other PR write made through it. A raw `gh pr comment`, `gh pr review` or `gh api` write does not pass through the helper and is not refused, so the review skills put that text in the scratchpad instead.
- The PR is still opened as a draft, pushed to, checked by CI and marked ready as usual. Hosted reviewers (Gemini, Copilot) still post their own reviews. Replies to them go to the scratchpad, and their threads are still resolved.
- When the run ends, the herder shows you one short summary: each fixed finding with its file and commit, counts of deferred and dismissed findings, and the result. It posts that summary only if you say yes. If you say no, nothing is posted.

Silent mode cannot start part-way through a PR that already carries review-chain comments. With `--silent` the pin is refused and the review stops. A PR in a profile-listed repository that was already reviewed loudly finishes loud; `silent-status` reports `"silent": false` for it. `dep-analysis` still posts its own analysis comment on dependency updates.

### `auto-glance <pr>` — one model instead of a human glance

Only runs when the repository sets `glance.auto: true`. What you type: `/auto-glance 42`; `hreview` starts it directly at the glance gate, including when invoked without `horch`. The orchestrator watches that result instead of starting a second glancer.

It confirms the PR really is glance-sized and not on an always-Deep surface, resolves the author as `hreview` does (`--author`, then a single trailer engine, then the full-auto inference), picks the first non-author engine from your Lean order, and starts it in a pane below. The reviewer runs as a read-only session, without your permission-off flags, and reads the whole diff. It returns one comment, starting with an `auto-glance:v1` marker, that lists every finding with severity and confidence, and the skill posts it. If nothing is blocking or major and CI at that exact head is green, the PR is marked ready and an `auto-glance-result:v1` reply records the clean result. Otherwise the PR is left alone and you are alerted.

It never merges, never pushes to the PR (the reviewer may not either), and never drops or downgrades a finding.

### `hgrill <issue>` — automated grill chain

What you type: `/hgrill 17`, `/hgrill 17 18 --kind product-grill`, or `/hgrill next 3` for the top of the grill queue.

What appears: one `G<n>` tab per issue, at most three at once. In each, a driver session and a row of engine panes. Each engine runs the `grill` or `product-grill` skill on the issue in turn, with the driver answering as the issue owner: it accepts recommendations that preserve prior owner calls (surfacing proposed reversals backed by a new fact for the owner instead), challenges every summary for its most controversial calls before confirming, and approves the handback.

After the last pass the driver itself reconciles the disputes (technical ones re-decided on merit, product ones left to you with a recommendation), checks the easy assumptions against the code and documentation, and runs a correction pass if one turns out to be false. It then puts an **assumptions block** at the top of the issue: the product calls the passes made for you, the assumptions they rest on, what was checked, and work owed to other issues. It adds the hold label so nothing picks the issue up until you have read it.

To sign off, tell any session you accept the block. It records the sign-off in one step with `signoff.py record`: it flips the callout, removes the hold and the `needs: grill` / `needs: product-grill` labels, and checks that all three agree. Don't remove the hold label by hand: an issue whose callout and hold disagree is reported as needing repair and is never chained. Once signed off, hgrill skips the issue whatever labels remain, unless its decision waits on other issues (below); `/hgrill 17 --rechain --kind <kind>` chains it again. To reject calls, say which, and a correction run applies your decisions.

A chain that cannot settle until other issues close records a **re-entry rule** in its decision comment: `<!-- hgrill-reentry blocked-by: #12, #34 -->`, directly above the decision marker. While any listed issue is open, hgrill skips the issue and names the rule; when all are closed, it can be chained again. If you sign off such a decision, the issue keeps its `needs:` label, so the next `hgrill next` you run after the blockers close can pick it up. `/hgrill 17 --ignore-reentry` chains it early; it never overrides a rule line that cannot be read, which needs a new decision comment to replace it. Only decisions by the repository's owners, members and collaborators set or clear a rule, and plain `/grill` sessions do not read it.

It touches only the chained issue and its children.

#### Agreement patterns in the assumptions block

Each product call and assumption is labelled by how the original passes stated it, as a tag after its title such as `[hgrill: returned; corrected=4]`. `split`: the last pass took a new position after earlier passes disagreed. `alone`: the last pass took a new position against a single earlier one or earlier agreement. `returned`: the last pass went back to an earlier position that the pass just before it had left. `converged`: the last pass agreed with the one just before it. `added`: only the last pass raised the call. `corrected=<k>` names a correction pass that changed it. The driver judges which positions are the same, Reconcile lists each dispute's positions so you can check that judgement, and `signoff.py pattern` works out the label. Reconcile and correction passes don't vote.

Consequence still picks which calls appear and every call keeps its full text. Within each section, disputes come first in the order split, alone, returned, converged, then additions, then unlabelled calls. The label says what happened, not whether a call is right; the sign-off page shows it as a badge and keeps its own grouping.

Don't re-run a chain to get more votes on a call. In the [variance study](grill-variance.md), replicates repeated pass 1's earlier position and added new peripheral disputes, and whether replicates are independent is unproven. Use `--rechain` when facts or scope have changed.

#### Rotating the grill order

With a fixed order, one engine always goes first, so an engine's effect and the effect of its position cannot be told apart. `grill.order: random` lets a study separate them. Before the first pass, `herd-config.py grill-assign` works out the eligible engines itself, draws the order, and saves it in hgrill's state directory before any pass starts. The chain keeps that order when it is resumed and when the configuration changes. The assumptions block lists the passes in the order they ran and ends its `Passes:` line with `| Order: fixed` or `| Order: random (uniform-v1)`, plus any `; excluded: <engine> (<reason>)`.

Rotation does not balance positions: independent draws can repeat, and over a dozen chains one engine can still lead more often than the others. It does not make the passes independent votes, and it cannot show what an engine caused by itself.

When the driver finishes a chain, it records the chain's pass links once. A correction run for your sign-off uses that chain's order: it must run on the host that ran the chain, and it blocks if that host's latest finished chain has different pass links from the assumptions block. To drop an unfinished chain rather than resume it, hold the issue lock and run `herd-config.py grill-complete --repo <owner/name> --issue <n> --abandoned`.

For how much grill results vary when the same issue is grilled more than once, see [Run-to-run variance in grill chains](grill-variance.md).

### `horch [instruction file]` — workspace orchestrator

What you type: `/horch ./push-notes.md` in a fresh session in the workspace you want orchestrated. The instruction file is yours and stays local: what this push covers, the order of work, PRs to hold back, and decisions you reserve. With no file, `horch` looks for its last handoff and otherwise asks you.

`horch` first locates its invoking tab in Herdr's live inventory. It recovers stale inherited workspace or pane IDs using session identity or the matching conversation, then uses the resolved IDs for the run and the workspace label for handoff lookup. UI focus alone never selects the workspace. It asks you only when the live evidence cannot identify a unique tab; stale environment IDs alone do not require opening a new session.

Sessions `horch` starts record a completion event (identifiers only) in its state directory when they finish, and `horch` wakes on it instead of waiting for its next 300-second poll. `approve-restart` and `approve-transition` record one too, in every `horch` inbox for the repository on that host. An event grants nothing: `horch` re-reads GitHub, the run state and the pane before acting, acknowledges each event once, and keeps the 300-second poll as a watchdog, so a lost event only delays it.

When `horch` alerts you about something only you can do, it also records it in the workspace's waiting ledger. Run `waiting.py list` in any terminal to see what waits on you across every workspace on the host, without asking an orchestrator. See [Waiting on you](#waiting-on-you-the-cross-workspace-inbox).

It inventories every tab and session in the workspace, checks your instruction file against GitHub, and then:

- starts an `hreview` chain in a new tab for each PR that is ready to review;
- dispatches requested work and confirmed in-scope repairs on the engines `builds.engines` allows (in the PR's existing worktree and branch when repairing an open PR; each new build ends at a draft PR);
- watches `hreview` dispatch and finish `auto-glance` for glance-sized PRs (or alerts you when `glance.auto` is off);
- dispatches `hgrill`, `hloop` and `hpromote` when you ask;
- holds: when you ask it to pause, it starts no new work until you lift the hold;
- hands production-lane work to the configured engine and queues the result for your approval;
- offers a [manual test plan](#manual-test-plans) for a converged PR that touches a UX glob or declares manual checks, once per converged head;
- **ships** each converged chain or clean glance to the integration branch through `ship-staging`, after a fail-closed gate: converged at the exact head with coverage verified (or a clean glance), mergeable, required checks green, and, by default, every CI run at the head green. The merge method follows the branch's rules, with merge commits preferred. When the branch requires a merge queue, `horch` queues the PR, keeps shipping other work, and reports the PR as shipped only once it merges; a PR that leaves the queue raises an alert and is never put back by itself. The queue's own checks do not replace the tests run at the head. Shipped tabs stay open with a banner as the record.

Invocation grants standing authority within your repository, workspace and instruction scope. A completed diagnosis with a reproducible in-scope defect proceeds to a focused repair without another build go-ahead. Scoped issues or refinement, local implementation, synthetic or non-sensitive tests, draft PRs and configured review lead to integration shipment only after the existing gates. Read-only access to a restricted environment limits operations there; it does not block an independently authorized local repair. Whole-task read-only, review-only and do-nothing-else instructions remain binding.

When current work cannot advance, `horch` can select one bounded priority issue from an explicitly allowed queue using the existing `ready.py` policy and `hloop` screens. Direction must be settled; assignment, exclusion, refinement, dependency, open `Closes`/`Refs` PR and workspace file-overlap checks still apply. Missing scope grants no authority over arbitrary backlog. Necessary prerequisites within scope can proceed; new product choices and unrelated work need your decision. A blocked unit does not pause independent authorized work or expand a finite batch.

Use the local instruction file or consumer instructions to narrow or disable this behavior. For example:

```markdown
Allowed scope: the named tasks and confirmed defects in their implementation.
Ready-queue scope: only issues in the named milestone; no open design choices.
Override: stop at draft PR; do not start review or ship.
Reserved decisions: new product behavior and changes to external systems.
```

`scheduled-builds-only` is another instruction override when each build should wait for explicit scheduling. These are instruction boundaries, not new configuration keys or changes to tool permissions. Holds, workspace isolation, concurrency limits and author/non-author independence remain in force. Production or restricted-environment mutations, deployment or promotion activation, destructive or external irreversible actions, live-data migrations or reconciliation, and reserved decisions still require repository policy and explicit owner approval. Promotion dispatch remains an explicit user request; production merge authority is never granted.

Before starting a chain it reads the PR's run state (`local-review-handoff.py run-state`). For a PR whose run has already ended it starts a herder only when you have recorded a [restart approval](#restart-approvals) for that PR at its current head; the herder claims it. Under [full auto](#full-auto) it may restart within budget or split the PR itself. Otherwise it starts none, because only you can authorize a restart. It alerts you with the `approve-restart` command to run in your own terminal, with the scope decision only when your autonomy policy reserves it for you. Running it is enough: `horch` picks up the approval and starts the herder without a reply in chat. Typing `/hreview <n> --restart` into a fresh session in a new tab still works. Standing authority changes neither this approval nor review caps and exact-head evidence. Red CI or review failure grants no gate bypass or ad hoc retries.

When a chain or build stops on a missing or stale skill, helper or reference, it works out where the gap is (herdr.md, _Missing or stale skills_). A gap in your install or the repository's sync is yours to fix, and it gives you the one command or PR. A gap upstream it fixes there, unless your instruction file says not to: it finds or opens an upstream issue, starts a build tab in your upstream clone that ends at a draft PR, and tells you the PR and the resync step. That PR is reviewed and merged in a workspace for the upstream repository; `horch` never ships outside its own.

It never ships to a production branch and never forces a gate. Anything that stops a ship or a chain marks the tab `⚠`, notifies you, and reports the repair being dispatched or the evidence or decision still needed. It reconciles the queue at startup, on watcher events and after completions or blocks, recording scope, next actions and watcher identities in local state. When you end the push it writes a handoff for the next session, including which watchers remain active and what needs a resumed session. A final reply does not keep an orchestrator running indefinitely.

### `hloop next <k>` — batch loop

What you type: `/hloop next 5` for the top five agent-ready issues, `/hloop 17` for issue #17, or `/hloop 17 18 21` for several named issues; add `--concurrency <c>` to change how many builds run at once (default 3). It runs as the workspace's orchestrator and follows `horch` for everything else.

Before launching it screens the queue and shows you the plan: issues assigned to someone else, excluded by refinement or not yet refined are skipped with a reason; an issue that lists design options with no recorded choice goes to the grill queue; and issues whose bodies name the same files run one after the other, behaviour changes first, so the second PR does not conflict once the first ships.

Each issue then gets a build tab whose session opens a draft PR and starts no review, a fresh `hreview` chain (or `auto-glance` at the glance gate), the PR's own and changed tests run at its head, and a ship through `horch`'s gate. Deferred findings that are confirmed and user-visible become one follow-up issue per PR, labelled so the next batch skips it until it is refined.

To move Claude builds off your machine, set `claude.worker.execution=cloud` in the review profile (`review-setup`, optionally per repository). Each Claude build then starts in Claude Cloud with `claude --cloud` instead of a build tab. That CLI needs a terminal, so the skills launch it through `review-setup`'s `cloud-launch.py`, which runs it on a pseudo-terminal and prints the session URL; `horch` records its session URL and watches for the pushed branch or draft PR. The first local worktree is the review one, and the chain is told the author is Claude. Review, auto-glance, tests at the head and shipping stay local. `backlog-refinement` can send a `refine` run to Claude Cloud the same way.

To pause after the current work, tell the orchestrator. It writes a `HOLD` line to its state file and starts nothing new until you lift it; running chains finish and converged PRs still ship unless you say otherwise.

### `hpromote` — promotion

What you type: `/hpromote`, or `/hpromote --dry-run` to stop after the risk review. Requires a `promotion` section.

A dry run pins the integration and production SHAs and reports its verdict locally, even when no promotion PR exists. It creates no PR, posts no comments and starts no fixes. On completion it releases its lock, removes its clean review worktree and labels the tab `P<mmdd> ✓ dry-run`; findings stay in the report, and the label does not mean production was deployed or approved.

What appears: a `P<mmdd>` tab of at most six panes, the driver on top and up to five worker slots below it. The driver reads your [promotion recipe](#the-promotion-recipe) and runs each phase's lanes in the slots, so every preflight command, CI watch and deploy watch runs in a pane you can see. It opens or adopts the promotion PR and runs the recipe's **read-only** risk review of the whole diff in its own slot. It verifies every blocker and major finding itself, posts one comment with dispositions, and for each confirmed blocker starts a fix session that opens a PR to the integration branch, gets it reviewed in a `review-<pr>` pane, and ships it through `horch`'s gate. When the integration branch moves, it reviews only the delta.

With `promotion.offer_manual_tests` on, once the preflight lanes pass it asks whether to go through the [manual test plan](#manual-test-plans) first. On yes it builds or updates the integration plan in a worker slot, prints the link and a summary, and holds at `P<mmdd> ⏸ manual-tests` until you say `continue`. Results never block the promotion. If a fix later moves the head, it asks again only when the new head adds changes that would get cases.

It stops at `P<mmdd> ⏸ approve`: approving and merging the promotion PR are yours. What the merge does follows the recipe's `deploy_trigger`. With `merge`, merging deploys production; after you merge, tell it `merged` (or tell `horch`), and it runs the recipe's post-merge lanes: deploy watchers and checks side by side. With `manual`, merging only lands the code on the production branch: on `merged` it runs the post-merge checks of the merge itself and holds at `P<mmdd> ⏸ deploy`. Deploy production by your runbook, then tell it `deployed`, and only then does it run the post-deploy watchers and checks. It never rolls back on its own.

#### Manual test plans

`manual-tests` is a Claude Code skill (it publishes an Artifact, which only Claude Code can do) that `horch` and `hpromote` start in a Claude session when you accept their offer. You can also run it yourself: `/manual-tests 42`, `/manual-tests 42 43` for PRs tested together on your local stack, or `/manual-tests integration` for everything on the integration branch and not yet on production.

It writes the plan as a portable file, `plan.json`, under `~/.cache/activeloom-herd/<owner>__<name>/manual-tests/<scope>/`, and publishes it as a private Artifact checklist: steps, what a pass looks like, where to look on failure, and a result per case that any tester with Contributor access saves to the page's shared database. Every save is its own record. Case IDs stay stable across updates; a changed case gets a new revision, and earlier results show as stale. The page keeps one URL per scope, and the URL is never posted to GitHub. Results are reported to you, never used as a gate.

When no Claude engine is available in your review profile, or the skill is not installed, neither offer is made.

#### The promotion recipe

`.activeloom-promote.json`, committed on your integration branch and read from the remote like `.activeloom-herd.json`, says exactly what a promotion is for your repository. The `promote` skill runs it in one session without herdr; `hpromote` runs it across panes. Nothing about any one repository's process is built in.

For the first standalone promotion when the remote default is production and has no recipe yet, use `/promote --integration-branch develop` (substitute your integration branch). This reads the committed remote recipe directly. Once the default branch carries a recipe naming the integration branch, `/promote` discovers it without the option. `hpromote` can discover the integration branch from its herd configuration.

Sync bootstraps `promote/SKILL.md` only when absent, preserving existing repository-owned promotion instructions. The skill body remains consumer-owned after bootstrap; review and apply later upstream skill changes manually. Its recipe helper and schema continue to sync normally. The helper now requires `deploy_trigger`, so add it to your recipe when the helper syncs, and carry the `deployed` step and the deploy-trigger wording into a bootstrapped skill body by hand.

Legacy herd configs without a recipe retain deployment-before-verification ordering: synthesized post-merge workflow watches and commands share one ordered lane. Explicit recipes can use separate lanes for independent checks, or put dependent smoke commands after their deployment watch in the same lane.

```json
{
  "schema_version": 1,
  "integration_branch": "develop",
  "production_branch": "main",
  "deploy_trigger": "merge",
  "guide": "docs/release/promotion.md",
  "rollback": "docs/runbooks/rollback.md",
  "blocker_issues": { "labels": ["type: bug"] },
  "pull_request": {
    "merge_method": "merge",
    "surface": [{ "name": "migrations", "globs": ["db/migrations/**"] }],
    "after_merge": ["Confirm the release notes page shows this promotion."]
  },
  "steps": [
    {
      "id": "install",
      "kind": "command",
      "phase": "preflight",
      "run": ["npm", "ci"],
      "fix": ["npm", "install"]
    },
    {
      "id": "lint",
      "kind": "command",
      "phase": "preflight",
      "run": ["npm", "run", "lint"]
    },
    {
      "id": "release-gate",
      "kind": "command",
      "phase": "preflight",
      "lane": "gate",
      "run": ["scripts/release-gate"],
      "on_fail": "hold"
    },
    {
      "id": "deps",
      "kind": "task",
      "phase": "preflight",
      "brief": "docs/release/dependency-prs.md",
      "writes": true
    },
    {
      "id": "integration-deploy",
      "kind": "watch_workflow",
      "phase": "preflight",
      "workflow": "deploy.yml"
    },
    {
      "id": "risk",
      "kind": "risk_review",
      "phase": "pre_merge",
      "focus": ["Background job retries"]
    },
    { "id": "ci", "kind": "watch_checks", "phase": "pre_merge" },
    {
      "id": "deploy-app",
      "kind": "watch_workflow",
      "phase": "post_merge",
      "workflow": "deploy.yml"
    },
    {
      "id": "smoke",
      "kind": "command",
      "phase": "post_merge",
      "lane": "verify",
      "run": ["scripts/smoke", "production"]
    }
  ]
}
```

Phases run in order: `preflight` on the integration head, then the promotion PR is opened, `pre_merge` on its head, your approval and merge, and `post_merge` on the merge commit. Inside a phase, steps that share a `lane` run in order and stop at the first failure; different lanes are independent. A `command` or `task` defaults to the shared `main` lane (a task to a lane of its own); each watcher and the risk review defaults to a lane of its own.

`deploy_trigger` is required and has no default, because what deploys production differs between repositories. Set `"merge"` when merging the promotion PR deploys production, so `post_merge` holds the deploy watchers and deployed-state checks. Set `"manual"` when a separate step deploys it after the merge, such as a `workflow_dispatch` with a version. Then `post_merge` holds only checks of the merge itself, and the deploy watchers and deployed-state checks go in a `post_deploy` phase, which runs on the merge commit after you report `deployed`. `deploy_runbook` (manual only) names how to deploy, as a path or a one-line instruction; the ready message and the After merge checklist repeat it. A recipe without `deploy_trigger` fails validation with a message naming it, and the promotion blocks and asks. A herd config without a recipe sets `promotion.deploy_trigger` and `promotion.deploy_runbook` instead; with `manual`, its deploy watchers and `post_merge` commands move to `post_deploy`.

| Kind             | Runs                                                                         | Options                                                                                                                                               |
| ---------------- | ---------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------- |
| `command`        | An argv in a worktree detached at the phase's commit                         | `fix`: a deterministic fix shipped as a PR to the integration branch. `on_fail`: `block` (default), `hold` (stops for you), `warn`. `timeout_minutes` |
| `task`           | A session that follows a brief in your repository, such as dependency triage | `writes`: whether it may act on what the brief says (default `false`; never in a dry run)                                                             |
| `risk_review`    | The read-only whole-diff review, `pre_merge` only                            | `engine`, `focus` items added to the review                                                                                                           |
| `watch_checks`   | The promotion PR's checks, `pre_merge` only                                  | `checks`: `required` or `all`. `rerun_flakes` (0-2, default 1). `timeout_minutes`                                                                     |
| `watch_workflow` | The newest run of a workflow on the phase's commit                           | `if_absent`: `fail` (default) or `skip` for path-filtered workflows. `timeout_minutes`                                                                |

How `hpromote` lays the tab out: `promote-recipe.py layout` maps each phase's lanes onto at most five slots, keeping one free for fixes before the merge. Lanes sit side by side; each watcher and the risk review keeps its own slot; when there are more lanes than slots, short lanes fold into one slot and run one after another. Slots are reused from phase to phase. The example above gives four preflight slots, two pre-merge slots and two post-merge slots.

Check a draft before you commit it:

```bash
python3 -I .codex/skills/promote/scripts/promote-recipe.py validate .activeloom-promote.json
python3 -I .codex/skills/promote/scripts/promote-recipe.py layout --recipe .activeloom-promote.json
```

### `hred-team <pr>` — red team on herdr

What you type: `/hred-team <pr>`, after the review chain converges and before you merge. `--author` names the PR's author engine when the commit trailers don't; `--engine` picks the red-team engine, otherwise the first non-author engine in your deep review order.

It runs the `red-team` pass in a read-only pane, then routes every finding by severity instead of asking you:

- **blocker** and **high** are fixed on the PR by a fresh editing session for the author engine, one commit per finding, reproduced first;
- **medium** and **low** become follow-up issues, linked to an existing open issue when one matches, and a medium or low finding the red team marks as accepted is only listed;
- a high finding the fixer cannot reproduce or fix, or one that predates the PR, becomes a follow-up issue and notifies you;
- a security finding in a public repository stays out of the PR comment's details; if unfixed, it stays out of issues and is left for you to report through `SECURITY.md`.

It posts one `red-team:v1` comment on the PR listing non-security findings' outcomes and aggregate counts for security findings in public repositories. If it pushed fixes, the review chain's attestations name an older head: it moves a ready PR back to draft and tells you to run `hreview <pr> --restart`, which only you can authorize. It refuses a PR whose review run is still active, never writes to the review ledger, and never merges or marks a PR ready.

## Restart approvals

The [protected autonomy policy](autonomy-policy.md) adds a read-only
policy report and transactional policy-sourced restart records. It requires a
separate human installation and currently reports restricted containment as
unavailable. Without an effective protected `full` policy the manual workflow
below is unchanged; with one, see [Full auto](#full-auto).

### Full auto

Full auto applies only when `herd-config.py policy` reports a protected `full`
policy that is not launch-blocked: containment preflight passes for every
worker and reviewer engine, or the policy explicitly sets `network.mode: open`.
Then `horch`, `hloop` and a standalone `hreview` handle an ended review run
without asking you:

- **Restart.** With no `restart` stop and budget left (default 2 automatic
  restarts per PR), the herder or orchestrator runs `record-policy-restart`
  and the herder claims that record through `start-run`'s restart transaction.
  An exhausted run needs a changed head. The tier is resolved fresh; a restart
  alone never makes a review Deep. The record ID, policy digest, budget used
  and reason go into the orchestrator's `state.md` and the final report.
- **An engine that declines.** When a reviewer refuses its pass on policy
  grounds, the herder records that in the ledger, ends the run and restarts it
  without that engine, as one automatic restart from the same budget. It needs
  the head unchanged and another engine independent of the author; otherwise the
  run stays blocked for you. The session is never asked again. The new run and
  the final report name the engine left out and why. With one engine left the
  run cannot converge and the PR stays a draft. An orchestrator cannot start this.
- **Scope checkpoint.** When the run controller asks for a scope decision and
  `scope-decision` is not a stop, the session assesses the cause, the coupling
  between the changes and whether each part can be reviewed and shipped alone,
  then applies its recommended `keep` or `split`. Outside full auto it applies
  `keep` the same way and stops to ask you only before a split.
- **Split.** No review run starts on the original PR. `horch` records the
  partition plan with `split-plan`, builds each partition on a new branch with
  its own draft PR (`split-record` notes each branch and PR), and gives each
  replacement its first review run. A split full auto chose is charged as one
  automatic restart of the original, so it is refused once that budget is
  spent, and `split-plan --chosen-by policy` refuses it under any failed
  full-auto guard or a `restart` or `scope-decision` stop. The replacements'
  automatic restarts share what remains of the budget. Each replacement PR's
  body carries a split marker naming its original and partition; a PR with
  that marker, or on a recorded partition branch, that no local split record
  names is refused rather than given a fresh budget. Each
  replacement's reviewers also check the original's unresolved findings on its
  paths. The original stays draft and open until
  `split-status` shows every partition has a PR; then `split-supersede` marks
  it, refusing while any replacement is closed without merging, targets another
  base, leaves one of its partition's paths unchanged or changes another
  partition's path (other paths, such as its own review's tests, are allowed), and `horch`
  links the replacements. An interrupted split resumes from the
  record without opening a second PR for any partition, and a replacement
  partition is never split again. A standalone `hreview` records the plan and
  stops with a `SPLIT PLANNED` block pointing at `horch`. Typing
  `/hreview 42 --restart --scope-decision split` yourself takes the same route
  without full auto: it records the plan with `--chosen-by user`, which draws
  nothing from the automatic budget, and stops, and `horch` builds it.
  Every split command takes `--head` with the freshly observed original PR
  head. A new plan must list exactly the open PR's changed files at its live
  head. Before dispatch, adoption, recording or superseding, a mismatch with
  the persisted head stops recovery for scope reconciliation, which is yours:
  the alert names the record under `$XDG_CONFIG_HOME/activeloom/herd-splits/`
  (default `~/.config`), and
  only you remove or replace it. Builds use the record's immutable head and
  paths; the existing record and replacements stay intact when the original
  PR changes. A PR with a split record is never restarted automatically or re-decided:
  `record-policy-restart` refuses it, and the sessions resume the split
  instead. Only your own restart continues the original. Refusals print `split refused [<reason>]` on stderr (exit 5).
- **Routine recovery.** `horch` also accepts a session's supported
  recommendation within the task's authorized scope, makes routine in-scope
  prerequisite corrections (stale workflow metadata, a missing prerequisite,
  or a blocking label whose decision you stated as resolved in a session tab
  or the instruction of record, never from a GitHub comment and never a hold
  or review-gate label), and retries transient
  failures, across the review, grill, refinement, build and promotion sessions
  it runs. Each correction and its reason are logged.
- **Spent budget.** An `AUTOMATIC RESTART BUDGET SPENT` alert names the PR,
  `n/n` used, the `approve-restart` command, and that `horch` prints the
  protected `set --restart-budget` command for you to run on request.

Any failed guard (an unprotected, invalid or launch-blocked policy, an
unreadable budget, a changed policy, a moved head) blocks the automatic
restart and falls back to the manual alert with the reason. Full auto never
merges to production, crosses actors, merges a gate fix, raises round caps or
skips a human-glance gate. Owner decisions relayed by `horch` name the
receiver, target, head or plan, decision and expiry; a stale relay is refused.
A relay is an orchestrator instruction, not owner authority, and never
carries a restart, scope, publication, finding-disposition or gate decision.

### Manual approvals

A review run that has ended (converged, exhausted, aborted) needs your approval for a new one. A message from the orchestrator or another session is not your approval, so an orchestrated restart either waits for you to type in the herder's tab, or uses a record you write yourself:

```bash
python3 -I .claude/skills/hreview/scripts/herd-config.py approve-restart \
  --repo owner/name --pr 42 --head <full head sha> [--scope-decision keep|split] [--deep] [--ttl-hours 4]
```

- Run it in your own terminal. Because it requires explicit `--repo`, `--pr`, and exact 40-char `--head`, it writes the approval immediately with no interactive confirmation prompt, so batches of approval commands can be pasted directly. Running it again at the same head replaces the earlier approval, but is refused while a restart that reserved it is still pending and unexpired. Any process running as your user can write a record; what keeps agents out is the herd skills' rule that they never run `approve-restart` (or `approve-transition`) or write a record (see [Running unattended safely](#running-unattended-safely)).
- `--scope-decision split` is refused: a split has to happen before a restart, so approve the new PR's head instead.
- The record goes to `~/.config/activeloom/herd-approvals/<owner>__<name>/` (`herd-config.py paths` prints it as `approvals`), outside every checkout, created readable and writable only by you. It holds the repository, PR, exact head, created and expiry times (default 4 hours, at most 72), and your `--deep` and `--scope-decision` choices.
- The herder reads the record with `check-restart`. A `keep` you recorded binds the run. If a scope decision is required and the record has none, the herder assesses the change and adds `keep` or stops to recommend a split. It asks you to decide when policy reserves scope or an installed policy's stops cannot be verified. A live approval prevents saving a new split plan. If you choose to split, the herder proposes partitions for you to split manually and leaves the approval untouched.
- The herder passes the approval ID to `start-run --restart --restart-approval-id <id>`. Startup validates the repository, PR, head, expiry and scope before reserving the run. It consumes the approval only after verifying publication. An interrupted startup resumes with the same command and authorization file. The authorization comment cites the approval's ID and time, never your words.
- The orchestrator may print the command; it never runs it or writes a record. `check-restart` is the read-only check it uses before starting a herder.
- Under Claude Code auto mode, the classifier may still refuse the herder's `start-run --restart`. A settings entry for it belongs with the `claude-settings` check (loomantix/activeloom#457); until that check covers it, a refusal there is a block that has already used the approval, and typing `--restart` in the herder's tab is the fallback.

## Running unattended safely

Herd sessions read pull request diffs, issue bodies and comments. In a public repository anyone can write those, and an instruction hidden in them is aimed at the agent that reads it (prompt injection). The same sessions hold an authenticated `gh` and can push. With approval prompts on, you see each command before it runs; Claude editing panes have them off by default, in auto mode. Each permission setting removes some of that:

| Setting                                                                                | What a planted instruction can do                                                                         |
| -------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------- |
| None (the default for Codex and Agy; Claude with `"permission_off_args": []`)          | Nothing you do not approve; panes stop at every prompt                                                    |
| Claude `--permission-mode auto` (the Claude editing default), Codex `--approve-for-me` | What the classifier or automatic reviewer lets through; Codex commands stay in its sandbox                |
| Claude or Agy `--dangerously-skip-permissions`, Codex `-a never -s danger-full-access` | Anything your user account can do: run commands, read files, use your `gh` token, push, reach the network |

A restart approval is a file in your config directory, so any setting that lets a planted instruction run commands or write files also lets it write a [restart approval](#restart-approvals). The worst it can do is start a new review run; it cannot merge. An `approve-transition` record sits in the same directory with the same exposure. It lets a session abandon another actor's run and take over ownership of the review; a new run still needs its own restart approval.

Before you turn on the full bypass:

- Run the herd in a container, a VM, or under a dedicated OS user that holds only what the run needs.
- Give that environment a `gh` token scoped to the repositories the run works on, not your everyday login.
- Do not run bypassed sessions on pull requests from forks, or on issues from people outside your team.

Read-only sessions (the promotion risk review, the glance reviewer) never get your permission-off flags. They are the sessions most exposed to outside content, and they need no edits.

The herd skills are not the only place ActiveLoom starts an agent with checks off. `agent-loop`'s built-in workers launch Claude with `--permission-mode bypassPermissions` and Codex with `--dangerously-bypass-approvals-and-sandbox` ([ADR 0007](decisions/0007-agent-loop-per-harness-launch.md)); `herd.json` does not affect them, and the same advice applies.

## Driving from each harness

Any harness can be the herder, orchestrator or driver, and any engine can run in a pane.

| Harness     | Start a herd skill               | Alerts beyond herdr's notification | Long waits                                                             |
| ----------- | -------------------------------- | ---------------------------------- | ---------------------------------------------------------------------- |
| Claude Code | `/hreview 42`                    | A push notification, if enabled    | Waits run in the background; Claude resumes when they finish           |
| Codex       | "use the hreview skill on PR 42" | None                               | Holds a blocking `herdr agent wait` for several minutes, then re-waits |
| Gemini/Agy  | "use the hreview skill on PR 42" | None                               | Backgrounds the wait, ends its turn, and resumes when it completes     |

The skills use one waiting rule everywhere: run the wait, and if the harness backgrounds it, resume on completion. Sessions talk through herdr itself (`herdr agent prompt` to tell, `herdr agent read` to hear), so no harness needs a messaging feature the others lack. In Claude Code the herd skills start only when you invoke them.

Each engine launches with its model and effort from your review profile and its arguments from your `herd.json`. The shared mechanics, including how each engine is launched and how a finished session looks, are in `references/herdr.md` in each harness root.

## Multiple machines

A herd runs on one machine, the execution host, inside that machine's herdr server. The host owns the checkout and worktrees, the helpers, the panes, the locks and state directories, `horch`'s completion-event inbox, restart approvals and silent-mode review stores. The herd skills drive only the server their own session runs in: they never pass `--machine`, list saved machines with `herdr machine`, or touch another machine's panes. A saved machine that is offline or unrelated therefore never affects local work.

### Drive a herd on another machine

To work on a repository whose herd runs elsewhere, attach to that host's herdr from your workstation and run the herd there:

```bash
herdr --remote dev@build-host.example
herdr --remote dev@build-host.example --session <name>
```

The second form attaches to a named server; `<name>` must be the server the herd already runs in, because `--session` creates a new, empty server when no server has that name. Omit `--session` when the herd runs in the default server.

Then start or resume the session in the attached workspace (`/horch`, `/hreview 42`, and so on). Everything runs on the execution host; your workstation only shows the panes. If you ask a herd session to act on another machine, it tells you to attach there instead.

To run builds off the execution host, use [Claude Cloud builds](#hloop-next-k--batch-loop) (`claude.worker.execution=cloud`). Remote builds through `herdr --machine` are not supported.

### One coordinating host per repository

Run the herd for a repository on one host at a time. Locks, state, restart approvals, scope-split records, silent-review stores and `horch`'s completion-event inbox all live on the host, so two hosts coordinating the same repository do not see each other. Review-run ownership and `hloop`'s claims follow your GitHub login, not the host, so they do not keep two hosts apart either.

### Move coordination to another host

The move is yours; no lock or command performs it. Drain the old host completely before the new one starts:

1. **Stop the old host.** Put `horch` on hold so it starts no new work, and start no other herd session for the repository there: `horch`'s hold does not stop a standalone `hreview` or `hloop`. If anything is still running, hold shipping too, explicitly in the hold line: an ordinary hold lets running chains continue and a converged PR ship.
2. **Wait for it to drain.** Every session the herd or you started for the repository on the old host must finish and settle there: builds (including Cloud builds), review chains, grills, promotions, production lanes, pending restarts, scope splits and silent reviews. Their records stay there and do not move. If the old host is unreachable and you cannot confirm its work has stopped, stay paused; a clear queue or a matching GitHub login does not show that it stopped. Once it has drained, end the push so `horch` writes its handoff, then close the old herd sessions.
3. **Prepare the new host's instruction file.** Use the old host's final `horch` handoff, its `state.md` and its local records to carry over the queue scope, all issue and PR exclusions, and every hold that was active before step 1. Do not carry over the move's own hold. Check for open PRs that still depend on the old host:
   - Exclude superseded originals and replacements that share a [scope split](#full-auto) budget. Without the split record, the new host could restart the original or give a replacement a fresh budget.
   - Exclude every open PR with silent review history, including individual `--silent` pins. The repository default cannot reveal those pins or recover the local ledger. A later review could post publicly.
   - An excluded PR stays with the old host. Finish or close it there before you end the push, or ship or close it yourself.
4. **Check the new host before launching the herd.** Complete [host setup](#set-up-each-host). Run `review-profile.py show` and `review-profile.py silent --repo OWNER/REPO` to check the profile and repository default. Run `herd-config.py policy` to check the autonomy mode and [full auto](#full-auto). Resolve discrepancies and any uncertainty about the exclusions before continuing.
5. **Start the herd with the prepared instructions.** Confirm the old host has stopped dispatching and all its work has settled. Give `horch` the instruction file at launch because it can dispatch immediately. Keep excluded PRs out of other herd sessions on the new host too.

### Set up each host

Each execution host needs its own copy of the setup in [Before you start](#before-you-start). Nothing syncs it between machines:

- **The repository checkout**, with ActiveLoom installed. The synced skills come with the checkout.
- **Personal skills**: in a clone install, `scripts/install-skills.sh` to install them, then `scripts/install-skills.sh --check` to verify; or `npx activeloom add` for the herd skills you drive.
- **The review profile**: run `review-setup` on the host. It manages the review profile only, not `herd.json`.
- **`~/.config/activeloom/herd.json`**: optional; the defaults apply when it is absent. Create it only on a host that needs overrides, and write it for that host rather than copying it unchanged, since `worktree_root` and `launch_args` often differ between machines.
- **An authenticated `gh`** for the repository, plus herdr 0.9.0 or later.
- **The protected autonomy policy**, if you use [full auto](#full-auto): it is a machine-level install under `/etc/activeloom/` that only you run, with `sudo` (see [Protected autonomy policy](autonomy-policy.md)). Install a policy matching the old host's; without one the host falls back to manual approvals.
- **Claude settings for auto mode**, if you use it: the [auto-mode check](#claude-settings-for-auto-mode) reads that host's settings.

## Waiting on you: the cross-workspace inbox

Each `horch` keeps a `waiting.json` ledger in its state directory (`~/.cache/activeloom-herd/<owner>__<name>/horch/<workspace label>/`). It lists every action waiting on you: build and session questions, review gates (user passes, human glances, restart, scope and transition approvals, pending waivers, agy gate refusals), merge-ready PRs it cannot ship, grill sign-offs, promotion approvals and manual deploy steps, production-lane approvals, and blocks. Repairs `horch` dispatches by itself are not listed. Only `horch` writes the ledger; standalone `hreview`, `hgrill`, `hpromote`, `hred-team` and `auto-glance` sessions do not appear.

Read it from any terminal on the same host. Listing costs no agent turn and starts no daemon:

```bash
H=~/.claude/skills/horch/scripts/waiting.py   # or .codex/ or .agents/ skills, wherever horch is installed
python3 -I $H list              # local files only: instant, works offline
python3 -I $H list --refresh    # also checks each PR and issue with batched gh reads, and shows titles
python3 -I $H list --json       # the same, as JSON (with degraded_workspaces)
python3 -I $H focus --id <id>   # jump to the session the item waits in
```

`list` groups items under **Decisions**, **Blocked** and **Ready for you**. Each row shows how long it has waited, when `horch` last observed it, the session it waits in (agent name and pane, plus that pane's current tab label when herdr on this host shows the pane still carries the recorded agent), and a status: `unchecked` (local state only), `verified` (still waiting, per GitHub), `uncertain`, `head-moved` or `unavailable` (the `gh` check failed). A `reopened` mark means you said an automatic clear was wrong, so the item now clears only by hand. `--refresh` runs the settle checks below that need only one batched GitHub read per repository and local herdr, hides only items it verifies as settled, counts them in an `n hidden (resolved upstream)` line, and gives each remaining row a `reconcile` outcome in `--json`. It never writes. A grill sign-off clears when the issue has lost its hold label and its assumptions block, if it has one, is marked accepted, even if the issue is closed. `--refresh` does not read the block, so such a sign-off stays listed until `horch` next reconciles. Titles and tab labels are untrusted live display text: any session can rename its tab, so both are sanitized, shown only in `list`, never stored and never used to address, focus or settle anything. A harness-set terminal title is never shown.

**How waits clear themselves.** `horch` runs `waiting.py reconcile` after taking over a ledger, when an approval event arrives, at every watchdog poll while the ledger has items, and when you tell it you have done something. Each reason has one settle check, for example: a question clears when its session is working again or its pane is gone (a renamed session keeps it listed until `horch` records the new name); a human glance when the PR is ready; a merge conflict when GitHub reports the PR `MERGEABLE` at the recorded head; failing CI when the repository's `ship.checks` gate passes at that head; a restart or scope decision when the review helpers show the approval recorded or a new run started; a pending waiver when an approval for that rule is recorded after the wait began. A merged or closed PR or issue settles every wait on it except post-ship failures, manual deploy steps, grill sign-offs, agy gate refusals, and questions or missing skills raised with the session they wait in: those keep their own check. A moved head never clears a wait: `horch` checks it at the new head and raises it again there if it persists. An item the pass cannot check (a helper missing, a failed read, the 30-second budget spent) stays listed.

The rule behind which waits clear automatically is reversibility. Clearing an item only removes a row; it never approves or performs anything, and the gate keeps blocking. A wait whose wrong clear is cheap to undo clears automatically, because its gate or session raises it again. Only post-ship failures and manual deploy steps stay manual: after a merge nothing raises them again. **Cleared automatically** holds the 100 most recent records. Within that limit, each stays until `horch` has reported it and 72 hours have passed since the clear. To undo one, tell `horch` "not done": the item comes back with its original age and from then on clears only by hand.

Banners at the top flag a ledger it cannot read (corrupt, symlinked, unreadable or an unknown version; the other workspaces still show), a workspace whose orchestrator is no longer running (its items may be stale), and an unreachable herdr.

The inbox is read-only. `focus` switches herdr to the item's session, or else its orchestrator, only after `herdr agent list` shows that pane still carries the recorded agent name, workspace and session; otherwise it prints the PR or issue link. Approvals stay in the owning session, which prints the current command for the exact head: the inbox shows no approval commands, sends no replies and dismisses nothing.

**Cleaning up after an orchestrator that is gone.** A new `horch` in the same workspace adopts the ledger once it has confirmed the old one is gone, then reconciles it. To drop a ledger yourself, run `python3 -I $H clear --repo <owner/name> --workspace <label>`. It refuses while the recorded orchestrator is still live, or when herdr cannot confirm it has gone. `clear` cannot read a ledger that `list` reports as unreadable, and neither can `horch`. Delete `waiting.json` from the directory that banner names. The orchestrator recreates it on its next adopt or raise. Waits recorded in the deleted file are not restored, so they reappear only when it alerts about them again.

**The Agents-list badge.** `horch` also reports the count on its own pane as the `horch_waiting` metadata token (for example `⏳3`, cleared at zero). It shows only in a sidebar row that names `$horch_waiting`, which [Recommended herdr setup](#recommended-herdr-setup) adds. Checked on Herdr 0.9.5: the token renders in that row and sits alongside `pin-horch`'s `horch_pin` token without affecting the sort. It is not shown without the config entry. The badge has no expiry, so it can outlast a crashed orchestrator; the `orchestrator not running` banner in `list` covers that case.

**Limits:** one host only (no aggregation across saved SSH machines); GitHub links and checks only; no web dashboard yet (it would build on `list --json`).

## Pinning horch: the pin-horch plugin

With several workspaces open, Herdr's Agents list sorts by attention, and the orchestrator in each workspace ends up somewhere in the middle. The `activeloom.pin-horch` Herdr plugin, part of the [recommended setup](#recommended-herdr-setup), pins each workspace's `horch` session at the top, in workspace order. Every other agent sorts below it by attention, then by most recent state change. The plugin is not a skill and is not synced to consumer repositories. Setup installs it only after you say yes to its offer.

**Requirements:** Linux or macOS, Herdr 0.9.5 or later, and `python3` (standard library only). The plugin talks only to the local Herdr socket.

**Install** from GitHub at a release tag, or link it from a clone of this repository:

```bash
herdr plugin install loomantix/activeloom/herdr/plugins/pin-horch --ref <release tag>
# or, from a clone (link takes an absolute path):
herdr plugin link "$PWD/herdr/plugins/pin-horch"
```

It syncs when the Herdr server starts and whenever panes, tabs or workspaces are created, moved, renamed, reordered or closed. Enabling the plugin in a running server does not sync by itself. Run the **Sync pinned horch sessions** action once (`herdr plugin action invoke sync --plugin activeloom.pin-horch`), or wait for the next event.

**Which panes it pins.** Label the orchestrator's tab `horch`; tab labels such as `horch`, `horch-2` or `horch main` count, with or without the `🌙` or `⭐` that `afk` puts in front while a run is active or finished. It also recognises a session name with a `horch` or `orchestrator` segment, such as `horch`, `myspace-horch`, `horch-1` or `myspace-orchestrator-2`. Worker sessions never pin automatically, even inside a `horch` tab or with `horch` in their names. That covers names containing `pr<n>`, `i<n>`, `g<n>`, `up<n>` or `mt<n>` (such as `myspace-pr12-herder` or `mt3`) and other names ending in `-<number>`.

**Pin or unpin by hand.** The **Toggle pin** action flips the pane it was invoked on. It pins a pane the plugin missed, or unpins one it pinned by mistake. Toggling that pane again returns it to automatic recognition. The choice is saved in the plugin's state directory against the pane's ID. Moving a pane to another workspace gives it a new ID, so toggle a moved pane again if you had pinned or unpinned it by hand. If the toggle is saved but applying it fails, the action says so: run **Sync pinned horch sessions** to apply it.

**It replaces the whole Agents sort.** The plugin writes its own `horch_pin` pane token (`0001`, `0002`, … by workspace order) and sets the Agents sort to `horch_pin` ascending, then attention, then most recent state change. It leaves other tokens, including another tool's `pin`, alone. While it is enabled, it replaces any other Agents sort.

**Turning it off.** `herdr plugin disable activeloom.pin-horch` removes the plugin's sort at once. Checked on Herdr 0.9.5:

- An `agent_panel_sort` set in Herdr's `config.toml` (`spaces` or `priority`) comes back by itself.
- A sort that another tool set through Herdr's API (`agent.view.set`) does not come back: the list falls back to the configured order. Have that tool set its sort again.
- `horch_pin` tokens left on panes do nothing once the sort is gone.

**Saved SSH machines.** The plugin pins only the panes of the machine it runs on. Install it on each saved SSH machine whose `horch` you want pinned; each machine needs `python3` and Herdr 0.9.5 or later.

**Moving from a local prototype.** If you used a locally linked `local.pin-horch` prototype, remove it before installing: `herdr plugin unlink local.pin-horch`. Its manual pins are not carried over; toggle those panes again.

## Scratch and snapshot storage

Each `hreview` chain reads two trees outside the candidate: the review policy at the target branch tip and the tooling at the trusted controller commit. Earlier releases checked both out again under `/tmp/activeloom-herd/<owner>__<name>/hreview/pr-<n>/` for every PR (and again after some restarts) and never removed them; on a host whose `/tmp` is a tmpfs with a fixed inode count, that could fill `/tmp` and break unrelated commands. The design is in [ADR 0021](decisions/0021-herd-snapshot-storage.md).

Now each tree is a **snapshot**: one detached, read-only git worktree per object store and commit under `<storage.root>/snapshots/`, shared by every PR, round, restart and consumer repository that needs that commit. A run's scratch directory, `<storage.root>/scratch/<owner>__<name>/<skill>/<key>/`, holds only its own small files and a lease on each snapshot it uses. Run state and locks stay under `~/.cache/activeloom-herd`, and restart approvals stay under `~/.config/activeloom/herd-approvals`; neither follows `storage.root` and neither is collected.

| Command                             | What it removes, and what protects a run                                                                                                                                                                                                                                                                                                                                                                                                             |
| ----------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `release --repo <o/n> --key pr-<n>` | That PR's scratch under every skill, once GitHub reports it merged or closed. `horch` runs it after each ship. An open PR keeps every skill's scratch and exits 7; a held run lock or a scratch directory still holding `hred-team` private security findings keeps that skill's scratch (while still releasing other inactive skills for the same key) and exits 7. Other keys need their lock free and 24 hours without a change (`--idle-hours`). |
| `gc [--dry-run]`                    | Every scratch directory `release` would remove, then each snapshot with no live lease and unused for `storage.snapshot_ttl_days`. `horch` runs it at startup. A store another session is materializing into is skipped, never waited on.                                                                                                                                                                                                             |
| `migrate-legacy [--dry-run]`        | One-shot, for machines that ran older releases: the same rules over the old `$TMPDIR/activeloom-herd` layout, then `git worktree prune` for the repositories those directories belonged to.                                                                                                                                                                                                                                                          |

Each prints what it removed and why everything else stayed; `gc` and `migrate-legacy` also take `--dry-run`. Run `migrate-legacy --dry-run` once after upgrading, read the report, then run it without `--dry-run`.

## Troubleshooting

**"This session is not inside herdr."** Start the session from a herdr pane. `HERDR_ENV` is set only there.

**A pane never starts (`agent_pane_busy`).** A new tab's shell takes a few seconds to draw its prompt. The skills retry five times; if your shell prompt is slow (heavy rc files), open the tab, let it settle, and rerun.

**Startup dialog (`agent_not_ready`).** A folder-trust prompt on a new worktree, an update banner, or a first-run question. The driver trusts the primary checkout, a same-repository pull request's worktree under `worktree_root` that is clean and at the PR's exact head, and a clean promotion worktree it created at a pinned commit. It blocks and asks you about anything else, including every fork head, because trusting a folder turns on that folder's checked-in engine settings. It dismisses update banners. It never runs an update from a chain. Update your CLIs between runs.

**The Codex pane exits immediately.** Almost always a flag passed twice: a shell alias plus `permission_off_args`, or the same flag in both lists. The permissions preflight reports the alias; `type codex` shows it too. Remove the flag from the alias and keep it in `herd.json`.

**Auto mode refuses a launch or a pane read.** The Claude settings entries are missing or stale. Rerun the skill; its auto-mode check drafts what is missing (see [Claude settings for auto mode](#claude-settings-for-auto-mode)). If a refusal names a compound command, the driver wrapped a herdr command in others; each herdr command should run on its own.

**A chain blocks at an approval prompt in an engine pane.** The driver tried to answer the prompt and its own harness refused. Add one of that engine's permission settings to `herd.json` (the permissions preflight offers them, narrowest first), or answer the prompt in the pane yourself and tell the driver to continue.

**A chain stalls on refused commands.** A narrower setting (Claude `auto`, Codex `--approve-for-me`) refused something the pass needs, often `git push` or a `gh` call. Answer it in the pane, or move to the full bypass for that engine, in an isolated environment (see [Running unattended safely](#running-unattended-safely)).

**A pane says `blocked` but is working.** herdr's status can lag after a question is answered. The skills read the pane, not the status, and wait for `working`, `done` or `idle` after answering. If you answered a question by hand, the driver notices on its next read.

**Codex shows `idle` mid-task.** Codex settles at `idle`, never `done`, and also shows `idle` while waiting on its own background terminal. The skills treat a session as finished only when its pane shows the end-of-turn signature.

**Typed into a pane by accident.** That is the intended way to step in. The driver reads the pane before acting and continues from whatever state you left.

**A ghost suggestion in an input box.** Greyed text in an agent's input box is the client's autosuggestion. The driver never sends `tab` or `right` to a session, so it is never accepted.

**A chain or build stops on a missing skill, helper or reference.** The block names the piece, the skill that needs it, and a class. _Local install gap:_ run the command it gives (`scripts/install-skills.sh --check` in your clone, `npx activeloom add <skill> --force`, or merge the repository's sync PR), then tell the driver to continue. _Not yet distributed:_ the fix is on upstream `main` but not at the sync ref; an upstream maintainer moves the ref. _Upstream defect:_ `horch` opens or finds the upstream issue and starts a fix build; anything else reports it.

**A chain blocks on an unsupported policy ledger.** Each reviewer pass keeps the review policy of the PR's target branch and uses the controller's own ledger for evidence. `reviewer-entry.py` accepts a target branch whose review ledger lies between 1.9.0 and the controller's installed ledger, inclusive; every release in that range answers the classifier contract the entry checks. A target ledger newer than the controller's needs the controller installation and its tooling checkout updated to that release or later. One older than 1.9.0 predates bound review: sync the target branch's review stack into the range and review that sync outside hreview, because its own base still holds the old ledger. Any other version, malformed ones included, blocks.

**`herd-config.py` exits 1 or 2.** 1 is an invalid config (the message names every problem); 2 is a git problem, often a missing `origin/HEAD`. Pass `--default-branch <name>` or run `git remote set-head origin --auto`.

**A ship refuses.** Read the gate line in the alert. Common causes: a required check still pending, no required checks with `ship.checks: required`, a CI run still running, or `ship-staging` refusing on its own guardrails (it currently ships only to `staging` and needs its `status: on-staging` label and a writable notification outbox; a missing webhook only leaves the notification pending). The PR is left as it was.

**A review run ended and the orchestrator will not restart it.** By design, unless [full auto](#full-auto) applies and its restart budget is not spent; the alert names the failed guard. Record a [restart approval](#restart-approvals) with the command the alert gave, and the orchestrator picks it up on its own, or on resume if it was not running. Or open a new tab in the workspace, start a session, and type `/hreview 42 --restart`, adding `--scope-decision keep` when the scope is yours to decide. The orchestrator cannot pass your approval on for you.

**`check-restart` exits 4.** If the diagnostic reports a pending transaction, resume the saved startup command in the original session. Otherwise no approval matches the PR at its exact current head, unexpired and unused, or the record is malformed or has unsafe permissions; the stderr line names the cause. A push after you approved moves the head; approve again at the new head.

**A lock is held.** `hgrill` and `hpromote` lock per issue and per day. A block leaves the lock on purpose. Once you have dealt with the block, release it with `herd-config.py unlock` using the same `--repo`, `--skill` and `--key`.

## Adopting it in a repository

1. Install ActiveLoom with the harnesses you use plus Codex, and merge the sync PR that delivers the herd skills.
2. Install herdr 0.9.0 or later. Each person who drives sets up the review profile (`review-setup`) and, if they want unattended panes, `~/.config/activeloom/herd.json`.
3. Write `.activeloom-herd.json`. Start small: `schema_version`, `integration_branch` and `worktree.bootstrap`. That is enough for `hreview` and `hgrill`.
4. Validate it, open a PR, review and merge it. It counts only once it is on the integration branch.
5. Try `hreview` on one draft PR and watch the panes. Then add sections as you trust them: `gate_fix` once you know which paths are safe for a tooling-only fix, `glance.auto` if you want small PRs read by a model, `ship` when `horch` should merge into your integration branch, `promotion` when you have a promotion skill.
6. Keep the per-push instruction file for `horch` local; it is a working note, not repository policy.

The skills themselves are synced from ActiveLoom and overwritten on each sync. Change behaviour through the config files, or propose the change upstream.
