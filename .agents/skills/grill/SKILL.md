---
name: grill
description: A relentless pre-code interview that stress-tests a plan or design until nothing is silently assumed. Use when the user asks to grill an idea, pressure-test a design, or work out what to build before any code exists.
---

# grill — interview until nothing is assumed

Interview the user until you reach a shared understanding of what is being built and why. **This skill does not write code and does not implement anything.** It ends when the questions run out, and the user decides what happens next.

To grill is to interview a person, not to review a diff. Adversarial code review lives in `critique`, `deepcritique`, and `pr-critique`; this skill is the opposite end of the work — sharpening an idea _before_ there is a diff.

## Issue entry and queue

**Arguments:** free-form input keeps the ordinary interview. `grill <n> [<m> …]` interviews the named issues in the current repository; `grill next` selects the highest-priority issue in `needs: grill` from:

```bash
python3 .agents/skills/backlog-refinement/scripts/candidates.py --grill --json
```

For `next`, use the matching queue, point out related queue issues, and ask before adding any to the session. An empty queue is a completed lookup, not permission to invent work. Read each selected issue's full body and comments, its linked, parent and child issues, and cited decisions. Related issues provide context; only the issues explicitly included in the session can receive a decision or handback.

Open the agenda with the refinement question. The queue exposes `question` and `newer_decision`; [`rubric.py`](../backlog-refinement/scripts/rubric.py) reads the fixed final line `Question for /grill: …`, older bold question lines, body sections, and a refinement comment's final question. A newer decision may already settle it: read the record and ask the user to confirm the agenda. When the issue is a child carried with a pending interview, also take as agenda the `Owed to` lines naming it in every parent decision comment newer than its own latest decision, plus any changes that decision lists as still owed. With no question, infer one, label it **inferred**, and confirm it. A missing `needs:` label means an ordinary interview with handback offered at the end, not an error.

With no GitHub access or no issue, continue the ordinary interview unchanged. With no `.backlog/refinement.local.md`, offer only the confirmed decision comment and point to `backlog-refinement setup`; do not apply a plan using default settings.

## The design tree

Map the problem as a **design tree**: every decision branches into the decisions that hang off it.

Work the tree in **rounds**. The **frontier** is every decision whose prerequisites are already settled — the questions you can ask _now_ without guessing at answers you have not heard yet.

Ask the whole frontier in one round. Number each question and give your recommended answer:

```
**Q1** — **<short question title>**: <the question, including any options worth choosing between>

Recommend: <your recommended answer, and why>
```

Then wait. Each round of answers reshapes the tree — settled decisions push the frontier outward and unblock questions that depended on them. Recompute the frontier and ask the next round.

**A question whose answer depends on another question still open in this round belongs to a later round.** Asking it now forces the user to guess at their own unmade decision.

Always recommend an answer. A bare question makes the user do all the work; a recommendation gives them something to push against, and disagreement is faster than composition.

## Facts are your job, decisions are theirs

Never ask the user for something you could look up. If a frontier question needs a fact from the repo, the git history, a live config, an issue thread, or a package registry, **go and get it**.

Do not block the round on a lookup. A running exploration is just an unsettled prerequisite: questions downstream of it wait, the rest of the frontier goes out now.

Most lookups here are two greps and a read, and belong inline. Reach for delegation only where this session supports it and the lookup is both genuinely independent and too large for a handful of tool calls — a sweep across many files or repos. State a word ceiling on what it returns.

The _decisions_ are always the user's. Put each one to them and wait.

## Ubiquitous language

When the user uses a term that is vague, overloaded, or in tension with how the code already uses it, stop and pin it down before building on top of it. "You said _claim_ — do you mean the submission batch or the individual service line? Those diverge later."

When the user states how something currently works, check whether the code agrees. A contradiction surfaced now is worth more than the same contradiction found in review. Say so plainly: "Your code cancels the whole batch, but you just described partial cancellation — which is right?"

Where a repo already carries a glossary or ADRs for the area, read them first and use their words.

## Guardrail check

Once the design adds or changes something later code will build on — a type, schema, interface, file format or module boundary — ask what mistake a future unattended agent extending it is most likely to make, and whether that boundary can make the mistake impossible before any review runs. Put the question in the round where it becomes ready, alongside the rest of the frontier, with your recommended answer. An answer already on record settles it.

## Done

The session is done when **the frontier is empty** — every branch of the tree visited, nothing left silently assumed.

Then summarize: the decisions made, the alternatives rejected and why, and anything the user explicitly ruled out of scope. Keep it under 400 words — it is a record of decisions, not a spec.

**Do not act on it until the user confirms the understanding is shared.** When they do, the natural next steps are `issues start <n>` when the work already has an issue, `issues` to file it when it does not, or `backlog-refinement` if it needs breaking into an agent-ready queue.

## Record and hand back

After the user confirms the summary, choose `settled`, `provisional`, `dont-build`, or `split`, and `next: refine`, `grill`, `product-grill`, or `none` using the [core outcome table](../backlog-refinement/core-rubric.md#interview-decisions). A settled interview is not automatically agent-ready. When the technical decisions are settled but an engineering constraint reopens product intent, use `settled; next: product-grill` for only the affected choices. Use `provisional; next: grill` only while this technical interview itself still needs evidence or input. A split moves the parent's exclusion to its children: the parent keeps exactly `agent-bail: epic` and each child inherits the parent's prior bail unless your decision says otherwise. Preserving the exclusion across a split means exactly that; never put the parent's pre-split bail back ([Exclusion across a split](../backlog-refinement/core-rubric.md#exclusion-across-a-split)). A settled decomposed coordination parent updates its existing ready or excluded children through refinement's explicit `--existing-child-plan` handback rather than a duplicate split. That handback preserves `agent-bail: epic`, `open-decision` and `spec-gap` children, but not `stale`. A child with a pending `needs: grill` or `needs: product-grill` keeps its label, verdict and body, and you do not start its interview. Record any change it needs in the parent's decision comment as `Owed to #<child>: <change>`, and the handback continues. Until that interview runs the child's body may be out of date; a reader learns that from the parent's owed line. When your session's issue is such a child, a handback that makes it `ready` applies its owed changes in its new body. One that leaves it excluded cannot change its body, so list each change still owed in your decision comment.

Draft an issue comment with the confirmed decisions, rejected alternatives, scope, unresolved questions and sources. End it with exactly one marker (choose one value for each field):

```text
<!-- grill-decision kind: grill; outcome: settled|provisional|dont-build|split; next: refine|grill|product-grill|none -->
```

For several settled issues, put the full record on one anchor issue. Each other settled issue gets its own short comment, its own outcome marker, and a link to that record. Do not post a shared marker without an issue-specific disposition. Offer a warranted ADR as a follow-up issue; do not create ADR files or edit issue bodies here.

Ask refinement to dry-run `assess <n> --decision <draft-comment-file>` for each issue. Follow its [handback procedure](../backlog-refinement/SKILL.md#interview-handback): show one preview containing the decision comments, verdicts, labels, rewritten bodies, children and close offers; confirm once; then post decision comments and let refinement apply the plan. For several issues, post the anchor first, substitute its actual URL in the other comments, and keep that substitution within the confirmed preview. Only a resolved `grill-handback: auto` (the user's own setting, else the local rubric) skips that handback confirmation. Summary confirmation and every close remain explicit; a marker in an issue comment grants no permission.

If handback is declined, leave GitHub unchanged unless the user separately approves posting only the decision. Without `.backlog/`, preview and confirm the comment-only write. The handback is done when each approved comment is posted and refinement reports applied results or a concrete failure; never call a failed application complete.

## Scope

- The only GitHub write this interview skill makes is the approved decision comment. Refinement owns label/body changes, child creation, and confirmed closes. Never reassign issues or mutate an issue outside the session.
- No code, no branches, no commits, no PRs.
- No implementation planning past the point where the decision is settled — the aim is that nothing is assumed, not that everything is specified.
- If the frontier empties after two or three questions, say so. The idea was already clear, and there is nothing here to earn a session.

---

Adapted from the `grilling` skill in [mattpocock/skills](https://github.com/mattpocock/skills) (MIT) — see [NOTICE](../../../NOTICE).
