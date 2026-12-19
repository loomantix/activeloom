# 0022 — GitLab is a second forge: a capability model and whole-operation seams

- Status: accepted
- Date: 2026-12-19

The GitLab epic planned this as "ADR 0020"; 0020 and 0021 were taken by the
time it landed, so it takes the next number.

## Context

Every skill, review protocol and sync path assumes GitHub: the
`review-ledger` package builds GitHub REST paths and GraphQL queries
directly, Python skill scripts shell out to `gh`, and prompt prose names
`gh` commands. GitLab support is being built in vertical slices, Phase 1 on
GitLab.com Free and Phase 2 adding paid-tier capabilities. Before the first
slice, four Free-tier behaviours that the design depends on were unconfirmed.
They were checked against a live GitLab.com Free dogfood project with
`glab` 1.53 on 2026-12-19, using temporary branches, merge requests and
issues that were removed afterwards.

## Spike results

1. **Note edit state after resolution.** A diff note was posted on a draft
   MR, its discussion resolved without touching the body, then the body
   edited.

   | Moment      | REST `updated_at` | GraphQL `lastEditedAt` | GraphQL `lastEditedBy` |
   | ----------- | ----------------- | ---------------------- | ---------------------- |
   | Created     | = `created_at`    | = `createdAt`          | `null`                 |
   | Resolved    | **changes**       | **changes**            | `null`                 |
   | Body edited | changes           | changes                | the editor             |

   Neither timestamp distinguishes an edit from a resolution, and unlike
   GitHub `lastEditedAt` is never `null`. **`lastEditedBy` is the only
   edit signal**: non-null means the body was edited. REST notes do not
   expose it, so ledger reads use GraphQL and fail closed when the field is
   absent. Resolving also adds a separate `system: true` note to the
   discussion, which marker reads must skip.

2. **API commit signing.** With _Sign web-based commits_ on, commits created
   through `POST /projects/:id/repository/commits` are signed: SSH
   signature, `verification_status: verified_system`, committer
   `GitLab <noreply@gitlab.com>`, author the token's user. A control commit
   with the toggle off has no signature (`404 Signature Not Found`) and the
   token's user as committer. Attested sync commits are therefore possible
   on Free, with the toggle as a documented consumer prerequisite.
3. **Native blocking links.** `POST /projects/:id/issues/:iid/links` with
   `link_type=blocks` or `is_blocked_by` returns `403 Blocked issues not
available for current license`; `relates_to` succeeds. Text
   `Blocked by #N` / `Depends on #N` parsing stays the Free path.
4. **Capability probing.** There is no single capability API, and on Free
   several paid endpoints accept requests without applying them:

   | Capability               | Free-tier response                                                                   | Usable probe                                               |
   | ------------------------ | ------------------------------------------------------------------------------------ | ---------------------------------------------------------- |
   | `required_approvals`     | Creating a project approval rule succeeds, but new MRs report `approvalsRequired: 0` | Effective `approvals_required` on an MR, not rule creation |
   | `code_owner_approval`    | `PATCH` of `code_owner_approval_required=true` returns 200 and reads back `false`    | Read back the field after setting it                       |
   | `project_access_tokens`  | Listing returns `[]`; creating returns 400 "does not have permission"                | Creation only; listing proves nothing                      |
   | `scoped_labels`          | Labels named `x::a` and `x::b` coexist on one issue                                  | Exclusivity on a scratch issue only                        |
   | `pull_mirroring`         | `GET /projects/:id/mirror/pull` returns 403                                          | That read                                                  |
   | `external_status_checks` | `GET /projects/:id/external_status_checks` returns 401                               | That read                                                  |

   The namespace's `plan` (`GET /namespaces/:id`, `free` here) is visible
   to group owners but not necessarily to a bot user. GraphQL exposes no
   plan field; `allowsMultipleAssignees` on an MR is a license signal but
   not one per capability. Positive responses on a paid plan are confirmed
   at Phase 2 kickoff.

## Decision

- **Configuration.** `.activeloom-config.yml` gains three optional keys,
  validated by `scripts/sync-engine.py` and read by `cli/lib/detect.js`:
  - `forge: github | gitlab`. Absent means detect it from `origin`; the
    installer writes it for a detected GitLab remote. GitHub configs are
    unchanged.
  - `forge_host`: a lowercase host name with an optional port, for a
    custom or self-managed instance. It requires `forge`. Defaults are
    `github.com` and `gitlab.com`; no other code may hard-code
    `gitlab.com`.
  - `forge_capabilities`: a list of paid capabilities, empty by default.
    A non-empty list requires `forge`, and each entry must be known for that forge
    (GitLab: `required_approvals`, `code_owner_approval`,
    `project_access_tokens`, `scoped_labels`, `pull_mirroring`,
    `external_status_checks`; GitHub: none yet).
- **Remote detection.** `ssh://`, `git+ssh://`, `git://`, `http(s)://`
  and scp-like `user@host:path` remotes are parsed into host and path.
  With `forge` set, `forge_host` (or the default host) says which remote
  host is that forge, compared by host name because an SSH URL's port is
  not the web port. Without it only `github.com` and `gitlab.com` are
  recognised; any other host is reported as unknown, never guessed from
  its name. GitLab paths may nest groups; GitHub paths are `owner/repo`.
  An invalid forge config makes detection report no forge.
- **Capability model.** Empty capabilities is the Free tier. Preflight
  probes each listed capability with the effective-behaviour checks above
  and fails closed when one is unavailable or cannot be proven; where a
  probe would have to mutate, preflight needs the namespace plan or treats
  the capability as unavailable. Preflight may report paid capabilities it
  notices but never enables them. A paid capability may add a gate or a
  convenience; it never replaces or weakens a Free gate (ledger, exact
  head, pipeline). **Prose depends on forge only; gates depend on
  capability.**
- **Seams.** TypeScript adapters in `packages/review-ledger` are whole
  operations (MR, note, discussion, diff position, pipeline), not a renamed
  `runGh`; each slice extracts only what it uses and leaves the GitHub
  adapter byte-identical. Standalone skill scripts get a synced Python
  forge module limited to the operations they call, so `issues` and
  `backlog-refinement` keep installing without Node. Both languages run
  shared contract fixtures, as `tests/fixtures/forge-config-cases.json`
  already does for this config: Python in the `fast` lane, Node in the CLI
  test job.
  Prompts render forge partials from `prompts/partials/forge/{github,gitlab}`
  at sync time, so no consumer carries both forges' prose.
- **Host portability.** Design for any host, test GitLab.com only in
  Phase 1. Contract fixtures carry a custom `forge_host` case.

### Concept map

| GitHub                                | GitLab                                           |
| ------------------------------------- | ------------------------------------------------ |
| Pull request, `#N`                    | Merge request, `!N` (issues stay `#N`)           |
| Draft PR / ready for review           | Draft MR (`Draft:` title prefix) / mark ready    |
| Review thread                         | Resolvable discussion                            |
| Issue or review comment               | Note (`system` notes excluded)                   |
| `lastEditedAt == null` means unedited | `lastEditedBy == null` means unedited            |
| Check run, `statusCheckRollup`        | Pipeline job on `head_pipeline`, `sha == head`   |
| Required status check                 | "Pipelines must succeed" plus a job allowlist    |
| `owner/repo`                          | `group[/subgroup…]/project`                      |
| `gh api`                              | `glab api` (minimum version pinned in preflight) |

## Why it stands

Request success is not a capability signal on GitLab.com Free, so trusting
configuration alone or a 2xx response would let a plan downgrade silently
drop a gate; probing effective behaviour and failing closed keeps the Free
gates authoritative. Using `lastEditedBy`, not timestamps, is the only reading
under which a resolved but unedited marker stays valid and an edited one does
not. Keeping detection to known hosts follows the CLI's rule that detection
returns facts, not inferences.
