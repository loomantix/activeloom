# ActiveLoom agent entry guide

Use this page to decide which part of ActiveLoom helps the current task. ActiveLoom supplies repository engineering workflows and distribution tooling. Your agent client executes those workflows using its own tools and permissions.

## Copy into a session

```text
Read https://github.com/loomantix/activeloom/blob/main/README.md and
https://github.com/loomantix/activeloom/blob/main/docs/agent-guide.md.
Assess how ActiveLoom can help with the task in this repository.

Read the repository's own agent instructions first. Inspect existing harness
roots, ActiveLoom sync configuration, and relevant installed skills.
Identify the smallest useful workflow, its prerequisites, and missing setup.
Distinguish what is installed from what current upstream documentation describes.
Report the recommended entry point and why it fits. Do not install files,
enable automation, or start reviewers solely because this assessment names them.
Proceed with implementation or review only within the task's existing scope.
```

When the session already has an implementation or review task, append its concrete scope and completion criteria. The prompt above alone requests an assessment, not installation or a review run.

When the user asks to be set up for development — "help me set up ActiveLoom", "get agents working our backlog" — follow [Set up for autonomous development](autonomous-development.md) instead. It briefs the user, finds the first incomplete stage, and carries the repository through `backlog-refinement` to a first allowlisted `agent-loop` run, asking before each change to GitHub state.

## Establish the local facts

1. Read the consumer repository's `AGENTS.md`, `CLAUDE.md`, or equivalent. Preserve its provider choices, worktree rules, validation requirements, and action boundaries.
2. Inspect `.activeloom-config.yml`. Identify selected harnesses and existing sync workflows before proposing another installation.
3. Locate the relevant installed `SKILL.md` and its supporting references. The distribution roots are `.claude/`, `.codex/`, and `.agents/`; personal installations can also supply skills. Do not assume the skill loaded by the session is the repository copy.
4. Establish the installed revision where available: configured upstream ref, latest merged sync commit, and ledger version/integrity files for review work. A movable tag name alone does not prove which bytes are installed.
5. Read only the selected skill and the references it requires. Check tools, authentication, and prerequisites before attempting its workflow. An installed prompt is not evidence that a reviewer launcher is usable.

If ActiveLoom is absent, use [Getting started](getting-started.md) to prepare the appropriate installation. If it is already present, prefer the installed contract and diagnose missing or outdated pieces before replacing files.

## Select by task

Names below identify skills; use the invocation supported by the current harness. Availability must be checked in that harness's directory or the CLI's `npx activeloom add --harness <id>` listing. [Everyday workflows](workflows.md) shows how the most common ones — `issues`, `diagnosing-bugs`, `backlog-refinement`, `grill`, `product-grill`, `agent-loop`, `critique`, `deepcritique`, and the automatic review chain — are started and how they hand off to each other.

| Need                                          | Entry point                                | Boundary                                                                                                                            |
| --------------------------------------------- | ------------------------------------------ | ----------------------------------------------------------------------------------------------------------------------------------- |
| Clarify a design before code                  | `grill`                                    | An interview and design exercise; does not implement the feature                                                                    |
| Validate a product problem or user value      | `product-grill`                            | Product discovery regardless of job title; can conclude don't build or gather evidence first                                        |
| Investigate a reproducible bug                | `diagnosing-bugs`                          | Establish the symptom and a tight reproduction before changing code                                                                 |
| Write or resume an issue-comment handoff      | `handoff`                                  | The marked comment is the instruction of record; every fact it states is checked at write time                                      |
| Reduce comment bloat without changing code    | `simplify-comments`                        | Comments and docstrings only; the code fingerprint and repository gates must pass before the PR                                     |
| Build a feature with architectural discovery  | `feature-dev`                              | Requires a concrete user objective and repository context                                                                           |
| Fill project-specific onboarding fields       | `onboard`                                  | Draft evidence-based values for confirmation; do not invent domain rules                                                            |
| Manage issue dependencies and readiness       | `issues`                                   | Uses GitHub issue state; follow the command's read/write scope                                                                      |
| Implement one issue to a draft PR             | `issues start <n>`                         | Stops on a failed scope check, blocker, or existing PR; ends at a draft PR, with review in a fresh session                          |
| Set up a repository for autonomous work       | [Setup guide](autonomous-development.md)   | Stage by stage with user confirmation; ends at a first allowlisted loop run, not at merge                                           |
| Prepare issues for autonomous work            | `backlog-refinement`                       | Curates the queue; does not authorize implementing every open issue                                                                 |
| Implement a bounded issue queue               | `agent-loop`                               | Requires an explicit issue allowlist, harness-specific worker/review setup, and its own launch contract                             |
| Keep work going while the owner is away       | `afk`                                      | One session, no herdr; runs only a plan the owner approved; ends at draft PRs and never merges                                      |
| Choose reviewer models, effort, and order     | `review-setup`                             | Confirm settings with the user; the helper is the profile's only writer                                                             |
| Clean up or review an existing PR             | `refactorpass`, `critique`, `deepcritique` | Read the review workflow and ledger first; resolve the tier before running                                                          |
| Automate a local review relay                 | `review-chain-runner.py`                   | Requires an authorized plan, clean dedicated worktree, draft PR, reviewers, and a repository validation contract or legacy commands |
| Find how a reviewed PR fails before merge     | `red-team`                                 | Run after the review chain; writes no ledger records; fixes and follow-up issues only on user confirmation                          |
| Handle hosted review comments                 | `copilot-review` or `reviewit`             | Only when the task and repository policy permit that hosted workflow                                                                |
| Run a review chain in visible herdr panes     | `hreview`                                  | Requires herdr and the Codex control surface; same ledger and tier rules as an ordinary chain; never merges                         |
| Stand a model in for a human glance           | `auto-glance`                              | Only when the repository sets `glance.auto`; never merges or pushes to the PR                                                       |
| Grill issues across several engines           | `hgrill`                                   | Touches only the chained issues and their children; ends at an assumptions block for a human check                                  |
| Orchestrate a herdr workspace                 | `horch`                                    | Standing authority within the instruction scope; honors overrides and ships only through integration-branch gates                   |
| Run a batch of agent issues on herdr          | `hloop`                                    | Runs under `horch`'s rules; skips issues with an open design; ships only through `horch`'s gate                                     |
| Promote integration to production             | `promote`                                  | Runs the repository's `.activeloom-promote.json` recipe; stops at the human approval and merge                                      |
| Red-team a reviewed PR on herdr               | `hred-team`                                | Fixes blocker and high findings on the PR and files the rest as issues; never restarts the review chain or merges                   |
| Promote integration to production on herdr    | `hpromote`                                 | Needs a `promotion` section; stops at the human approval and merge                                                                  |
| Build a checklist for testing changes by hand | `manual-tests` (Claude Code)               | Publishes a private Artifact from a portable plan file; results are report-only; never runs automated suites                        |

The herd skills (`hreview`, `auto-glance`, `hgrill`, `horch`, `hloop`, `hpromote`, `hred-team`) share their mechanics in each root's `references/herdr.md` and read `.activeloom-herd.json` from the integration branch; see [Herd orchestration](herd-orchestration.md).

When a user wants to run the herd workflow, route them to herdr with `horch`, the recommended way to run it. Have them complete the [recommended herdr setup](herd-orchestration.md#recommended-herdr-setup) first: the `pin-horch` plugin and the `$horch_waiting` badge in their Agents rows. Setup offers both on a terminal. A user who only wants the plain review skills or the everyday workflows does not need herdr.

For repository-owned internal documentation, use `internal-docs` and the
consumer command/setup contract described in [Internal docs](internal-docs.md).

Specialized skills also exist, such as Actions usage auditing, mobile installation, accessibility review, and package publication. Their presence varies by harness; inspect their requirements rather than treating the toolkit as a uniform menu.

Not every artifact here is a skill: [`claude/github-api-usage.md`](../claude/github-api-usage.md) is drop-in guidance on rate-limit-aware GitHub API usage, written to be pasted into a project's own agent guide.

## Review an existing PR

Read the installed harness's `REVIEW_WORKFLOW.md`, then `references/local-review-ledger.md`, then the selected review skill. Upstream entry points are [Claude](../.claude/REVIEW_WORKFLOW.md), [Codex](../.codex/REVIEW_WORKFLOW.md), and [Gemini/Agy](../.agents/REVIEW_WORKFLOW.md).

The protocol uses a draft PR as shared review context. Reviewers record verified findings before fixes, then push, reply with validation, and resolve threads. Evidence belongs to a specific head commit. Read both resolved and unresolved findings so another engine does not rediscover or contradict prior work without examining it.

Lean and Deep describe review scope and budgets. Resolve them from the installed workflow's triggers; the size of a diff or the presence of a `deepcritique` skill is not sufficient to choose a tier. The workflow defines how explicit deep-review requests are handled.

For automatic chains, follow the [runner reference](../.codex/references/review-chain-runner.md); [Everyday workflows](workflows.md#the-automatic-review-chain) summarizes setup and outcomes for the user. The runner lives in the Codex control surface and can coordinate the supported engines. Selecting only Claude or Gemini at installation does not install the runner. It is not the run controller that numbers each pass — that ships with every harness root, so a single-harness repository can still run `critique` and `deepcritique`. A skill copied with `add` is also not proof that all peer reviewers and their supporting skills are installed.

Use checked-in launchers and the required validation commands. Launcher failure, missing evidence, and exhausted budgets must be reported as such. A fixed plan can complete without independent convergence. Success does not authorize merge, deployment, or a new run with a reset budget.

## Install only the scope you need

| Scope               | Appropriate when                                 | What changes                                                                                                     |
| ------------------- | ------------------------------------------------ | ---------------------------------------------------------------------------------------------------------------- |
| Personal `add`      | One developer wants selected skills              | Home-directory skills and supporting harness files; existing files are preserved unless replacement is requested |
| Repository `init`   | The team should share reviewed workflow files    | Selected harness trees, shared targets, and consumer configuration                                               |
| `init --sync`       | The repository should receive update proposals   | Repository setup plus a scheduled GitHub Actions workflow                                                        |
| `init --sync --app` | App identity or signed sync commits are required | App-backed workflow plus separately configured permissions and credentials                                       |

Use explicit `--harness` selections and preview the change. `init --dry-run` on a new consumer cannot render the full tree until its config exists; its output reports that limitation. Review the actual generated diff after installation and fill `TODO(activeloom)` fields before relying on the resulting project guidance.

Scheduled sync requires its workflow on the default branch and the appropriate repository permissions. A generated workflow file is not proof of an enabled or successful schedule. See [setup](getting-started.md) for requirements and [sync](sync.md) for ownership and migration.

## Know which source to edit

| Source                                           | Purpose                                                      | Editing rule                                                     |
| ------------------------------------------------ | ------------------------------------------------------------ | ---------------------------------------------------------------- |
| `prompts/skills/` and `prompts/profiles/`        | Shared skill sources and harness vocabulary                  | Edit here for rendered skills, then run the renderer             |
| `prompts/partials/review/` and `prompts/review/` | Shared review policy and separate engine templates           | Edit the policy or engine template, then regenerate the Markdown |
| `prompts/rendered-files.txt`                     | Generated ownership inventory                                | Inspect to identify generated files; do not maintain by hand     |
| `.claude/`, `.codex/`, `.agents/`                | Distributed prompts, references, and helpers                 | Some files are generated or vendored; establish ownership first  |
| `scripts/sync-targets.yml`                       | Consumer destination and ownership contract                  | Controls shared and selected-harness targets                     |
| `cli/`                                           | Installer and detection code                                 | Separate from the content it downloads                           |
| Consumer `.activeloom-config.yml`                | Harness selection, substitutions, path permissions, opt-outs | Owned by that consumer                                           |
| Consumer `.review/addendum.local.md`             | Repository-specific review lessons                           | Keep local context here; sync preserves it                       |

Review prompts intentionally retain engine-specific implementations. Do not consolidate them merely because their names match. Read [prompt rendering](prompt-rendering.md), [decision records](decisions/README.md), and [Contributing](../CONTRIBUTING.md) before changing the shared source.

## Report a useful assessment

Return the applicable skill or controller, the installed harness and source you inspected, the missing prerequisites, the files an installation would change, and the next action justified by the user's task. For a review result, also distinguish completed work from missing current-head evidence and name the actual runner outcome when used.

Keep secrets, private project details, and operational logs out of public ActiveLoom issues and contributions. Generic lessons may belong upstream; repository-specific lessons belong in the consumer. The [review learning loop](review-learning-loop.md) explains that distinction.
