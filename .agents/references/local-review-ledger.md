# Local Review Ledger

Use an open draft pull request as the durable ledger for every local review
pass. The ledger is part of the review contract, not optional reporting after
the code changes.

This document is the engine-neutral protocol. Its source lives in ActiveLoom's
`packages/review-ledger` package and it is vendored verbatim into each harness
root, so all engines read the same contract. Anything specific to one engine — its skill names, its
vendored helper path, its lens roster — belongs in that engine's
`REVIEW_WORKFLOW.md`, not here.

Throughout, `<ledger-helper>` stands for this engine's vendored copy of
`review-ledger.js`. Your `REVIEW_WORKFLOW.md` gives the concrete path.

## Roles, not engine names

The protocol has two roles:

- **author** — the engine that wrote the change. Exactly one per pull request.
- **reviewer** — an engine that reads the change cold. A roster can name up
  to three distinct reviewers, or up to two with strict author exclusion.

`gemini` and `antigravity` are two spellings of one engine. Markers in either
spelling parse, and an attestation in either spelling counts for that engine,
but the reviewer list cannot contain both. Strict exclusion applies to both
spellings of the author. Supersede a conflicting roster with `post-roster`.

Every ordering, restart, and convergence rule below is written against those
roles. No rule names a specific engine, and adding a fourth engine changes no
rule in this document.

By default the author engine can participate as a declared reviewer in a fresh
session. Its pass counts toward participation and eligible lens coverage.
Only distinct non-author engines count toward the cross-model coverage tier.
Set `review.exclude_author: true` in herd configuration for strict exclusion.

## Declare the review roster

Participation must be **declared**, never inferred. An engine that has not
posted an attestation is indistinguishable from an engine that was never going
to run, so without a declared roster no reader can tell a round that is
incomplete from one that is finished.

Before the first reviewer runs, post the roster:

```bash
node <ledger-helper> post-roster \
  --repo <owner/repo> --pr <number> --head <full-head-sha> \
  --author <engine> --reviewers <engine[,engine[,engine]]|none> \
  --content-file <regular-utf8-file> [--exclude-author|--no-exclude-author]
```

To include the author, list it in `--reviewers`; the helper never adds it. For
strict exclusion, omit the author from the reviewer list and pass
`--exclude-author`. Without a mode flag, a roster that supersedes another keeps
that roster's mode, and a first roster records `exclude-author=false` even when
the list omits the author. After an ownership transition the new owner's roster
counts as a first roster: it inherits no mode, so pass `--exclude-author` again
to stay strict. Otherwise only `--no-exclude-author` relaxes a strict roster.
`post-roster` does not read herd configuration. The author cannot be the only
reviewer: declare that as solo with `--reviewers none`. The helper writes one
marker to the pull request:

```text
<!-- local-review-roster:v2 author=<engine> reviewers=<engine[,engine[,engine]]|none> head=<sha> supersedes=<comment-id|none> exclude-author=<true|false> declaration-sha256=<hash> -->
```

`declaration-sha256` covers the declaration, not just the reason prose beneath
it. Its pre-image is these lines, joined by `\n`, followed by a blank line and
the content:

```text
local-review-roster:v2
author=<engine>
reviewers=<engine[,engine[,engine]]|none>
head=<sha>
supersedes=<comment-id|none>
exclude-author=<true|false>
```

The digest binds the policy to the declaration and its justification. Legacy
v1 and v2 rosters without `exclude-author=` retain strict exclusion. Verify
older v2 digests by omitting the entire `exclude-author=` line.

`head=` binds the declaration to the commit it was made over. A roster declared
while a branch held only documentation says nothing about the auth code that
lands on it later.

The authenticated relay actor owns the roster chain, and every local engine in
the relay must use that same pinned actor. `read-roster` returns the effective
declaration and the chain that produced it.

### Cross-actor lifecycle

Lifecycle discovery is PR-wide; findings, dispositions, attestations and coverage
remain actor-owned. `review-ledger lifecycle-state --repo <repo> --pr <n>`
partitions run/supersession chains by actor before resolving ownership. Run v1
digests alone are not repository/PR/actor-qualified identities. Complete pagination
and immutable GitHub edit metadata are required. Conflicting active chains,
edited markers or competing transitions block rather than selecting the newest.

An explicit ownership transition is a separate record by the new authenticated
actor. It preserves the old run, its terminal status (if any), findings and pins.
It never forges an old-actor end, marks convergence, grants a fresh budget, imports
foreign coverage, changes the author engine or modifies a running relay's pins.
Late old-owner findings remain historical context; a competing successor blocks.

The user creates a one-shot approval in their own terminal:

```text
python3 -I <herd-config.py> approve-transition --repo <repo> --pr <n> --head <full-head> --run-id <old-run-digest> --run-comment-id <old-comment-id> --from-actor <old-login> --to-actor <new-login>
```

It prints the complete confirmation phrase and stores a private expiring record.
Agents must not answer that prompt or manufacture the record. The approved worker
uses `local-review-handoff.py transition-run` with those same scope arguments and
`--approval-id <id>`. The new login must equal the live authenticated actor.
The command rechecks head/lifecycle before and after publication and reserves a
deterministic intent before writing. Retry uncertain publication with the identical
saved command. Expired or consumed approvals can reconcile existing publication
only; they cannot authorize another transition. Conflicts remain explicit blocks.

If the PR head moves after the transition but before the new owner's first run,
the pending transition no longer binds the current head. The user approves a
superseding transition at the exact new head for the same old run and actors,
adding `--supersedes <pending-transition-digest>`; the confirmation phrase then
ends with `superseding <digest>`. `transition-run` takes the same
`--supersedes` value. Its hashed binding carries `supersedes`, and the ledger
then treats it as the pending transition. The ledger accepts it only while the
named transition is pending and unconsumed, from that transition's new owner,
for the same source run, at a different head. It refuses a superseding record
from another actor, one naming a consumed or older transition, and a second
plain transition. A run must bind the newest pending transition at its head.
Without a superseding approval, `start-run` at a moved head still refuses.

After verified transition, obtain a separate explicit restart authorization and
scope decision. `start-run --restart --owner-transition-id <transition-digest>
--scope-decision keep` also needs the ordinary authorization file, tier, head,
base and engine-plan arguments, and the existing restart approval mechanism when
using a recorded approval. Transition authority is not restart authority.
The new run binds the transition in its hashed authorization content, keeps the
normal caps, and declares a fresh actor-owned roster. `next-pass`, pass/fix
authorization, finish, handoff/recovery, runner resume and shipping coverage all
use the same lifecycle guard. Earlier results cannot resurrect abandoned ownership.

Distribute the controller, ledger bundle, skills and protocol together. A pinned
older runner that lacks the lifecycle command must stop; do not replace its
control hashes to make it resume. A new implementation cannot prevent an older
client from attempting a write, but a current client rejects conflicting history
and never counts that client's late foreign evidence as its own coverage.

### Re-declaring the roster

Rosters supersede rather than replace. Posting a roster over an existing one
writes a new marker naming the previous comment in `supersedes=`; the previous
declaration stays on the pull request. Re-posting a byte-identical declaration
replays instead of appending.

Readers resolve the effective roster the way they resolve the review tier:

1. Read actor-owned issue comments in chronological order. Accept only a comment
   whose marker is one exact line in the grammar above and whose digest
   verifies. A malformed marker, a failed digest, or two roster candidates in
   one comment is a hard stop.
2. The chain must be a single path: exactly one first declaration, no two links
   superseding the same comment, no link superseding a comment that is not on
   the pull request, and every roster on the pull request covered by the chain.
   The newest link is the effective roster.

Unlike the tier marker, roster links carry **no ancestry requirement** between
their heads. Recording a transition always beats refusing it: a developer who
decides late that a change no longer needs a second reviewer must be able to
record that in one step, and a rebase must never make that step unreachable.
Hard stops are for genuine ambiguity — a forked or dangling chain, a forged
digest — never for a human changing their mind.

Pull requests carrying the older `local-review-roster:v1` marker still read. v1
put the declaration outside its own hash and named no commit, so it is treated
as **advisory**: its declared reviewers are still held to attesting the current
head, but a v1 solo declaration is not evidence a reader will repeat. Posting a
v2 roster supersedes the v1 comment and migrates the pull request in one step.

### How many reviewers

One non-author reviewer is the recommended floor and covers the great majority
of changes. A second adds real value mainly where a defect is expensive and
hard to see: auth, crypto, secret handling, schema and data-shape work, release
and sync tooling, or a change whose blast radius crosses repositories.

Solo review — `reviewers=none` — is a **legitimate outcome, not a degraded
one**. What it must be is declared, with the reason in the roster's content
file, at the head it applies to. That keeps the choice visible and attributable
on the pull request rather than resting on whoever remembered it. Narrowing to
solo late in a pull request's life is equally legitimate; post the narrowed
roster and it becomes an ordered, visible link in the chain.

### Reviewer order

A fresh sequenced `start-run` names who chose its plan with
`--order-source profile|explicit`; the controller refuses one without it and
never infers the source from the engines. An inheriting restart omits both the
plan and the source.

- `explicit`: the user named the `--cycle` or `--chain`. It runs as given,
  repeated slots and manual initiation rules included.
- `profile`: the controller reads `order.<tier>` and `order_mode.<tier>` from
  the review profile. Every configured engine the run leaves out needs
  `--exclude <engine>:<reason>`, the reason `unavailable`, `policy-ineligible`
  or `authorship-ineligible`. A `--cycle`, if given, must equal the configured
  order after those exclusions. One remaining engine cannot form a cycle: name a
  one-engine `--chain` with `explicit`. Under `random`, the controller draws
  uniformly from the legal orders (`uniform-v1`), records a sole legal order as
  `fixed` with reason `constrained`, and blocks when none is legal.

The run's hashed content binds the realized order beside the sequence or plan
marker:

```text
<!-- local-review-order:v1 mode=random|fixed|explicit policy=uniform-v1|none reason=drawn|profile|constrained|single|named excluded=<engine:reason[,…]|none> -->
```

`excluded` also carries `<engine>:declined`, under any mode, for an engine a
policy restart left out ([An engine that declines](#an-engine-that-declines)).
It is never an `--exclude` reason.

A run without it is unrecorded, never `fixed`. A duplicated marker, or one that
disagrees with its plan, fails closed. `start-run` returns the realized
`sequence` separately from the `requested` plan. Rosters, panes, announcements
and recovery use `sequence`, which `next-pass` reads from the same marker.

**One order per PR.** Every later run on the PR inherits the realized order,
across restarts, replays, owner transitions and scope keeps; nothing redraws
it. A start that names the same engines in a different order than a drawn one
is refused. Changed participation, or an order the controller cannot recover,
needs restart authority (`--restart` from the user, or `--restart-approval-id`)
with `--order-source explicit` and an explicit plan. A replacement PR draws
afresh.

**Coordination.** The starting host reserves the order before drawing (under
`$XDG_STATE_HOME/activeloom/review-order/`), so a crash, a retry or a concurrent
start on that host replays the first commitment. The run is then published, and
the PR-wide lifecycle is checked again: a simultaneous start from another
machine is refused as a competing run and blocks the PR; no order is redrawn. A
silent PR reserves inside its local store, so two silent stores for one PR
cannot see each other's order. A controller older than this marker ignores
`order_mode` and runs the fixed order. See decision record 0023.

## An engine that declines

A reviewer may refuse its pass on policy grounds. The answer stands: nobody
prompts the session again, rephrases the request or relaunches the pass.
`decline-pass` records the refusal as a blocked pass whose result carries the
blocker `engine-declined: policy-refusal`, and posts:

```text
<!-- local-review-declined:v1 run=<run-id> engine=<engine> round=<n> base=<sha> head=<sha> reason=policy-refusal result-sha256=<sha256> refusal-sha256=<sha256> content-sha256=<sha256> -->
```

It is not an attestation. The session's words stay private; only their digest is
published. The command refuses unless the pass is due and unattested at the
exact head, no finding is open, and the saved text names a refusal and no outage
or limit. An outage, a quota stop, a finding and a clean result keep their own
routes. `next-pass` then reports `declined`, and no further pass is authorized
in that run.

The run stays active and blocked until the user decides, except in a herd chain
under protected full auto: `herd-config.py record-policy-restart
--declined-engine <engine>` ends it as aborted and records one budgeted policy
restart. It requires every automatic-restart guard, the same head, and another
engine that the roster lists as a reviewer and is not the author. The new run
inherits the ended run's plan and order without that engine, and says which
engine was left out and why.

## Coverage and completeness

Coverage is computed from actor-owned attestations naming the pull request's
**exact current head**:

```bash
node <ledger-helper> coverage        --repo <owner/repo> --pr <number> --head <full-head-sha>
node <ledger-helper> verify-coverage --repo <owner/repo> --pr <number> --head <full-head-sha>
```

`coverage` reports; `verify-coverage` additionally refuses a ledger that would
assert something untrue about what happened. Both report a tier over distinct
**non-author** engines: `solo` (none), `cross` (one), `full` (two or more).

`verify-coverage` refuses when:

- no roster is declared;
- a declared reviewer has not attested this head;
- a solo relay is declared in the v1 grammar, whose declaration sits outside its
  own hash;
- a solo relay was declared at a commit other than this one;
- a declared solo relay carries no attestation from the author engine.

Missing or stale roster evidence clears in one `post-roster` step at the current
head, available at any point in a pull request's life. Missing review evidence
clears when the named engine posts its attestation, or when the developer
deliberately re-declares the roster to reflect the review they judge sufficient.

**Neither command is a merge gate.** The ledger records evidence; it holds no
authority over whether a change ships. Do not wire `verify-coverage` into branch
protection, a required check, or anything that reads as one. A developer who has
looked at a change and judged the review it has had to be enough merges it, and
no roster state may make that impossible or require a workaround to reach.

### The head is the invalidation rule

An engine's attestation is evidence for the exact commit it names, and for no
other. That single fact replaces every position-based restart rule:

- an engine whose newest attestation names an **earlier** commit has not
  reviewed what the pull request currently contains, and is missing from the
  round;
- an engine whose attestation names the **current** commit has, regardless of
  what moved the head, which engine moved it, or how many rounds preceded it.

So a material fix does not "restart at the first engine". It moves the head,
which invalidates exactly those attestations that named the old head — no more.
An engine that already attested the post-fix commit stays valid and does not
re-run. This is what keeps a three-engine relay from costing appreciably more
than a two-engine one; a whole-round restart would spend passes re-confirming a
commit that had already been read cold.

A round is complete when every declared reviewer holds an attestation at the
current head. Convergence additionally requires a later non-material pass by a
different engine after the last material fix, if any, and that every
local-review thread carries a disposition reply and is resolved.

## Establish the PR boundary

After the changeset classification below finds a review-significant file, and
before any cleanup or adversarial review:

1. Require a clean, committed feature branch.
2. Reuse the open PR whose head is that branch. If none exists, push the branch
   and open a draft PR before running a reviewer.
3. Record the PR number, base branch, current PR head SHA, and exact base SHA.
4. Refuse to review a different local branch or a stale local head.

Never force-push during a review relay. A moved remote head ends the pass.

## Classify the changeset

Classification is the first step of every review entry point, before the PR
boundary above. This is the shared definition for the `<base-sha>..<head-sha>`
review range:

- **Source code** — `.ts`, `.tsx`, `.js`, `.jsx`, `.py`, `.rs`, `.go`, `.java`,
  `.cpp`, `.c`, `.h`, `.cs`, `.rb`, `.swift`, `.kt`, `.sh`, `.bash`.
- **Prompt surface — source, whatever the extension.** Every path under the
  engine's prompt directory, including its Markdown. These files are read by the
  model as instructions and sync to every consumer, so a defect in them ships
  exactly like a code defect. Classifying them as docs would make the review-tier
  triggers unreachable for the surface they were written to protect.
- **Docs, inert config, or fixtures** — `.md`, `.txt`, `.gitignore`,
  `.gitattributes`, `LICENSE`, `CHANGELOG`, `README`,
  `.env.example`, paths under `docs/`, `*.fixture.*`, and snapshot files.
- **Review-significant config** — workflows, dependency manifests and lockfiles,
  schemas, migrations, deploy configuration, and sync targets are source even
  when their extension is `.yml`, `.yaml`, `.json`, or `.toml`.
- **Anything else** — treat as source.

Zero review-significant files means **human glance**: a human reads the diff and
merges, and no review chain runs. The entry point prints one line and stops
before it requires or opens a draft PR, checks context, resolves a round or
stance, takes a telemetry snapshot, or writes a result, attestation, tier or
refactor marker, or telemetry record — so none of those artifacts exists for a
human-glance range. One or more review-significant files means the normal chain,
unless the workflow recommends human glance for a small change, which stops the
same way until a human asks for the chain, or the range is a dependency update.
A dependency update — every review-significant file a dependency pin change —
never gets a review chain: it stops the same way and gets a dependency analysis,
which records its verdict in a `dependency-analysis:v1` comment at the exact
head. A mixed changeset is not a partial human glance; in a bump-plus-code range
the code follows the chain and the dependency files get the analysis.

The workflow's "Human glance" section names the range each entry point
classifies, the small-change recommendation and its overrides, the
dependency-update route and its mixed-range rule, and the controller-scheduled pass that skips the
gate. A later push that adds a review-significant file takes the
PR out of human glance, and the normal tier resolution then covers the whole
range.

The file and size rules above are executable: `review-ledger classify-changeset
--base <sha> --head <sha>` returns `skip`, `smallChange`, and `dependencyUpdate`
with `dependencyPaths`, `derivedPaths` and `derivedChecks` alongside per-file
classifications, and every entry point uses those flags for the file, size, and
dependency gates. `derivedPaths` lists declared derived artifacts (from the
repository's unchanged `.review/derived-artifacts.json`, with no declared source
changed) that a dependency update carries; `derivedChecks` names the CI checks
that must pass at the exact head in their place. A file is a dependency
pin change only when its kind is known and every changed line is a recognised
version, pin, tag, or digest line, with complete pinned before/after contents
proving that non-pin fields and structure stayed unchanged. Missing context or
unsupported syntax keeps the file on the normal route. That recognition is a
best-effort heuristic over lines, not a parse, so `--force-review` reports
`dependencyUpdate: false` and `dependencyReviewForced: true` for a range that
would otherwise be a dependency update, keeping `dependencyPaths`; entry points
pass it under the workflow's durable dependency review override: a direct human
request, a current or previously applied `review: full` label, or a matching
always-Deep repository tier extension. Lockfiles and gitlinks
are the content-independent exceptions; renames and mode transitions still
take the normal route. Neither a manifest filename alone nor a bot author
makes a range a dependency update.

The same call returns the class each file's churn belongs to — `app`, `test`,
`docsConfig`, `generated` — which is a separate axis from whether the file is
review-significant. A lockfile is both generated and review-significant: the
dependency bump must be analysed, and its line count must stay out of every
ratio.

## Build one immutable review packet

Review fan-out must use one canonical description of the changeset. Without an
explicit contract, each lane tends to rebuild the PR context, ingest the whole
diff, and inherit unrelated implementation conversation. That duplicates the
largest inputs to the pass and reduces the useful context available for review.

Resolve these values once, before invoking any cleanup or adversarial lane:

```bash
git diff --name-only <base-sha>..<head-sha>
git diff --stat <base-sha>..<head-sha>
```

Create one immutable review packet containing, in this order:

1. canonical repository identity and PR number;
2. exact base SHA, reviewed head SHA, and literal review range;
3. resolved round and stance;
4. changed-file list and diff stat, copied exactly from the commands above;
5. repository and path-specific instruction files the lanes must read; and
6. the output contract: actionable findings only, with severity and `file:line`
   evidence, or `NO FINDINGS`.

Use this canonical prefix shape so prompt wording as well as data stays stable:

```text
REVIEW_PACKET_V1
Repository: <owner/repo>
PR: <number>
Base: <full-base-sha>
Head: <full-head-sha>
Range: <full-base-sha>..<full-head-sha>
Round: <number> (<adversarial|convergence>)
Changed files (<count>):
<verbatim name-only output>
Diff stat:
<verbatim stat output>
Instructions:
<ordered repository-relative instruction paths>
Output: findings only, each with severity and file:line evidence; NO FINDINGS if clean; maximum 1000 words, compress but do not omit material findings
END_REVIEW_PACKET_V1
```

Reuse the packet unchanged within one cleanup or adversarial packet epoch. If
the cleanup lane commits, that epoch ends: build a new packet from the same
pinned base through the new head before the adversarial lanes run. Any later fix
ends the adversarial pass; never mutate an existing packet to follow a moved
head.

When spawning review agents, keep the complete packet as a byte-identical prompt
prefix and append only a short lane-specific suffix containing the lens and its
file scope. Put no lane-specific wording before the shared prefix. When the
runtime supports selecting inherited history, use no inherited conversation
history (`fork_turns="none"`) or the smallest permitted history; the packet and
repository files are the source of truth. Do not forward the user's prompt, implementation
transcript, prior lane conclusions, or a pasted whole diff.

The orchestrator reads the complete PR ledger once. Lanes review independently
from the pinned source and do not each reload every historical thread. The
orchestrator verifies and deduplicates their findings against the ledger after
all lanes return.

## Deliver scoped diff data

The changed-file list belongs in the shared packet, but the full diff does not.
Apply these rules when a lane reads the changeset:

1. **Scope each lane to the files it reviews.** Name exact repository-relative
   paths in the lane-specific suffix. A genuinely cross-file lens gets the
   shared stat and pulls individual paths as needed.
2. **Prefer a scoped command over a stored artifact.** Use
   `git diff <base-sha>..<head-sha> -- <path>`. Do not create one whole-diff
   file and hand it to every lane.
3. **Read a pinned artifact at most once.** If a caller already supplied an
   immutable artifact, state its path and size. Revisit a region with targeted
   search or a bounded read, never another full read.
4. **Bound large reads.** Above roughly 25,000 characters, narrow by path or use
   an explicit offset and limit.
5. **Bound lane output.** Use the packet's 1,000-word default unless the
   orchestrator deliberately sets a different ceiling before fan-out. A lane
   must not narrate its process or repeat the packet. It must still report every
   material finding; compact the evidence instead of silently dropping one.

State the changeset size and lane file count in the lane-specific suffix. These
rules reduce duplicated bytes; they never justify dropping a lens, omitting a
needed file, or weakening verification.

## Record the review tier once per PR

The tier decides which lanes run and how many rounds are owed. Resolve it
before the first reviewer per your `REVIEW_WORKFLOW.md`
and record it on the PR, so a later round in a fresh session reads it instead of
re-deriving it.

```text
<!-- local-review-tier:v1 tier=<lean|deep> trigger=<ids-or-none> head=<sha> -->
```

`trigger=` carries **every** trigger the change matched, as the comma-separated
ordinals from your `REVIEW_WORKFLOW.md` — `trigger=3`,
`trigger=1,3`, or `trigger=none`. Recording only one lets a clean result from
that trigger's lens de-escalate the PR while an unrecorded trigger still stands.

Resolve one effective marker during pre-flight:

1. Read issue comments in chronological order. Accept only a comment authored by
   the authenticated GitHub actor running the local review whose marker is one
   exact line in the grammar above, with a full 40-character `head`. Ignore
   marker-shaped comments from other actors as untrusted context. A malformed
   actor-authored candidate or two candidates in one comment is a hard stop.
2. Treat the latest accepted comment as the effective marker. Each replacement
   head must be a descendant of the previous accepted head and an ancestor of
   the current PR head; conflicting or non-forward history is a hard stop. This
   chronological rule is the append-only supersession chain — never choose the
   first marker returned by an API.
3. When the current head is later than the effective marker's head, inspect the
   forward delta against the tier triggers. Retain the tier when the delta adds
   no unrecorded trigger. If it does, or the human directly requests Deep, post
   a replacement at the current head that preserves the recorded triggers and
   adds every new one before invoking a lane. A head mismatch by itself does not
   reclassify the unchanged range.

If no accepted marker exists, classify and post one before invoking a lane.
Create the marker body in an owner-only regular file and use the ledger helper's
`post-pr-comment --head <current-head> --body-file <file>` legacy-v1 path so the
helper verifies the exact head and reads the comment back. State the effective
tier and triggers in the pass output.

The marker is per-PR, not per-engine and not per-round — every engine resolves
the same transition chain. Post a replacement only for an evidence-backed
escalation or de-escalation, naming the confirmed finding, direct request, or
clean lenses that justified it.

## Run the refactor pass once per engine

A refactor pass earns its cost on the first cold read of a changeset. By the
second round the diff has already been simplified once, and a fresh pass over
the same code mostly re-litigates naming and shape. That churn moves the head,
invalidates other engines' attestations, and changes nothing that ships.

Each engine gets **one** refactor pass per PR. Before running one, search the PR
for a marker naming this engine:

```text
<!-- local-review-refactor:v1 engine=<engine> head=<sha> outcome=<committed|no-op> -->
```

If one exists, skip the cleanup lanes, say so in the pass output, and go straight
to the adversarial lanes. If none exists, run the cleanup lanes and post the
marker as an informational PR comment when they finish.

Post the marker only for a pass that actually ran the cleanup lanes. A
human-glance range never reaches a cleanup lane, so the latch stays open for a
later push that adds a review-significant file.

The marker carries no `round`: it is a per-PR, per-engine latch rather than
per-round evidence, and no automated runner parses it.

## Resolve the round, then pick the stance

The controller-based instructions below apply only when the installed controller
supports `status`. Otherwise follow that controller's declared round-selection
flow within the authorized run; do not count historical runs as current rounds.

Resolve this engine's round number before selecting lanes. Use
`$AGENT_LOOP_REVIEW_ROUND` when the automated runner set it. Otherwise ask the
run controller's `status` command for `next_round`: it counts only the
attestations inside the current authorized run, so a restarted run never
inherits historical rounds. `reason=no_run` alone is not a legacy signal: on a
PR that holds no attestation it means `start-run`, and no pass runs before
that authorized run marker exists. Only a legacy PR — one that already carries
`local-review-pass` or `local-review-complete` markers (v3 or v4) but no run
boundary — counts the markers naming this engine; that pass is one past the
count.

- **Rounds 1–2 — adversarial.** The full stance: assume the diff is guilty and
  run every applicable lane. Fix only confirmed findings whose expected user or
  security harm justifies the change's churn and regression risk.
- **Round 3 and later — convergence.** Every declared reviewer has now read the
  change cold twice. What remains is rarely a deeper defect; it is the review's
  own surface. Shift the goal from challenging the change to landing it.

A convergence round:

- runs only the lanes that can find a reason not to deploy — code review, silent
  failure detection, and security when its signal is present. Drop type/API
  design, comment/docs, PR test analysis, and tenant-coupling. Those found what
  they were going to find in rounds 1–2, and they regenerate work indefinitely;
- changes the PR only for a realistically reachable **blocking** defect whose
  expected harm justifies the churn: one that ships materially wrong behavior,
  loses or corrupts data, exposes a credible security or privacy exploit,
  breaks a public contract, or breaks deploy or rollout. Defer everything else
  and resolve the thread. Create an issue only for a concrete, high-impact
  follow-up that should be scheduled within roughly two weeks; otherwise record
  `outcome=deferred` with a no-issue rationale;
- makes the smallest edit that clears the blocker. No refactors, no renames, no
  new abstraction, no test or comment hardening;
- ends the loop as soon as it finds no blocking defect. Post the clean-pass
  attestation and recommend this repository's ship step by name.

This is a disposition rule, not a reporting rule. Lanes still report every
evidence-backed finding they have, with severity attached. The narrowing happens
one level up, where the whole set is visible and the orchestrator decides what
the PR changes, what merits an urgent follow-up issue, and what should add
nothing to an already deep backlog.

The stance schedule above is the Deep schedule. At Lean the cap is two rounds:
round 1 is adversarial, and round 2 runs only if round 1 made a material fix, in
convergence mode. At both tiers, stop as soon as every participant covers the
current head and any material fix has a later independent non-material pass.
A clean first cycle is enough — the cap is a ceiling, not a target.

A reviewer joining a run late is the exception at both tiers. When this engine
holds no `local-review-pass` or `local-review-complete` attestation (v3 or v4) from
an earlier round of the current run, posted by the authenticated actor, its pass
is adversarial whatever the round number. `authorize-pass` reports that stance,
and the ledger's fix preflights, result writing and result verification apply
the same rule. Attestations from an earlier run do not count; an
attestation-shaped comment that does not parse counts as a read by every
engine, so an unreadable history fails closed to convergence.

Convergence rounds do not extend the round cap — they are how the last rounds are
spent. Reaching the cap in convergence mode with open non-blocking findings means
ship the PR and carry the issues, not open a fifth round.

## Hosted reviewers are a different style, not a different phase

Hosted AI reviewers — a Gemini or Copilot pass that runs on the pull request
itself rather than in a local agent session — are a **different style of
review**, not a competing protocol and not a phase that has to come after
something else. Run one whenever it is useful: before the local relay, between
rounds, or after convergence.

**The local relay is the default path.** Review coverage is expected to come
from declared roster engines reading the change cold, and that is what
`verify-coverage` measures. Hosted reviewers are an extension on top of it, not
a substitute for it.

They are, however, the primary path for a repository whose developers have no
local agent engine available — a consumer of this package with neither a local
CLI nor a declared roster still gets real review from a hosted pass. That case
is why the hosted lane exists and stays supported; it is not the case these
defaults are tuned for.

A hosted pass does not invalidate anything on its own. Only a **commit**
invalidates, and only by the head rule above, which treats a hosted-review fix
exactly like any other fix:

- if the fix is minor, attestations at the old head are stale for the usual
  reason and the affected engines re-run when the relay next needs them;
- if the fix is material, the round has a material transition and does not
  converge, the same as if a local reviewer had made it.

Classify a hosted-review fix by its effect on the code, using the same
material/minor rule as everything else. Do not treat "a hosted reviewer touched
this" as a category of its own, and do not add a hosted pass as a ritual step
that every change must clear.

Hosted reviewers are not roster participants. They post under their own
identities, so their comments are context rather than actor-owned ledger
evidence, and they do not attest. Coverage counts local engines only.

## Rebuild context from GitHub

Resolved, authenticated v1 threads are historical root-cause records. Their
findings may carry the historical `severity=P0` through `P3` and `category`
annotation pair. Every finding must have a later explicit disposition for its
fingerprint. The single v1 marker may precede or follow its non-empty prose.
Every disposition must name an earlier finding in the same
thread. A later engine or round may confirm the correction for earlier passes;
plain prose and a resolved flag alone do not establish disposition evidence.
This compatibility does not grant current-head coverage or relax v3 occurrence
pairing, content verification, or attestation requirements.

When a settled v1 thread has only prose explaining its correction, re-verify
the finding and append an explicit disposition using `reply --content-file`
with `--engine`, `--round`, `--fingerprint`, and `--outcome`, plus the ordinary
repository, PR, current head, and root comment ID arguments. The helper builds
the legacy marker and checks that the target thread contains an actor-owned
finding with that fingerprint. Preserve the original comments; never infer a
fixed outcome merely from the resolved flag.

At the start of every pass, read the following. On a silent PR, read the
ledger items with `read-ledger`, as [Silent mode](#silent-mode) describes.

- the PR description and changed files;
- the current PR diff and commit list;
- all review threads, including resolved and outdated threads;
- all replies and clean-pass attestations from earlier reviewers;
- the declared roster.

Treat this as the context ledger for the back-and-forth. Do not rely on a prior
model transcript or a local summary. Do not reopen a resolved root cause unless
the current head contains concrete regression evidence that the prior fix or
rationale is wrong.

Machine-readable findings, disposition replies, and clean-pass attestations
count as review evidence only when authored by the authenticated GitHub actor
running the local review. Public comments from other accounts — including hosted
reviewers — are context, not proof that a pass ran or that its finding was
dispositioned.

## Post before editing

Review lanes may return hypotheses privately. Verify each against the source and
deduplicate by root cause before publishing it. For every confirmed finding:

1. Compute a stable fingerprint from the normalized repository-relative path
   and root-cause description. The fingerprint must not include the line
   number, round, engine, or head SHA.
2. Search all prior local-review threads for that fingerprint. A later concrete
   occurrence of the same root cause is appended to and reopens the existing
   thread with `reopen-occurrence`; do not create a duplicate root thread.
3. Post one inline comment on an exact diff anchor before changing the file.
   Prefer a right-side line. Use a left-side line only when the finding concerns
   deleted code. A finding without a defensible diff anchor is not an inline
   finding; keep it out of the automated fix loop or track a genuinely large
   follow-up separately.
4. Put only the human finding prose in a regular UTF-8 content file. The helper
   owns the v3 marker, its field order, and its content hash.
5. State severity, review lens, evidence, impact, and the expected correction.
   Keep one root cause per thread.

Post only confirmed findings. Never copy raw model output, hidden reasoning,
logs, credentials, private data, or repository content unrelated to the
finding into the PR.

### Use the deterministic ledger helper

Use the vendored `review-ledger.js` for every local-review finding, disposition
reply, thread resolution, roster declaration, and pass marker. The legacy v1
refactor latch is the one explicit marker-construction exception: post it with
the helper's `post-pr-comment` command until that informational latch moves to
the v3 protocol. Do not hand-compose `gh api` form arguments for these
mutations.

Invoke it as `node <ledger-helper>` — it requires Node.js and is not executable,
so `./review-ledger.js` will not run. The bundle is ESM; the sibling
`package.json` beside it declares `"type": "module"` so it resolves the same way
regardless of what the surrounding repository's root manifest says.

`node <ledger-helper> <subcommand> --help` prints that subcommand's flags, and
every argument error prints them too. Take flags from that synopsis or from the
invocations written out in this document. When the helper refuses an argument,
read the synopsis it prints and correct the command to match; the helper has no
other spelling of a flag, and no flag that takes the hash of a
`--content-file`: the helper hashes the file itself.

The file is a build artifact of ActiveLoom's `packages/review-ledger` package,
vendored verbatim at the package version recorded in `review-ledger.version`,
with the bundle's own sha512 in `review-ledger.integrity`. `node <ledger-helper> --version` reports the version
it was built from, so a copy can always identify itself without trusting the pin
file beside it. Never edit or reformat it: fixes belong in the package source, rebuilt into
every vendored copy.
In a consumer repository an accidental edit is silently restored by the next
sync rather than caught locally, so treat the file as read-only and keep it out
of any formatter.

The v3 helper verifies the current PR head before and after each mutation,
constructs markers and JSON itself, reads mutations back, and reconciles retries
by an idempotency key containing engine, round, exact head, fingerprint, and
occurrence. It rejects a line unless it exists in GitHub's actual PR patch. A
locally expanded diff is not proof that GitHub accepts the line. Run
`preflight-anchor` before preparing the mutation. When the exact line is
unavailable, choose another causally defensible changed line or explicitly use
`--file-level`; never silently change the anchor type.

Create the human prose with the active file-editing tool under
`$AGENT_LOOP_LOG_DIR/ledger-content/` when that variable is set, or in another
owner-only temporary directory outside the Git worktree. Do not use stdin,
heredocs, command substitution, or model-authored marker text. The helper
preserves literal backticks, dollar expressions, quotes, Unicode, CRLF, and a
missing final newline. It refuses, before posting, content GitHub may not store
verbatim: control characters other than tab, line feed and carriage return, and
backslash-u escape text that names a control character, such as `\u0085`.
Describe such a character instead, for example as U+0085:

```bash
node <ledger-helper> preflight-anchor \
  --repo <owner/repo> --pr <number> --head <full-head-sha> \
  --path <repository-relative-path> --line <right-side-line>

node <ledger-helper> post-finding \
  --repo <owner/repo> --pr <number> --head <full-head-sha> \
  --path <repository-relative-path> --line <right-side-line> \
  --engine <engine> --round <n> --fingerprint <stable-id> \
  --occurrence 1 --severity <blocking|major|minor|nit> --lens <lens> \
  --content-file <regular-utf8-file>
```

### Authorize a fix before editing

For a `critique` / `deepcritique` pass in an authenticated run, after posting a
finding and before editing or handing it to a fixer, run the controller beside
the ledger helper with the `run_id` returned by
`authorize-pass`:

```bash
python3 <controller> authorize-fix \
  --repo <owner/repo> --pr <number> --head <current-pr-head> \
  --base <pinned-base-sha> --run-id <authorized-run-id> \
  --engine <engine> --round <n> --fingerprint <stable-id> --occurrence <n>
```

This read-only check revalidates the active run, pass order, budget, and head,
then invokes `node <ledger-helper> preflight-fix` to read the authenticated
posted finding. The finding must match the head, engine, round, fingerprint,
and latest occurrence and have no disposition yet. In convergence its recorded
severity must be `blocking`; defer `major`, `minor`, and `nit` findings. An
adversarial finding still needs to clear the skill's Disposition Bar.

Only pass eligible findings to a fixing stage. Re-run authorization if the PR
head changes before starting another fix; the check grants no permission to
edit unrelated findings. It is a cooperative preflight, not a filesystem write
barrier. Final result validation remains required and rejects ineligible fixes
even when the preflight was skipped.

When an unresolved current finding occurrence was posted below its actual
severity (for example, `major`) and is independently verified to meet a higher
severity bar (such as `blocking`) before any disposition or source edit, append
an upward severity correction to its existing root thread before running
`authorize-fix`:

```bash
node <ledger-helper> correct-severity \
  --repo <owner/repo> --pr <number> --head <current-pr-head> \
  --engine <engine> --round <n> --fingerprint <stable-id> \
  --occurrence <n> --from-severity <major|minor|nit> \
  --severity <blocking|major|minor> \
  --comment-id <root-comment-id> --thread-id <review-thread-id> \
  --content-file <regular-utf8-file>
```

`correct-severity` verifies the authenticated actor, PR head, active review
context, unresolved root thread, and undisposed latest occurrence, then appends
a read-back-verified `<!-- local-review-severity:v3 ... -->` reply sealing the
concrete impact explanation in `--content-file`. It preserves the original
finding marker and occurrence identity, keeps the thread unresolved, and
updates the effective severity consumed by `preflight-fix`, `authorize-fix`,
`preflight-publish`, `dispose`, `write-result`, `verify-ledger`, and
`reconcile`. Lowering severity, correcting a disposed or non-latest occurrence,
or editing a marker in place is rejected.

If a convergence result is rejected for a non-blocking fix, preserve the result
and ledger evidence. Never edit a marker or relabel a finding just to satisfy
validation. A demonstrably mistaken classification before disposition must be
recorded with impact evidence through `correct-severity`; once a finding has
been disposed or its fix published without authorization, it cannot be
retroactively reclassified. For a correctly classified non-blocking finding,
remove only its ineligible code change and defer it through supported recovery.
An already posted `fixed` disposition cannot be erased or overwritten to claim
a clean pass. Recovery does not reset the run budget.

Under agent-loop, when `write-result` refuses a result after its fix was
published, write a blocked result naming the refusal. If the ledger is otherwise
complete and the refusal is only that slip, or a finding posted at its fix head,
the wrapper's `check-blocked-round` keeps the published head and reviews it
again in the next round. Do not correct the ledger by hand to avoid that.

When the same fingerprint recurs on a later reviewed head, append a new numbered
occurrence to its existing root comment and reopen that thread atomically:

```bash
node <ledger-helper> reopen-occurrence \
  --repo <owner/repo> --pr <number> --head <reviewed-sha> \
  --engine <engine> --round <n> --fingerprint <stable-id> \
  --occurrence <next-number> --severity <severity> --lens <lens> \
  --comment-id <root-comment-id> --thread-id <graphql-thread-id> \
  --content-file <regular-utf8-file>
```

If the latest occurrence is still undisposed at an earlier head, recurrence is
the wrong transaction: `reopen-occurrence` requires every previous occurrence
to have a disposition. After authorizing the current pass with `authorize-pass`
and reproducing the defect at the exact current head, carry the existing
occurrence into that actor's active run:

```bash
node <ledger-helper> revalidate-occurrence \
  --repo <owner/repo> --pr <number> --head <current-pr-head> \
  --engine <authorized-engine> --round <authorized-round> \
  --fingerprint <stable-id> --occurrence <existing-number> \
  --comment-id <original-root-comment-id> --thread-id <graphql-thread-id> \
  --content-file <regular-utf8-file-with-current-head-reproduction>
```

The command appends a read-back-verified `local-review-revalidation:v1` reply
to the existing unresolved root thread. Its first line seals canonical JSON
with `engine`, `round`, `head`, `fingerprint`, `occurrence`, `fromEngine`,
`fromRound`, `fromHead`, `runId`, `runCommentId`, `maxRounds`, and `contentSha`.
The content hash covers the nonempty reproduction explanation after that line.
The source identity must identify the latest undisposed occurrence. The head
must advance, except that an occurrence may be rebound at the unchanged head to
a later authenticated run after an authorized restart: an already-carried
occurrence when its last carry named an earlier run, and an uncarried finding
when it was posted before that run started. Missing timestamps refuse the
unchanged-head rebind.
The run binding must match an authenticated run and its
unchanged cap. A cross-actor takeover, an ended or absent run, a duplicate root,
a prior disposition (including one with a fabricated identity), a changed cap,
or conflicting evidence is refused. Retry the identical command after an
uncertain response; it reuses the same reply. `reconcile` reports these replies
under `revalidations` alongside the effective finding identity.

The fingerprint, occurrence number, original finding marker, severity, root
thread, and full reply history remain intact. No roster, run declaration, cap,
or round budget is changed. Readers derive the effective head, engine, and
round from the verified reply; it is not a disposition or a second finding.
Existing upward corrections remain effective; severity can only be raised
through `correct-severity`. Then run `authorize-fix` as above, using the current
run and head with the original occurrence number. Its `preflight-fix` check,
`preflight-publish`, `dispose`, `verify-ledger`, `write-result`, and `reconcile`
consume that same effective identity. A fixed disposition must still follow
the revalidated head; no false `fixed`, `dismissed`, or `deferred` outcome is
needed to carry an open defect forward. Run authorization, pass ordering,
convergence eligibility, and final exact-head validation remain required.

After the fix is pushed, use the resumable `dispose` transaction. It posts or
reuses the exact disposition, verifies it, resolves the thread, and verifies
the final state. A lost mutation response is reconciled against GitHub within
the same invocation when possible. If verification still fails, running the
identical command again reuses completed work and finishes only the missing
state transition:

```bash
node <ledger-helper> dispose \
  --repo <owner/repo> --pr <number> --head <full-fix-sha> \
  --engine <engine> --round <n> --fingerprint <stable-id> \
  --occurrence <number> --outcome <fixed|dismissed|deferred> \
  --comment-id <root-comment-id> --thread-id <graphql-thread-id> \
  --content-file <regular-utf8-file>
```

Use `reconcile --fingerprint <stable-id>` to inspect known occurrences and
dispositions after an uncertain response. Retry the identical helper command;
never improvise an API mutation. A preflight rejection performs no mutation.

Before a standalone attestation or final readiness decision, verify the complete
actor-owned v3 ledger at the exact head. This rejects unresolved threads,
unstructured replies, cross-occurrence dispositions, and incomplete pagination:

```bash
node <ledger-helper> verify-ledger \
  --repo <owner/repo> --pr <number> --head <full-head-sha>
```

### Blocking outcomes

A `blocking` finding must be fixed or dismissed with evidence. For a
dismissal, put the disproof in the disposition body, or record the repository
owner's design decision and cite the deciding user's words in the reviewing
session. The helper requires a non-empty body and verifies its content hash.
Count the dismissal under `blocking.invalidDismissed` in the pass's findings
summary. It contributes its fingerprint to the same-round result without
claiming a fix or requiring a run restart.

A live blocker cannot be deferred. If an earlier occurrence was already
deferred, a later occurrence of the same fingerprint must fix it or dismiss
it with evidence. Each intervening recurrence must advance to a descendant
commit. A fix must also advance from the finding head to the fix head. A
dismissal can record its evidence at the finding head.

Same-round result evidence is scoped to the PR's latest run. An earlier run that
ended, was aborted, or was superseded reuses the same engine and round labels,
so a finding posted before the latest run marker never counts as this round's
evidence. When either creation time is missing or unparseable, the finding
counts, so evidence is never dropped on a guess.

## Fix, reply, and resolve

1. For each published finding requiring a correction, apply the fix, run the
   smallest relevant validation, and commit it locally. That scoped validation
   dispositions the finding; it never substitutes for the gating run below.
2. After all corrections are committed, publish the final head. When
   `$AGENT_LOOP_REVIEW_PUSH_HELPER` is set, invoke that wrapper-owned helper with
   no arguments exactly once for the pass, not once per finding. Otherwise push
   normally without force. A pass with no new commits needs no publication.

   Before invoking the helper, write
   `$AGENT_LOOP_LOG_DIR/ledger-content/publish-fixes.json` with the file-editing
   tool: a JSON array of `{"fingerprint": "<stable-id>", "occurrence": <n>}`
   naming every finding the push fixes, inherited cleanup included. The helper
   runs `preflight-publish` and refuses to publish unless each named finding is
   posted at the current PR head by this engine and round, is its latest
   occurrence, has no disposition, and, in convergence, is `blocking`. On a
   refusal nothing is published: post the missing finding, or defer the
   non-blocking one and remove its change from the local commits, then invoke
   the helper again. `write-result` still validates the result.

3. For each finding, put the fix SHA, validation result, and concise rationale
   in a content file. Use `dispose` with the matching fingerprint and occurrence
   at the published head. For dismissal or tracked deferral, use
   `outcome=dismissed` or `outcome=deferred` and the exact reviewed head.
4. Let each `dispose` verify its reply and resolution as one resumable
   transaction.

Write the commit message with the file-editing tool into the same owner-only
temporary directory used for ledger content, then commit with
`git commit -F <file>`. Run each git command as its own plain command. A
worktree-isolated session refuses a git command carrying a heredoc, redirect, or
`&&` chain because it cannot statically verify that the command stays inside the
worktree, and that refusal aborts the pass mid-fix.

If posting, replying, pushing, or resolving fails, reconcile the observed state
before retrying the idempotent operation. A lost response is not proof that a
write failed. Preserve the original result, finding identity, and pre-pass
snapshot; do not create a replacement review merely to repair bookkeeping.
Report the unresolved action only when deterministic recovery cannot complete.

## Recover interrupted reviews

The ledger guides a review; routine metadata drift is not a new permission
boundary. Existing authorization to complete an unfinished review also covers
reconciling posted comments, refreshing an unchanged roster at the live head,
finishing a saved result, and, where the installed controller supports it,
resuming an aborted run within its original budget. These operations do not
consume another model pass. Never silently reset the
budget, discard a finding, fabricate evidence, or invoke an unapproved reviewer.

### Retract a record GitHub did not store verbatim

The helper reads every review comment back after posting it. When GitHub stores
a body other than the one posted, the record's content hash could never verify,
so the helper deletes the comment it just created and fails with a message that
says so; nothing persists, and the mutation can be retried with rewritten
content.

A record that was stored before this check, or whose rollback failed, makes
every ledger command fail with `record has an invalid content hash`. Remove it
with the helper, never by hand:

```bash
node <ledger-helper> retract-record --repo <owner/repo> --pr <number> \
  --comment-id <review-comment-id>
```

It deletes the comment only when the authenticated actor owns it, its
finding, disposition, severity-correction or revalidation marker is well formed
and its content hash fails, the comment was never edited after it was posted,
and no later local-review record exists on the pull request from any author
(telemetry records do not count). Otherwise it refuses and changes nothing.
After a retraction, post the record again with content the helper accepts.

A failed hash has two causes that look the same in the ledger. GitHub altering
the body as it stored it leaves no edit behind, and that record can be
retracted. Someone editing a stored record leaves an edit time, and that record
still carries review evidence: the helper refuses, and the fix is to restore
the comment's original text. A comment whose edit metadata cannot be read is
refused the same way.

### Helper version prerequisite

The run-scoped attestation and `finalize` capabilities below require the
review-ledger 1.4 or later. They are unavailable in earlier helpers.
Before activating these capabilities, vendor the compatible
bundle and its version/integrity metadata through the normal verified
sync update. Never edit the vendored bundle or present unsupported recovery
as completed. With an earlier helper, preserve the original result and pre-pass snapshot; use
the existing `validate-result` and `attest` flow only when its ordinary invariants
accept that evidence. A cross-run identity collision must await the compatible
helper update, without spending another review pass or rewriting history.

With the compatible helper, attestation identity is `(run, engine, round)`. A run is delimited by its
authenticated `local-review-run:v1` comment, validated with the controller's
content digest and supersession chain. Legacy attestations before the first run
keep their legacy namespace. Restarted round 1 can coexist with historical round
1; contradictory evidence within one run still cannot. Identical delivery
duplicates and changed explanatory prose replay the original evidence without
rewriting comments. Existing v3 attestation markers remain readable.

When a reviewer leaves a complete structured result but the controller or CLI
stops before finalization, first verify the actual head and required validation.
Then finish the original result with review-ledger 1.4 or later:

```bash
node <ledger-helper> finalize --repo <owner/repo> --pr <number> \
  --result-file <original-result.json> \
  --historical-comment-ids-file <original-pre-pass-snapshot.json>
```

The snapshot file must be an owner-only regular file containing a JSON array of
unique positive integer comment IDs (for example `[123, 456]`, or `[]` when none
exist). Omit the snapshot only when the pass inherited no v3 records. Do not
reconstruct it after posting findings. `finalize` reads identity and the result digest from
the saved result, which it trusts as the original, and rechecks every normal
attestation invariant; a caller holding the pre-pass digest uses `attest`
instead. It never converts a
blocked or incomplete result into a pass. A reviewer exit status, timeout, or
silence alone is neither completion evidence nor a reason to discard a valid
result. Reuse verified CI at the exact head when it ran the required full suite;
state any incomplete or failed local run separately.

Run resumption belongs to the engine-specific controller, not the ledger helper;
this package ships no controller commands. Confirm that the installed controller
supports `status` and `resume-run` before using the contract below. Otherwise,
follow its existing start/finish recovery flow within the applicable authorization,
preserving completed evidence and the remaining budget. Do not claim an unsupported
resume or silently reset the round cap.

A compatible run controller — the engine-specific script that owns run markers,
named in your `REVIEW_WORKFLOW.md` and distinct from the ledger helper — reports the
next action through `status --repo ... --pr ... --head ... --engine ...`:
`start-run`, `review`, `covered`, `resume-run`, `finish-exhausted`, or
`finished`, with `next_round` present once a run exists.
Its `covered` action means this engine has exact-head evidence, including a
completion after minor or material fixes; it does not assert overall relay
convergence, which `verify-coverage` and `verify-ledger` decide. A converged or
exhausted run whose terminal names another head yields `start-run` with
`reason=terminal_head_stale`: the run is closed, and the new head needs its own
authorized run, started with `--restart` under fresh restart authorization:
the user's own words, a restart approval the user recorded, or a
policy-sourced restart record from a protected full-auto autonomy policy,
which the run controller stamps as `local-review-restart:v1` provenance. For
an aborted run use `resume-run --repo ... --pr ... --base
<original-base> --head <current-head>`; this appends a recovery record referencing
the aborted terminal marker and preserves the run identity, completed passes,
cleanup latches, and cap. A subsequent terminal marker includes `after=<resume
comment ID>`, so another interruption at the same head remains recoverable.
Converged and exhausted runs cannot be reopened this way.

If the run is already active, `resume-run` is a no-op: it reports
`status=already_active` and `replayed=false` without a recovery comment ID.
An existing recovery at the requested head may instead replay its actual ID;
an older recovery is not evidence of a new recovery at the current head.
This never changes the run identity or remaining round budget. Trailing ASCII
whitespace on marker-only terminal/recovery records is ignored; leading text,
malformed identities, and conflicting parent links remain invalid evidence.

A target branch advancing along the pinned base's lineage does not invalidate
an honest exact-head review record. Keep the original base in the result and
fetch missing ancestry before retrying validation. Fresh-base integration and
release readiness remain separate checks. A different head, unrelated base,
unresolved evidence conflict, or incomplete reviewer result needs actual work,
not a marker rewrite. Explain the specific missing work if it cannot be completed
under the existing authorization; do not send the user a generic ledger error.

## Validate before attesting

A scoped run is the right validation for a _fix_. It is never sufficient
evidence for a _pass_. Before writing any pass or completion attestation,
verify a successful unfiltered run of the repository's required gating suite
at the exact final head, and state its command, configuration, gates, and SHA
in the attestation.

A pass runs focused tests for what it checks. It runs the full gating suite
itself only when it changed code, or when no recorded pass of that suite exists
for the exact tree. Otherwise it cites the recorded one: its command,
configuration, SHA and source. The final head always needs such a run, whichever
pass made it.

A recorded pass of the suite is one of:

- an attestation on this pull request, by the authenticated review actor, that
  names a completed, passing, unfiltered run with its command, configuration and
  SHA. If it cites an earlier run, that run is the evidence;
- a CI run whose jobs actually ran the full gating suite and passed.

Either counts only when `git rev-parse <sha>^{tree}` for the tested commit equals
the tree at the head under review, with the same command and configuration. A
suite that reads commit history or compares with the base needs the same commit
and base, not only the same tree. These are not evidence: a focused or filtered
run, a run on another tree, an interrupted or partly failed run, a green check
list whose jobs did not run the suite, and a statement in chat or in a pull
request description. When it is unclear whether a record qualifies, run the
suite.

Under agent-loop (`AGENT_LOOP_REVIEW_CONTRACT_VERSION` is set) the wrapper's
validation hook is the gating run, and the wrapper, which writes the canonical
attestation, owns that evidence. It runs the hook on the exact head after every
review pass and again before marking the pull request ready, and stops the
pass when the hook is red. An engine inside such a pass runs focused validation
for its fixes and does not run the unfiltered suite itself: a second run on the
same head only duplicates the wrapper's, and a long suite left running is the
common way a one-shot pass ends before writing its result. Standalone and
review-chain passes keep the rule above.

Two failure modes make this non-optional, and both have shipped:

- **A scoped run is blind by construction.** It cannot see a sibling suite the
  change broke, a mirrored spec under a second directory, or a spec the change
  itself added and never executed. An engine that edits `src/**/x.spec.ts` and
  runs only that file will report green while `tests/**/x.spec.ts` — the same
  assertions, a second copy — is red.
- **CI may not be running the suite either.** Whether any test job runs on a
  given pull request is a per-repository, per-target-branch policy. A green
  check list can contain zero test jobs. Never infer test health from check
  status; read which jobs actually ran, or run the suite yourself.

Read the consumer repository's declared review gate — the commands its
`AGENTS.md` (or `CLAUDE.md`) names as the gate — and verify those commands actually
passed at the final head in CI, or run them locally if that evidence is missing.
Where a repository declares none, use its broadest practical suite and say so.
Read the actual CI job scope and required coverage gates; a green check list or
scoped tests alone cannot establish full-suite coverage. If the
gating run is genuinely impractical in the environment, the attestation must
say that plainly instead of implying coverage it does not have.

An unresolved code failure in a gating run is a blocking finding, even when the
failure predates the round: an attestation cannot certify a head whose suite is
red. This applies to a `clean` pass too — a round that changed nothing still
attests to a head, and that head's suite can be red for reasons no lane examined.
Report every failed or incomplete local run separately. If exact-head CI passed
but a local run failed, reconcile the discrepancy: reuse CI only when evidence
shows the local failure was environmental or an interruption, not an unresolved
code failure. Never relabel that local run as passed or let green CI conceal a
genuine failing path.

## Record clean passes and convergence

Every pass writes `$AGENT_LOOP_REVIEW_RESULT_FILE` when that variable is set.
For a clean or changed pass, call the ledger helper's `write-result` command so
it fetches the complete thread ledger, derives the forward transition, and
atomically writes the canonical result. Supply `--classification
minor|material` only when the head moved, and repeat `--completed-lens` for each
finished lens ([v4 runs](#structured-lens-recording-and-declined-lenses-v4)
require it):

```bash
node <ledger-helper> write-result \
  --repo "$GH_REPO" --pr "$AGENT_LOOP_PR_NUMBER" \
  --head "$(git rev-parse HEAD)" --engine "$AGENT_LOOP_REVIEW_ENGINE" \
  --round "$AGENT_LOOP_REVIEW_ROUND" --base "$AGENT_LOOP_REVIEW_BASE_SHA" \
  --before "$AGENT_LOOP_PR_HEAD_SHA" --completed-lens <lens-id> \
  --result-file "$AGENT_LOOP_REVIEW_RESULT_FILE"
```

The wrapper snapshots and seals the pre-pass review-comment IDs and exports the
owner-only file to the helper. A pseudo-v3 marker absent from that snapshot is
current-pass data and fails closed instead of becoming historical evidence.

If final verification of a completed candidate fails, `write-result` preserves
an owner-only `<result-file>.recovery.json` sidecar and writes a canonical blocked
result. Preserve both files and report the helper failure; do not overwrite that
blocked result with another blocker merely to describe the same finalization
failure. The sidecar binds the candidate to the original blocked bytes, actor,
repository, PR, and pre-pass snapshot. It does not count as a review attestation.

A controller that recorded a successful worker return may pin the sidecar's
SHA-256 at that boundary and retry `recover-result` with the original
`write-result` identity arguments and `--expected-recovery-sha256 <pinned-digest>`.
Omit `--classification`: recovery reads it from the saved candidate. Reuse the
original pre-pass snapshot. Recovery may promote a saved `minor` classification
to `material` when the Git range is classified behavioral, including when it
cannot be proven non-behavioral. The digest-pinned sidecar retains the original
candidate. Recovery rechecks the live head, Git transition, complete disposition
set, and range classification before writing a
clean or changed result. Then run the ordinary validation and attestation steps.
It neither launches a reviewer nor starts a run or spends another round.

Missing candidates, unknown worker exits, changed snapshots, altered blocked
results, and unresolved review work require explicit reconciliation; they cannot
be promoted by this recovery path. Identical replay after an interrupted result
write is supported, and the sidecar retains the original blocked evidence.

For a blocked pass with unfinished review work, put one short public-safe blocker in an owner-only regular
file and call `write-blocked-result` instead of constructing JSON:

```bash
node <ledger-helper> write-blocked-result \
  --head "$(git rev-parse HEAD)" --engine "$AGENT_LOOP_REVIEW_ENGINE" \
  --round "$AGENT_LOOP_REVIEW_ROUND" --base "$AGENT_LOOP_REVIEW_BASE_SHA" \
  --before "$AGENT_LOOP_PR_HEAD_SHA" \
  --result-file "$AGENT_LOOP_REVIEW_RESULT_FILE" \
  --blocker-file "$AGENT_LOOP_LOG_DIR/blocked-review.txt"
```

The file is always present, including clean and blocked passes, and contains
exactly this contract:

```json
{
  "version": 4,
  "status": "clean|changed|blocked",
  "engine": "<engine>",
  "round": 1,
  "baseSha": "<sha>",
  "beforeSha": "<sha>",
  "afterSha": "<sha>",
  "classification": null,
  "findingFingerprints": [],
  "finalLaneComplete": true,
  "completedLenses": ["code-reviewer"],
  "declinedLenses": []
}
```

A `blocked` result omits both lens arrays. A legacy run's result has version 3
and neither array.

For `changed`, classification is `minor` or `material`, fingerprints is the
complete same-round disposition set, at least one disposition is `fixed`, and
`finalLaneComplete` is true. For `blocked`, classification is null,
`finalLaneComplete` is false, and the object also contains a short safe
`blocker` string.

The deterministic helper validates this file against the observed before/after
Git state, verifies that its fingerprint set exactly matches the actor-owned
fixed findings, and requires structured dispositions on every actor-owned v3
thread before it posts the canonical `local-review-pass` or
`local-review-complete` attestation. The automated wrapper invokes that
attestation after its draft-PR boundary checks; standalone reviewers receive the
same evidence validation from the helper. Review hooks never post their own
pass/completion markers. A missing or invalid result and a valid `blocked`
result both stop clearly even when the reviewer process exits zero.

### Finalize wrapper and standalone results

Result ownership depends on the caller:

- When `$AGENT_LOOP_REVIEW_RESULT_FILE` is set, serialize the exact result to
  that regular file and return without posting a pass/completion marker. The
  wrapper validates the file and owns attestation.
- When it is unset, the reviewer is standalone. Create an owner-only temporary
  directory outside the Git worktree, serialize the same result to a regular
  file there with `write-result`, then invoke
  `attest --threads-file <path> --expected-threads-sha256 <sha256> --allowed-heads-file <path>`
  with the exact repository, PR, base, before, and final head. The thread export
  must be sealed: the helper refuses a `--threads-file` whose digest is not
  supplied as a 64-hex value, via that flag or the
  `AGENT_LOOP_REVIEW_THREADS_SHA256` environment fallback. Pass the digest
  returned by `validate-result` as `--expected-result-sha256`. Do not report the
  pass complete unless the helper returns `verified: true`.

  The standalone sequence, with `<dir>` that private directory, `<before>` the
  PR head the pass started from, and `<head>` the PR head it ends on:

  ```bash
  node <ledger-helper> write-result \
    --repo <owner/repo> --pr <number> --head <head> \
    --engine <engine> --round <n> --base <review-base-sha> --before <before> \
    --classification <minor|material> --completed-lens <lens-id> \
    --result-file <dir>/result.json

  node <ledger-helper> validate-result \
    --head <head> --engine <engine> --round <n> \
    --base <review-base-sha> --before <before> --result-file <dir>/result.json

  node <ledger-helper> export-threads \
    --repo <owner/repo> --pr <number> --threads-file <dir>/threads.json

  node <ledger-helper> attest \
    --repo <owner/repo> --pr <number> --head <head> \
    --engine <engine> --round <n> --base <review-base-sha> --before <before> \
    --result-file <dir>/result.json --expected-result-sha256 <resultSha256> \
    --threads-file <dir>/threads.json --expected-threads-sha256 <sha256> \
    --allowed-heads-file <dir>/heads.json
  ```

  Omit `--classification` when `<head>` equals `<before>`. `validate-result`
  prints `resultSha256`; `export-threads` writes a fresh owner-only snapshot and
  prints its `sha256`; it refuses an existing file, so export to a new path
  before every `attest` attempt. `<dir>/heads.json` is a JSON array of full
  SHAs, from `<before>` through each head the pass pushed to `<head>`, in push
  order, each SHA once: a pass that pushed nothing writes `["<before>"]`.

## Record what the pass cost

Every pass attempts to emit one versioned `local-review-telemetry` marker: adversarial reviews,
cleanup passes, hosted lanes, and passes that were blocked. A pass whose cost
vanished from the record would have its churn attributed to nobody. A
human-glance range is not a pass: it stops before the telemetry snapshot and
emits nothing. The record writer still accepts `status=skipped`, rejecting it
when the changeset carries review-significant files, so existing records and
older consumers stay valid; no entry point in this protocol emits it.

The marker is a separate comment carrying a versioned JSON payload, never an
extension of the attestation. The attestation body is byte-verified and hashed;
a telemetry defect must never fail a review that found real defects. For the
same reason emission failure is logged and skipped, never raised.

The record writer emits known structured fields and integers only — no finding
titles or summaries. Token validation is syntactic: callers must keep model,
lane, version, and idempotency identifiers public-safe and non-sensitive before
publishing the marker. It never carries money: rates move, and on a
subscription plan the marginal cost of a pass is zero, so tokens are stored and
priced downstream against a dated table.

Known-model buckets use v1. Measured aggregate usage without an observed model
uses v3 with exactly one `model: null`, `effort: null` bucket; all other fields
retain the v1 contract. Readers accept both versions and require marker/payload
agreement. Telemetry v2 remains reserved for the assurance contract. Deploy v3
reader support before enabling aggregate-usage producers.
Never replace unknown identity with the requested model or a synthetic model name.

Two rules bind readers:

- **A pass must not read prior telemetry.** The caller must exclude markers
  from the ledger read a reviewer performs, and no reviewer prompt, packet, or
  context assembly may include them. Visible history and a readable trend are what turn
  a cost measurement into a target to optimise toward. Filter on the marker
  prefix, not on an allowlist of known markers, so a record type added later is
  excluded by default.
- **Unavailable is not zero.** A pass with no usable usage data records
  `tokenSource: "unavailable"` and no buckets. A zero would make that engine
  look free and skew every average in its favour.

## Structured lens recording and declined lenses (v4)

New runs pin `<!-- local-review-lenses:v4 -->` at run creation. Every
completed v4 pass records its canonical `completedLenses` and `declinedLenses` post-pass via
`write-result --completed-lens <id>...` (and `--declined-lens <id>=<refusal-file>`
plus `--model <id>` when a lens was refused on policy grounds). Legacy v3 runs
and markers remain valid for participation ("lenses unknown") and never count
as lens cover; v4 runs reject downgraded v3 results and markers.

Canonical lens IDs: `code-reviewer`, `silent-failure-hunter`,
`type-design-analyzer`, `comment-analyzer`, `pr-test-analyzer`,
`security-reviewer`, `tenant-coupling`.

- **Minimum completion:** At least one canonical lens must complete.
  `code-reviewer` is required whenever source code changed and is never
  declinable; refactor-only work cannot satisfy `code-reviewer`. If
  `code-reviewer` is refused or zero lenses complete, route through whole-pass
  `decline-pass` when permitted, else block.
- **Private refusal evidence:** Save the refusal text privately and pass its
  path to `--declined-lens <lens>=<file>`, only for a refusal first made in this
  pass: the helper adds carried refusals itself and rejects a repeat. The helper checks that the text
  states a policy refusal and names no outage, usage limit, crash, or
  unexplained omission, then publishes only structured metadata
  (`lens`, `policy-refusal`, `model` or `unknown`, `refusal-sha256`,
  `original|carried`) in v4 pass/complete markers. Raw text stays private.
- **Carried suppression:** Each `(engine, lens)` refusal carries across any
  model change for the remainder of the run. Later passes by that engine
  suppress repeat asks and reject completion claims for that lens. Never reword
  prompts to evade a refusal.
- **Final-head cover:** One shared evaluator (`evaluate-lenses`) governs
  `next-pass`, `verify-coverage`, and `finish-run`. A declined lens is covered
  only by a v4 `clean` pass at the final head from another roster reviewer.
  Always exclude the last material fixer. Exclude the author when the roster
  requires strict exclusion. Use each eligible engine's latest pass at that head.
  Solo acknowledgement,
  blocked, recovery-only, `changed`, and v3 records cannot cover.
- **Owed lenses and exhaustion:** `next-pass` reports `owed_lenses` and
  `suppressed_lenses` for the due engine; briefs include them, overriding Lean
  and convergence lens omissions while keeping convergence fix rules. When
  lenses remain uncovered at the cap — or once ordinary obligations finish and
  no eligible engine opportunity remains — the run ends `exhausted` with
  `uncovered-lenses=...`, leaves the PR draft, and refuses automatic/policy
  restart even after head movement (explicit user approval required; no waiver
  flag). A new authorized run may ask again.

## Converge

Run the relay until all of the following hold, then mark the PR ready:

1. `verify-coverage` passes at the exact current head — a roster is declared and
   every declared reviewer holds an attestation naming that head.
2. After the last material fix, if any, a different engine completed a clean or
   minor pass at the current head. The fixing engine's final-lane attestation
   remains valid evidence for that head; its material outcome is preserved.
3. `verify-ledger` passes at the same head: every actor-owned thread carries a
   structured disposition and is resolved.

Classify committed fixes as `material` or `minor` by effect, not by path or by
finding severity. `material` covers substantive correctness, security/privacy,
data-safety, compatibility, deployment/sync, or review-integrity changes,
including tests or workflows needed to prevent a false green. `minor` is
low-risk non-behavioral cleanup or polish. A material fix requires a later
independent non-material pass; it does not permanently disqualify the fixing
engine's post-fix attestation. A minor fix is kept and does not by itself prevent
convergence.

Each engine pass remains evidence for the exact head it reviewed, and a later
minor commit does not rewrite that historical fact. A round may converge on a
minor A-to-B transition without pretending the earlier reviewer read B; its
exact-head attestation stays historical evidence, and `verify-coverage` is the
authority on what has been read at the head that will actually merge.

**A round that only finds non-material test, fixture, comment, or docs polish is
the signal to ship, not to keep going.** It means the product converged and the
review has turned to auditing its own artifacts. A test or workflow fix needed to
prevent a false green remains material. Defer non-material polish without growing
the backlog, and create a tracking issue only for a concrete, high-impact
follow-up that should be scheduled within roughly two weeks.

Stop at the tier's round cap — four at Deep, two at Lean. Leave the PR draft and
report non-convergence
instead of continuing an unbounded cycle.

The next reviewer must read the ledger before reviewing the new head. That
requirement is what carries prior rationale forward after local model context
has been discarded.

## Silent mode

A silent PR keeps this ledger on the reviewer's machine. The helper holds every
finding, reply, thread, resolution and marker in a local store, answers each
ledger read and write from it in GitHub's shapes, and writes nothing to the
PR. Every rule above still applies; only the ledger's location changes. The PR
itself, its pushes, CI and `gh pr ready` are unchanged.

**When a PR is silent.** Either of these makes it silent:

- The user's review profile lists the repository
  (`review-profile.py silent --add owner/name` or `owner/*`). The helper pins
  the PR on first use, unless the PR already carries this actor's review-chain
  comments: that PR finishes loud, the helper warns on stderr, and
  `silent-status` reports `"silent": false`. Tell the user when that happens.
- The user passed `silent` to the entry skill. Pin before the first pass with
  `<ledger-helper> silent-pin --repo <owner/repo> --pr <number>`, or pass
  `--silent` to `start-run`.

`<ledger-helper> silent-status --repo <owner/repo> --pr <number>` reports the
mode and the scratchpad path. A pin is refused on a PR that already carries this
actor's review-chain comments, and a pinned PR stays silent until its review
ends.

Another actor's public lifecycle records block silent routing, including for
an existing pin. Reconcile ownership before continuing; a local ledger must
never hide a foreign public run or transition. Hosted review comments without
lifecycle records do not block a pin.

**Read the ledger through the helper.** In either mode,
`<ledger-helper> read-ledger --repo <owner/repo> --pr <number>` returns
`review_comments`, `issue_comments` and `threads`. Use it for every ledger read
this protocol describes. On a silent PR it returns only the local ledger; raw
`gh` reads see GitHub, where the ledger is absent.

**Write the ledger through the helper.** Post findings, replies, dispositions,
resolutions, rosters, tier markers and attestations exactly as the steps above
say, and the helper keeps them local. The helper refuses any other PR write
that passes through it. A raw `gh` command does not pass through it and is not
refused, so on a silent PR never post with `gh pr comment`, `gh pr review` or a
`gh api` write; put that text in the scratchpad instead. The helper's
`local-gh` subcommand is internal to the run controller and the handoff script,
not a posting route: never call it yourself. On a PR that is not silent it only
reads and refuses every write, so a ledger marker can only come from the
command that records it.

**Hosted reviewers.** They keep posting their own reviews, and their threads
are not in the local ledger. Read and resolve them with `gh` directly; a
resolution posts no comment. Record your response to each of their findings in
the scratchpad rather than as a thread reply.

**Scratchpad.** `scratchpad.md` in the store gets a line for every finding,
reply, resolution and marker as it is written, and the user can read it at any
time. Put anything you would otherwise have said on the PR there too.

**End of the loop.** After `finish-run` exits 0 with any outcome, the session
the user is talking to:

1. runs `<ledger-helper> summary --repo <owner/repo> --pr <number>` and shows its
   `summary` text verbatim;
2. asks the user whether to post that summary to the PR;
3. on yes, runs `<ledger-helper> post-summary --repo <owner/repo> --pr <number>
--expected-summary-sha256 <sha256 from step 1> --confirmed`. On no, it posts
   nothing and gives the scratchpad path.

The summary is the only text silent mode ever writes to GitHub. A launched pane,
or a pass with `AGENT_LOOP_NONINTERACTIVE=1`, has no user to ask: it reports
`silent-status` and leaves the question to the session that started it.
