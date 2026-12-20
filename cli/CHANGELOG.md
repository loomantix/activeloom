# Changelog

All notable user-visible changes to the `activeloom` CLI (npm package
`activeloom`, source in `cli/`) are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/spec/v2.0.0.html). Each version is
released from the signed tag `activeloom-v<version>`; see
[RELEASING.md](RELEASING.md). Release dates are npm publication dates, in UTC.

## [Unreleased]

### Added

- `add` (when a herd skill is installed or already present) and `init` offer
  the recommended herdr setup on a terminal when herdr is installed: the
  `activeloom.pin-horch` plugin at the same `--ref`, and the `$horch_waiting`
  badge added to your `[ui.sidebar.agents]` rows after a timestamped backup,
  followed by `herdr config check` and `herdr server reload-config`. It writes
  nothing without a yes. `--yes`, `--dry-run`, a session without a terminal
  and the new `--no-herdr-setup` flag skip it.

## [0.2.0] - 2026-12-03

Tagged as `activeloom-v0.2.0` (commit `3f9ae848`) and published to npm on
2026-12-03.

### Added

- `review-config` command: shows or sets your per-user review profile by
  passing its arguments to the review-profile helper in the selected upstream
  `--ref` or `--upstream-dir`; it does not need a personal skill install. Put
  those options before the command, as in
  `activeloom --ref <ref> review-config <command>`: every argument after
  `review-config` goes to the helper.
- `add` installs the skills a selected skill requires, and warns when an
  existing support file differs from upstream.
- `add` points to `review-setup` for personal review settings and the
  per-repository auto-glance choice.
- `init` lists `.github/workflows/review-glance-label.yml` next to
  `.github/workflows/dco.yml` in the `.activeloom-config.yml` it generates:
  under `skip_targets` for tier 2, and under `allow_sensitive_writes` for
  tiers 1 and 3. Rerunning `init` keeps an existing config unchanged.

### Changed

- `review-config` refuses `agy-enable` before it downloads content or starts
  the helper, even in a terminal, and tells you to run the installed helper
  yourself. This is a convenience guard, not a security boundary. Other
  `review-config` commands pass through unchanged, and none can save
  `automated`.
- Once the helper's `agy` policy is on, `init` leaves the `agy` plan question
  unanswered, with `--yes`, without a terminal or interactively, and its
  next steps tell you to run `review-setup` in your agent to answer it.
- `add` installs Codex skills into `~/.agents/skills` and Gemini/Agy skills
  into `~/.gemini/antigravity-cli/skills`, the directories each harness
  documents, instead of `~/.codex/skills` and `~/.agents/skills`. The new
  Codex directory is the old Gemini/Agy one: `add --harness codex` skips a
  skill a 0.1.0 Gemini/Agy install already put there and leaves that copy in
  place. Inspect `~/.agents/skills` before re-running with `--force`.
- Gemini/Agy machine detection looks for `~/.gemini/antigravity-cli` instead
  of `~/.agents`. If the old directory was your only Gemini signal, Gemini is
  no longer selected automatically; pass `--harness gemini`.
- `add` and `init` no longer default to Claude Code when no harness is
  detected. They ask which harness on a terminal (`init` only without
  `--yes`), and otherwise exit non-zero naming `--harness`. For `init` this
  applies only when it creates `.activeloom-config.yml`; an existing config
  supplies the harnesses. Explicit `--harness` and detected harnesses behave
  as before.
- `init` no longer reads the retired per-harness config files
  (`.platform-config.yml`, `.codex-platform-config.yml`,
  `.gemini-platform-config.yml`). Use `.activeloom-config.yml`.

### Fixed

- The interactive `add` prompt names unknown harness ids instead of reporting
  "no harness chosen", and returns the chosen harnesses in manifest order.
- `add --force` replaces existing support-file symlinks without modifying
  the files they point to in a clone.
- `review-config` checks every leading argument for `agy-enable`, preserves
  helper operands, validates global options at the helper's argument
  boundary so an option value cannot hide a dry-run request.
- `init` handles unavailable temporary storage for its `agy` policy probe
  without failing a completed install.

## [0.1.0] - 2026-09-12

First publication, from tag `activeloom-v0.1.0`.

### Added

- `add`: installs selected skills and supporting files into personal harness
  configuration (tier 0).
- `init`: writes harness trees, shared targets and consumer configuration into
  a repository (tier 1); `--sync` adds a scheduled sync workflow using the
  built-in GitHub token (tier 2), and `--sync --app` uses a GitHub App
  (tier 3).
- `detect`: reports harness and repository facts without installing files.
- `tiers`: describes the installation tiers.
- Harnesses `claude`, `codex` and `gemini` (Agy), with options `--harness`,
  `--ref`, `--upstream-dir`, `--base-branch`, `--python`, `--consumer-dir`,
  `--yes`, `--dry-run` and `--force`.

[Unreleased]: https://github.com/loomantix/activeloom/compare/activeloom-v0.2.0...HEAD
[0.2.0]: https://github.com/loomantix/activeloom/compare/activeloom-v0.1.0...activeloom-v0.2.0
[0.1.0]: https://github.com/loomantix/activeloom/tree/activeloom-v0.1.0
