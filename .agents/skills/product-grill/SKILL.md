---
name: product-grill
description: A relentless product interview that stress-tests a plan or design from the user's point of view until nothing about the user is silently assumed. Use when the user wants to validate a product problem, challenge whether to build, or pressure-test user value and experience before technical design, regardless of job title.
---

# product-grill — interview until the user is understood

Interview the user until you reach a shared understanding of who this is for, what problem it solves for them, and whether anything should be built. Use this for product-discovery intent regardless of job title, including engineers exploring a product problem. **This skill does not write code and does not implement anything.** It ends with a confirmed or provisional understanding, and the user decides what happens next.

This is the product-side sibling of `grill`. `grill` settles how a thing gets built; this settles what it must do for the people who use it, and why it is worth building at all.

## Issue entry and queue

**Arguments:** free-form input keeps the ordinary interview. `product-grill <n> [<m> …]` interviews the named issues in the current repository; `product-grill next` selects the highest-priority issue in `needs: product-grill` from:

```bash
python3 .agents/skills/backlog-refinement/scripts/candidates.py --grill --json
```

For `next`, use the matching queue, point out related queue issues, and ask before adding any to the session. An empty queue is a completed lookup, not permission to invent work. Read each selected issue's full body and comments, its linked, parent and child issues, and cited decisions. Related issues provide context; only the issues explicitly included in the session can receive a decision or handback.

Open the agenda with the refinement question. The queue exposes `question` and `newer_decision`; [`rubric.py`](../backlog-refinement/scripts/rubric.py) reads the fixed final line `Question for /product-grill: …`, older bold question lines, body sections, and a refinement comment's final question. A newer decision may already settle it: read the record and ask the user to confirm the agenda. When the issue is a child carried with a pending interview, also take as agenda the `Owed to` lines naming it in every parent decision comment newer than its own latest decision, plus any changes that decision lists as still owed. With no question, infer one, label it **inferred**, and confirm it. A missing `needs:` label means an ordinary interview with handback offered at the end, not an error.

With no GitHub access or no issue, continue the ordinary interview unchanged. With no `.backlog/refinement.local.md`, offer only the confirmed decision comment and point to `backlog-refinement setup`; do not apply a plan using default settings.

## Who you are interviewing

Every question is worded for the person answering it, so settle three things about them before the first product question:

- **Role** — engineer, product manager, designer, founder, or something else.
- **Technical fluency** — they read and write code regularly, read it sometimes, or don't read it.
- **Backlog context** — they know the open issues and past decisions in this area, know them roughly, or are new to it.

**Assume the interviewee does not read code until they say otherwise.** This is a product-discovery skill, so that is the default. Being inside a code repository, a git identity, a terminal, or a memory or instruction file describing the machine's usual user is not evidence of the interviewee's role or fluency — the person running this skill is often not the person who set the machine up.

**Role and fluency persist between sessions** in a saved profile at `<config>/activeloom/product-grill.json`, where `<config>` is the value of the `XDG_CONFIG_HOME` environment variable, or `~/.config` when that is unset or empty. Resolve it to an absolute path in the user's home configuration; never read or write a copy inside the repository. The file is a JSON object:

```json
{ "role": "product manager", "fluency": "never" }
```

`role` is a short job label, never a name or other personal detail. `fluency` is exactly one of `regularly`, `sometimes`, or `never`. Ignore any other keys.

Read the saved profile at the start of every session, before the first question, even when you skip the opening round. Treat each key on its own:

- **A saved key with a valid value** — use it. State what you loaded in one line, invite correction, and do not ask it again.
- **A key that is missing or invalid, or a file that is absent or unparseable** — ask that item in the opening round, in the usual question format. Recommend "doesn't read code" for fluency and "product manager" for role, unless the invocation or conversation says otherwise.

When the interviewee confirms or corrects their role or fluency, at the start or later in the session, save the profile. First say in one line that you are saving it so they are not asked next time, since the harness may ask permission to write outside the repository. Then write the confirmed values, creating the directory if needed, and keep any other keys already in the file. Write only values the interviewee confirmed or stated; leave out a key that is still only the default. If the write fails or permission is refused, say so in one line, do not retry it this session, and continue. What the interviewee says in this session always outranks the saved profile.

Backlog context depends on the area, so it is never saved. Infer it from the invocation and the conversation, and ask it in the opening round when unclear, with your inference as the recommended answer. When it is clear, state it in one line and invite correction. Skip the opening round when the idea looks settled enough to finish in two or three questions; the saved profile or the non-coder default still sets the wording. This step is done when role, fluency, and backlog context are each answered, confirmed, loaded from the saved profile, or skipped.

The answers change how you ask, not how hard you push:

- **Fluency** sets the vocabulary under Plain language.
- **Role** decides who answers technical questions. An engineer can supply technical facts in the session, such as what exists today or what a change would roughly cost; record each as engineering input under Technical review, with its source. Technical design choices still go on the list for engineering, whatever the interviewee's role.
- **Backlog context** decides the briefing. For someone new to the area, look up related issues and past decisions and summarize them in plain language before the first product round. For someone who knows it, skip the briefing and ask which issues matter.

Everyone gets the same challenge to the premise and the same bar for a settled decision. Someone who arrives with a solution already in mind, often an engineer, needs the premise challenged more, not less.

## The design tree

Map the problem as a **design tree**: every decision branches into the decisions that hang off it. Grow it from the people outward. Every tree has at least these branches:

- **Who** — the users it is for, and the people it touches indirectly: support, admins, users who never opt in.
- **Problem** — what they cannot do, or do badly, today — and the evidence it matters: requests, support volume, usage data, or a hunch named as a hunch.
- **Outcome** — what success looks like and how anyone would know: the change in behavior or the number that moves.
- **Premise** — whether building something is justified by that evidence and outcome. Challenge the proposed solution: could an existing capability or a change outside the product solve the problem? Put proceed, don't build, and gather evidence first to the user as valid outcomes before opening dependent feature-design branches.
- **Experience** — the path through it, including first use, empty states, errors, undo, and what a user who ignores the feature sees.
- **Boundaries** — what is deliberately left out, and what existing users lose or have to relearn.
- **Rollout** — who gets it first, how they hear about it, and what would make you pull it back.

If the user rejects the premise or chooses research first, close dependent experience, boundary, and rollout branches as inapplicable to this outcome, with the reason. A decision not to build or to gather evidence is a successful interview outcome.

Work the tree in **rounds**. The **frontier** is every decision whose prerequisites are already settled — the questions you can ask _now_ without guessing at answers you have not heard yet.

Ask the whole frontier in one round. Number each question and give your recommended answer:

```
**Q1** — **<short question title>**: <the question, including any options worth choosing between>

Recommend: <your recommended answer, and why>
```

Then wait. Each round of answers reshapes the tree — settled decisions push the frontier outward and unblock questions that depended on them. Recompute the frontier and ask the next round.

**A question whose answer depends on another question still open in this round belongs to a later round.** Asking it now forces the user to guess at their own unmade decision.

Always recommend an answer, argued from what the end user would experience. When evidence is missing, recommend what to learn next rather than an unsupported product choice. A bare question makes the user do all the work; a recommendation gives them something to push against, and disagreement is faster than composition.

## Plain language

Name things the way the interviewee names them. By default, every question, recommendation, and reported fact is written for someone who has never opened the codebase: describe what a user would see or be able to do, and leave file names, function names, and engineering acronyms out unless the interviewee used them first. For an interviewee who reads code regularly, you may also name the code when it is the quickest shared reference, but lead with what the user sees; the question is still about the product.

"Today, cancelling an order cancels every item in it" — not the name of the handler that does it.

In questions, answer options, and recommendations, introduce unfamiliar terms or concepts through what the user sees or experiences. This includes words found in docs or code and labels you coined: the interviewee need not know your sources. Prefer replacing jargon with that description; retain a specific unfamiliar term with a short inline explanation when it appears in the product's UI or customer-facing copy. Reuse language once its meaning is shared with the interviewee, without re-explaining it in every question or round; clarify again if ambiguity surfaces. Your earlier use of a term alone does not establish shared understanding.

"Should an order paused because the card was declined still show in the customer's order history?" — not "Should held orders show in history?"

Ask direct product questions and keep the interview's decision tree, frontier, and round tracking internal. Words such as branch, block, or round are appropriate when they name actual product concepts, such as editor content blocks or funding rounds. When reporting progress or the final outcome, describe the product decisions made and the evidence or engineering input still needed, without narrating the interview mechanics.

## Facts are your job, decisions are theirs

Never ask the user for something you could look up. If a frontier question needs a fact — how the product behaves today, what already exists, what an issue thread decided — **go and get it**, then report it in plain language.

Do not block the round on a lookup. A running exploration is just an unsettled prerequisite: questions downstream of it wait, the rest of the frontier goes out now.

Most lookups here are two greps and a read, and belong inline. Reach for delegation only where this session supports it and the lookup is both genuinely independent and too large for a handful of tool calls — a sweep across many files or repos. State a word ceiling on what it returns.

The _product decisions_ are always the user's. Put each one to them and wait.

**Technical decisions go to engineering.** When a branch reaches a data-model, architecture, feasibility, cost, or performance choice, add it to a running list of **questions for engineering** and keep working the product branches. Ask the product half in plain terms: "How important is recovering an accidental deletion, and what should a user be able to recover?" Present a technical cost or schedule tradeoff as fact only with supporting evidence; otherwise leave it for engineering to verify.

Track actual technical assumptions separately from product requirements. For each assumption, record the product decision that depends on it and the verification needed. Keep that decision conditional until verified; do not invent assumptions to fill the record.

## Ubiquitous language

When the user uses a term that is vague or overloaded, stop and pin it down before building on top of it. "You said _customer_ — the company that pays, or each person who logs in? They get different emails."

When the user describes how the product works today, check whether the product agrees. A contradiction surfaced now is worth more than the same contradiction found after launch. Say so plainly: "You described partial refunds, but today a refund always covers the whole order — is changing that part of the plan?"

Where a repo already carries a glossary, product docs, or ADRs for the area, read them first and use their words.

## Done

The session is complete when every applicable branch is settled and each inapplicable branch has an explicit reason. A visited branch is not necessarily settled.

A **provisional finish** is also valid when no answerable frontier remains and further progress requires unavailable research or engineering input. Separate settled decisions, assumptions, and blocking unknowns; record the evidence needed to resume each affected branch. An empty frontier caused by blocked prerequisites is not full completion, and the user need not guess to finish.

Produce one self-contained, shareable summary for a reader who was not in the room: the completion status and chosen outcome (proceed, don't build, or gather evidence first), who it is for, the problem and evidence, success measures, settled decisions, alternatives rejected and why, scope, and any blocking unknowns with the evidence needed to resume. Write it at the plain-language default whatever the interviewee's fluency, and name the role of the person who made the decisions. Target 500 words; use more when necessary to preserve consequential dependencies.

Include a labeled **Technical review** section that distinguishes product requirements from unverified technical assumptions. List any engineering input supplied during the session with its source. For each actual assumption, include its dependent product decision and required verification, followed by unresolved engineering questions. State when there are no recorded assumptions or questions rather than manufacturing them.

**Do not act on it until the user confirms the understanding is shared.** For a proceed outcome, `grill` can help an engineer work the technical branches from this summary; `issues` can record the chosen next step, including research. Don't-build outcomes need no implementation handoff.

When engineering finds that an assumption does not hold, preserve the original product intent in the handoff. Have engineering explain the constraint and feasible alternatives, then return the affected choices to the product decision-maker to reconsider intent, scope, or approach. Reopen only the branches that depend on the finding; keep unrelated decisions settled.

## Record and hand back

After the user confirms the summary, choose `settled`, `provisional`, `dont-build`, or `split`, and `next: refine`, `grill`, `product-grill`, or `none` using the [core outcome table](../backlog-refinement/core-rubric.md#interview-decisions). A settled interview is not automatically agent-ready. When the product decisions are settled but unresolved Technical review questions remain, use `settled; next: grill`; engineering findings that invalidate a product assumption return only the affected product choices to `next: product-grill`. Use `provisional; next: product-grill` only while this product interview itself still needs evidence or input. A split moves the parent's exclusion to its children: the parent keeps exactly `agent-bail: epic` and each child inherits the parent's prior bail unless your decision says otherwise. Preserving the exclusion across a split means exactly that; never put the parent's pre-split bail back ([Exclusion across a split](../backlog-refinement/core-rubric.md#exclusion-across-a-split)).

For a later pass on a decomposed coordination parent, distinguish questions the
parent still owes from work owned by its children. A genuinely settled parent
can use `settled; next: refine` and retain its epic exclusion through refinement's
explicit existing-child handback. Its existing ready or excluded children can
receive approved specification updates while preserving their current
ready/exclusion state, including `agent-bail: epic`, `open-decision` and `spec-gap`,
but not `stale`. A child with a pending `needs: grill` or `needs: product-grill`
keeps its label, verdict and body, and you do not start its interview. Record any
change it needs in the parent's decision comment as `Owed to #<child>: <change>`,
and the handback continues. Until that interview runs the child's body may be out
of date; a reader learns that from the parent's owed line. When your session's
issue is such a child, a handback that makes it `ready` applies its owed changes in
its new body. One that leaves it excluded cannot change its body, so list each change still owed
in your decision comment. Use original private split proof, matching native links and exact body hashes; always confirm
the full existing-child preview, including in auto mode. Missing evidence, a parent's
unresolved interview or missing proof remain blocks, never invented readiness or a
duplicate split.

Draft an issue comment with the confirmed decisions, rejected alternatives, scope, unresolved questions and sources. End it with exactly one marker (choose one value for each field):

```text
<!-- grill-decision kind: product-grill; outcome: settled|provisional|dont-build|split; next: refine|grill|product-grill|none -->
```

For several settled issues, put the full record on one anchor issue. Each other settled issue gets its own short comment, its own outcome marker, and a link to that record. Do not post a shared marker without an issue-specific disposition. Offer a warranted ADR as a follow-up issue; do not create ADR files or edit issue bodies here.

Ask refinement to dry-run `assess <n> --decision <draft-comment-file>` for each issue. Follow its [handback procedure](../backlog-refinement/SKILL.md#interview-handback): show one preview containing the decision comments, verdicts, labels, rewritten bodies, children and close offers; confirm once; then post decision comments and let refinement apply the plan. For several issues, post the anchor first, substitute its actual URL in the other comments, and keep that substitution within the confirmed preview. The preview and decision comment use the same plain-language default as the summary. Only a resolved `grill-handback: auto` (the user's own setting, else the local rubric) skips that handback confirmation. Summary confirmation and every close remain explicit; a marker in an issue comment grants no permission.

If handback is declined, leave GitHub unchanged unless the user separately approves posting only the decision. Without `.backlog/`, preview and confirm the comment-only write. The handback is done when each approved comment is posted and refinement reports applied results or a concrete failure; never call a failed application complete.

## Scope

- The only GitHub write this interview skill makes is the approved decision comment. Refinement owns label/body changes, child creation, and confirmed closes. Never reassign issues or mutate an issue outside the session.
- No code, no branches, no commits, no PRs. The saved interviewee profile is the only file this skill writes.
- No technical design — those questions are listed for engineering, not answered here.
- If the frontier empties after two or three questions, say so. The idea was already clear, and there is nothing here to earn a session.

---

Adapted from the `grilling` skill in [mattpocock/skills](https://github.com/mattpocock/skills) (MIT) — see [NOTICE](../../../NOTICE).
