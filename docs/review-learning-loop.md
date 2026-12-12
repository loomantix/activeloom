# The review learning loop

Every review cycle teaches something. This doc says where each lesson goes so
it is still there for the next one — and, in particular, why writing it in the
obvious place loses it.

## The failure this prevents

Role prompts (`.claude/agents/*`, `.codex/references/roles/*`,
`.agents/references/roles/*`) and the `critique` / `deepcritique` skills are
**upstream-owned**. The sync engine rewrites them from the pinned upstream tag
on every run. A reviewer that learns a lesson mid-cycle and edits the role
prompt in the consumer repo has written into a file the next sync PR reverts —
silently, inside a large routine diff that reviewers skim.

Worked example: a consumer repo added five review rules to the role prompts and
critique skills across all three engine surfaces, in one commit. Two days later
the next round of sync PRs — one per engine — reverted every one of them.
Nothing warned; the rules just stopped being applied, inside diffs whose titles
said "Sync from upstream". The rules themselves were good, and one had already
been upstreamed independently into `gemini-platform`, which is why that engine's
sync PR reverted four of the five rather than all five.

## The layers

| Layer                                             | Owner        | Holds                                                                             |
| ------------------------------------------------- | ------------ | --------------------------------------------------------------------------------- |
| Role prompts + `critique` / `deepcritique` skills | this repo    | Review heuristics true of **any** codebase                                        |
| `.review/addendum.local.md`                       | the consumer | That repo's **instances**: its flags, paths, invariants, past defects             |
| `CLAUDE.md` / `AGENTS.md` / `GEMINI.md`           | the consumer | How to build, test, and ship — read by every session, not just reviews            |
| `.review/invariants.json`                         | the consumer | That repo's **executable** invariants: commands that block a change before review |

The first three layers are read; the fourth runs. See
[the fourth layer](#the-fourth-layer-executable-invariants).

### The routing test

> **Would this rule still be correct in a repo that has never heard of this
> product?**

- **Yes → upstream.** It is a _class_ of defect. Open a PR against the engine
  platform repo. A generic rule written into a consumer's addendum is not
  wrong, it is just invisible to every other repo that needs it.
- **No → the addendum.** It names this repo's flags, paths, services, or past
  incidents. It is an _instance_, and upstreaming it would push one product's
  vocabulary into 25 unrelated repos.

Most lessons split. "Evaluate a new state branch under every mode flag, not
just the one the author had in mind" is the class; "the modes here are
`clipboardFirst` / `deliveryMode` / the two recovery flags" is the instance.
Upstream the first sentence and write the second in the addendum — the upstream
rule tells the reviewer to go read the addendum for the axes.

## The addendum

`.review/addendum.local.md`, at the consumer repo root. Engine-neutral on
purpose: all three engines read the same file, so a lesson learned during a
Codex round is applied by the Claude round that follows it.

Two properties make it safe to append to:

- **It is in no sync manifest.** No upstream target writes that path.
- **It is in no consumer's `allowed_destinations`.** Even a compromised or
  mistaken upstream manifest is refused at the consumer's allowlist. This is
  deliberate and should stay that way: the file's whole value is that it cannot
  be overwritten from outside the repo. Do not "helpfully" add `.review/**` to
  an allowlist, and do not bootstrap the file with a `create_if_missing:` sync
  target — that trades the guarantee for a convenience.

Every role prompt and the `critique` skill tell the reviewer to read it if
present and to review from the prompt alone if it is absent, so a repo that has
never created one loses nothing.

### Adding it to a new repo

1. Create `.review/addendum.local.md`. Start it with a line saying it is
   repo-owned and never synced, then add sections named for the lenses that
   read them (`code-reviewer`, `silent-failure-hunter`, `pr-test-analyzer`, the
   `critique` orchestrator, plus an "all lenses" section).
2. Leave `.review/**` out of the consumer config's `allowed_destinations`
   (every `allowed_destinations` in it, if the repo scopes them per harness). Add a comment there saying the omission is
   deliberate, so a later reader does not read it as an oversight.
3. Optionally add a pointer paragraph in the repo-owned instruction files
   (`CLAUDE.md`, `AGENTS.md`, `GEMINI.md`). The synced prompts already point at
   the addendum, so this is a bridge for engines and sessions that are not
   running a review skill — and it is what makes the mechanism work in a
   consumer whose sync tag has not advanced yet.

Nothing else is per-repo. The same three steps work in any consumer of any of
the three platform repos.

## The guardrail ladder

Prose is the weakest place a lesson can live. Addenda grow, overlap and are
followed less the longer they get, so the strongest response to a recurring
defect is often to make it impossible or to catch it mechanically.
Shopify's public write-up
[_90 days to Black Friday_](https://shopify.engineering/rust) makes the same
case. The rungs, strongest first:

- **Structural** — a type, schema, interface or module boundary makes the
  defect unrepresentable: typestate, a declared input struct, a strict schema
  loader, an exhaustive switch.
- **Deterministic** — a lint rule, test invariant or CI check catches it, or a
  `kind: command` rule in
  [`.review/invariants.json`](#the-fourth-layer-executable-invariants) blocks
  the change before any reviewer reads it. Fast feedback is the point: a check
  that answers in about a second runs on every change.
- **Classifier** — a `kind: classifier` rule asks a yes/no question about the
  diff when the defect needs semantic judgement a script cannot make. It is
  asked of both the raw and the comment-stripped diff (see
  [Classifier rules](#classifier-rules)), and it costs a model call per
  matched file.
- **Prose** — an actionable addendum entry or upstream role-prompt rule, for
  what still needs a reviewer's judgement.

Pick the highest rung proportionate to the lesson's impact, how often it
recurs, and what enforcing it costs. One serious finding can justify a
structural fix; a focused test can be the better answer than a broad
migration. The rungs are named, not numbered, so the ladder can gain a rung
without renumbering anything that cites it.

## The harvest step

At the end of a review cycle — when the ledger converges, or a round produces a
finding that surprised the author — ask one question:

> **What did this round teach that a cold reviewer could not have known from
> the diff and the generic prompts?**

Concretely, the lessons worth harvesting are:

- A defect an engine **missed** that a later engine caught. The lens that
  should have caught it is under-specified; that is an upstream fix if the
  defect class is generic.
- A **green signal that lied** — a suite that reported success while checking
  nothing, a config that scoped a job out, a mirror spec that stayed stale.
  Almost always repo-specific, and almost always invisible to a cold reader.
- A **claim accepted without evidence** that turned out false, especially about
  un-diffed code ("the existing pipe already handles this").
- A **round that fixed the previous round's fix** in the same few lines. That
  is a seam problem, not a defect; record the seam.
- A **false positive** an engine keeps re-raising. Recording the settled answer
  in the addendum stops the whole fleet's next round from relitigating it.

Then place each lesson:

1. **Climb the [guardrail ladder](#the-guardrail-ladder) first.** Pick the
   highest rung the lesson warrants.
2. **A guardrail rung becomes a follow-up, not a fix in this PR.** For a
   structural, deterministic or classifier lesson, name the guardrail and the
   repository that can enforce it, then reuse an existing issue or, when you
   are authorized to, file one. The guardrail is built in its own change, so
   the reviewed PR stays the diff its reviewers converged on. A read-only
   review puts the proposed follow-up, and any interim wording, in the
   handback it is allowed to write.
3. **Add an interim entry only when a reviewer can act on it.** Until the
   guardrail is enforced, an addendum entry earns its place only when a cold
   reviewer can perform a specific check that existing guidance does not
   already cover. Link the tracking issue when there is one. A structural
   refactor no reviewer can check stays in its issue.
4. **Route the residual prose** — the prose-rung lessons and any interim
   wording — by [the routing test](#the-routing-test): upstream role prompts
   for the class, the addendum for the instance.

Do not harvest routine findings. The addendum is a ledger of what the prompts
cannot derive, not a log of every issue found.

## The fourth layer: executable invariants

`.review/invariants.json` is a repo-owned contract of command and classifier
rules that run before review and again at the ship gate. It shares the addendum's
guarantees: it is in no sync manifest and must stay out of every
`allowed_destinations`, so nothing upstream can write it. A repo without the
file is unaffected.

```json
{
  "version": 1,
  "rules": [
    {
      "id": "no-direct-db-access",
      "kind": "command",
      "severity": "block",
      "description": "Handlers use the repository layer, never the driver.",
      "paths": ["src/handlers/**/*.ts"],
      "argv": ["node", "scripts/check-db-access.mjs"],
      "timeout_seconds": 60
    }
  ]
}
```

Validation is strict: an unknown key or `kind`, a missing field, or a duplicate
`id` fails with the offending path (`rules[0].argv`), so a misspelled rule
cannot be skipped silently. Check a draft with
`node <skills root>/critique/scripts/review-ledger.js invariants validate --file .review/invariants.json`.

- `id` is stable: 1–64 lowercase letters, digits and inner hyphens. Waivers and
  reports refer to it.
- `kind` is `command`, the deterministic option, or `classifier`, a yes/no
  question a model answers (see [Classifier rules](#classifier-rules)).
  `severity` is `block`; there is no warning level, because a lesson that
  should not block belongs in the addendum.
- `paths` are globs anchored at the repo root, using `*`, `**` and `?`. A rule
  runs only when a changed file matches: a rename matches on either path, a
  deletion on its old path. Otherwise it is `not-applicable`.
- `argv` runs without a shell. `timeout_seconds` defaults to 60.

### How a rule runs

The **merge base's** contract decides what runs. The head's contract is
validated, and its added, edited and removed rules are reported as pending
until they merge, so a pull request cannot run a command it introduced or
weaken a rule it breaks. That includes the rule's own checker: an `argv`
element naming a regular file tracked at the merge base, such as
`scripts/check-db-access.mjs` above, resolves to the merge base's copy, so
the change cannot rewrite it. A bare program name stays a `PATH` lookup.

That rewrite applies to **every** relative `argv` element that names a regular
file (or an in-tree symlink to one) at the merge base, data arguments included:
`["node", "scripts/check.mjs", "package.json"]` checks the merge base's
`package.json`, never the head's. Read the content under check through
`INVARIANT_FILES`, `INVARIANT_CHANGES` and `INVARIANT_HEAD_DIR`, not through
`argv`. Nothing else is pinned. A directory (`python3 tools/check` with a
`__main__.py`), a path absent at the merge base (`node_modules/.bin/tool`), a
path inside an option (`--config=eslint.config.js`) and anything resolved from
the working directory (`python3 -m pkg`, `npm run`, `npx`, a tool's config
discovery, a test runner) run or load the head's copy. Such a rule is only as
strong as head code the change can rewrite, and that code runs as the operator,
so it can also write the local receipts and approvals the gate reads. Name a
merge-base script when the check must not be weakened by the change it checks.

A first opt-in PR therefore runs nothing: it passes
once its contract validates, and reviewers audit the pending rules. Deleting
the contract keeps the merge base's rules running for that PR.

Each rule's command runs in a disposable, read-only snapshot of the head (with
no `.git`), with a stripped environment: `PATH`, locale and time zone survive;
tokens, agent sockets and the operator's `HOME` do not. It gets a private
writable `TMPDIR` and these variables:

| Variable                                   | Value                                                            |
| ------------------------------------------ | ---------------------------------------------------------------- |
| `INVARIANT_BASE`, `INVARIANT_HEAD`         | Merge-base and head commit SHAs                                  |
| `INVARIANT_TARGET`                         | The target branch tip the comparison was resolved from           |
| `INVARIANT_BASE_DIR`, `INVARIANT_HEAD_DIR` | The two snapshots; the command starts in the head's              |
| `INVARIANT_FILES`                          | A file of matched paths that exist at the head, NUL-separated    |
| `INVARIANT_CHANGES`                        | A JSON file of matched changes: `status`, `old_path`, `new_path` |
| `INVARIANT_RULE_ID`                        | The rule's `id`                                                  |

This isolates the command from the operator's credentials, not from the
machine: it still has the network and can read outside its snapshot. A
contract is code the repository's maintainers merged; review it as such.

**Exit 0 passes and exit 1 reports a violation.** Every other exit, a signal,
a failure to start and the timeout are incomplete checks: they block, and they
can never be waived, because the check did not run. Wrap a tool with a
different convention:

```bash
#!/usr/bin/env bash
# This tool exits 0 when clean, 2 on findings, and anything else on error.
my-linter --null-separated-paths "$INVARIANT_FILES"
case $? in 0) exit 0 ;; 2) exit 1 ;; *) exit 3 ;; esac
```

### Classifier rules

A `classifier` rule asks a question a deterministic check cannot answer, such
as "does this handler await independent requests one after another?". The
question is phrased so that **YES means violated**:

```json
{
  "id": "no-sequential-awaits",
  "kind": "classifier",
  "severity": "block",
  "paths": ["src/**/*.ts"],
  "question": "Does this change await two independent requests one after the other instead of together?",
  "max_bytes": 20000,
  "strip_required": false
}
```

The operator chooses the model in their review profile with the `review-setup`
skill: `checker.engine` (`claude` or `codex`), `checker.model` and
`checker.effort`. There is no default model. Until one is set, a matching
classifier rule blocks and names `review-setup`.

For each matched file the checker is asked twice: once with the raw diff and
once with a diff of the file with every comment removed, so a persuasive
comment cannot talk it out of a YES. Either YES is a violation. Each call
carries only the question, the file's repository-relative path and that one
diff. The checker CLI runs headless from an empty temporary directory, at most
four calls at a time, 30 seconds each. Claude runs with no tools, MCP servers
or customizations. Codex offers no switch for its shell tool, so it runs in its
read-only sandbox without the user's Codex config or rules: it cannot write,
but it could still read files the operator can. It still
uses the operator's sign-in and sends that input to the model provider, so a
classifier rule sends the matched diffs off the machine; the merge-base
authorization above means only a merged rule can do that.

Comments are stripped from the complete base and head files before they are
diffed, with the bundled JavaScript parser, for `.js`, `.jsx`, `.mjs`, `.cjs`,
`.ts`, `.tsx`, `.mts` and `.cts`. The result is checked: it must parse with no
comments left and the same code tokens, so string, template and regex literals
are untouched. Any other file type is `unsupported`, and a file the parser
rejects is `error`; either way only the raw diff is asked, unless the rule sets
`strip_required`, which makes it block instead.

Only an exact `YES` or `NO` on the first line of the answer counts. Each of
these blocks as an incomplete check, which can never be waived: no checker, any
other answer, the CLI missing or exiting with an error (retried once), the
timeout, a binary or non-UTF-8 file, and a diff over `max_bytes`. A diff is
never truncated; split the change or raise the limit. A completed YES can be
waived like a command violation.

Valid verdicts are cached locally, keyed by the rule, its question, the
checker's fixed instructions, the path, the variant, the exact input, the
checker settings and the preprocessing version; a silent PR keeps its cache in
its own silent store. An identical question is answered from the cache rather
than asked again, even with `--rerun`. A failed call caches nothing, so the
next check asks again.

### Where it runs

`review-ledger invariants check` is one shared receipt check for every entry:
a herd build before it reports its PR, `agent-loop` after it opens the draft
and again with `--ship` before marking the PR ready, `hreview` and the `horch`
/ `hloop` orchestrators before a review chain, and `horch`'s ship gate. A
receipt bound to the repository, merge base, head, head
tree, effective contract, runner version and, for a contract with classifier
rules, the checker settings is kept locally and reused, so
repeated entries do not rerun the commands. At ship time the target is read
again: an unrelated advance reuses the receipt, but a changed target contract
blocks until the PR merges or rebases the target.

The check posts a `review-invariants:v1` report on the PR with each rule's
status, exit code and matched files, each classifier file's strip status and
per-variant verdicts, the contract changes and any overrides. Command output
and model prose never go there; the last 40 lines stay in the local receipt
and the terminal that ran the check. On a silent PR the report stays in the
local store and appears in the end-of-loop summary.

### Waivers

A commit between the merge base and the head can ask to waive a completed
violation with a trailer:

```text
invariant-override: no-direct-db-access: migration shim, removed in the follow-up issue
```

The trailer is only a request. The operator approves it in their own
terminal; agents never run this command:

```bash
node <skills root>/critique/scripts/review-ledger.js invariants approve \
  --repo <owner/repo> --base <target tip> --head <head> --rule no-direct-db-access
```

It shows the rule, the reason, the failed result, the target and the head,
and records the approval under
`$XDG_CONFIG_HOME/activeloom/invariant-approvals/<owner>__<repo>/`. The
approval is bound to the rule's definition, the reason and the content of the
matched files: unrelated commits and target advances keep it, while a change to
a matched file or to the rule needs a new approval. Another machine without the
approval runs the check again and needs its own. Reviewers audit every
override and contract change the report lists.

## Hygiene

- **One claim plus its evidence per entry.** Cite the PR or issue that produced
  it. An entry a reader cannot check is an entry they cannot prune.
- **Prune on absorption.** When an upstream prompt grows a rule that covers an
  addendum entry, delete the entry. Otherwise the addendum grows into a second
  copy of the role prompts and stops being read.
- **Prune on promotion.** Once a structural, deterministic or classifier
  guardrail is merged **and enforced** on the consumer's normal validation
  path — blocking CI, a type error, a failing test, or a blocking
  `.review/invariants.json` rule — delete the claim it covers, citing the
  guardrail PR and the evidence that it enforces. Prune only that claim; keep
  any part of the entry the guardrail does not cover. A warn-level lint, or an
  upstream merge the consumer has not yet adopted, leaves the entry in place.
  When an entry's tracking issue has aged, reassess that entry on its own:
  escalate the issue, rewrite the entry, or retire it.
- **No secrets and no sensitive data.** The addendum is a normal committed file
  with the same content rules as any other repo Markdown — in a
  PHI/PII-handling repo, that means redacted identifiers, not raw ones.
- **Upstreaming ships on the tag, not the merge.** A merged platform PR reaches
  migrated consumers only when the `sync-v2` tag advances. Until then the consumer's
  addendum is the only place the rule is live, which is a reason to write the
  instance there even when the class is already upstream in flight.
