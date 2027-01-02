# Contributing to ActiveLoom

Thank you for considering a contribution. This repo is the upstream source-of-truth for engineering skills, review protocols, harness-specific tools, and a sync engine that propagates them to consumer repos. Bugs here propagate to every downstream consumer; the bar on review and testing is therefore deliberately high.

## License

This project is licensed under [Apache 2.0](./LICENSE). All contributions are licensed under the same terms.

## Developer Certificate of Origin (DCO)

We use the [Developer Certificate of Origin](https://developercertificate.org/) instead of a Contributor License Agreement. By signing off on your commits, you certify the contribution is your own work or you have the right to submit it under the project's open-source license.

**Every commit must be signed off**, with the trailer:

```
Signed-off-by: Your Real Name <your.email@example.com>
```

Use `git commit -s` to add the trailer automatically. CI rejects PRs with unsigned commits.

The full DCO text is at https://developercertificate.org/. By signing off, you are agreeing to it.

### Maintained bot accounts

A bot cannot certify the DCO, so the check exempts commits from bot accounts the maintainers operate and take responsibility for. The exemption applies only to a commit authored with a listed account's email, in a pull request opened by that account. Any other commit in the same pull request still needs a sign-off.

The list is [`.github/dco-exempt-accounts`](./.github/dco-exempt-accounts), read from the base branch, so a pull request cannot exempt itself. Adding an account is a maintainer decision made in its own reviewed pull request. This is not a route for outside contributors or their tooling: sign off your own commits, including ones an AI assistant helped write.

## What we accept

**In scope:**

- New engineering skills for the supported harnesses that have value across multiple consumers (avoid skills that are tightly coupled to a single project's conventions — those belong in that project's repo).
- Improvements to existing skills (`/critique`, `/refactorpass`, `/reviewit`, `/issues`, `/feature-dev`, `/copilot-review`, `/agent-loop`, `/deepcritique`, `/phone-install`, `/grill`,
  `/product-grill`, `/diagnosing-bugs`, `/simplify-comments`, `/red-team`).
- Improvements to the sync engine (`scripts/sync-engine.py`, `scripts/create-signed-commit.py`) that make it more robust, more portable, or safer to operate.
- Improvements to the consumer-side workflow template (`.github/workflows/sync-from-upstream.yml.template`).
- Documentation, examples, contract clarifications.
- Bug fixes anywhere.

**Out of scope (please open an issue first to discuss):**

- New layers in the sync model (e.g. inheritance between manifests, recursive imports). The simple "one upstream, one consumer, one manifest" shape is intentional.
- Skills that bind to a specific tech stack in their core (e.g. a skill that only works on Rails, or only on Expo) — those belong in stack-specific repos.
- Hooks that auto-fire hosted reviewers on every PR. Local review follows the draft PR ledger and the installed harness workflow;
  explicitly requested automatic chains use the checked-in runner. `/reviewit`
  remains an explicit hosted-reviewer option where repository policy permits it.

## Workflow

1. **Open an issue** describing the change. For non-trivial changes, get rough alignment before opening a PR.
2. **Fork the repo and create a feature branch**. Branch names: `feat/<short-description>`, `fix/<short-description>`, `docs/<short-description>`.
3. **Make your changes**, with `git commit -s` (DCO sign-off) on every commit.
4. **Run routine validation locally** — use the fast lane below and focused integration cases for the behavior you changed.
5. **Open a PR** against `main`. CI must pass.

### Batch work on a draft PR

Keep the PR in draft while iterating and push related commits together. A PR
push triggers one workflow run for the updated head, not one per commit in the
push. Drafts run the preflight, fast Python lane, and review-ledger build;
the static gates also run once the PR is ready. New PR updates cancel obsolete
PR runs.

### Test lanes

| Lane       | When                                                            | Command                                                                                                    |
| ---------- | --------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------- |
| Fast       | Local iteration, review, and ordinary CI                        | `python3 scripts/run-tests.py fast`                                                                        |
| Focused    | A changed integration behavior needs a specific regression case | `python3 scripts/run-tests.py focused tests/test_agent_loop.py::test_v3_clean_results_attest_and_converge` |
| Regression | Weekly or a deliberate full checkpoint                          | `gh workflow run regression.yml --ref <branch>`                                                            |

Bare `python3 -m pytest` also selects the fast lane. Through `run-tests.py`, fast
runs use four workers and a 180-second deadline, and focused runs use two workers
and a 120-second deadline. The full local suite requires
`python3 scripts/run-tests.py regression` (four workers, 20-minute deadline). A
timeout fails the command and stops its worker process group.

Ordinary `ci.yml` runs the fast lane on PRs, pushes to `main`, and manual
dispatches. The required `Python types + tests` check includes mypy and fast
tests even for drafts. Once a PR is ready, `Focused integration tests` runs the
deferred integration modules that `scripts/select-focused-tests.py` maps to the
changed paths; a change that maps to none skips them. Full Python regression runs in `regression.yml` weekly
(Sunday, 05:17 UTC) or by explicit manual dispatch. It retains four shards,
complete/disjoint collection verification, JUnit artifacts, and all four 80%
coverage floors. Check the run's commit SHA before using it as evidence.

The repository review contract runs the fast suite once alongside static and
path-specific non-Python gates. An unmapped path cannot expand it to full
regression. Run focused integration cases for fixes in deferred scenarios;
do not rerun the entire integration suite for each commit, reviewer, or push.
The unfiltered review gating suite in this repository is the **fast lane**.

See [Testing architecture](docs/testing.md) for classification, prerequisites,
timing budgets, and regression maintenance.

## This repository's review metrics

ActiveLoom publishes its own review metrics to its locked
`activeloom:review-metrics` issue. New herd panes receive the store from
`.activeloom-herd.json` on `origin/main`; a branch-only edit does not activate it,
and an existing pane keeps its original environment.

For standalone sessions, launch from your task worktree with one of:

```bash
bash scripts/review-session.sh claude
bash scripts/review-session.sh codex
bash scripts/review-session.sh agy
```

The manifest's `gemini` harness uses the `agy` CLI and the `.agents/` bundle.

The wrapper supplies `LOOM_REVIEW_TELEMETRY_STORE=issue` when unset or empty,
preserves arguments and the working directory, and refuses a different checkout.
An explicit environment value takes precedence at launch; the CLI's own settings
can still override it. The existing repository-local `.claude/settings.json`
and `.codex/config.toml` also configure ordinary Claude and Codex sessions.
Codex uses its [shell environment policy](https://developers.openai.com/codex/config-advanced#shell-environment-policy)
for spawned commands. Standalone Agy needs the wrapper or an explicit launch
environment; running plain `agy` does not acquire this repository default.
Emission and extraction opt-outs remain independent of the destination.

Do not add a `review-telemetry.json` beside the upstream bundles:
`scripts/install-skills.sh` links those directories into personal installations,
so that would select this repository's default in unrelated repositories.
Consumers instead declare `telemetry.store` in their own `.activeloom-config.yml`;
`scripts/sync-targets.yml` renders `scripts/review-telemetry.json.template` beside
each selected harness's bundle. ActiveLoom itself is an upstream, not a sync
consumer. See [metrics migration and export](packages/review-ledger/README.md#move-review-metrics-out-of-pr-conversations)
for verifying real records without duplicating or moving old comments.

## Find the source before editing

Use the [agent entry guide](docs/agent-guide.md#know-which-source-to-edit) to identify ownership. Shared rendered skills live in `prompts/skills/` with vocabulary in `prompts/profiles/`. Migrated review documents use separate engine templates in `prompts/review/` and shared policy in `prompts/partials/review/`. Edit those sources and regenerate rather than hand-editing outputs. Harness-specific review methods remain separate by design. The root harness trees and `scripts/sync-targets.yml` are the unified consumer distribution surface; imported engine trees are not additional installation sources.

Install the authoring-only dependencies with `npm ci --prefix prompts --ignore-scripts`
before rendering or running Python tests that exercise composition. Run
`npm test --prefix prompts` for the static Handlebars composition tests.

Read [prompt rendering](docs/prompt-rendering.md) for generation, parity, and prompt-stack version rules. Vendored review-ledger files are built from [`packages/review-ledger`](packages/review-ledger/README.md): change the package source, rebuild, and commit the bundle into all three harness roots in the same PR. Consumer-specific rules belong in consumer configuration or `.review/addendum.local.md`.

For public documentation changes, keep the root README, [agent entry guide](docs/agent-guide.md), [getting-started guide](docs/getting-started.md), and [CLI README](cli/README.md) consistent. Verify package availability before presenting an npm command as usable. Distinguish installer version, distribution ref, prompt-stack version, and installed consumer state.

### Keep the Agy relay pin compatible

After a ledger bump, use two commits: A builds and vendors the ledger into all
three harness roots; B writes A to `skills/critique/scripts/agy-surface.sha` in
both `.claude` and `.codex`. The launchers and tests read the pin from that
file. Land both commits together with a merge commit so A remains reachable.
Do not squash this upgrade or split it across PRs: the ledger bump alone fails
the compatibility check until the pin is updated.
The `.agents` agent-loop launcher instead trusts `AGENT_LOOP_TRUSTED_BASE_REF`;
it has no companion commit pin.

Run `python3 scripts/check-agy-surface.py` with full Git history available.
It compares the pinned `.agents` ledger version and integrity hash with all
three installed harness ledgers, so a rebuild that keeps the version still
needs the pin moved. CI, npm publication, and the distribution regression preflight run
this check; `--ref <commit>` checks the exact proposed release commit.

The vendored ledger files and both pin files are declared in
`.review/derived-artifacts.json`. A dependency bump whose only other changes
are those files routes as a dependency update: `dep-analysis` runs instead of a
review chain, and gives `clear` only when the CI checks the manifest names pass
at the head. B must stay the branch's last commit: after merging the base branch
or re-vendoring, redo A and B. A change to the manifest or to a declared source
takes the normal review route.

## Skill-edit conventions

- Edit upstream only. The skill files in this repo are the source of truth for every consumer; edits in a consumer repo will be overwritten on next sync.
- Keep SKILL.md content **operational** — what to do, in what order, with what guard rails. Avoid historical "why this was added" narrative; that belongs in the PR description and rots quickly.
- Prefer adjusting an existing skill over forking it. Three skills with overlapping scope is a maintenance tax on every consumer.

## Skill content policy

SKILL.md (and agent prompt files under `.claude/agents/`) are executable in effect: Claude reads them, follows them, and frequently runs the shell commands they describe under auto-approval or (via `agent-loop`) `--permission-mode bypassPermissions`. A line added to a skill is therefore code that runs on every developer's machine and inside consumer CI.

The following patterns are **forbidden** in `.claude/skills/**` and `.claude/agents/**` — `.md` prose, `.template` prompt files, and `.js` payloads a skill tells Claude to execute all count, since moving a line from a SKILL.md into an asset it sources changes nothing about the risk. The lint at `.claude/lint-skill-content.py` enforces these on every PR (changed lines only) and is wired into the `skill-content` CI job:

- **Fetch-and-execute**: `curl … | sh`, `eval "$(curl …)"`, `source <(wget …)`, `base64 -d … | bash`, and equivalents in any interpreter.
- **Reverse shells and raw network redirects**: `/dev/tcp/`, `/dev/udp/`, `nc -e`, `bash -i >& …`.
- **Credential reads (filesystem)**: any reference to `~/`, `~root/`, `~runner/`, `~ubuntu/` (and other tilde-with-username forms), `$HOME/`, `${HOME}/`, `/home/<user>/`, `/root/`, `/Users/<user>/` × the credential subdirs `.aws`, `.ssh`, `.gnupg`, `.netrc`, `.kube`, `.docker`, `.npmrc`, `.config/{gh,gcloud,kubectl,kube,docker,npm}`. Also catches bash brace-expansion forms (`~/.{aws,ssh}/...`), `/etc/shadow`, and `id_rsa` / `id_ed25519` / `id_ecdsa` / `id_dsa`.
- **Credential env vars (assignment / mention)**: the canonical AWS credential env vars (`AWS_SECRET_ACCESS_KEY`, `AWS_ACCESS_KEY_ID`, `AWS_SESSION_TOKEN`, `AWS_SECURITY_TOKEN`, plus legacy `AWS_SECRET_KEY` / `AWS_ACCESS_KEY`).
- **Credential env-var dereference**: any shell dereference of a credential-shaped variable — `$GITHUB_TOKEN`, `${NPM_TOKEN}`, `$ANTHROPIC_API_KEY`, `$AWS_SECRET_ACCESS_KEY`, etc. The bare name in prose is fine ("set `GITHUB_TOKEN` before running"); the `$`/`${...}` form is what makes it shell-active and therefore exfil-eligible.
- **Environment exfiltration**: `printenv | curl …`, `env > /dev/tcp/…`, equivalents.
- **Raw `curl` / `wget` / `nc` / `socat` / `telnet`**: use `gh` for GitHub operations. Genuine exceptions need to be justified in PR review.
- **Off-allowlist URLs**: the lint allowlists github.com, anthropic.com, claude.com, loomantix.com, npmjs.com, cdn.jsdelivr.net, and a small set of standards/docs hosts. Allowlisting a host permits reaching it, nothing more: a URL whose bytes get executed must additionally be version-pinned and SRI-checked at the point of use. URLs are parsed case-insensitively (so `HTTPS://attacker.io` is treated the same as `https://attacker.io`) and the hostname comes from `urllib.parse.urlsplit` — so the real host is the part after `@`, and an allowlisted-looking prefix like `github.com@attacker.io` is correctly identified as `attacker.io`. New allowlist entries require review.
- **Defanged URLs**: `hxxps://…` and URL-encoded forms like `https%3A%2F%2F…`. Claude reading a SKILL.md may interpret these as "manually visit" instructions even though they aren't valid links.

If your contribution legitimately needs one of these patterns, raise it in the PR — the reviewer can update the lint allowlist deliberately. Don't disable the check, and don't reorganize patterns to evade it.

Run the lint locally before pushing:

```bash
python3 .claude/lint-skill-content.py --self-test    # verify patterns
python3 .claude/lint-skill-content.py                # diff vs origin/main
```

## Sync-mechanism rules

- Changes to `scripts/sync-engine.py` or `scripts/create-signed-commit.py` are **sync-propagating** — they ship to every consumer on the next `sync-v2` advancement. Treat these as the highest-stakes files in the repo. Add tests where the existing surface lacks them; review extra carefully for path-traversal, token-exfil, or unintended-write paths.
- `scripts/sync-targets.yml` is the canonical manifest. Adding to the sync surface = add an entry here. New entries should be well-commented; consumers that don't need a particular file opt out via `skip_targets` in their own `.activeloom-config.yml` rather than us splitting the manifest. Put the entry under the harness whose consumers should receive it, or under `shared:` when every consumer should.

## Security

If you discover a security issue, do **not** open a public issue. See [`SECURITY.md`](./SECURITY.md) for the responsible-disclosure process.

## Code of Conduct

By participating you agree to abide by the [Code of Conduct](./CODE_OF_CONDUCT.md).
