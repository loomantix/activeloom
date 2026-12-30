import { execFileSync } from 'node:child_process';
import { readFileSync } from 'node:fs';
import { errorMessage, fail, LedgerError } from './errors.js';
import { assertRegularFile, parseJsonOrFail } from './io.js';
import { matchProtocol, matchPseudoV3 } from './protocol.js';
import {
  SUBPROCESS_MAX_BUFFER,
  SUPPORTED_ENGINES,
  engineIdentity,
  EXPECTED_ACTOR_ENV,
  EXPECTED_THREADS_SHA256_ENV,
  HISTORICAL_COMMENT_IDS_ENV,
  DISPOSITION_V1,
  FINDING_V1,
  FINDING_V3_OPENER,
  FINDING_V3_RE,
  PSEUDO_V3_RE,
  SHA_64_RE,
  SHA_RE,
} from './constants.js';
import { requireToken, sha256Bytes } from './hash.js';
import type { ReviewRun } from './runs.js';
import {
  lifecycleState,
  requireLifecycleOwner,
  type LifecycleState,
} from './lifecycle.js';
import type {
  GitHubReviewCommentNode,
  GitHubReviewThreadNode,
  GitHubRunner,
} from './types.js';
import { onGitLab } from './forges/config.js';
import {
  cacheableRead,
  conditionalRead,
  countGhRun,
  credentialKey,
  type GhResult,
} from './gh-cache.js';
import { gitlabOperations } from './forges/gitlab.js';
import type { HeadPipeline, InlineCommentRequest } from './forges/types.js';

let defaultActor: string | null = null;

/** Describe a failed subprocess, handling buffer overflow errors. */
export function execFailureDetail(error: unknown): string {
  const execError = error as { stderr?: string; code?: string };
  if (execError.code === 'ENOBUFS') {
    return `output exceeded the ${SUBPROCESS_MAX_BUFFER}-byte subprocess buffer`;
  }
  return execError.stderr?.trim() || 'no diagnostic returned';
}

/** Default runner: shells out to `gh` and `git`. */
export class DefaultGitHubRunner implements GitHubRunner {
  private actorOverride: string | null = null;
  private cachedActor: string | null = null;
  private credentialHash: string | null | undefined;

  constructor(customActor?: string) {
    this.setActor(customActor ?? null);
  }

  setActor(actor: string | null): void {
    this.actorOverride = actor ? requireToken(actor, 'actor') : null;
    this.cachedActor = null;
  }

  runGh(args: string[], payload?: unknown): string {
    const read = payload === undefined ? cacheableRead(args) : null;
    if (read !== null) {
      const body = conditionalRead(
        (ghArgs) => this.execGh(ghArgs),
        read,
        () => this.credential(),
      );
      if (body !== null) return body;
    }
    countGhRun(args);
    const command = 'gh';
    const finalArgs = [...args];
    let input: string | undefined;
    if (payload !== undefined) {
      finalArgs.push('--input', '-');
      input = JSON.stringify(payload);
    }
    try {
      const stdout = execFileSync(command, finalArgs, {
        input,
        encoding: 'utf8',
        stdio: ['pipe', 'pipe', 'pipe'],
        maxBuffer: SUBPROCESS_MAX_BUFFER,
      });
      return stdout;
    } catch (error: unknown) {
      fail(`GitHub operation failed: ${execFailureDetail(error)}`);
    }
  }

  /** Run `gh` and report its exit status and output instead of throwing. */
  private execGh(args: string[]): GhResult {
    const command = 'gh';
    try {
      const stdout = execFileSync(command, args, {
        encoding: 'utf8',
        stdio: ['ignore', 'pipe', 'pipe'],
        maxBuffer: SUBPROCESS_MAX_BUFFER,
      });
      return { status: 0, stdout, stderr: '' };
    } catch (error: unknown) {
      const execError = error as {
        status?: number | null;
        stdout?: string;
        stderr?: string;
        code?: string;
      };
      if (execError.code === 'ENOBUFS' || typeof execError.status !== 'number')
        fail(`GitHub operation failed: ${execFailureDetail(error)}`);
      return {
        status: execError.status,
        stdout: execError.stdout ?? '',
        stderr: execError.stderr ?? '',
      };
    }
  }

  /**
   * Hash of the account credential `gh` will send, resolved once per process,
   * or null when it cannot be read (reads are then sent unconditionally).
   * GitHub still validates every conditional read against the credential it
   * receives, so a credential changed mid-process cannot be served another
   * account's response.
   */
  private credential(): string | null {
    if (this.credentialHash === undefined) {
      this.credentialHash = null;
      if (!onGitLab()) {
        const result = this.execGh(['auth', 'token']);
        const token = result.status === 0 ? result.stdout.trim() : '';
        if (/^[\x21-\x7e]{1,1024}$/.test(token))
          this.credentialHash = credentialKey(token);
      }
    }
    return this.credentialHash;
  }

  currentActor(): string {
    this.cachedActor ??= this.liveActor();
    return this.cachedActor;
  }

  /** Resolve the actor bypassing the cache. */
  liveActor(): string {
    if (this.actorOverride !== null) {
      return this.actorOverride;
    }
    if (onGitLab()) return gitlabOperations.authenticatedUser();
    return resolveLoginOrFail(this.runGh(['api', 'user']));
  }

  gitCompare(repo: string, before: string, after: string): unknown {
    const raw = this.runGh([
      'api',
      `repos/${repo}/compare/${before}...${after}`,
    ]);
    return parseJsonOrFail(raw, 'GitHub returned invalid JSON');
  }

  gitRevList(before: string, head: string): string[] {
    try {
      const stdout = execFileSync(
        'git',
        ['rev-list', '--reverse', '--ancestry-path', `${before}..${head}`],
        {
          encoding: 'utf8',
          stdio: ['pipe', 'pipe', 'pipe'],
          maxBuffer: SUBPROCESS_MAX_BUFFER,
        },
      );
      return stdout.trim().split(/\r?\n/).filter(Boolean);
    } catch {
      fail('could not derive the forward review transition');
    }
  }

  runGit(args: string[]): string {
    try {
      return execFileSync('git', args, {
        encoding: 'utf8',
        stdio: ['pipe', 'pipe', 'pipe'],
        maxBuffer: SUBPROCESS_MAX_BUFFER,
      });
    } catch (error: unknown) {
      fail(`Git operation failed: ${execFailureDetail(error)}`);
    }
  }

  isAncestor(ancestor: string, descendant: string): boolean {
    try {
      execFileSync(
        'git',
        ['merge-base', '--is-ancestor', ancestor, descendant],
        {
          encoding: 'utf8',
          stdio: ['pipe', 'pipe', 'pipe'],
          maxBuffer: SUBPROCESS_MAX_BUFFER,
        },
      );
      return true;
    } catch (error: unknown) {
      const execError = error as { status?: number };
      if (execError.status === 1) {
        return false;
      }
      fail(`Git ancestry check failed: ${execFailureDetail(error)}`);
    }
  }
}

let activeRunner: GitHubRunner = new DefaultGitHubRunner();

/** Return the runner all GitHub and git access flows through. */
export function getGitHubRunner(): GitHubRunner {
  return activeRunner;
}

/** Replace the active runner. Test seam. */
export function setGitHubRunner(runner: GitHubRunner): void {
  activeRunner = runner;
}

/** Restore the default runner and clear any cached actor. */
export function resetGitHubRunner(actor?: string): void {
  defaultActor = actor ?? null;
  activeRunner = new DefaultGitHubRunner(actor);
}

/** Invoke `gh` through the active runner, optionally with a JSON body. */
export function runGh(args: string[], payload?: unknown): string {
  return activeRunner.runGh(args, payload);
}

/** Invoke `gh` and parse its stdout as JSON. */
export function jsonOutput<T = unknown>(args: string[], payload?: unknown): T {
  const raw = runGh(args, payload);
  return parseJsonOrFail<T>(raw, 'GitHub returned invalid JSON');
}

/** Report whether `after` is strictly ahead of `before` with `before` as merge base. */
export function compareIsForward(
  repo: string,
  before: string,
  after: string,
): boolean {
  if (onGitLab()) {
    // GitLab's compare API reports no merge base or direction; the local clone
    // already holds both commits for every caller.
    return before !== after && isAncestor(before, after);
  }
  const comparison = activeRunner.gitCompare
    ? (activeRunner.gitCompare(repo, before, after) as Record<string, unknown>)
    : jsonOutput<Record<string, unknown>>([
        'api',
        `repos/${repo}/compare/${before}...${after}`,
      ]);
  const mergeBase = comparison?.['merge_base_commit'] as
    | { sha?: string }
    | undefined;
  return (
    typeof comparison === 'object' &&
    comparison !== null &&
    comparison['status'] === 'ahead' &&
    typeof mergeBase === 'object' &&
    mergeBase !== null &&
    mergeBase.sha === before
  );
}

/** Parse a `gh api user` response and require a non-empty string `login`. */
function resolveLoginOrFail(raw: string): string {
  const response = parseJsonOrFail<Record<string, unknown>>(
    raw,
    'GitHub returned an invalid authenticated-user response',
  );
  const login = response?.['login'];
  if (
    typeof response !== 'object' ||
    response === null ||
    typeof login !== 'string'
  ) {
    fail('GitHub returned an invalid authenticated-user response');
  }
  if (!login) {
    fail('GitHub returned an empty authenticated user');
  }
  return login;
}

/** Resolve the authenticated GitHub login, honouring the actor pin. */
export function currentActor(): string {
  let login: string;
  if (activeRunner.currentActor) {
    login = activeRunner.currentActor();
  } else {
    if (defaultActor === null) {
      defaultActor = onGitLab()
        ? gitlabOperations.authenticatedUser()
        : resolveLoginOrFail(runGh(['api', 'user']));
    }
    login = defaultActor;
  }
  return assertActorPins(login);
}

function assertActorPins(login: string, expected?: string): string {
  if (!login) {
    fail('GitHub returned an empty authenticated user');
  }
  const rawEnvironmentActor = process.env[EXPECTED_ACTOR_ENV];
  if (rawEnvironmentActor !== undefined) {
    const environmentActor = requireToken(rawEnvironmentActor, 'actor');
    if (login !== environmentActor) {
      fail(
        `authenticated GitHub actor changed: expected ${environmentActor}, found ${login}`,
      );
    }
  }
  if (expected !== undefined && requireToken(expected, 'actor') !== login) {
    fail(
      `authenticated GitHub actor changed: expected ${expected}, found ${login}`,
    );
  }
  return login;
}

/** Resolve the live authenticated actor and assert it matches any expected pin. */
export function assertActor(expected?: string | undefined): string {
  return assertActorPins(currentActor(), expected);
}

/** Re-resolve the authenticated actor without consulting the runner cache. */
export function assertLiveActor(expected?: string | undefined): string {
  if (!activeRunner.liveActor && activeRunner.currentActor) {
    fail('GitHub runner cannot re-resolve the live authenticated actor');
  }
  const actor = activeRunner.liveActor
    ? activeRunner.liveActor()
    : onGitLab()
      ? gitlabOperations.authenticatedUser()
      : resolveLoginOrFail(runGh(['api', 'user']));
  return assertActorPins(actor, expected);
}

/** Seed the actor cache. Test seam only. */
export function setCurrentActor(actor: string | null): void {
  defaultActor = actor ? requireToken(actor, 'actor') : null;
  if (activeRunner instanceof DefaultGitHubRunner) {
    activeRunner.setActor(defaultActor);
  }
}

/** Filter rows to only those authored by the authenticated actor. */
export function authenticatedRows<T extends Record<string, unknown>>(
  rows: T[],
  options?: { graphql?: boolean; actor?: string },
): T[] {
  const actor =
    options?.actor === undefined
      ? currentActor()
      : assertLiveActor(options.actor);
  return rows.filter((row) => {
    const user = row['user'] as { login?: string } | undefined;
    const author = row['author'] as { login?: string } | undefined;
    const identity = options?.graphql ? (author ?? user) : (user ?? author);
    return (
      typeof identity === 'object' &&
      identity !== null &&
      identity.login === actor
    );
  });
}

/** Assert the PR's live head is the commit the caller is acting on. */
export function verifyHead(
  repo: string,
  pr: number,
  expectedHead: string,
): void {
  const actual = onGitLab()
    ? gitlabOperations.viewChange(repo, pr).headSha
    : runGh([
        'pr',
        'view',
        String(pr),
        '--repo',
        repo,
        '--json',
        'headRefOid',
        '--jq',
        '.headRefOid',
      ]).trim();
  if (actual !== expectedHead) {
    fail(
      `PR head mismatch: expected ${expectedHead}, found ${actual || '<empty>'}`,
    );
  }
  requireLifecycleOwner(readLifecycle(repo, pr));
}

/** Run a local git command through the active runner. */
export function runGit(args: string[]): string {
  const runner = getGitHubRunner();
  if (!runner.runGit) {
    fail('Git operations are unavailable in the active runner');
  }
  return runner.runGit(args);
}

/** Report whether `ancestor` is an ancestor of `descendant` in the local clone. */
export function isAncestor(ancestor: string, descendant: string): boolean {
  const runner = getGitHubRunner();
  if (!runner.isAncestor) {
    fail('Git operations are unavailable in the active runner');
  }
  return runner.isAncestor(ancestor, descendant);
}

/** Bind the pinned review base to the target branch lineage and local history. */
export function verifyReviewBase(
  repo: string,
  pr: number,
  base: string,
  before: string,
): void {
  const resolved = runGit(['rev-parse', '--verify', `${base}^{commit}`]).trim();
  if (resolved !== base) {
    fail('review base did not resolve to the supplied commit');
  }
  if (!isAncestor(base, before)) {
    fail('review base is not an ancestor of beforeSha');
  }
  const prBase = onGitLab()
    ? gitlabOperations.viewChange(repo, pr).baseSha
    : runGh([
        'pr',
        'view',
        String(pr),
        '--repo',
        repo,
        '--json',
        'baseRefOid',
        '--jq',
        '.baseRefOid',
      ]).trim();
  if (prBase === base) {
    return;
  }
  if (!SHA_RE.test(prBase)) {
    fail(`PR base is not a commit SHA: found ${prBase || '<empty>'}`);
  }
  let descendant: boolean;
  try {
    descendant = isAncestor(base, prBase);
  } catch (error) {
    if (!(error instanceof LedgerError)) throw error;
    fail(
      `could not verify PR base ${prBase} against the pinned base ${base}: ${error.message}; fetch the target branch before retrying`,
    );
  }
  if (!descendant) {
    fail(
      `PR base is outside the pinned review lineage: expected a descendant of ${base}, found ${prBase}; the target branch history diverged from the pinned base`,
    );
  }
}

/**
 * Bind the attested transition to the local checkout and the live PR head.
 */
export function verifyGitTransition(
  before: string,
  resultHead: string,
  liveHead: string,
): void {
  const localHead = runGit(['rev-parse', 'HEAD']).trim();
  if (localHead !== liveHead) {
    fail(
      `local HEAD mismatch: expected ${liveHead}, found ${localHead || '<empty>'}`,
    );
  }
  if (!isAncestor(before, resultHead)) {
    fail('review result rewrites or does not descend from beforeSha');
  }
  if (!isAncestor(resultHead, liveHead)) {
    fail('review result head is not an ancestor of the live head');
  }
}

/** Flatten a `gh api --paginate --slurp` response into its rows. */
export function flattenPages<T>(value: unknown, label: string): T[] {
  if (!Array.isArray(value)) {
    fail(`GitHub ${label} response has an unexpected shape`);
  }
  const rows: T[] = [];
  for (const page of value) {
    if (!Array.isArray(page)) {
      fail(`GitHub ${label} page has an unexpected shape`);
    }
    for (const item of page) {
      if (typeof item !== 'object' || item === null) {
        fail(`GitHub ${label} item has an unexpected shape`);
      }
      rows.push(item as T);
    }
  }
  return rows;
}

/**
 * Fetch every changed file on the PR with its unified diff patch.
 */
export function getPrFiles(
  repo: string,
  pr: number,
): Record<string, string | null> {
  if (onGitLab()) return gitlabOperations.listChangeFiles(repo, pr);
  const pages = jsonOutput<unknown[]>([
    'api',
    '--paginate',
    '--slurp',
    `repos/${repo}/pulls/${pr}/files?per_page=100`,
  ]);
  const rows = flattenPages<{ filename?: unknown; patch?: unknown }>(
    pages,
    'PR-files',
  );
  const files: Record<string, string | null> = Object.create(null) as Record<
    string,
    string | null
  >;
  for (const item of rows) {
    if (typeof item.filename !== 'string') {
      fail('GitHub PR-files item has an unexpected shape');
    }
    files[item.filename] = typeof item.patch === 'string' ? item.patch : null;
  }
  return files;
}

/**
 * Fetch every actor-owned review (inline) comment on the PR.
 */
export function getReviewComments(
  repo: string,
  pr: number,
): GitHubReviewCommentNode[] {
  return authenticatedRows(getAllReviewComments(repo, pr));
}

/** Fetch every inline review comment on the PR, whoever wrote it. */
export function getAllReviewComments(
  repo: string,
  pr: number,
): GitHubReviewCommentNode[] {
  if (onGitLab()) return gitlabOperations.listInlineComments(repo, pr);
  const pages = jsonOutput<unknown[]>([
    'api',
    '--paginate',
    '--slurp',
    `repos/${repo}/pulls/${pr}/comments?per_page=100`,
  ]);
  return flattenPages<GitHubReviewCommentNode>(pages, 'review-comments');
}

/**
 * Whether a review comment's body was edited after it was posted.
 *
 * GitHub's REST rows carry no edit time, and their `updated_at` is often a
 * second later than `created_at` on a comment nobody edited, so the edit time
 * is read through GraphQL. An edit time that cannot be read fails closed.
 */
export function reviewCommentWasEdited(
  row: GitHubReviewCommentNode,
  commentId: number,
): boolean {
  let source: Record<string, unknown> | null | undefined = row;
  if (!Object.hasOwn(row, 'lastEditedAt')) {
    const nodeId = row['node_id'];
    source =
      typeof nodeId === 'string' && nodeId !== ''
        ? jsonOutput<{ data?: { node?: Record<string, unknown> | null } }>(
            ['api', 'graphql'],
            {
              query:
                'query($nodeId:ID!){node(id:$nodeId){... on PullRequestReviewComment{databaseId lastEditedAt}}}',
              variables: { nodeId },
            },
          )?.data?.node
        : null;
    if (source?.['databaseId'] !== commentId) source = null;
  }
  const edited = source?.['lastEditedAt'];
  if (edited === null) return false;
  if (typeof edited === 'string' && edited !== '') return true;
  fail(
    `could not read the edit history of review comment ${commentId}; nothing was deleted`,
  );
}

/**
 * Fetch every issue (conversation) comment on the PR.
 */
export function getIssueComments(
  repo: string,
  pr: number,
  expectedActor?: string,
): Array<Record<string, unknown>> {
  const actor =
    expectedActor === undefined ? undefined : assertLiveActor(expectedActor);
  const rows = getAllIssueComments(repo, pr);
  if (hasLifecycle(rows)) {
    const lifecycleActor = assertLiveActor(actor ?? currentActor());
    const metadata = lifecycleMetadata(repo, pr, rows);
    assertLiveActor(lifecycleActor);
    requireLifecycleOwner(lifecycleState(metadata, repo, pr, lifecycleActor));
  }
  if (actor === undefined) {
    return authenticatedRows(rows);
  }
  return authenticatedRows(rows, { actor });
}

function hasLifecycle(rows: Array<Record<string, unknown>>): boolean {
  return rows.some(
    (row) =>
      typeof row['body'] === 'string' &&
      /^<!-- local-review-(?:run:|run-end:|transition:)/.test(row['body']),
  );
}

function object(value: unknown): Record<string, unknown> {
  if (value === null || typeof value !== 'object' || Array.isArray(value))
    fail('malformed lifecycle response');
  return value as Record<string, unknown>;
}

/** Reconcile REST pagination with GraphQL's explicit edit history and total count. */
function lifecycleMetadata(
  repo: string,
  pr: number,
  rows: Array<Record<string, unknown>>,
): Array<Record<string, unknown>> {
  if (!hasLifecycle(rows)) return rows;
  // GitLab notes are already read through GraphQL with their edit state and
  // creation time, so there is no second inventory to reconcile.
  if (onGitLab()) return rows;
  const [owner, name, extra] = repo.split('/');
  if (!owner || !name || extra) fail('invalid lifecycle repository');
  const fields =
    'comments(first:100,after:$endCursor){totalCount pageInfo{hasNextPage endCursor} nodes{databaseId body createdAt lastEditedAt author{login}}}';
  const query = `query($owner:String!,$name:String!,$number:Int!,$endCursor:String){repository(owner:$owner,name:$name){issueOrPullRequest(number:$number){... on PullRequest{${fields}} ... on Issue{${fields}}}}}`;
  const pages = jsonOutput<unknown>([
    'api',
    'graphql',
    '--paginate',
    '--slurp',
    '-f',
    `query=${query}`,
    '-f',
    `owner=${owner}`,
    '-f',
    `name=${name}`,
    '-F',
    `number=${pr}`,
  ]);
  if (!Array.isArray(pages) || !pages.length)
    fail('incomplete lifecycle pagination');
  const byId = new Map<number, Record<string, unknown>>();
  let total: number | undefined;
  const cursors = new Set<string>();
  for (const [index, page] of pages.entries()) {
    const envelope = object(page);
    if (envelope['errors'] !== undefined)
      fail('lifecycle GraphQL query failed');
    const connection = object(
      object(
        object(object(envelope['data'])['repository'])['issueOrPullRequest'],
      )['comments'],
    );
    const pageInfo = object(connection['pageInfo']);
    if (
      !Number.isSafeInteger(connection['totalCount']) ||
      Number(connection['totalCount']) < 0 ||
      (total !== undefined && total !== connection['totalCount']) ||
      pageInfo['hasNextPage'] !== index < pages.length - 1
    )
      fail('incomplete lifecycle pagination');
    total = Number(connection['totalCount']);
    if (pageInfo['hasNextPage']) {
      const cursor = pageInfo['endCursor'];
      if (typeof cursor !== 'string' || !cursor || cursors.has(cursor))
        fail('repeated lifecycle cursor');
      cursors.add(cursor);
    }
    const nodes = connection['nodes'];
    if (!Array.isArray(nodes)) fail('missing lifecycle comment nodes');
    for (const node of nodes) {
      const item = object(node);
      const id = item['databaseId'];
      if (!Number.isSafeInteger(id) || Number(id) < 1 || byId.has(Number(id)))
        fail('duplicate or missing lifecycle comment identity');
      byId.set(Number(id), item);
    }
  }
  if (
    total !== byId.size ||
    total !== rows.length ||
    rows.some(
      (row) => !Number.isSafeInteger(row['id']) || Number(row['id']) < 1,
    ) ||
    new Set(rows.map((row) => row['id'])).size !== rows.length
  )
    fail('lifecycle inventory changed or pagination is incomplete');
  return rows.map((row) => {
    const item = byId.get(Number(row['id']));
    if (
      !item ||
      item['body'] !== row['body'] ||
      !Object.hasOwn(item, 'lastEditedAt')
    )
      fail('lifecycle comment changed during inventory');
    if (
      hasLifecycle([row]) &&
      object(item['author'])['login'] !== object(row['user'])['login']
    )
      fail('lifecycle author changed during inventory');
    return {
      ...row,
      lastEditedAt: item['lastEditedAt'],
      created_at: item['createdAt'],
    };
  });
}

/** PR-wide state is independent from the actor-owned findings/coverage view. */
export function readLifecycle(repo: string, pr: number): LifecycleState {
  const actor = assertLiveActor();
  const rows = lifecycleMetadata(repo, pr, getAllIssueComments(repo, pr));
  assertLiveActor(actor);
  return lifecycleState(rows, repo, pr, actor);
}

/** Fetch every issue (conversation) comment, whoever wrote it. */
export function getAllIssueComments(
  repo: string,
  pr: number,
): Array<Record<string, unknown>> {
  if (onGitLab()) return gitlabOperations.listNotes(repo, pr);
  const pages = jsonOutput<unknown[]>([
    'api',
    '--paginate',
    '--slurp',
    `repos/${repo}/issues/${pr}/comments?per_page=100`,
  ]);
  return flattenPages<Record<string, unknown>>(pages, 'PR-comments');
}

/**
 * Assert a review comment still has the expected author and body.
 * When supplied, recheck the operation actor before and after readback.
 */
export function verifyComment(
  repo: string,
  commentId: number,
  expectedBody: string,
  expectedActor?: string,
  pr?: number,
): void {
  verifyOwnedComment(
    gitlabCommentRead(repo, pr, commentId) ??
      `repos/${repo}/pulls/comments/${commentId}`,
    commentId,
    expectedBody,
    'review comment',
    expectedActor,
  );
}

/**
 * Assert an issue comment still has the expected author and body.
 */
export function verifyIssueComment(
  repo: string,
  commentId: number,
  expectedBody: string,
  expectedActor?: string,
  pr?: number,
): void {
  verifyOwnedComment(
    gitlabCommentRead(repo, pr, commentId) ??
      `repos/${repo}/issues/comments/${commentId}`,
    commentId,
    expectedBody,
    'PR comment',
    expectedActor,
  );
}

/**
 * On GitLab a note is addressed through its merge request, so a read-back
 * needs the change number; without it verification fails closed.
 */
function gitlabCommentRead(
  repo: string,
  pr: number | undefined,
  commentId: number,
): (() => Record<string, unknown>) | null {
  if (!onGitLab()) return null;
  return () => {
    if (pr === undefined) {
      fail(`cannot verify GitLab note ${commentId} without its merge request`);
    }
    return gitlabOperations.getNote(repo, pr, commentId);
  };
}

function verifyOwnedComment(
  endpoint: string | (() => Record<string, unknown>),
  commentId: number,
  expectedBody: string,
  label: string,
  expectedActor?: string,
): void {
  const actor =
    expectedActor === undefined
      ? assertActor()
      : assertLiveActor(expectedActor);
  const response =
    typeof endpoint === 'string'
      ? jsonOutput<Record<string, unknown>>(['api', endpoint])
      : endpoint();
  if (expectedActor !== undefined) {
    assertLiveActor(actor);
  }
  const user = (response['user'] ?? response['author']) as
    | { login?: string }
    | undefined;
  if (
    typeof response !== 'object' ||
    response === null ||
    response['body'] !== expectedBody ||
    typeof user !== 'object' ||
    user === null ||
    user.login !== actor
  ) {
    fail(`could not verify ${label} ${commentId} after posting`);
  }
}

/** Find a prior attestation for this engine and round in the current run. */
export function findMatchingAttestation(
  rows: Array<Record<string, unknown>>,
  runs: ReviewRun[],
  engine: string,
  round: number,
  body: string,
): { id: number; body: string } | null {
  const prefixes = SUPPORTED_ENGINES.filter(
    (name) => engineIdentity(name) === engineIdentity(engine),
  ).flatMap((name) => [
    `<!-- local-review-pass:v3 engine=${name} round=${round} `,
    `<!-- local-review-complete:v3 engine=${name} round=${round} `,
    `<!-- local-review-pass:v4 engine=${name} round=${round} `,
    `<!-- local-review-complete:v4 engine=${name} round=${round} `,
  ]);
  const start = runs.at(-1)?.commentId;
  const matches = rows.filter(
    (row) =>
      (start === undefined ||
        (typeof row['id'] === 'number' && row['id'] > start)) &&
      prefixes.some((prefix) => String(row['body'] ?? '').startsWith(prefix)),
  );
  if (matches.length === 0) {
    return null;
  }
  const marker = body.split('\n')[0];
  let earliest: { id: number; body: string } | null = null;
  for (const row of matches) {
    const existingBody = String(row['body']);
    if (
      existingBody.split('\n')[0] !== marker ||
      typeof row['id'] !== 'number'
    ) {
      fail(
        'local-review attestation identity conflicts with existing evidence in this run; recover the original sealed result instead of rewriting it',
      );
    }
    if (earliest === null || row['id'] < earliest.id) {
      earliest = { id: row['id'], body: existingBody };
    }
  }
  return earliest;
}

/**
 * Report whether an issue comment is still present on the pull request.
 */
export function issueCommentExists(
  repo: string,
  pr: number,
  commentId: number,
): boolean {
  return getAllIssueComments(repo, pr).some((row) => row['id'] === commentId);
}

/**
 * Delete an issue comment and confirm it is gone.
 */
export function deleteIssueComment(
  repo: string,
  pr: number,
  commentId: number,
): void {
  try {
    if (onGitLab()) gitlabOperations.deleteNote(repo, pr, commentId);
    else
      runGh([
        'api',
        '-X',
        'DELETE',
        `repos/${repo}/issues/comments/${commentId}`,
      ]);
  } catch (error) {
    if (issueCommentExists(repo, pr, commentId)) {
      throw error;
    }
    return;
  }
  if (issueCommentExists(repo, pr, commentId)) {
    fail(`could not verify rollback of PR comment ${commentId}`);
  }
}

/**
 * Report whether an actor-owned review comment is still present on the pull request.
 */
export function reviewCommentExists(
  repo: string,
  pr: number,
  commentId: number,
): boolean {
  return getReviewComments(repo, pr).some((row) => row['id'] === commentId);
}

/**
 * Delete an actor-owned review comment and confirm it is gone.
 */
export function deleteReviewComment(
  repo: string,
  pr: number,
  commentId: number,
): void {
  try {
    if (onGitLab()) gitlabOperations.deleteInlineComment(repo, pr, commentId);
    else
      runGh([
        'api',
        '-X',
        'DELETE',
        `repos/${repo}/pulls/comments/${commentId}`,
      ]);
  } catch (error) {
    if (reviewCommentExists(repo, pr, commentId)) {
      throw error;
    }
    return;
  }
  if (reviewCommentExists(repo, pr, commentId)) {
    fail(`could not verify deletion of review comment ${commentId}`);
  }
}

/**
 * Delete a review comment this call just created when GitHub stored a body
 * other than the one posted.
 *
 * The marker's content hash covers the posted bytes, so a rewritten body would
 * fail hash verification on every later read and block the whole ledger. Only
 * an actor-owned comment is removed; any other read-back failure is left to
 * `verifyComment`.
 */
function rollBackUnstoredBody(
  repo: string,
  pr: number,
  commentId: number,
  expectedBody: string,
): void {
  const actor = assertActor();
  const response = onGitLab()
    ? gitlabOperations.getInlineComment(repo, pr, commentId)
    : jsonOutput<Record<string, unknown>>([
        'api',
        `repos/${repo}/pulls/comments/${commentId}`,
      ]);
  const user = (response['user'] ?? response['author']) as
    | { login?: string }
    | undefined;
  if (
    typeof response['body'] !== 'string' ||
    response['body'] === expectedBody ||
    user?.login !== actor
  ) {
    return;
  }
  try {
    deleteReviewComment(repo, pr, commentId);
  } catch (error) {
    throw new LedgerError(
      `GitHub stored review comment ${commentId} differently from the posted body and deleting it failed (${errorMessage(error)}); remove it with retract-record --comment-id ${commentId}`,
      { cause: error },
    );
  }
  fail(
    `GitHub did not store review comment ${commentId} verbatim, so its content hash could not verify; the comment was deleted and no record persists. Rewrite the content without escape sequences or control characters and retry`,
  );
}

/**
 * Extract the comment id from a create-comment response.
 */
export function getPostedCommentId(response: unknown): number {
  if (
    typeof response !== 'object' ||
    response === null ||
    typeof (response as { id?: unknown }).id !== 'number'
  ) {
    fail('GitHub accepted the mutation but returned no comment ID');
  }
  return (response as { id: number }).id;
}

/**
 * Find an existing comment with an identical marker and body.
 */
export function findMatchingBody(
  rows: Array<Record<string, unknown>>,
  marker: string,
  body: string,
): number | null {
  const matches = rows.filter((row) =>
    String(row['body'] ?? '').includes(marker),
  );
  if (matches.length === 0) {
    return null;
  }
  if (matches.length !== 1) {
    fail('ledger idempotency key is duplicated');
  }
  const row = matches[0]!;
  if (row['body'] !== body || typeof row['id'] !== 'number') {
    fail('ledger idempotency key already exists with conflicting content');
  }
  return row['id'] as number;
}

/**
 * Post an inline review comment, recovering an identical prior post.
 */
export function postReviewComment(
  repo: string,
  pr: number,
  head: string,
  marker: string,
  body: string,
  options: {
    path?: string | undefined;
    line?: number | undefined;
    side?: string | undefined;
    fileLevel?: boolean | undefined;
    replyTo?: number | undefined;
  },
): { commentId: number; replayed: boolean } {
  const existing = findMatchingBody(
    getReviewComments(repo, pr) as unknown as Array<Record<string, unknown>>,
    marker,
    body,
  );
  if (existing !== null) {
    verifyComment(repo, existing, body, undefined, pr);
    verifyHead(repo, pr, head);
    return { commentId: existing, replayed: true };
  }

  let replayed = false;
  let commentId: number;
  try {
    const response =
      options.replyTo === undefined
        ? postInlineComment(repo, pr, {
            body,
            commitId: head,
            path: options.path,
            line: options.line,
            side: options.side,
            fileLevel: options.fileLevel,
          })
        : postReviewReply(repo, pr, options.replyTo, body);
    commentId = getPostedCommentId(response);
  } catch (error) {
    if (error instanceof LedgerError) {
      const recovered = findMatchingBody(
        getReviewComments(repo, pr) as unknown as Array<
          Record<string, unknown>
        >,
        marker,
        body,
      );
      if (recovered === null) {
        throw error;
      }
      commentId = recovered;
      replayed = true;
    } else {
      throw error;
    }
  }

  if (!replayed) {
    rollBackUnstoredBody(repo, pr, commentId, body);
  }
  verifyComment(repo, commentId, body, undefined, pr);
  verifyHead(repo, pr, head);
  return { commentId, replayed };
}

/** Post a conversation comment on the change and return the created record. */
export function postIssueComment(
  repo: string,
  pr: number,
  body: string,
): unknown {
  if (onGitLab()) return gitlabOperations.postNote(repo, pr, body);
  return jsonOutput(
    ['api', '-X', 'POST', `repos/${repo}/issues/${pr}/comments`],
    { body },
  );
}

/** Post a new inline review comment and return the created record. */
export function postInlineComment(
  repo: string,
  pr: number,
  request: InlineCommentRequest,
): unknown {
  if (onGitLab()) return gitlabOperations.postInlineComment(repo, pr, request);
  const payload: Record<string, unknown> = {
    body: request.body,
    commit_id: request.commitId,
    path: request.path,
  };
  if (request.fileLevel) {
    payload['subject_type'] = 'file';
  } else {
    payload['line'] = request.line;
    payload['side'] = request.side;
  }
  return jsonOutput(
    ['api', '-X', 'POST', `repos/${repo}/pulls/${pr}/comments`],
    payload,
  );
}

/** Reply in the review thread rooted at `commentId`. */
export function postReviewReply(
  repo: string,
  pr: number,
  commentId: number,
  body: string,
): unknown {
  if (onGitLab()) {
    return gitlabOperations.replyToInlineComment(repo, pr, commentId, body);
  }
  return jsonOutput(
    [
      'api',
      '-X',
      'POST',
      `repos/${repo}/pulls/${pr}/comments/${commentId}/replies`,
    ],
    { body },
  );
}

const CHECK_FAILED = new Set([
  'FAILURE',
  'ERROR',
  'CANCELLED',
  'TIMED_OUT',
  'ACTION_REQUIRED',
  'STARTUP_FAILURE',
  'STALE',
]);
const CHECK_PASSED = new Set(['SUCCESS', 'NEUTRAL', 'SKIPPED']);

/** Read the CI state at the change's current head. */
export function headPipeline(repo: string, pr: number): HeadPipeline {
  if (onGitLab()) return gitlabOperations.headPipeline(repo, pr);
  const view = jsonOutput<Record<string, unknown>>([
    'pr',
    'view',
    String(pr),
    '--repo',
    repo,
    '--json',
    'headRefOid,statusCheckRollup',
  ]);
  const sha = view['headRefOid'];
  const rollup = view['statusCheckRollup'];
  if (typeof sha !== 'string' || !SHA_RE.test(sha) || !Array.isArray(rollup)) {
    fail('GitHub returned an unexpected check rollup');
  }
  const jobs = rollup.map((entry: unknown) => {
    if (entry === null || typeof entry !== 'object' || Array.isArray(entry)) {
      fail('GitHub returned an unexpected check rollup');
    }
    const check = entry as Record<string, unknown>;
    const name = check['name'] ?? check['context'];
    const state =
      check['status'] === 'COMPLETED' || check['state'] !== undefined
        ? (check['conclusion'] ?? check['state'])
        : check['status'];
    if (typeof name !== 'string' || typeof state !== 'string') {
      fail('GitHub returned an unexpected check rollup');
    }
    return { name, status: state };
  });
  let status: HeadPipeline['status'] = 'none';
  if (jobs.length) {
    if (jobs.some((job) => CHECK_FAILED.has(job.status))) status = 'failed';
    else if (jobs.some((job) => !CHECK_PASSED.has(job.status)))
      status = 'pending';
    else if (jobs.every((job) => job.status === 'SKIPPED')) status = 'skipped';
    else status = 'success';
  }
  return { sha, status, rawStatus: null, jobs };
}

/**
 * Report whether a review thread is currently resolved.
 */
export function getThreadState(
  threadId: string,
  commentId?: number,
  scope?: { repo: string; pr: number },
): boolean {
  if (onGitLab()) return gitlabThreadState(threadId, commentId, scope);
  const query = `
query($threadId: ID!) {
  node(id: $threadId) {
    ... on PullRequestReviewThread {
      id
      isResolved
      repository { nameWithOwner }
      pullRequest { number }
      comments(first: 100) {
        nodes { databaseId }
        pageInfo { hasNextPage }
      }
    }
  }
}
`.trim();

  const response = jsonOutput<{ data?: { node?: unknown } }>(
    ['api', 'graphql'],
    { query, variables: { threadId } },
  );

  const thread = response?.data?.node as
    | {
        id?: unknown;
        isResolved?: unknown;
        repository?: { nameWithOwner?: unknown };
        pullRequest?: { number?: unknown };
        comments?: {
          nodes?: Array<{ databaseId?: unknown }>;
          pageInfo?: { hasNextPage?: unknown };
        };
      }
    | undefined;

  if (typeof thread !== 'object' || thread === null || thread.id !== threadId) {
    fail(`could not verify review thread ${threadId}`);
  }
  if (scope) {
    const repository = thread.repository;
    const pullRequest = thread.pullRequest;
    if (
      typeof repository !== 'object' ||
      repository === null ||
      repository.nameWithOwner !== scope.repo ||
      typeof pullRequest !== 'object' ||
      pullRequest === null ||
      pullRequest.number !== scope.pr
    ) {
      fail(
        `review thread ${threadId} does not belong to ${scope.repo}#${scope.pr}`,
      );
    }
  }
  if (typeof thread.isResolved !== 'boolean') {
    fail(`review thread ${threadId} has invalid resolution state`);
  }

  if (commentId !== undefined) {
    const comments = thread.comments;
    if (typeof comments !== 'object' || comments === null) {
      fail('review thread read-back omitted comments');
    }
    const pageInfo = comments.pageInfo;
    const nodes = comments.nodes;
    if (
      typeof pageInfo !== 'object' ||
      pageInfo === null ||
      pageInfo.hasNextPage !== false ||
      !Array.isArray(nodes)
    ) {
      fail('review thread comments are incomplete');
    }
    const ids = nodes.map((node) => node.databaseId);
    if (ids.length === 0 || ids[0] !== commentId) {
      fail('--comment-id is not the root comment of --thread-id');
    }
  }

  return thread.isResolved;
}

/**
 * Resolve or unresolve a review thread and confirm the new state.
 */
export function setThreadState(
  threadId: string,
  resolved: boolean,
  commentId?: number,
  scope?: { repo: string; pr: number },
): boolean {
  if (getThreadState(threadId, commentId, scope) === resolved) {
    return true;
  }
  if (onGitLab()) {
    gitlabOperations.setThreadResolved(
      scope!.repo,
      scope!.pr,
      threadId,
      resolved,
    );
    if (getThreadState(threadId, commentId, scope) !== resolved) {
      fail(`could not verify review thread ${threadId} resolved=${resolved}`);
    }
    return false;
  }
  const field = resolved ? 'resolveReviewThread' : 'unresolveReviewThread';
  const mutation = `
mutation($threadId: ID!) {
  ${field}(input: {threadId: $threadId}) {
    thread { id isResolved }
  }
}
`.trim();

  try {
    const response = jsonOutput<
      Record<
        string,
        Record<string, { thread?: { id?: unknown; isResolved?: unknown } }>
      >
    >(['api', 'graphql'], { query: mutation, variables: { threadId } });
    const thread = response?.['data']?.[field]?.['thread'];
    if (typeof thread !== 'object' || thread === null) {
      fail('GitHub returned an invalid thread mutation response');
    }
    if (thread.id !== threadId || thread.isResolved !== resolved) {
      fail(`GitHub did not set review thread ${threadId} resolved=${resolved}`);
    }
  } catch (error: unknown) {
    let verifiedAfterError = false;
    try {
      if (getThreadState(threadId, commentId, scope) === resolved) {
        verifiedAfterError = true;
      }
    } catch {
      // ignore
    }
    if (verifiedAfterError) {
      return false;
    }
    if (error instanceof LedgerError) {
      throw error;
    }
    throw new LedgerError(
      'GitHub returned an invalid thread mutation response',
      { cause: error },
    );
  }

  let verified: boolean;
  try {
    verified = getThreadState(threadId, commentId, scope);
  } catch {
    verified = getThreadState(threadId, commentId, scope);
  }
  if (verified !== resolved) {
    fail(`could not verify review thread ${threadId} resolved=${resolved}`);
  }
  return false;
}

/**
 * GitLab discussions are addressed through their merge request, so a thread
 * read without its scope fails closed.
 */
function gitlabThreadState(
  threadId: string,
  commentId: number | undefined,
  scope: { repo: string; pr: number } | undefined,
): boolean {
  if (!scope) {
    fail(`cannot verify GitLab discussion ${threadId} without --repo and --pr`);
  }
  const thread = gitlabOperations.readThread(scope.repo, scope.pr, threadId);
  if (
    commentId !== undefined &&
    thread.comments.nodes[0]?.databaseId !== commentId
  ) {
    fail('--comment-id is not the root comment of --thread-id');
  }
  return thread.isResolved;
}

/** Validate a paginated review-thread response and flatten it to threads. */
export function parseReviewThreadPages(
  pages: unknown,
  options?: { requireFullComments?: boolean },
): GitHubReviewThreadNode[] {
  const requireFullComments = options?.requireFullComments ?? true;
  if (!Array.isArray(pages)) {
    fail('GitHub review-thread response has an unexpected shape');
  }
  if (pages.length === 0) {
    fail('GitHub review-thread response is empty');
  }

  const threads: GitHubReviewThreadNode[] = [];
  for (let pageIndex = 0; pageIndex < pages.length; pageIndex++) {
    const page = pages[pageIndex] as {
      errors?: unknown;
      data?: {
        repository?: {
          pullRequest?: {
            reviewThreads?: {
              nodes?: unknown;
              pageInfo?: { hasNextPage?: unknown; endCursor?: unknown };
            };
          };
        };
      };
    };
    if (typeof page !== 'object' || page === null || page.errors) {
      fail('GitHub review-thread response is incomplete');
    }
    const connection = page.data?.repository?.pullRequest?.reviewThreads;
    if (
      !connection ||
      !Array.isArray(connection.nodes) ||
      typeof connection.pageInfo !== 'object' ||
      connection.pageInfo === null
    ) {
      fail('GitHub review-thread nodes have an unexpected shape');
    }
    const expectedMore = pageIndex < pages.length - 1;
    if (connection.pageInfo.hasNextPage !== expectedMore) {
      fail('GitHub review-thread pagination is incomplete');
    }
    if (expectedMore && typeof connection.pageInfo.endCursor !== 'string') {
      fail('GitHub review-thread pagination omitted its cursor');
    }
    for (const thread of connection.nodes as Array<{
      comments?: { nodes?: unknown; pageInfo?: { hasNextPage?: unknown } };
    }>) {
      if (typeof thread !== 'object' || thread === null) {
        fail('GitHub review thread has an unexpected shape');
      }
      const comments = thread.comments;
      if (
        !comments ||
        !Array.isArray(comments.nodes) ||
        typeof comments.pageInfo !== 'object' ||
        comments.pageInfo === null ||
        typeof comments.pageInfo.hasNextPage !== 'boolean' ||
        (requireFullComments && comments.pageInfo.hasNextPage !== false)
      ) {
        fail('GitHub review-thread comments are incomplete');
      }
      threads.push(thread as unknown as GitHubReviewThreadNode);
    }
  }

  return threads;
}

/** Load a review-thread snapshot from disk, requiring a sealed SHA-256 digest. */
export function loadReviewThreads(
  pathValue: string,
  expectedDigest?: string | undefined,
): GitHubReviewThreadNode[] {
  assertRegularFile(
    pathValue,
    'review-thread snapshot must be a regular non-symlink file',
  );

  const digest = expectedDigest ?? process.env[EXPECTED_THREADS_SHA256_ENV];
  if (digest === undefined || !SHA_64_RE.test(digest)) {
    fail('review-thread snapshot requires a sealed SHA-256 digest');
  }

  const raw = readFileSync(pathValue);
  if (sha256Bytes(raw) !== digest) {
    fail('review-thread snapshot changed after it was sealed');
  }

  const pages = parseJsonOrFail(
    raw.toString('utf8'),
    'review-thread snapshot must contain valid UTF-8 JSON',
  );

  return parseReviewThreadPages(pages);
}

/** Assert every thread belongs to the requested repository and pull request. */
export function assertThreadScope(
  threads: GitHubReviewThreadNode[],
  repo: string,
  pr: number,
): void {
  for (const thread of threads) {
    const repository = thread.repository;
    const pullRequest = thread.pullRequest;
    if (
      typeof repository !== 'object' ||
      repository === null ||
      repository.nameWithOwner !== repo ||
      typeof pullRequest !== 'object' ||
      pullRequest === null ||
      pullRequest.number !== pr
    ) {
      fail('GitHub returned a review thread outside the requested PR');
    }
  }
}

/** Resolve review threads live or from snapshot, asserting PR scope. */
export function reviewThreads(
  repo: string,
  pr: number,
  threadsFile?: string | undefined,
  expectedDigest?: string | undefined,
): GitHubReviewThreadNode[] {
  const threads =
    threadsFile === undefined
      ? fetchReviewThreads(repo, pr)
      : loadReviewThreads(threadsFile, expectedDigest);
  assertThreadScope(threads, repo, pr);
  return threads;
}

/** Fetch every review thread on a PR, with its PR scope attached. */
export function fetchReviewThreads(
  repo: string,
  pr: number,
): GitHubReviewThreadNode[] {
  return parseReviewThreadPages(fetchReviewThreadPages(repo, pr));
}

/**
 * Fetch the raw paginated review-thread response, the exact shape a sealed
 * `--threads-file` snapshot holds. Validated before it is returned.
 */
export function fetchReviewThreadPages(repo: string, pr: number): unknown[] {
  if (onGitLab()) {
    const pages = gitlabOperations.reviewThreadPages(repo, pr);
    parseReviewThreadPages(pages);
    return pages;
  }
  const parts = repo.split('/');
  if (parts.length !== 2 || !parts[0] || !parts[1]) {
    fail('--repo must be OWNER/REPO');
  }
  const [owner, name] = parts;
  const query = `
query($owner:String!, $name:String!, $number:Int!, $endCursor:String) {
  repository(owner:$owner, name:$name) {
    pullRequest(number:$number) {
      reviewThreads(first:100, after:$endCursor) {
        nodes {
          id
          isResolved
          repository { nameWithOwner }
          pullRequest { number }
          comments(first:100) {
            nodes { databaseId body createdAt author { login } }
            pageInfo { hasNextPage }
          }
        }
        pageInfo { hasNextPage endCursor }
      }
    }
  }
}
`.trim();

  const pages = jsonOutput<unknown[]>([
    'api',
    'graphql',
    '--paginate',
    '--slurp',
    '-f',
    `query=${query}`,
    '-f',
    `owner=${owner}`,
    '-f',
    `name=${name}`,
    '-F',
    `number=${pr}`,
  ]);

  parseReviewThreadPages(pages);
  return pages;
}

/** Find the review thread whose first comment is `rootCommentId`. */
export function findRootThread(
  repo: string,
  pr: number,
  rootCommentId: number,
): GitHubReviewThreadNode | null {
  if (onGitLab()) {
    const matching = fetchReviewThreads(repo, pr).filter(
      (thread) => thread.comments.nodes[0]?.databaseId === rootCommentId,
    );
    if (matching.length > 1) {
      fail('could not identify exactly one root review thread');
    }
    return matching[0] ?? null;
  }
  const parts = repo.split('/');
  if (parts.length !== 2 || !parts[0] || !parts[1]) {
    fail('--repo must be OWNER/REPO');
  }
  const [owner, name] = parts;
  const query = `
query($owner:String!, $name:String!, $number:Int!, $endCursor:String) {
  repository(owner:$owner, name:$name) {
    pullRequest(number:$number) {
      reviewThreads(first:100, after:$endCursor) {
        nodes {
          id
          isResolved
          repository { nameWithOwner }
          pullRequest { number }
          comments(first:1) {
            nodes { databaseId body author { login } }
            pageInfo { hasNextPage }
          }
        }
        pageInfo { hasNextPage endCursor }
      }
    }
  }
}
`.trim();

  const pages = jsonOutput<unknown[]>([
    'api',
    'graphql',
    '--paginate',
    '--slurp',
    '-f',
    `query=${query}`,
    '-f',
    `owner=${owner}`,
    '-f',
    `name=${name}`,
    '-F',
    `number=${pr}`,
  ]);

  const threads = parseReviewThreadPages(pages, { requireFullComments: false });
  assertThreadScope(threads, repo, pr);

  const matching = threads.filter(
    (thread) => thread.comments.nodes[0]?.databaseId === rootCommentId,
  );
  if (matching.length > 1) {
    fail('could not identify exactly one root review thread');
  }
  return matching[0] ?? null;
}

/**
 * Load the set of comment ids a pass may treat as pre-existing history.
 */
export function loadHistoricalCommentIds(pathValue?: string): Set<number> {
  const finalPath = pathValue || process.env[HISTORICAL_COMMENT_IDS_ENV];
  if (!finalPath) {
    return new Set();
  }
  assertRegularFile(
    finalPath,
    'historical comment IDs must be a regular non-symlink file',
  );

  const values = parseJsonOrFail(
    readFileSync(finalPath, 'utf8'),
    'historical comment IDs must contain valid UTF-8 JSON',
  );

  if (
    !Array.isArray(values) ||
    values.some(
      (v) => typeof v !== 'number' || !Number.isInteger(v) || v < 1,
    ) ||
    new Set(values).size !== values.length
  ) {
    fail('historical comment IDs must be unique positive integers');
  }

  return new Set(values as number[]);
}

/**
 * Assert every historical v3 record is settled, owned, and in-bounds.
 */
export function verifyPseudoV3History(
  threads: GitHubReviewThreadNode[],
  historicalCommentIds?: Set<number>,
): void {
  const actor = currentActor();
  for (const thread of threads) {
    const comments = thread.comments;
    if (
      !comments ||
      !Array.isArray(comments.nodes) ||
      !comments.pageInfo ||
      comments.pageInfo.hasNextPage !== false
    ) {
      fail('GitHub review thread comments are incomplete');
    }
    const nodes = comments.nodes;
    for (let index = 0; index < nodes.length; index++) {
      const row = nodes[index]!;
      const body = String(row.body ?? '');
      const author = row.author;
      if (!author || typeof author.login !== 'string') {
        if (body.includes('<!-- local-review')) {
          fail('could not establish local-review comment ownership');
        }
        continue;
      }
      if (author.login !== actor) {
        continue;
      }
      if (!body.includes('<!-- local-review:v3')) {
        continue;
      }
      const pseudo = matchPseudoV3(body);
      if (pseudo === null) {
        matchProtocol(body, FINDING_V3_RE, '<!-- local-review:v3');
        continue;
      }
      if (
        historicalCommentIds !== undefined &&
        (typeof row.databaseId !== 'number' ||
          !historicalCommentIds.has(row.databaseId))
      ) {
        fail(
          'historical local-review:v3 finding was not captured before the current pass',
        );
      }
      const laterSameActor = nodes.slice(index + 1).some((reply) => {
        const replyAuthor = reply.author;
        const replyBody = String(reply.body ?? '').trim();
        return (
          replyAuthor &&
          replyAuthor.login === actor &&
          Boolean(replyBody) &&
          !replyBody.includes('<!-- local-review')
        );
      });
      if (
        index !== 0 ||
        typeof thread.id !== 'string' ||
        thread.isResolved !== true ||
        !laterSameActor
      ) {
        fail(
          'historical local-review:v3 finding is not settled actor-owned history',
        );
      }
    }
  }
}

/**
 * Load and forward-verify the head sequence a transition may span.
 */
export function loadAllowedHeads(
  path: string,
  before: string,
  afterSha: string,
  repo: string,
): Record<string, number> {
  assertRegularFile(
    path,
    'allowed transition heads must be a regular non-symlink file',
  );

  const values = parseJsonOrFail(
    readFileSync(path, 'utf8'),
    'allowed transition heads must contain valid UTF-8 JSON',
  );

  if (
    !Array.isArray(values) ||
    values.length === 0 ||
    values.some((v) => typeof v !== 'string' || !SHA_RE.test(v)) ||
    new Set(values).size !== values.length ||
    values[0] !== before ||
    values[values.length - 1] !== afterSha
  ) {
    fail(
      'allowed transition heads do not match the observed review transition',
    );
  }

  const headList = values as string[];
  for (let i = 0; i < headList.length - 1; i++) {
    const cur = headList[i]!;
    const nxt = headList[i + 1]!;
    if (!compareIsForward(repo, cur, nxt)) {
      fail('allowed transition heads are not forward-only');
    }
  }

  const allowed: Record<string, number> = {};
  headList.forEach((val, idx) => {
    allowed[val] = idx;
  });
  return allowed;
}

/**
 * Report whether any row carries a historical pseudo-v3 marker.
 */
export function rowsHaveHistoricalMarkers(
  rows: Array<{ body?: unknown }>,
): boolean {
  return rows.some((row) => {
    const body = String(row.body ?? '');
    if (body.includes(FINDING_V1) || body.includes(DISPOSITION_V1)) {
      return true;
    }
    if (body.includes(FINDING_V3_OPENER) && !FINDING_V3_RE.test(body)) {
      return true;
    }
    return PSEUDO_V3_RE.test(body);
  });
}
