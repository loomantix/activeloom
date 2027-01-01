# @loomantix/review-ledger

Deterministic local-review ledger protocol, verification, and CLI for multi-engine code review relays (`codex`, `claude`, `gemini`, `antigravity`).

## Overview

The review ledger uses an open draft pull request as a durable ledger of actor-owned, content-integrity-checked records for local adversarial code reviews and cleanup passes. `@loomantix/review-ledger` provides:

- **Strict Protocol Validation**: Deterministic v3 marker serialization, SHA-256 content hashing, sequential occurrence verification, and blocker resolution enforcement.
- **Multi-Engine Support**: Unified contract for `codex`, `claude`, `gemini`, and `antigravity` reviewer engines.
- **Declared Rosters & Coverage**: A pull request declares its author engine and up to three reviewer engines; coverage is then derived from attestations naming the exact current head.
- **Vendored Protocol**: The engine-neutral contract every engine follows lives at [`protocol/local-review-ledger.md`](./protocol/local-review-ledger.md). Each harness root's `references/local-review-ledger.md` is rendered from it by `scripts/render-prompts.py`, so the copies cannot drift from this file.
- **Standalone CLI & TypeScript API**: Self-contained vendored CLI, dual ESM/CJS distribution, and CLI executable (`review-ledger`).

## Building

This package is not published. It lives in ActiveLoom and exists to produce the
vendored `review-ledger.js` bundle each harness root carries under
`skills/critique/scripts/`. It is a standalone pnpm package with its own
lockfile; there is no root workspace.

```bash
cd packages/review-ledger
pnpm install --frozen-lockfile
pnpm run typecheck
pnpm test
pnpm run build
```

Most GitHub-backed commands require Node.js 24 or later, Git with the reviewed
history available locally, and an authenticated [GitHub CLI](https://cli.github.com/)
session. File-only result validation and `--protocol-version` do not use GitHub.

### Vendored single-file build

The build emits `dist/review-ledger.bundle.js`: the whole CLI as one
self-contained, unminified ES module with a `#!/usr/bin/env node` shebang. It
imports no sibling chunk and needs no `node_modules`, so it can be copied
anywhere and run as `node review-ledger.js`. It answers `--version` with the
version in this package's `package.json`, so a vendored copy can always identify
itself. Invoke it through `node` rather than executing it directly; the vendored
files are committed with mode 0644.

A change to this package is not finished until the bundle is rebuilt and copied,
with its version and integrity pins, into all three harness roots in the same
pull request. From the repository root:

```bash
built=packages/review-ledger/dist/review-ledger.bundle.js
version="$(node -p 'require("./packages/review-ledger/package.json").version')"
integrity="sha512-$(openssl dgst -sha512 -binary "$built" | base64 -w0)"
for root in .claude .codex .agents; do
  dir="$root/skills/critique/scripts"
  cp "$built" "$dir/review-ledger.js"
  printf '%s\n' "$version" > "$dir/review-ledger.version"
  printf '%s\n' "$integrity" > "$dir/review-ledger.integrity"
done
```

CI rebuilds the bundle and fails when any vendored copy or pin differs.

`protocol/local-review-ledger.md` is **not** in that loop. It is a render
source: `scripts/render-prompts.py` writes it into every harness root's
`references/`, so an edit here is published with

```bash
python3 scripts/render-prompts.py
```

and `--check` fails the build on a stale or hand-edited copy. A protocol edit is
also a prompt-stack input change, so it advances `PROMPT_STACK_VERSION`. See
[`docs/prompt-rendering.md`](../../docs/prompt-rendering.md).

The package's `.npmrc` keeps pnpm's virtual store at `../../node_modules/.pnpm`.
esbuild records bundled module paths relative to the build directory, and that
location keeps the output byte-identical to bundles built before the package
moved here. Do not change it without rebuilding every vendored copy.

## Run controller: plans without branch rules

Before a review starts or continues, `protocol/local-review-handoff.py` reads the
target branch's active rules to learn whether every PR commit must be signed. If
that read fails, the policy is unknown and the controller refuses.

The one exception is a private repository owned by a personal account on
github.com whose plan has no branch rules. GitHub does not document a stable
error for that limit, so the controller accepts it only when every check holds:

- the rules read returns HTTP 403 with the exact plan-limit JSON body, no
  `Retry-After` or `X-GitHub-SSO` header, and rate limit remaining;
- the repository metadata shows a private, user-owned github.com repository;
- the branch read shows the exact target as unprotected, and the complete
  `branches?protected=false` list contains it once at the same commit;
- GraphQL confirms the same repository and commit, no rulesets, and explicit
  nulls for `branchProtectionRule` and `refUpdateRule`.

Anything else stays a refusal, including a changed GitHub message, a leftover
ruleset or classic rule, and organization or GitHub Enterprise Server
repositories. The result is never cached, there is no flag to skip it, and it is
resolved again wherever the signature check repeats. If the target branch moves
between the reads, the command refuses; run it again.

## CLI Usage

### Recover an interrupted pass

Use the original result and pre-pass snapshot; do not rerun a model just to
recreate a missing attestation:

```bash
review-ledger finalize --repo owner/repo --pr 123 \
  --result-file /path/to/original-result.json \
  --historical-comment-ids-file /path/to/original-snapshot.json
```

The command reads the pinned identity and digest from the saved result, which
it trusts as the original, and performs normal evidence, actor, Git, and
exact-head checks; use `attest` when you hold the pre-pass digest. Blocked or incomplete
results remain incomplete. Explanatory text can differ on a retry without
rewriting the original attestation. Run boundaries distinguish restarted rounds;
contradictory evidence within one run is still rejected. A target branch advancing
does not invalidate the reviewed base when it remains in the same ancestry.

See [recovery semantics](./protocol/local-review-ledger.md#recover-interrupted-reviews)
for bounded run resumption and the distinction between bookkeeping recovery and
missing review work. Complete the required validation before finalization.

When `write-result` reached a completed candidate but its final verification
failed, it writes a blocked result plus `<result-file>.recovery.json`. Preserve
both files. A controller that observed the successful worker return can retry
`recover-result` with the original identity arguments and
`--expected-recovery-sha256 <digest-pinned-at-worker-return>`, reusing the
original historical snapshot and omitting `--classification`. The command
promotes a saved `minor` label to `material` when the Git range is classified
behavioral (including when proof of a non-behavioral edit is unavailable),
retaining the original candidate in the pinned sidecar. It revalidates all live
evidence and writes the completed result; ordinary validation and attestation
still follow. It cannot recover an unfinished review
or create a new run. An explicit successful `write-result` retry archives any
obsolete recovery sidecar under its digest.

The `review-ledger` binary exposes all subcommands:

### Check Versions

```bash
review-ledger --version           # e.g. 1.0.2 — this package's version
review-ledger --protocol-version  # 4 — the ledger protocol it speaks
```

The two are independent: `--protocol-version` is the cross-engine compatibility
gate that must agree with every other implementation, while `--version`
identifies this build. `--version` is baked in at build time rather than read
from `package.json`, so it still answers correctly for a vendored single-file
build sitting on its own in a consumer repo.

### Check Protocol Version

```bash
review-ledger --protocol-version
# 4
```

### Preflight Diff Anchor

Verify that an inline review comment targets an exact diff line in GitHub's patch:

```bash
review-ledger preflight-anchor \
  --repo owner/repo \
  --pr 123 \
  --head 0123456789abcdef0123456789abcdef01234567 \
  --path src/utils.ts \
  --line 42 \
  --side RIGHT
```

### Post Inline Finding

Post an inline finding with an actor-owned v3 protocol marker and content hash:

```bash
review-ledger post-finding \
  --repo owner/repo \
  --pr 123 \
  --head 0123456789abcdef0123456789abcdef01234567 \
  --path src/utils.ts \
  --line 42 \
  --engine gemini \
  --round 1 \
  --fingerprint auth-token-leak \
  --occurrence 1 \
  --severity blocking \
  --lens security-reviewer \
  --content-file ./finding-notes.txt
```

### Correct Finding Severity

Append an upward severity correction reply with impact evidence for an unresolved current occurrence before disposition:

```bash
review-ledger correct-severity \
  --repo owner/repo \
  --pr 123 \
  --head 0123456789abcdef0123456789abcdef01234567 \
  --engine gemini \
  --round 3 \
  --fingerprint auth-token-leak \
  --occurrence 1 \
  --from-severity major \
  --severity blocking \
  --comment-id 1001 \
  --thread-id PRRT_kwDO123 \
  --content-file ./blocking-impact.txt
```

### Dispose Finding

Post a disposition reply and resolve the review thread:

```bash
review-ledger dispose \
  --repo owner/repo \
  --pr 123 \
  --head 0123456789abcdef0123456789abcdef01234567 \
  --engine gemini \
  --round 1 \
  --fingerprint auth-token-leak \
  --occurrence 1 \
  --outcome fixed \
  --comment-id 1001 \
  --thread-id PRRT_kwDO123 \
  --content-file ./fix-rationale.txt
```

### Write & Validate Structured Results

Write pass result file:

```bash
review-ledger write-result \
  --repo owner/repo \
  --pr 123 \
  --head 0123456789abcdef0123456789abcdef01234567 \
  --engine gemini \
  --round 1 \
  --base 0000000000000000000000000000000000000000 \
  --before 1111111111111111111111111111111111111111 \
  --result-file ./review-result.json \
  --classification minor
```

Write blocked result:

```bash
review-ledger write-blocked-result \
  --head 0123456789abcdef0123456789abcdef01234567 \
  --engine gemini \
  --round 1 \
  --base 0000000000000000000000000000000000000000 \
  --before 1111111111111111111111111111111111111111 \
  --result-file ./review-result.json \
  --blocker-file ./blocked-reason.txt
```

### Declare the Roster & Check Coverage

Participation is declared, never inferred: an engine that has not attested is
otherwise indistinguishable from one that was never going to run.

```bash
# Claude wrote the change; all three engines will review it
review-ledger post-roster --repo owner/repo --pr 123 --head <sha> \
  --author claude --reviewers codex,claude,gemini --content-file ./roster-reason.txt

# Strict exclusion: leave the author out of the list and record the mode
review-ledger post-roster --repo owner/repo --pr 123 --head <sha> \
  --author claude --reviewers codex,gemini --exclude-author \
  --content-file ./roster-reason.txt

# Solo review is allowed, but must be declared with a recorded reason
review-ledger post-roster --repo owner/repo --pr 123 --head <sha> \
  --author claude --reviewers none --content-file ./solo-reason.txt

# Changed your mind? Post again. The new roster supersedes the old one and
# both stay on the pull request, so the narrowing is visible and ordered.
review-ledger post-roster --repo owner/repo --pr 123 --head <new-sha> \
  --author claude --reviewers none --content-file ./narrowed-reason.txt

review-ledger read-roster --repo owner/repo --pr 123

# Report coverage at the exact current head
review-ledger coverage --repo owner/repo --pr 123 --head <sha>

# ...or fail when the ledger would assert something untrue about what happened
review-ledger verify-coverage --repo owner/repo --pr 123 --head <sha>
```

The roster marker is `local-review-roster:v2`. Its `declaration-sha256` covers
`author`, `reviewers`, `head`, `supersedes`, and `exclude-author` together with
the recorded reason, so no field can be edited in place after the fact; `head=`
binds the declaration to the commit it was made over; `supersedes=` chains each
replacement to the roster it replaces; and `exclude-author=` records whether the
author engine is excluded (`--exclude-author`; a re-post without a mode flag
keeps the superseded roster's mode, and a first roster defaults to `false`). Pull requests
carrying older `local-review-roster:v1` or `v2` markers without `exclude-author=`
continue to verify under strict author exclusion (`excludeAuthor: true`).

Neither `coverage` nor `verify-coverage` is a merge gate, and neither should be
wired into one. A developer who has looked at a change and judged its review
sufficient is always free to ship it. Solo review with a recorded reason is a
legitimate outcome, not a degraded one — what these commands owe you is an
accurate record of what happened, not a verdict on it.

`coverage` reports a `tier` over distinct **non-author** engines that attested
the exact head: `solo` (none), `cross` (one), `full` (two or more). By default
(`excludeAuthor: false`), the author engine may appear in `reviewers` and cover
declined lenses (as long as it is not the `lastMaterialFixer`). Pass
`--exclude-author` to `post-roster` to opt into strict author exclusion. In both
modes, the author engine's own pass is reported as `authorAttested` and
`nonAuthorAttested` counts distinct non-author engines.

Because coverage is keyed to the exact head, it is also the invalidation rule.
An engine whose newest attestation names an earlier commit has not reviewed what
the pull request currently contains; an engine whose attestation names the
current commit has, whatever moved the head. A fix therefore invalidates only
the attestations that named the old head, rather than restarting a whole round.

### Classify the Changeset

The source-versus-docs rule every lane skips on is executable code rather than
prose, so four skills reading the same paragraph cannot drift into four
different answers.

```bash
# Which classes does the pinned review range touch, and may the pass skip?
review-ledger classify-changeset --base <base-sha> --head <head-sha>

# Classify a diff captured elsewhere, e.g. in CI
review-ledger classify-changeset --diff-file ./range.diff \
  --prompt-surface prompts/
```

Two answers come back per file and they are independent. `class` is what kind
of work a line represents — `app`, `test`, `docsConfig`, `generated` — which is
what makes tokens-per-application-line comparable. `reviewSignificant` is
whether a lane must run at all. A lockfile proves they cannot be one field: it
must be reviewed and it must stay out of every ratio.

The report carries two gate answers that never hold together. `skip` is true
when no file is review-significant. `smallChange` is true when the range is
review-significant but changes fewer than `smallChangeLimit` (20) non-blank
`app` lines, reported as `smallChangeLines`. It fails closed: a lockfile, a
dependency manifest, a submodule gitlink, the derived-artifact manifest, or a
review-significant file with no line churn keeps a range out, and comment lines count until a lexer can exclude
them. Test lines are outside the limit, so a test-only range of any size is
small; a caller reports `linesChanged.test` beside `smallChangeLines`.

A third gate answer, `dependencyUpdate`, is exclusive of both. It is true when
every review-significant file is a dependency pin change — a lockfile, a
manifest or workspace-catalog version line, a GitHub Actions `uses:` pin, a
container image tag or digest, or a submodule gitlink — and the range gets a
dependency analysis instead of a review chain. `dependencyPaths` lists the pin
changes whether or not the range is dependency-only, so a non-empty list with
`dependencyUpdate` false marks a mixed range. Recognition reads each file's
changed lines and is a best-effort heuristic, not a parser: a manifest with
any non-version edit, a workflow with any line other than a `uses:` or `image:`
pin, or a file of an unknown kind keeps the range on the normal route, but a
line pattern cannot prove that a change is dependency-only.

A dependency bump can also regenerate files this repository builds from its
own sources, such as a vendored bundle. A repository declares those in
`.review/derived-artifacts.json`:

```json
{
  "version": 1,
  "artifacts": [
    {
      "name": "bundle",
      "paths": ["vendor/tool.js", "vendor/tool.integrity"],
      "sources": ["packages/tool/src/", "packages/tool/build.config.ts"],
      "checks": ["Build and compare the vendored tool"]
    }
  ]
}
```

`paths` are exact files; `sources` are exact files or directory prefixes ending
in `/`; `checks` are the CI check-run names that rebuild the files and compare
them with the committed bytes. `commitPin: true` marks files that each hold one
full commit SHA; such a file counts as derived only when that commit is in the
classified range and nothing but commit-pin files differs between it and the
head, so the pin names the commit just before the pin was written. `classifyRange` reads the manifest from both ends of the range.
A declared file beside the pins keeps `dependencyUpdate` true only when the
manifest is present and identical at both ends, no declared source changed
(a rename's source path counts), and the file was not renamed, copied or
re-moded. The report then lists the files in `derivedPaths` and their checks
in `derivedChecks`. Otherwise both are empty and the files count as any other.
A range of derived files with no pin is never a dependency update.
`--diff-file` input reads no manifest.

For `package.json`, classification also compares parsed before/after documents
from the pinned Git range. Existing `pnpm.overrides` entries support string
version pins and ranges under unchanged plain or scoped package names. Other
pnpm settings, added/removed keys, selector keys (such as `parent>child` or
`child@1`), aliases, dependency references, removal markers, paths, and malformed
or non-string values are not normalized. Changes to those fields retain normal
review routing. Context extraction uses the complete committed manifest, not
the working copy; dependency analysis and shipping requirements still apply.

`--force-review` is the review override: on a range that would be a
dependency update it reports `dependencyUpdate: false` and
`dependencyReviewForced: true`, keeps `dependencyPaths`, and so sends the range
down the mixed-range route. Entry points pass it under the workflow's durable
dependency review override: a direct human request, a current or previously
applied `review: full` label, or a matching always-Deep repository tier
extension. A manifest under a test path
is a fixture and is never a pin. A Dockerfile under a test path builds a test
runner's image, so its `FROM` pin is still a dependency; under a fixture path it
is not.

A Dockerfile pin is a `FROM` instruction on one physical line. Continued
instructions and heredoc bodies are compared literally, so an unchanged
continuation or heredoc elsewhere in the file does not block a `FROM` update,
while a change inside one keeps normal review routing. Instruction and heredoc
boundaries follow BuildKit: a heredoc opens only on `RUN`, `COPY` or `ADD`, from
a `<<` word with its delimiter attached, and the file must compare equal under
both escape characters. Any other `<<` on such a line, a quote, escape or `${`
anywhere in that instruction, an `ONBUILD` or JSON-form heredoc, a heredoc with
no closing line, or a U+0085 or non-leading U+FEFF character (whitespace that
BuildKit and this scanner read differently) keeps the whole file on that route.
In YAML, a quote opens a scalar only where a node begins (the line start, after
a `- `, `? ` or `: ` indicator, a node property, a `---` marker, or `[`, `{` or
a `,` inside a flow collection), so an apostrophe in a plain scalar or a
trailing `#` comment does not block a pin update. A quoted scalar that does not
close on its line, stray text after a closed one, a flow collection left open
or closed with the wrong bracket, or a lone CR, U+0085, U+2028 or U+2029 inside
a line keeps the whole file on the review route. A `|` or `>` inside a trailing
comment or a flow collection does not start a block scalar. A line that
continues a multi-line flow collection carries the node state of the line
before it and is never masked as a pin.

YAML pins require a recognized schema location: workflow/composite-action
steps, workflow containers and services, Docker actions, or Compose services.
Arbitrary YAML mappings (including Helm values) remain on the review route.
Gradle, Ruby, and Elixir manifests also remain on that route until their
executable context can be parsed; a version-shaped line alone is insufficient.

The test class is assigned by path, and a directory named `test` is not always
tests. A `test`-class file that also matches a config or prompt-surface rule,
such as `infra/environments/test/main.tf`, keeps its class and counts toward the
limit as well, so it appears in both figures. A file named as a test
(`*.test.*`, `*_test.py`) never does. A path the classifier knows only through
the test rule, such as a YAML contract under `spec/`, stays outside the limit.

### Check Repository Invariants

A repository opts in by committing `.review/invariants.json`. The contract,
its rules and how a workflow uses it are described in
[the review learning loop guide](../../docs/review-learning-loop.md#the-fourth-layer-executable-invariants).

```bash
# The shared receipt check: target tip and PR head, both full SHAs
review-ledger invariants check --repo owner/repo --pr 123 \
  --base <target-tip-sha> --head <head-sha> [--ship] [--rerun]

# Strict schema check while writing a contract
review-ledger invariants validate --file .review/invariants.json

# Operator only, in an interactive terminal: approve a requested waiver
review-ledger invariants approve --repo owner/repo \
  --base <target-tip-sha> --head <head-sha> --rule <id>
```

`check` resolves the merge base of the two commits and runs only the merge
base's rules; the head's contract is validated and its additions, edits and
removals are reported as pending. Each matching `command` rule runs its argv
without a shell in a disposable read-only snapshot of the head (the merge base
is beside it), with a stripped allowlist environment and a private writable
`TMPDIR`. An argv element that names a regular file tracked at the merge base
(`scripts/check.mjs`) resolves to the merge base's copy, so the change under
review cannot rewrite a rule's checker; a bare program name stays a `PATH`
lookup. That applies to data arguments too (`package.json` in argv is the
merge base's), so rules read head content through `INVARIANT_FILES` and
`INVARIANT_HEAD_DIR`. Directories, paths absent at the merge base, paths inside
options and anything resolved from the working directory (`python3 -m`,
`npm run`, config discovery, test runners) are not pinned: the command starts
in the head and runs that head code, which runs as the operator and can also
write the local receipts and approvals.
`check` resolves the contract and the changed files from the repository root,
whichever directory it runs in. Exit 0 passes, exit 1 is a violation, and anything else (another exit
code, a signal, a launch error or the timeout) is an incomplete check that
blocks and cannot be waived. Rules run in parallel up to the CPU count.

Each matching `classifier` rule sends its question, the file's path and one
bounded diff per call to the checker set in the review profile (`checker`,
Claude or Codex, configured with `review-setup`), once for the raw diff and once
for a diff of the comment-stripped base and head files. JS/TS comments are
stripped with the bundled `@babel/parser` and the result is token-checked;
other files are raw-only unless `strip_required`. The CLI runs headless from an
empty temporary directory, four calls at a time, 30 seconds each with one retry
on a CLI error: Claude with no tools, Codex in its read-only sandbox (it has no
switch for its shell tool). An exact `YES` on the first answer line is a
violation; a missing checker, any other answer, a timeout, binary,
undecodable or oversized input, and a path containing a control character or
line separator are incomplete. Valid verdicts are cached under
`invariants/<owner>__<repo>/verdicts/` (or in the PR's silent store) and reused.

The result is a local receipt bound to the repository, merge base, head, head
tree, effective contract, runner version and (with classifier rules) checker
settings, kept under the review state root
(`<git-common-dir>/activeloom-review/invariants/`) with each failing rule's last
40 output lines. A later check of the same comparison reuses a completed
receipt. With `--pr` it posts a `review-invariants:v1` report — rule IDs,
statuses, exit codes, matched files, classifier verdicts per file and variant,
contract changes and overrides, never command output or model prose — once per distinct report; on a silent PR it stays in the local
store, where `read-ledger` and the end-of-loop `summary` show it. With `--ship`
it also blocks when the target's contract differs from the merge base's.

The command exits 0 when the gate passes or no contract exists (printing
nothing in the second case), 3 when it blocks, and 1 when it cannot run.
`approve` reads the receipt, shows the rule, the trailer's reason, the failed
result, the target and the head, and records the approval under
`$XDG_CONFIG_HOME/activeloom/invariant-approvals/<owner>__<repo>/`; it runs no
rule and refuses to run without a terminal.

This command is the package's one audited exception to "subprocesses are local
`git` only": `src/invariants-exec.ts` starts `git`, the rule argv and the
classifier checker CLI, and `network-boundary.test.ts` holds it to that shape. It does not contain the rule
command: a rule keeps the operator's network and can read outside its
snapshot until a shared OS-level containment runtime exists.

### Record What a Pass Cost

```bash
review-ledger emit-telemetry --repo owner/repo --pr 123 \
  --engine claude --engine-version 2.1.237 \
  --pass-type review --review-tier deep --trigger interactive \
  --round 3 --stance convergence --status changed \
  --base <base-sha> --head <head-sha> \
  --token-source session-log-delta --tokens-file ./tokens.json \
  --findings-file ./findings.json --duration-seconds 512

# Render the record without posting it
review-ledger emit-telemetry ... --dry-run
```

For controller-managed reviews, supply `--telemetry-run-id <64-hex-run-id>`
(`runId` in the builder API) to separate restarted rounds at the same head.
Retries within that run retain the same key. Existing explicit
`--idempotency-key` values take precedence; callers without a controller must
save one unique key per pass and reuse it only for that pass's retries.

`--findings-file` is required, including for clean and skipped passes. Supply
explicit `posted` and `chainInducedRegressions` counts and the full
`bySeverityAndOutcome` ladder (`blocking`, `major`, `minor`, `nit`, each with
`validFixed`, `validDeferred`, and `invalidDismissed`). Missing or partial
measurements return `emitted: false`; they must not become a zero-finding pass.
The programmatic builder retains its existing optional-input defaults.

A pass with nothing to measure — a `clean` pass, a docs/config-only `skipped`
pass, or a `blocked` pass that ended before it dispositioned anything — must
still write a findings file, spelling the zeros out:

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

A measured zero and an omitted measurement are different claims, which is why
the zeros are written rather than inferred. Because emission is never fatal, an
invocation that omits the file reports `emitted: false` and still exits 0, so a
caller that skips this step loses the record without ever failing. Update the
callers that emit on these early-return paths before, or together with, the
bundle update that carries this requirement.

The marker is `local-review-telemetry:v1` or `local-review-telemetry:v3`, matching
the JSON payload's version. Four properties are load-bearing:

- **Numbers arrive as arguments.** This package never reads a session
  transcript, a home directory, or any other ambient state. Each engine
  extracts its own usage and passes it in.
- **`engine` and `lens` are open tokens** and the payload is versioned JSON
  validated against a schema, not regex-parsed inline attributes. Instrumenting
  a new engine needs no release of this package.
- **Unavailable never becomes zero.** A missing measurement is `null` and a
  measured zero is `0`; the two never collapse, and nothing is zero-filled.
- **Emission never fails a review.** A telemetry error is reported on stdout
  and the command still exits 0.

Records are written, never read back into a review: a pass must not see prior
telemetry. Callers must exclude them by marker prefix with
`isTelemetryComment` or `excludeTelemetryComments`, so a record type added
later is excluded without teaching the caller each versioned marker.

### Export Records

`export` reads telemetry records back out as JSONL on stdout. It is run by a
person or a job that wants the numbers, never by a review pass: no skill,
prompt, or runner calls it, and a reviewer must not be handed its output.

```bash
# By pull request number: one, a range, or a list
review-ledger export --repo owner/repo --pr 123
review-ledger export --repo owner/repo --prs 100-140,152 > records.jsonl

# By record emission date (a bare date covers its whole UTC day)
review-ledger export --repo owner/repo --since 2026-09-01 --until 2026-09-30

# Also require the comment author to be a named login
review-ledger export --repo owner/repo --prs 100-140 --allowed-logins octocat
```

Each record is one line, followed by a trailer:

```json
{"schema":"activeloom.review-metrics.export/v1","source":{"kind":"pr-comment","repo":"owner/repo","issue":123,"commentId":1234567890,"authorAssociation":"MEMBER","createdAt":"2026-10-05T15:43:03Z","updatedAt":"2026-10-05T15:51:10Z"},"record":{"version":1,"idempotencyKey":"…","pr":123,"…":"…"}}
{"schema":"activeloom.review-metrics.export-trailer/v1","sources":[{"kind":"pr-comment","issue":123,"commentsReported":25,"commentsRead":25}],"records":10,"duplicatesCollapsed":0,"conflicts":0,"rejectedAuthor":0,"malformed":0,"complete":true}
```

Both shapes are published as a JSON Schema at
[`protocol/review-metrics-export.v1.schema.json`](./protocol/review-metrics-export.v1.schema.json).
The schema version covers the envelope; `record` keeps its own `version`.

- **Read-only.** Every request is a `GET` through `gh api`, so a token with read
  access is enough. Nothing is written to GitHub.
- **Selection.** `--pr` and `--prs` select records by their PR number in both
  stores. Date bounds select `record.emittedAt` inclusively. Legacy discovery
  uses PR update/creation dates to bound reads; every labeled store is read,
  including closed generations. This narrows the legacy exporter's earlier
  date behavior, which returned all records on the selected PRs. Valid records
  outside the selection count as `excludedBySelection` (omitted when zero).
- **Authors are checked before a record is parsed.** A record is accepted only
  when the comment's `author_association` is `OWNER`, `MEMBER`, or
  `COLLABORATOR`. `--allowed-logins` narrows that further; it never admits an
  author the association rule rejects.
- **Nothing is skipped silently.** Every comment carrying a telemetry marker
  lands in exactly one trailer count: `records`, `duplicatesCollapsed` (a
  replay of an exported record), `conflicts` (the same `idempotencyKey` with
  different content; the earliest is exported and the rest are named on
  stderr), `rejectedAuthor`, `malformed`, or `excludedBySelection`. A legacy
  PR-comment record naming another PR counts as `malformed`, and each
  malformed comment is named on stderr with the reason.
- **`complete` is checked, not assumed.** It is true only when, for every pull
  request or store read, the comments read equal the count GitHub reports. An issue
  or comment listing that could not be read appears with `null` in place of the
  count. An incomplete export still writes its records and trailer, then exits 1.
  Output with no trailer was cut short.
- **Records are ordered** by the comment's creation time. `updatedAt` moves when
  a duration is enriched in place, so a downstream table can upsert on
  `record.idempotencyKey`.

### Retract an Unverifiable Record

```bash
review-ledger retract-record --repo owner/repo --pr 123 --comment-id 456
```

Deletes your own most recent finding, disposition, severity-correction or
revalidation comment whose content hash fails, so the remaining ledger can be
read again. It refuses a record that verifies, one another login owns, and one
followed by any later local-review record. Posting commands already delete a
comment GitHub stored differently from the posted body, and refuse content
GitHub may not store verbatim before posting; see
[Use the deterministic ledger helper](./protocol/local-review-ledger.md#use-the-deterministic-ledger-helper).

### Reconcile & Verify Ledger

```bash
# Reconcile finding state
review-ledger reconcile --repo owner/repo --pr 123 --head <sha> --fingerprint auth-token-leak

# Verify the complete thread ledger against live GitHub state
review-ledger verify-ledger --repo owner/repo --pr 123 --head <sha>

# ...or against a snapshot captured through a trusted channel. The digest
# detects later byte changes; it does not prove that the file came from GitHub.
review-ledger verify-ledger --repo owner/repo --pr 123 --head <sha> \
  --threads-file ./threads.json \
  --expected-threads-sha256 "$(sha256sum ./threads.json | cut -d' ' -f1)"
```

### GitLab merge requests

The ledger reaches GitLab through `glab api` when the repository's
`.activeloom-config.yml` sets `forge: gitlab` (with `forge_host` for a custom or
self-managed host), or when `origin` is on the default GitLab host. Any other
repository keeps the GitHub behaviour. `--repo` is the project path
(`group[/subgroup]/project`) and `--pr` the merge request IID.

The GitLab adapter (`src/forges/gitlab.ts`) covers the operations `/critique`
Lean uses: merge request view, notes, diff discussions positioned from
`diff_refs`, replies, resolve, the head pipeline, and the authenticated user.
Discussions are read through GraphQL, because only `lastEditedBy` separates an
edited note from a resolved one. System and internal notes are never returned,
and a read fails when one of the authenticated user's marker notes was edited.
Silent mode, the metrics store, telemetry export and duration enrichment fail
closed on GitLab for now.

Read the CI state at the exact reviewed head on either forge:

```bash
node review-ledger.js head-pipeline --repo <repo> --pr <n> --head <sha>
```

It prints the forge-neutral status (`success`, `failed`, `pending`, `canceled`,
`skipped`, or `none`) with each job, and fails when the pipeline ran on another
commit.

`hreview` Lean and its run controller use these GitLab-only commands; each
refuses a repository that is not on GitLab:

- `mr-view` prints the MR state (`OPEN`, `CLOSED`, `MERGED`, `LOCKED`), draft
  flag, head, branches, author, labels, whether it comes from a fork
  (`crossProject`) and GitLab's `detailed_merge_status` as `mergeStatus`.
- `mr-set-draft --head <sha> --state draft|ready` rewrites the `Draft:` title
  prefix, as `glab mr update --draft/--ready` does, and reads the flip back. A
  ready flip whose head moved meanwhile is put back to draft before failing.
- `mr-label-history` reads every `resource_label_events` page. It fails when
  the history cannot be proven complete: an event for a deleted label,
  overlapping pages, or current labels the events do not explain.
- `pipeline-gate --head <sha> [--job <name>]...` decides the exact-head gate
  as `green`, `red`, `pending`, `stale` (the head pipeline ran on another
  commit) or `none` (no pipeline). Only `green` passes. A skipped pipeline is
  green only when the project counts skipped pipelines as successful; a
  pipeline waiting on a manual action is red. With `--job`, each named job must
  run once and succeed. The overall pipeline must also pass when the project
  requires successful pipelines.
- `mr-scope-inputs`, `mr-notes`, `mr-note` and `mr-post-note` serve the run
  controller (`local-review-handoff.py`); `forge` and `whoami` work on either
  forge.

### Trust model

Three inputs are assertions the ledger checks, never values it takes on trust:

- `--actor` asserts who the authenticated GitHub session belongs to. It is
  compared against the live `gh api user` login and fails on mismatch; it cannot
  select whose comments count as actor-owned. `AGENT_LOOP_REVIEW_ACTOR` pins the
  same identity for a whole relay.
- `--threads-file` is offline input, not independently authenticated evidence.
  Capture it through a trusted channel and pass `--expected-threads-sha256` (or
  set `AGENT_LOOP_REVIEW_THREADS_SHA256`) from that channel. The digest detects
  changes after capture; a digest computed from the same untrusted file proves
  no GitHub provenance. Prefer a live fetch whenever provenance is required.
- Every thread must carry the repository and PR number it came from, and must
  match the `--repo` / `--pr` under review.

## Programmatic API

```typescript
import {
  writeResult,
  writeBlockedResult,
  readResult,
  formatFindings,
  verifyLedger,
  reconcile,
  postRoster,
  readRoster,
  coverage,
  verifyCoverage,
  classifyRange,
  buildTelemetryRecord,
  emitTelemetry,
  prCommentSink,
} from '@loomantix/review-ledger';

// Format findings table
const markdown = formatFindings([
  {
    path: 'packages/logging/src/index.ts',
    line: 15,
    severity: 'blocking',
    lens: 'security-reviewer',
    rootCause: 'Missing redaction on tenant ID',
  },
]);
```

## Migration from `review-ledger.py`

The subcommands and flags mirror `review-ledger.py`. For a marker whose protocol
version and engine both implementations support, the marker layout, content
hashing, and verification rules are intended to match. This package's tests pin
those rules for this implementation only — they do not execute
`review-ledger.py` or compare against its output, so they cannot detect drift
between the two. Verify compatibility against the implementation you exchange
records with rather than relying on this suite.

1. **Execution**: replace `python3 <skill>/scripts/review-ledger.py ...` with
   `node <skill>/scripts/review-ledger.js ...` (the vendored bundle). No Python runtime
   is needed; the external Git and GitHub CLI prerequisites above still apply.
2. **Fingerprints are supplied, not derived.** As in the Python, a fingerprint
   is a caller-chosen stable token for one root cause, passed as
   `--fingerprint`. This package deliberately ships no fingerprint generator: an
   engine-local hashing scheme would drift from the tokens already recorded on
   open PRs and would not agree across engines.
3. **Engine set.** This package accepts `codex`, `claude`, `gemini`, and
   `antigravity`. Before exchanging records with another implementation,
   confirm that it supports the selected engine and protocol version.
4. **`formatFindings` is additive**, with no counterpart in the Python. It is a
   presentation helper and no verification path depends on its output.

## License

Apache-2.0. Copyright 2026 Loomantix Inc.

### Aggregate usage without model identity

The writer emits telemetry v3 when a measured token bucket explicitly has
`model: null`. Such records contain exactly one aggregate bucket with
`effort: null`; model-attributed buckets cannot be mixed into the aggregate.
The remaining fields and validation match v1. Known-model records continue to
emit v1, and the reader accepts both versions, requiring marker/payload agreement.
Telemetry v2 remains reserved for the assurance contract. Consumers must add v3
support before rolling out producers of aggregate usage.
A null model is unknown identity, never a model identifier or a zero-cost model.

`enrich-telemetry-duration` fills a null `durationSeconds` on one existing,
actor-owned review record. It requires `--repo`, `--pr`, `--idempotency-key`,
`--engine`, `--round`, `--base`, `--head` and `--duration-seconds`; all identity
fields must match. A known duration is retained, other measurements are
preserved, and replay creates no comment. Failures are reported without failing
the review. Callers must honor extraction and publication opt-outs; the runner
uses only an observed, successfully returned launcher interval.

Managed Agy reviews consume the terminal JSON usage envelope documented in
[Antigravity headless mode](https://antigravity.google/docs/cli/headless/).
A fresh single-turn invocation supplies the pass interval; resumed cumulative
sessions are deliberately excluded. Requested model settings are not observed
model identity and are not copied into token buckets. These records use
`tokenSource: "terminal-json"`; they are not session-log measurements.

### Move review metrics out of PR conversations

The default destination remains `pr` for mixed-version compatibility. No
repository is switched by installing this version. The record stays in the
adopter's own GitHub repository; export is pull-only with read credentials.

1. Update downstream readers to consume `review-ledger export` JSONL, including
   `store-issue` source lines, before switching any repository.
2. Install the bundle, gate reader, and rendered configuration from the same
   upstream revision. Older readers reject the new `store` key.
3. A maintainer runs `review-ledger metrics-setup --repo owner/repo`. This creates
   the reserved `activeloom:review-metrics` label and a locked issue. Subscribers
   receive a notification per record. Running setup again reuses the locked
   active store. It does not alter repository configuration.
4. Set `telemetry.store: issue` in `.activeloom-config.yml` and sync. The generated
   `review-telemetry.json` supplies `LOOM_REVIEW_TELEMETRY_STORE` beside the bundle.
   An explicit environment value takes precedence. There is no dual-write.
5. Confirm `export --pr <number>` includes the new `store-issue` record and
   `complete: true`. Metrics emission failures remain nonfatal to reviews.

Emission requires exactly one open, locked labeled issue. A missing, unlocked,
ambiguous, full, or unreadable store does not fall back to PR comments or create
an issue. At 2,000 comments the writer warns to run
`review-ledger metrics-rotate --repo owner/repo`; 2,500 is the conservative
writer ceiling. Rotation locks the replacement before retiring the previous
store. Closed stores and their records remain available to the exporter.
If setup or rotation stops midway, inspect the labeled issues, keep every old
record, and restore exactly one open locked store before retrying emission.
Concurrent setup/rotation is unsupported and detected by the final discovery.
GitHub locking and label operations require the operator's existing issue
permissions; the commands do not request or create credentials.

`emit-telemetry` returns a validated `recoveryRecord` on delivery failure.
Save that object locally as `metrics-recovery.json`; the runner does this in
its private pass output directory. After repairing the store, a person runs:

```bash
review-ledger replay-telemetry --repo owner/repo --file metrics-recovery.json
```

Run it through the synced bundle, which has the rendered `review-telemetry.json`
beside it, or with `LOOM_REVIEW_TELEMETRY_STORE=issue` set: a copy with no file
beside it selects `pr`. The retry preserves the idempotency key and never posts
recovery text to the PR. A permission failure on a locked store skips the record; do not widen a
reviewer's credentials to make it pass. The runner's `telemetry-recorded`
probe returns only a boolean and is not review-control evidence.

Rollback: set `telemetry.store: pr` and sync. Export keeps reading both sources.
Legacy comments are not deleted, edited, hidden, or backfilled by this migration.
Ledger records, findings, dispositions, and attestations stay on the PR.

### Report and load records

```bash
review-ledger report --repo owner/repo --since 2026-10-01 --until 2026-10-31
review-ledger export --repo owner/repo --prs 100-140 > records.jsonl
```

The human-facing report shows known token counts by engine and PR, pass-level
finding outcomes, and the maximum observed review round per PR. Unknown usage
is explicit. Multiple runs can restart round numbering, and metrics never
prove convergence; use the review ledger for that question. Counts are sums of
pass measurements, not unique findings. No skill or runner invokes `report`.

With DuckDB installed, load the JSONL separately from the review process:

```sql
CREATE TABLE review_export AS SELECT * FROM read_json_auto('records.jsonl');
SELECT schema, complete FROM review_export
WHERE schema = 'activeloom.review-metrics.export-trailer/v1';
SELECT record.pr, record.engine, record.durationSeconds
FROM review_export WHERE schema = 'activeloom.review-metrics.export/v1';
```

Require one trailer with `complete = true` before treating an export as complete.
Inspect conflicts and rejected/malformed counts as well. Completeness compares
comments read with each source's reported count; it is not an immutable snapshot
and cannot prove that nobody previously deleted a comment. Re-export after
concurrent writes and upsert on `record.idempotencyKey`; `source.updatedAt`
exposes duration enrichment.

[`review-metrics-record.schema.json`](protocol/review-metrics-record.schema.json)
describes the allowlisted writer record (v1 and v3; v2 is reserved). The runtime
validator also enforces arithmetic and cross-field invariants. Readers tolerate
additive top-level fields; writers project onto known fields. Breaking record
changes require a new record version; the export envelope has its own version.
The export schema remains a permissive envelope around reader records, so
additive record evolution does not require an envelope change.

The package's ordinary test job includes an AST check rejecting new direct
network clients and non-git/gh subprocess routes. It is a CI architectural
check, not a runtime sandbox for modified source or a substituted `gh` binary.
No new account, service, app, or push exporter is introduced.
