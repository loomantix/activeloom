# Sync from upstream

ActiveLoom distributes selected Claude Code, Codex, and Gemini/Agy harness files plus shared targets from one upstream. Consumer repositories receive update proposals through a scheduled GitHub Action; the CLI also installs files locally. This page defines the sync and ownership contract. Start with [Getting started](getting-started.md) for installation or the [agent entry guide](agent-guide.md) for task selection. The root `scripts/sync-targets.yml` is authoritative; separate installs from imported engine trees are not required.

## What flows where

The single-source-of-truth list is [`scripts/sync-targets.yml`](../scripts/sync-targets.yml) — it lives in the **upstream** repo (this one, or a fork). Consumers don't author it; they only opt out of specific entries via `skip_targets` in `.activeloom-config.yml`. Each entry maps a file in the upstream repo to a destination path in the consumer, optionally with placeholder substitution (`<<KEY>>` form) resolved from the consumer's `.activeloom-config.yml`.

The manifest emits **one target set per harness plus one harness-independent `shared:` set**. A consumer receives the shared set plus the sets of every harness it names in its config's `harnesses:` list — so a repo that only runs Codex never sees a `.claude/**` write, and one that runs all three receives exactly what three separate upstreams used to deliver. Each harness declares a `root` (the prompt directory it owns) and its `targets`.

Harnesses are processed in manifest declaration order. That matters in exactly one place: a `create_if_missing` destination shipped by more than one harness is bootstrapped by the first declared harness and preserved by every later one.

A target with `delete: true` removes the destination from the consumer instead of writing to it (and prunes any empty parent directories). Use this to retire a previously-synced file across all consumers. When a later copy target in the same set writes the same destination, which reissues a retired path with new content, the delete leaves the file in place and the copy replaces it, so a sync that is already up to date removes nothing.

A target with `create_if_missing: true` bootstraps the destination on first sync and leaves it alone thereafter. Use this for files that consumers are expected to customize after creation (starter scaffolding, per-consumer configuration). On first creation, required substitutions are still validated and the sync hard-fails if any are missing — same contract as any other copy target. On subsequent syncs the engine short-circuits before substitution, so substitution values declared by the manifest don't have to remain present in the consumer's `.activeloom-config.yml` once the file exists. Mutually exclusive with `delete`.

A copy target with `forge_sources` maps a non-default forge to the upstream file copied in place of `source` when the consumer's `.activeloom-config.yml` sets that `forge:` (ADR 0022: prompts render per forge, so a consumer carries one forge's prose). For example, a `forge: gitlab` consumer receives `<root>/forges/gitlab/skills/critique/SKILL.md` at `<root>/skills/critique/SKILL.md`. `source` stays the GitHub file, and it is the name `skip_targets` matches. A consumer without `forge:` receives `source`; the installer writes `forge: gitlab` for a detected GitLab remote.

## CI flow (consumer-side workflow)

Each consumer repo drops in **one** `.github/workflows/sync-from-upstream.yml` (copied from [`sync-from-upstream.yml.template`](../.github/workflows/sync-from-upstream.yml.template), with `UPSTREAM_REPO`, `PR_BASE_BRANCH`, and the secret names filled in), however many harnesses it runs. Before sync-v2 the file was copied once per upstream and each copy passed its own `--config`; now the harness list lives in the consumer config instead. On its daily cron + `workflow_dispatch`, the workflow:

1. Clones the upstream repo at the pinned `UPSTREAM_REF` tag (defaults to `sync-v2`), with history for the Agy surface compatibility check.
2. Runs [`scripts/sync-engine.py`](../scripts/sync-engine.py) against the consumer working tree.
3. If the working tree changed, opens a PR titled `Sync from <upstream-repo>`.
4. Closes any prior open sync PR — humans either merged it or rejected it; the workflow doesn't accumulate stale sync PRs. The closed PR's review comments persist on GitHub; only the head branch is deleted.

A reviewer merges the PR; once merged, the next `git pull` on a developer's machine surfaces the changes.

### Tag advancement (the gate that ships)

Migrated consumers track a tag (`sync-v2`), not `main`. So an unintended push to upstream main does NOT propagate. Ship reviewed content updates by advancing that tag. `sync-v1` is retained as a frozen historical pin; the cutover is complete and no consumer tracks it.

The shared `.github/workflows/review-glance-label.yml` is synced verbatim from
this repository. Its Node 26 selection is intentionally inline: the workflow
runs against the consumer's base commit with a sparse checkout of classifier
scripts, and cannot depend on a consumer runtime file. Consume updates through
the normal sync PR after the approved distribution ref advances, with that
workflow listed in `allow_sensitive_writes` and absent from `skip_targets`.
Until the consumer PR merges, `pull_request_target` still executes the base
workflow; a green label job on the update PR does not validate the new runtime.

```bash
# in the upstream repo, on main, after merging changes you want to ship
scripts/require-regression-green.sh <commit-sha>
git tag -af sync-v2 -m "Retag sync-v2 to <reason>" <commit-sha>
git push --force-with-lease origin sync-v2
```

`require-regression-green.sh` first checks that the proposed commit's pinned Agy surface matches all three harness ledger versions, then fails unless the Regression workflow succeeded at exactly that commit. Routine CI runs only the fast lane and path-selected integration modules, so a green `main` is not evidence that the complete suite passed; if no run exists, start one with `gh workflow run regression.yml --ref main` and wait for it. See [Testing architecture](testing.md).

The bootstrap sync workflow templates also check the upstream pin before syncing.
Existing consumers do not receive template edits automatically; they rely on the
upstream CI, publication, and distribution preflight gates until their workflow
is updated separately.

The `--force-with-lease` is required and intentional — it asserts the tag's previous SHA so a concurrent retag from another maintainer fails loudly rather than silently clobbering. The annotated message documents the cumulative changes since the previous retag.

#### Why the tag suffix is a protocol version, not a content version

The suffix pins the **sync protocol** — the manifest schema, the substitution syntax, and the on-disk contract between this engine and consumer trees. A protocol bump requires a coordinated migration: consumers stay on their frozen protocol tag until their engine and workflow understand the new version, then update `UPSTREAM_REF` explicitly.

For ordinary content advances on the v2 protocol — adding a new file to the sync surface, retiring a stub, or fixing typos in a synced doc — advance the existing `sync-v2` tag. Do not advance `sync-v1` to a v2 commit or create a new protocol version for a content-only change.

In practice: `sync-v1` was the active tag from the protocol's introduction until the manifest grew its `harnesses:` layer and the three per-harness consumer configs became one. That change is engine-breaking in both directions — a sync-v1 engine reads the new manifest as zero targets, and this engine rejects a flat `targets:` list by name — which is what the protocol pin is for. `sync-v1` stays frozen at the last pre-restructure commit and is kept as the historical anchor for that protocol, not as a live route — every consumer now pins `sync-v2`. A future protocol break repeats the pattern with a new suffix rather than reusing this one.

### Kill switch

`SKIP_UPSTREAM_SYNC` repo variable disables the sync without editing the workflow:

```bash
gh variable set SKIP_UPSTREAM_SYNC --repo <consumer-repo> --body=true
# … later, to re-enable:
gh variable delete SKIP_UPSTREAM_SYNC --repo <consumer-repo>
```

Use it if upstream is in a known-bad state, or when temporarily stopping syncs during an emergency consumer-side patch (see below).

## Handling emergencies (consumer-side hotfix)

The sync model assumes consumer files are mirrors of upstream's canonical versions. If a consumer needs to hotfix a synced file (CVE in a workflow, urgent reviewer-instruction tweak, etc.), the next sync would normally REVERT that fix. Two-step escape:

1. **Add the file to `skip_targets` in `.activeloom-config.yml`** so sync stops touching it:
   ```yaml
   skip_targets:
     - .github/workflows/<file>.yml
   ```
2. **Apply the hotfix** to the consumer's copy of the file in a normal PR.
3. **Fix forward in upstream.** Open a PR against the upstream repo with the real fix. Once it lands and a new `sync-vN` tag ships, remove the file from `skip_targets` to resume sync.

The "fix forward in upstream first" rule is the only sustainable shape — the sync mechanism cannot reconcile parallel divergent histories, and `skip_targets` is the only legitimate way to pause it for a single file.

## Dev-side flow (`install-skills.sh`)

Each harness reads a user-level skills directory alongside the per-repo copy. Symlinking the upstream checkout's skills into those directories means **`git pull` in the upstream clone updates every skill instantly** — no per-repo PR-merge round-trip for the developer's own tooling.

```bash
cd <your upstream clone>
git pull
./scripts/install-skills.sh                 # every harness found on this machine
./scripts/install-skills.sh --harness codex # one harness
./scripts/install-skills.sh --force         # replaces existing entries (backed up)
./scripts/install-skills.sh --dry-run
./scripts/install-skills.sh --check         # after a pull: anything not installed or stale?
```

A pull can add a skill that linked skills already call; `--check` names it, the skills that require it ([`scripts/skill-requires.txt`](../scripts/skill-requires.txt)), and the fix, and exits 1. The script also links each harness's support files (`references/`, `agents/`, `REVIEW_WORKFLOW.md`, …) beside the skills directory, never replacing an existing file.

The script reads `root`, `home`, `skills`, and `cli` from each entry under `harnesses:` in `scripts/sync-targets.yml` and symlinks `<upstream>/<root>/skills/<name>` → `~/<skills>/<name>`:

| Harness  | Source           | Destination                        | Override            |
| -------- | ---------------- | ---------------------------------- | ------------------- |
| `claude` | `.claude/skills` | `~/.claude/skills`                 | `CLAUDE_SKILLS_DIR` |
| `codex`  | `.codex/skills`  | `~/.agents/skills`                 | `CODEX_SKILLS_DIR`  |
| `gemini` | `.agents/skills` | `~/.gemini/antigravity-cli/skills` | `GEMINI_SKILLS_DIR` |

`--dest <id>=DIR` overrides one destination and wins over the variable. A harness's optional `legacy_skills` names an older directory it still reads (`~/.codex/skills` for Codex); the script prunes dangling links into the checkout there and reports live ones, but never installs into it. Adding a harness to the manifest is enough for the script to install it; `cli/lib/detect.js` mirrors the same table for `activeloom add`, enforced by `tests/cli/harness-table.test.js`. Per-harness setup, including the Antigravity app and IDE directory, is in [Getting started](getting-started.md#installing-from-a-clone). Choose models and effort per engine with `review-setup` or `activeloom review-config` ([Review profile](getting-started.md#review-profile)).

The CI flow still keeps the in-repo copies in sync — those copies are what teammates without the global install (and CI contexts) use.

## `.activeloom-config.yml` schema

Each consumer repo has one `.activeloom-config.yml` at the root. It declares which harnesses the repo runs, supplies substitution values for templated targets, and carries the gates that bound what the sync may write:

```yaml
# Which harnesses this repository runs. List form when you need no
# per-harness overrides…
harnesses: [claude, codex]

# …or mapping form when you do. An empty entry means "this harness, under
# the top-level gates".
harnesses:
  claude:
    allowed_destinations:
      - .claude/**
      - agent-loop-instructions.md
  codex: {}

# A harness `allowed_destinations` REPLACES this list for that harness — it
# does not extend it. Declare the top-level list too: it is what governs the
# shared target set and any harness that declares none. Leaving it out is the
# migration fail-open, under which those scopes may be written anywhere.
allowed_destinations:
  - .claude/**
  - .codex/**
  - .github/copilot-instructions.md
  - .github/workflows/dco.yml
  - .github/workflows/review-glance-label.yml
  - agent-loop-instructions.md

# Review telemetry, declared once for the repository. Each gate is `on` or
# `off`. Both default on when omitted; extraction inherits emission.
# Set emit: off to opt out. Gates reach all selected harnesses — see below.
telemetry:
  emit: on

# Optional, top level only: the forge hosting this repository (ADR 0022).
# Omit all three for GitHub. Absent `forge`, the installer detects it from
# a github.com or gitlab.com origin. `forge_host` (a lowercase host name with
# an optional port) names a custom or self-managed host, and needs `forge`.
# `forge_capabilities` lists paid-tier capabilities you opt into: `[]` is the
# free tier, a non-empty list needs `forge`, and each entry must be one the
# forge knows. A bad value refuses the sync. A skill listed in
# `scripts/skill-forges.txt` is synced only to a consumer on a forge it names:
# on GitLab the engine skips the GitHub-only skills' files.
# forge: gitlab
# forge_host: gitlab.example.com
# forge_capabilities: []

substitutions:
  PROJECT_NAME: <your project>
  PROJECT_OVERVIEW: |
    Short description of the project — what it does, who uses it.
  STACK_TABLE: |
    | Layer    | Tech                          |
    | -------- | ----------------------------- |
    | Backend  | <runtime + framework>         |
  # ... see scripts/sync-targets.yml for the full key list per templated target.

# Optional: opt out of specific files. Use either the source or destination path.
skip_targets: []

# Required before the sync may write a sensitive path. Absent or empty
# means no sensitive path may be written, and the sync fails closed with
# the exact line to add rather than warning in a green job. The shared
# target set ships two workflows, which every consumer receives and which
# are sensitive paths, so these entries are required; the refusal names any
# others that appear, in a block you can paste as-is.
allow_sensitive_writes:
  - .github/workflows/dco.yml
  - .github/workflows/review-glance-label.yml
```

### How the two levels compose

`skip_targets`, `allowed_destinations`, `allow_sensitive_writes`, and `substitutions` may appear at the top level, inside a harness entry, or both. They do not compose the same way, and the difference is deliberate:

| Key                      | Top level + harness  | Why                                                                                                                                                                                               |
| ------------------------ | -------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `substitutions`          | merged, harness wins | A harness override is the narrower statement.                                                                                                                                                     |
| `skip_targets`           | union                | Both are opt-outs you wrote down; taking both is the conservative reading.                                                                                                                        |
| `allow_sensitive_writes` | union                | Same.                                                                                                                                                                                             |
| `allowed_destinations`   | **harness replaces** | This is the gate that bounds the write surface. Unioning it would hand every harness every other harness's surface — precisely the separation the three per-harness config files used to provide. |

The manifest's `shared:` set is governed by the top-level keys alone. A harness that declares no `allowed_destinations` falls back to the top-level list; a scope governed by neither keeps the migration-era fail-open, and says so as a workflow warning.

### Review telemetry

`telemetry:` declares review publication (`emit`) and usage extraction (`extract`) once in `.activeloom-config.yml`. Sync renders the declared gates into `skills/critique/scripts/review-telemetry.json` in each selected harness. All three usage helpers read this file; no developer-specific shell setup is required. Claude also receives the existing `.claude/settings.json` environment block.

Only declared gates are rendered. Missing configuration enables publication and extraction for every review. Set `telemetry.emit: off` to opt out of publication and, unless separately enabled, extraction. A non-empty process environment value overrides the corresponding file value, and explicit `off` disables that gate. An absent extraction gate inherits emission. Invalid or unreadable JSON disables both gates and reports an error. Add each selected harness's `skills/critique/scripts/review-telemetry.json` , `review-telemetry-gates.js`, and `telemetry-pass-key.js` to restrictive destination allowlists before syncing. Gemini also needs `usage-snapshot.js`.

Gemini currently has no usage adapter in this distribution. Its helper reports `tokenSource: unavailable`; it still permits the pass identity, outcome, changeset and finding counts to be published when emission is enabled. Never substitute zero tokens for unavailable usage.

The value is computed by the engine and exposed as the reserved substitution key `REVIEW_TELEMETRY_ENV`. Declaring that key under `substitutions:` is a config error rather than an override: two sources for one derived value is a bug either way.

### Migrating from the pre-sync-v2 config files

Before sync-v2 a consumer carried one config file per upstream: `.platform-config.yml`, `.codex-platform-config.yml`, `.gemini-platform-config.yml`. Those were not three names for one file — each **was** the config for its own harness, which is the fragmentation this schema removes.

**The engine no longer reads those files.** A compatibility shim composed them into one in-memory config while the migration was in progress; it has been removed now that the cutover is complete. The current engine reads `.activeloom-config.yml` and nothing else.

If a repository still carries one of the old files, the sync refuses to run and names it. Migrate by hand: write one `.activeloom-config.yml` whose `harnesses:` list names the harnesses the repository runs, move each old file's `substitutions`, `skip_targets`, `allowed_destinations`, and `allow_sensitive_writes` into that harness's entry (or to the top level where they were shared), then delete the old files. There is nothing to compose — each old file's keys belong to exactly one harness.

The engine cannot create, overwrite, or delete any automatically selectable config path, even while absent, or an explicitly supplied config file. Config migration is consumer-owned: an upstream manifest must not be able to change which permissions a later sync will read.

### `allow_sensitive_writes`

The engine treats a fixed set of destinations as sensitive: `.github/workflows/**`, `.github/actions/**`, `**/CODEOWNERS`, `**/package.json`, `**/pnpm-lock.yaml`, `**/prisma/schema.prisma`, and `**/Dockerfile` / `**/Dockerfile.*`. It refuses to `delete:` any of them unconditionally, and refuses to **write** any of them — overwrite or first-time create — unless the consumer has named that exact path here.

One carve-out: a path inside an engine's own prompt surface (`.claude/**`, `.codex/**`, `.agents/**`) is not sensitive to either guard. Both guards exist to stop a manifest reaching _outside_ its surface into the files that configure your project — what CI runs, who reviews it, what the build installs. The prompt tree is the manifest's own payload, in a directory you already opened to it through `allowed_destinations`, and the engine writes arbitrary executable content there — skills, hooks, the vendored review-ledger bundle — with no gate at all. Gating `.claude/skills/critique/scripts/package.json`, two lines of `{"type": "module"}` scoping the directory that holds that bundle, while writing the bundle itself ungated on the same run is not a smaller grant, only a more confusing one. None of the guarded shapes carry authority there either: GitHub reads workflows only from `.github/workflows/`, resolves `CODEOWNERS` only from the root, `.github/`, and `docs/`, and a package manager installs a nested manifest only when a workspace declares it. The carve-out is also what makes a synced sensitive path retirable — no consent key covers deletes, so without it a file the manifest ships could never be withdrawn by tombstone.

The `**/` entries match at any depth, root included, because a workspace-shaped repo keeps these files at `apps/web/package.json` or `services/api/Dockerfile` rather than at the root. `CODEOWNERS` is matched at any depth because GitHub resolves it from the repository root, `.github/`, and `docs/` — gating only one of the three would leave the review gate rewritable. The two `.github/` entries stay depth-pinned, since those directories are the only place GitHub reads workflows and composite actions from.

Writing is gated separately from deleting because it is the higher-impact operation on exactly these paths. A deleted workflow stops running; a rewritten workflow runs, with your secrets and whatever `permissions:` the manifest wrote into it. Rewriting `CODEOWNERS` removes the review gate without deleting anything, and rewriting a lockfile is a supply-chain edit your next CI run installs.

Entries must be literal, canonical, repo-relative paths — no globs. Consent inherited from `.github/workflows/**` is what this gate exists to prevent, so a pattern is rejected rather than expanded. Creating a file is gated alongside overwriting it: a workflow that didn't exist before still runs once a manifest authors it. An entry that isn't a sensitive path is a config error, since it's almost always a typo that would leave the real destination unauthorized.

Consent is required for any target the sync would write, whether or not this particular run changes the bytes — a sync that ran green for months and then failed the day upstream edited the file would surface the missing entry at the worst possible time. Two cases need no entry, because no write can happen: a target you opted out of with `skip_targets`, and a `create_if_missing` target whose destination already exists as a file (the engine has permanently committed to leaving that file alone). A destination outside `allowed_destinations` reports that error instead, since adding sensitive consent for it would not make it writable.

Your consumer config is refused as a destination, and no entry authorizes it. It records both `allow_sensitive_writes` and `allowed_destinations`, so a manifest able to rewrite it could grant itself consent on one run and spend that consent on the next — with the job log reporting an opt-in you never made. The refusal compares each destination against the resolved config path, so an explicit `--config` elsewhere is covered, while a config file vendored in your tree as an example or a fixture stays an ordinary destination. The retired pre-sync-v2 config filenames stay protected too, even though the engine no longer reads them.

Destinations inside a `.git` directory are refused too, with no opt-in: any path with a `.git` segment, at any depth and in any case (`.git/config`, `.GIT/hooks/x`, a nested `sub/.git`), for writes and deletes alike. Git metadata is never committed, so a sync write there reaches only the clone the job runs in, where `config` or `hooks` can change how later git commands behave. `.github/**`, `.gitignore`, `.gitattributes`, `.gitmodules`, and `.gitkeep` are unaffected. This check runs before anything is written, and it is the one that also tests the symlink-resolved path, so a destination whose parent links into `.git` is refused as well.

**Apart from the consumer-config and `.git` refusals, which also test the symlink-resolved path, these checks match the destination path as written, not the file it resolves to.** The write itself follows symlinks, so a symlink in your working tree decouples the path the gate judges from the file that ends up rewritten — an ordinary destination symlinked to a workflow is written without consent. The engine assumes an upstream-controlled manifest and a consumer tree free of malicious symlinks (see `resolve_under` in `scripts/sync-engine.py`); anyone able to commit a symlink to your repository can commit the target file directly regardless. Closing the gap is tracked internally.

When a refusal lists paths you have not granted, it prints the complete `allow_sensitive_writes:` block you should end up with — the newly denied destinations **and** the grants already in your config — to _replace_ that key rather than to append after it. Appending a second `allow_sensitive_writes:` key would silently discard the first, since YAML keeps only the last occurrence, and the following run would then refuse a path your config visibly names.

Substitution is plain `<<KEY>>` find-and-replace — no template engine. Multi-line values use YAML block scalars (the `|` form). Keys must be `[A-Z][A-Z0-9_]*`.

## Behavior contract

- **Idempotent.** Re-running the sync against an already-synced repo writes nothing and exits 0.
- **Hard fail on missing required substitution.** If a target declares a placeholder the consumer hasn't configured, the script exits 1 — better to break the sync PR than to silently leave an unfilled `<<KEY>>` in the destination file.
- **Soft warn on undeclared placeholders in the source.** If the source contains `<<FOO>>` but `sync-targets.yml` doesn't declare `FOO` for that target, the placeholder is left intact and a warning is printed. Catches the case where a template change forgot to update the manifest.
- **File mode preserved.** Targets with `mode: "0755"` get chmod'd after write.
- **Sensitive destinations fail closed.** Consent is checked for every target before the sync writes anything, so a missing `allow_sensitive_writes` entry aborts the run with the tree untouched — and the error lists every destination you need to add, not just the first. The one exception is the symlink caveat above: the pre-pass reads the tree as it stands at the start of the run, so an earlier `delete:` target that removes a symlinked ancestor can land before the refusal. The check also applies under `--dry-run`, so a dry run never reports a write the real run would refuse. A permitted sensitive write is announced in the job log and counted in the closing summary at the point it actually happens, so a reviewer can see "this run rewrites a workflow" without reading the diff — and a steady-state sync that rewrites nothing says nothing.
- **`create_if_missing` short-circuits before substitution.** When the destination already exists, the engine skips the source read, substitution, and write entirely. This means a consumer can leave `create_if_missing` substitution values undeclared after first creation without breaking later syncs.

## Adding a new consumer

1. **Verify the upstream-read secret exists** if the upstream repo is private. Set `UPSTREAM_READ_TOKEN` (fine-grained PAT or GitHub App token with `Contents: Read` on the upstream repo) on the consumer repo (or as an org-level secret scoped to the consumer). For public upstream repos, no token is needed.
2. **Verify App-token secrets exist** if you want signed sync commits. The reference template reads `SYNC_APP_ID` + `SYNC_APP_PRIVATE_KEY` from secrets — rename in the workflow file if your conventions differ.
3. Create `.activeloom-config.yml` at the consumer's root: a `harnesses:` list, and values for every placeholder used by any templated target.
4. Copy `.github/workflows/sync-from-upstream.yml.template` to `.github/workflows/sync-from-upstream.yml` (drop the `.template` suffix), then fill in `UPSTREAM_REPO`, `PR_BASE_BRANCH`, and the secret names. `PR_BASE_BRANCH` has no default: it is the branch sync PRs land on, which is not always the default branch — a repo that promotes staging → main lands them on `staging` while this workflow definition is still read from the default branch.
5. Manually trigger the workflow once (`gh workflow run "Sync from upstream"`) to verify the first PR opens cleanly.
6. Review the first sync PR carefully — it's the largest one the consumer will ever see. Subsequent syncs only carry actual upstream changes.

## Cross-repo secret hygiene

> **Important — use `--body "$VALUE"`, not `--body -`.** Passing a secret via stdin (`echo "$TOKEN" | gh secret set --body -`) silently mangles the value: the secret ends up non-empty (so the workflow's `[ -z "$UPSTREAM_READ_TOKEN" ]` validation passes) but the bytes don't authenticate. Failure mode looks identical to a legitimate auth error (`could not read Username for github.com`). The arg form (`--body "$TOKEN"`) is the only reliable transport.

## Prettier and synced files

Synced files are formatted upstream with the canonical [`.prettierrc`](../.prettierrc) at this repo's root. If a consumer runs Prettier with a different config, its `prettier --write` will reformat synced files and the next sync will revert that formatting — producing recurring local working-tree drift.

Two ways to avoid the drift:

1. **Adopt the canonical config** — copy this repo's `.prettierrc` into your consumer repo (or extend yours from it). Prettier then produces identical output on both sides and there's no drift.
2. **Exclude synced paths from your prettier run** — paste the marker block from [`recommended-prettierignore.txt`](../recommended-prettierignore.txt) into your consumer's `.prettierignore`. Keep the `>>> platform-synced paths <<<` markers intact so the block can be replaced mechanically when the synced surface changes. Do this **even if you adopt the canonical config** — synced files are vendored content, and your prettier run has nothing to add there.

Regenerate `recommended-prettierignore.txt` whenever `scripts/sync-targets.yml` changes — the snippet mirrors its `destination:` paths (excluding `delete: true` entries).

### Rendered templates must stay prettier-clean

`.github/copilot-instructions.md` is rendered per-consumer (template + `.activeloom-config.yml` substitutions), so its cleanliness has two halves:

- **Template half (enforced here).** Ordinary rendering preserves the template's surrounding bytes and splices in each configured value after stripping its trailing newlines. Structural blank collapsing is explicit, not inferred: a Markdown target may list prose-only keys under `collapse_empty_substitutions`. When every placeholder on such a line is opted in and renders exactly empty, the vacated line goes, plus one adjacent blank when keeping it would leave a run (file edges count as blank). Never opt in a key used inside fenced/indented code or raw HTML literal content — `scripts/lint-collapse-sites.py` fails CI on a key whose Markdown template site is not a whole-line placeholder in prose and rejects non-Markdown destinations, since the engine itself cannot classify every file format safely. The `render-check` CI job renders the full surface — every harness — against `tests/fixtures/render-check/.activeloom-config.yml` and runs `prettier --check`, then renders `tests/fixtures/render-fidelity/` and diffs it against a checked-in golden so an unintentional rewrite fails too.
- **Consumer half (your `.activeloom-config.yml`).** The engine does not parse or reformat the contents of substitution values beyond stripping their trailing newlines. Tables, lists, and paragraphs inside them must already be prettier-clean markdown (e.g. a blank line between a paragraph and the list that follows it, aligned table pipes). This is a hard boundary, not a best effort: the engine deliberately has no Markdown parser, because rewriting rendered output without knowing which bytes came from a value corrupts literal content that Prettier preserves. If a sync PR's diff against your repo is pure whitespace, your values are the first place to look.

## Adding a new file to the sync surface

1. Add an entry to the right set in `scripts/sync-targets.yml` — under `harnesses.<name>.targets` for a file only that harness's consumers should receive, or under `shared.targets` for a harness-independent one — with `source`, `destination`, and `substitutions: []` (or the placeholder list). For a Markdown destination, if an empty prose-only placeholder sits between blank separators, also add that key to `collapse_empty_substitutions` — it must appear in **both** lists, or the sync fails closed for every consumer. Do not opt in keys used in literal content; the `sync-targets` CI job checks both rules and rejects collapse opt-ins for non-Markdown destinations.
2. Two target sets must not write the same destination unless **every** entry for it is `create_if_missing` — one plain write beside a bootstrap re-writes the file on every sync. Both sets may also `delete: true` the same destination; what CI refuses is one set deleting it while another writes it, where the outcome would depend on plan order. CI fails the manifest otherwise. If the file uses placeholders, update each consumer's `.activeloom-config.yml` to provide the new values **before** the sync runs — otherwise the sync workflow fails closed for every consumer until they catch up.
3. Run the sync manually against one consumer first as a smoke test.

### Review metrics destination

`telemetry.store: pr | issue` renders `LOOM_REVIEW_TELEMETRY_STORE` beside each
harness's review-ledger bundle. Omission preserves `pr`; invalid values disable
measurement and emission rather than silently selecting a destination. Install
the updated reader and bundle before declaring the key. See the
[metrics migration](../packages/review-ledger/README.md#move-review-metrics-out-of-pr-conversations)
for reader migration, explicit store setup, rotation, and rollback. This switch
does not change `telemetry.emit` or `telemetry.extract` defaults.
