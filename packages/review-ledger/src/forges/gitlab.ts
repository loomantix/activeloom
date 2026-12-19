/**
 * GitLab adapter for the operations `/critique` Lean performs (ADR 0022).
 *
 * Transport is `glab api` against the configured host. Merge request
 * discussions are read through GraphQL, because only GraphQL exposes
 * `lastEditedBy`, the one signal that separates an edited note from a
 * resolved one (ADR 0022 spike result 1). Rows are returned in the shapes the
 * ledger already verifies:
 *
 * - a general note is a PR conversation comment;
 * - a diff discussion is a review thread, its notes inline comments;
 * - `system` and `internal` notes are never returned;
 * - `lastEditedAt` is null exactly when `lastEditedBy` is null.
 *
 * A note authored by the authenticated user that carries a ledger marker and
 * has been edited fails the read: its marker can no longer be trusted, and
 * skipping it would silently drop ledger evidence.
 */
import { execFileSync } from 'node:child_process';
import {
  SHA_RE,
  SUBPROCESS_MAX_BUFFER,
  TELEMETRY_MARKER_PREFIX,
} from '../constants.js';
import { fail } from '../errors.js';
import { parseJsonOrFail } from '../io.js';
import type {
  GitHubReviewCommentNode,
  GitHubReviewThreadNode,
} from '../types.js';
import { forgeSettings } from './config.js';
import type {
  ChangeView,
  ForgeOperations,
  HeadPipeline,
  InlineCommentRequest,
  NoteRow,
} from './types.js';

/** Seam through which every `glab` invocation flows. */
export interface GlabRunner {
  run(args: string[], input?: string): string;
}

/** Default runner: shells out to `glab`. */
export class DefaultGlabRunner implements GlabRunner {
  run(args: string[], input?: string): string {
    try {
      return execFileSync('glab', args, {
        input,
        encoding: 'utf8',
        stdio: ['pipe', 'pipe', 'pipe'],
        maxBuffer: SUBPROCESS_MAX_BUFFER,
      });
    } catch (error: unknown) {
      const execError = error as { stderr?: string; code?: string };
      const detail =
        execError.code === 'ENOBUFS'
          ? `output exceeded the ${SUBPROCESS_MAX_BUFFER}-byte subprocess buffer`
          : execError.stderr?.trim() || 'no diagnostic returned';
      fail(`GitLab operation failed: ${detail}`);
    }
  }
}

let runner: GlabRunner = new DefaultGlabRunner();

/** Replace the `glab` runner. Test seam. */
export function setGlabRunner(next: GlabRunner | null): void {
  runner = next ?? new DefaultGlabRunner();
}

const PAGE_SIZE = 100;
const MAX_PAGES = 1000;
const NOTE_GID = /^gid:\/\/gitlab\/[A-Za-z]*Note\/([1-9][0-9]*)$/;
const DISCUSSION_GID = /^gid:\/\/gitlab\/Discussion\/([0-9a-f]{40})$/;
const LEDGER_MARKER = /<!-- [a-z][a-z0-9-]*:v[0-9]+[\s-]/;

type Json = Record<string, unknown>;

function object(value: unknown, what: string): Json {
  if (value === null || typeof value !== 'object' || Array.isArray(value)) {
    fail(`GitLab returned a malformed ${what}`);
  }
  return value as Json;
}

function projectPath(repo: string): string {
  const segments = repo.split('/');
  if (
    segments.length < 2 ||
    segments.some((s) => !/^[A-Za-z0-9_.][A-Za-z0-9_.-]*$/.test(s))
  ) {
    fail('--repo must be a GitLab project path (group[/subgroup]/project)');
  }
  return repo;
}

function projectEndpoint(repo: string): string {
  return `projects/${encodeURIComponent(projectPath(repo))}`;
}

function mrEndpoint(repo: string, iid: number): string {
  if (!Number.isSafeInteger(iid) || iid < 1)
    fail('--pr must be a positive merge request IID');
  return `${projectEndpoint(repo)}/merge_requests/${iid}`;
}

/** A line GitLab may run as a quick action, such as `/approve` or `/merge`. */
const QUICK_ACTION_LINE = /^[ \t]*\/[A-Za-z]/m;

/**
 * GitLab executes quick actions in a posted note with the poster's rights, and
 * model-written ledger prose can quote author-controlled text. Refuse the body
 * before transport rather than let a quoted line approve or merge the MR.
 */
function noteBody(body: string): string {
  if (QUICK_ACTION_LINE.test(body)) {
    fail(
      'GitLab would run a line of this note that starts with "/" as a quick action; reword the content so no line starts with "/"',
    );
  }
  return body;
}

function api(method: string, endpoint: string, payload?: unknown): unknown {
  const args = [
    'api',
    '--hostname',
    forgeSettings().host,
    '-X',
    method,
    endpoint,
  ];
  let input: string | undefined;
  if (payload !== undefined) {
    args.push('-H', 'Content-Type: application/json', '--input', '-');
    input = JSON.stringify(payload);
  }
  const raw = runner.run(args, input);
  if (method === 'DELETE' && raw.trim() === '') return null;
  return parseJsonOrFail(raw, 'GitLab returned invalid JSON');
}

/** Read every page of a REST list endpoint. */
function list(endpoint: string): Json[] {
  const rows: Json[] = [];
  const join = endpoint.includes('?') ? '&' : '?';
  for (let page = 1; page <= MAX_PAGES; page++) {
    const value = api(
      'GET',
      `${endpoint}${join}per_page=${PAGE_SIZE}&page=${page}`,
    );
    if (!Array.isArray(value)) fail('GitLab returned a malformed list page');
    for (const item of value) rows.push(object(item, 'list item'));
    if (value.length < PAGE_SIZE) return rows;
  }
  fail('GitLab list pagination did not terminate');
}

function graphql(query: string, variables: Json): Json {
  const envelope = object(
    api('POST', 'graphql', { query, variables }),
    'GraphQL response',
  );
  if (envelope['errors'] !== undefined) fail('GitLab GraphQL query failed');
  return object(envelope['data'], 'GraphQL data');
}

function username(value: unknown, what: string): string {
  const name = object(value, what)['username'];
  if (typeof name !== 'string' || !name)
    fail(`GitLab returned a malformed ${what}`);
  return name;
}

function positiveId(value: unknown, what: string): number {
  if (!Number.isSafeInteger(value) || Number(value) < 1) {
    fail(`GitLab returned a malformed ${what}`);
  }
  return Number(value);
}

/** A note as read from a discussion, after integrity filtering. */
interface DiscussionNote {
  id: number;
  body: string;
  author: string;
  createdAt: string;
  updatedAt: string;
  lastEditedAt: string | null;
  position: Json | null;
}

interface Discussion {
  id: string;
  resolvable: boolean;
  resolved: boolean;
  notes: DiscussionNote[];
}

const DISCUSSIONS_QUERY = `
query($fullPath: ID!, $iid: String!, $after: String) {
  project(fullPath: $fullPath) {
    fullPath
    mergeRequest(iid: $iid) {
      iid
      discussions(first: ${PAGE_SIZE}, after: $after) {
        pageInfo { hasNextPage endCursor }
        nodes {
          id
          resolvable
          resolved
          notes(first: ${PAGE_SIZE}) {
            pageInfo { hasNextPage }
            nodes {
              id
              body
              system
              internal
              createdAt
              updatedAt
              lastEditedAt
              author { username }
              lastEditedBy { username }
              position {
                positionType
                filePath
                newPath
                oldPath
                newLine
                oldLine
                diffRefs { baseSha startSha headSha }
              }
            }
          }
        }
      }
    }
  }
}`.trim();

function readNote(value: unknown, actor: string): DiscussionNote | null {
  const note = object(value, 'note');
  if (
    typeof note['system'] !== 'boolean' ||
    typeof note['internal'] !== 'boolean'
  ) {
    fail('GitLab note is missing its system or internal flag');
  }
  if (note['system'] || note['internal']) return null;
  const gid = typeof note['id'] === 'string' ? NOTE_GID.exec(note['id']) : null;
  if (!gid) fail('GitLab returned a malformed note identity');
  const id = positiveId(Number(gid[1]), 'note identity');
  if (!Object.hasOwn(note, 'lastEditedBy')) {
    fail(`GitLab note ${id} has no edit metadata`);
  }
  const editedBy = note['lastEditedBy'];
  const editor = editedBy !== null ? username(editedBy, 'note editor') : null;
  const body = note['body'];
  const createdAt = note['createdAt'];
  const updatedAt = note['updatedAt'];
  if (
    typeof body !== 'string' ||
    typeof createdAt !== 'string' ||
    typeof updatedAt !== 'string'
  ) {
    fail(`GitLab note ${id} has an unexpected shape`);
  }
  const author = username(note['author'], 'note author');
  const edited = editor !== null;
  const telemetryOnly =
    note['position'] === null &&
    editor === actor &&
    body.startsWith(TELEMETRY_MARKER_PREFIX) &&
    !LEDGER_MARKER.test(body.slice(TELEMETRY_MARKER_PREFIX.length));
  if (
    edited &&
    author === actor &&
    LEDGER_MARKER.test(body) &&
    !telemetryOnly
  ) {
    fail(
      `GitLab note ${id} carries a ledger marker and was edited after posting; its record cannot be trusted`,
    );
  }
  const lastEditedAt = note['lastEditedAt'];
  return {
    id,
    body,
    author,
    createdAt,
    updatedAt,
    lastEditedAt: edited
      ? typeof lastEditedAt === 'string'
        ? lastEditedAt
        : updatedAt
      : null,
    position:
      note['position'] === null || note['position'] === undefined
        ? null
        : object(note['position'], 'note position'),
  };
}

function readDiscussions(repo: string, iid: number): Discussion[] {
  const actor = gitlabOperations.authenticatedUser();
  const discussions: Discussion[] = [];
  const seen = new Set<string>();
  let after: string | null = null;
  for (let page = 0; page < MAX_PAGES; page++) {
    const data = graphql(DISCUSSIONS_QUERY, {
      fullPath: projectPath(repo),
      iid: String(iid),
      after,
    });
    const project = object(data['project'], 'project');
    if (project['fullPath'] !== repo)
      fail('GitLab returned a different project');
    const mr = object(project['mergeRequest'], 'merge request');
    if (mr['iid'] !== String(iid))
      fail('GitLab returned a different merge request');
    const connection = object(mr['discussions'], 'discussion list');
    const pageInfo = object(connection['pageInfo'], 'discussion pagination');
    const nodes = connection['nodes'];
    if (!Array.isArray(nodes)) fail('GitLab returned malformed discussions');
    for (const node of nodes) {
      const discussion = object(node, 'discussion');
      const gid =
        typeof discussion['id'] === 'string'
          ? DISCUSSION_GID.exec(discussion['id'])
          : null;
      if (!gid || seen.has(gid[1]!))
        fail('GitLab returned a malformed discussion identity');
      seen.add(gid[1]!);
      if (
        typeof discussion['resolvable'] !== 'boolean' ||
        typeof discussion['resolved'] !== 'boolean'
      ) {
        fail('GitLab discussion has invalid resolution state');
      }
      const notes = object(discussion['notes'], 'discussion notes');
      const notePage = object(notes['pageInfo'], 'note pagination');
      if (notePage['hasNextPage'] !== false || !Array.isArray(notes['nodes'])) {
        fail(`GitLab discussion ${gid[1]} notes are incomplete`);
      }
      discussions.push({
        id: gid[1]!,
        resolvable: discussion['resolvable'],
        resolved: discussion['resolved'],
        notes: notes['nodes']
          .map((item: unknown) => readNote(item, actor))
          .filter((note): note is DiscussionNote => note !== null),
      });
    }
    if (pageInfo['hasNextPage'] === false) return discussions;
    const cursor = pageInfo['endCursor'];
    if (
      pageInfo['hasNextPage'] !== true ||
      typeof cursor !== 'string' ||
      !cursor ||
      cursor === after
    ) {
      fail('GitLab discussion pagination is incomplete');
    }
    after = cursor;
  }
  fail('GitLab discussion pagination did not terminate');
}

function isDiffDiscussion(discussion: Discussion): boolean {
  return discussion.notes[0]?.position != null;
}

function noteRow(note: DiscussionNote): NoteRow {
  return {
    id: note.id,
    body: note.body,
    user: { login: note.author },
    created_at: note.createdAt,
    updated_at: note.updatedAt,
    lastEditedAt: note.lastEditedAt,
  };
}

function inlineRow(
  note: DiscussionNote,
  root: DiscussionNote,
): GitHubReviewCommentNode {
  const position = root.position ?? {};
  const refs =
    position['diffRefs'] && typeof position['diffRefs'] === 'object'
      ? (position['diffRefs'] as Json)
      : {};
  const newLine = position['newLine'];
  const oldLine = position['oldLine'];
  const row: GitHubReviewCommentNode = {
    id: note.id,
    body: note.body,
    user: { login: note.author },
    path: String(position['newPath'] ?? position['filePath'] ?? ''),
    side: typeof newLine === 'number' ? 'RIGHT' : 'LEFT',
    commit_id:
      typeof refs['headSha'] === 'string' ? refs['headSha'] : undefined,
    created_at: note.createdAt,
    updated_at: note.updatedAt,
    lastEditedAt: note.lastEditedAt,
    subject_type: position['positionType'] === 'file' ? 'file' : 'line',
  };
  const line = typeof newLine === 'number' ? newLine : oldLine;
  if (typeof line === 'number') row.line = line;
  if (note !== root) row['in_reply_to_id'] = root.id;
  return row;
}

function threadNode(
  repo: string,
  iid: number,
  discussion: Discussion,
): GitHubReviewThreadNode {
  return {
    id: discussion.id,
    isResolved: discussion.resolved,
    repository: { nameWithOwner: repo },
    pullRequest: { number: iid },
    comments: {
      nodes: discussion.notes.map((note) => ({
        databaseId: note.id,
        body: note.body,
        createdAt: note.createdAt,
        author: { login: note.author },
      })),
      pageInfo: { hasNextPage: false, endCursor: null },
    },
  };
}

function restNoteRow(value: unknown, what: string): NoteRow {
  const note = object(value, what);
  if (
    note['system'] === true ||
    note['internal'] === true ||
    note['confidential'] === true
  ) {
    fail(`GitLab ${what} is not a user note`);
  }
  if (typeof note['body'] !== 'string')
    fail(`GitLab returned a malformed ${what}`);
  return {
    id: positiveId(note['id'], what),
    body: note['body'],
    user: { login: username(note['author'], `${what} author`) },
    created_at: note['created_at'],
    updated_at: note['updated_at'],
  };
}

interface DiffFile {
  oldPath: string;
  newPath: string;
  diff: string | null;
}

function changeDiffs(repo: string, iid: number): DiffFile[] {
  return list(`${mrEndpoint(repo, iid)}/diffs`).map((row) => {
    const oldPath = row['old_path'];
    const newPath = row['new_path'];
    if (typeof oldPath !== 'string' || typeof newPath !== 'string') {
      fail('GitLab merge request diff has an unexpected shape');
    }
    const diff = row['diff'];
    return {
      oldPath,
      newPath,
      diff: typeof diff === 'string' && diff !== '' ? diff : null,
    };
  });
}

/**
 * Map a line on one side of a file's diff to the GitLab position fields.
 * GitLab needs both line numbers for an unchanged context line.
 */
export function positionLines(
  diff: string,
  line: number,
  side: 'LEFT' | 'RIGHT',
): { new_line?: number; old_line?: number } {
  let oldLine = 0;
  let newLine = 0;
  let inHunk = false;
  for (const text of diff.split('\n')) {
    const hunk = /^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/.exec(text);
    if (hunk) {
      oldLine = Number(hunk[1]);
      newLine = Number(hunk[2]);
      inHunk = true;
      continue;
    }
    if (!inHunk || text.startsWith('\\')) continue;
    const kind = text[0];
    if (kind === '+') {
      if (side === 'RIGHT' && newLine === line) return { new_line: line };
      newLine++;
    } else if (kind === '-') {
      if (side === 'LEFT' && oldLine === line) return { old_line: line };
      oldLine++;
    } else if (kind === ' ' || text === '') {
      if ((side === 'RIGHT' ? newLine : oldLine) === line) {
        return { new_line: newLine, old_line: oldLine };
      }
      oldLine++;
      newLine++;
    }
  }
  fail(`line ${line} (${side}) is outside the merge request diff`);
}

function viewMr(repo: string, iid: number): Json {
  const mr = object(api('GET', mrEndpoint(repo, iid)), 'merge request');
  if (mr['iid'] !== iid) fail('GitLab returned a different merge request');
  return mr;
}

function diffRefs(mr: Json): { base: string; start: string; head: string } {
  const refs = object(mr['diff_refs'], 'merge request diff refs');
  const base = refs['base_sha'];
  const start = refs['start_sha'];
  const head = refs['head_sha'];
  if (
    typeof base !== 'string' ||
    typeof start !== 'string' ||
    typeof head !== 'string' ||
    !SHA_RE.test(base) ||
    !SHA_RE.test(start) ||
    !SHA_RE.test(head)
  ) {
    fail('GitLab merge request diff refs are incomplete');
  }
  return { base, start, head };
}

function pipelineStatus(raw: string): HeadPipeline['status'] {
  switch (raw) {
    case 'success':
      return 'success';
    case 'failed':
      return 'failed';
    case 'canceled':
    case 'canceling':
      return 'canceled';
    case 'skipped':
      return 'skipped';
    default:
      return 'pending';
  }
}

function findDiscussion(
  repo: string,
  iid: number,
  threadId: string,
): Discussion {
  if (!SHA_RE.test(threadId))
    fail(`GitLab discussion id ${threadId} is malformed`);
  const matches = readDiscussions(repo, iid).filter((d) => d.id === threadId);
  if (matches.length !== 1) {
    fail(`review thread ${threadId} does not belong to ${repo}!${iid}`);
  }
  return matches[0]!;
}

/** GitLab implementation of the forge operations. */
export const gitlabOperations: ForgeOperations = {
  kind: 'gitlab',

  authenticatedUser(): string {
    return username(api('GET', 'user'), 'authenticated user');
  },

  viewChange(repo: string, iid: number): ChangeView {
    const mr = viewMr(repo, iid);
    const head = mr['sha'];
    if (typeof head !== 'string' || !SHA_RE.test(head)) {
      fail('GitLab merge request has no head commit');
    }
    return { headSha: head, baseSha: diffRefs(mr).start };
  },

  listChangeFiles(repo: string, iid: number): Record<string, string | null> {
    const files = Object.create(null) as Record<string, string | null>;
    for (const file of changeDiffs(repo, iid)) files[file.newPath] = file.diff;
    return files;
  },

  listNotes(repo: string, iid: number): NoteRow[] {
    return readDiscussions(repo, iid)
      .filter((discussion) => !isDiffDiscussion(discussion))
      .flatMap((discussion) => discussion.notes.map(noteRow))
      .sort((a, b) => Number(a['id']) - Number(b['id']));
  },

  getNote(repo: string, iid: number, noteId: number): NoteRow {
    return restNoteRow(
      api(
        'GET',
        `${mrEndpoint(repo, iid)}/notes/${positiveId(noteId, 'note id')}`,
      ),
      'note',
    );
  },

  postNote(repo: string, iid: number, body: string): NoteRow {
    return restNoteRow(
      api('POST', `${mrEndpoint(repo, iid)}/notes`, { body: noteBody(body) }),
      'note',
    );
  },

  deleteNote(repo: string, iid: number, noteId: number): void {
    api(
      'DELETE',
      `${mrEndpoint(repo, iid)}/notes/${positiveId(noteId, 'note id')}`,
    );
  },

  listInlineComments(repo: string, iid: number): GitHubReviewCommentNode[] {
    return readDiscussions(repo, iid)
      .filter(isDiffDiscussion)
      .flatMap((discussion) =>
        discussion.notes.map((note) => inlineRow(note, discussion.notes[0]!)),
      )
      .sort((a, b) => Number(a.id) - Number(b.id));
  },

  getInlineComment(
    repo: string,
    iid: number,
    commentId: number,
  ): GitHubReviewCommentNode {
    return gitlabOperations.getNote(
      repo,
      iid,
      commentId,
    ) as GitHubReviewCommentNode;
  },

  postInlineComment(
    repo: string,
    iid: number,
    request: InlineCommentRequest,
  ): GitHubReviewCommentNode {
    const body = noteBody(request.body);
    const refs = diffRefs(viewMr(repo, iid));
    if (refs.head !== request.commitId) {
      fail(
        `merge request diff is at ${refs.head}, not ${request.commitId}; wait for GitLab to refresh the diff and retry`,
      );
    }
    if (!request.path) fail('an inline finding needs a file path');
    const file = changeDiffs(repo, iid).find(
      (entry) => entry.newPath === request.path,
    );
    if (!file) fail(`${request.path} is not changed in the merge request`);
    const position: Json = {
      base_sha: refs.base,
      start_sha: refs.start,
      head_sha: refs.head,
      old_path: file.oldPath,
      new_path: file.newPath,
    };
    if (request.fileLevel) {
      position['position_type'] = 'file';
    } else {
      if (file.diff === null || request.line === undefined) {
        fail(`${request.path} has no diff line to anchor on`);
      }
      position['position_type'] = 'text';
      Object.assign(
        position,
        positionLines(
          file.diff,
          request.line,
          request.side === 'LEFT' ? 'LEFT' : 'RIGHT',
        ),
      );
    }
    const discussion = object(
      api('POST', `${mrEndpoint(repo, iid)}/discussions`, { body, position }),
      'discussion',
    );
    const notes = discussion['notes'];
    if (!Array.isArray(notes) || notes.length === 0) {
      fail('GitLab accepted the discussion but returned no note');
    }
    const first = object(notes[0], 'note');
    if (first['type'] !== 'DiffNote' || first['position'] == null) {
      fail(
        'GitLab stored the inline finding as a note without a diff position',
      );
    }
    return restNoteRow(first, 'note') as GitHubReviewCommentNode;
  },

  replyToInlineComment(
    repo: string,
    iid: number,
    commentId: number,
    body: string,
  ): GitHubReviewCommentNode {
    noteBody(body);
    const owning = readDiscussions(repo, iid).filter(
      (discussion) =>
        isDiffDiscussion(discussion) &&
        discussion.notes.some((note) => note.id === commentId),
    );
    if (owning.length !== 1) {
      fail(
        `review comment ${commentId} is not in a diff discussion on ${repo}!${iid}`,
      );
    }
    const row = restNoteRow(
      api(
        'POST',
        `${mrEndpoint(repo, iid)}/discussions/${owning[0]!.id}/notes`,
        { body },
      ),
      'note',
    );
    return {
      ...row,
      in_reply_to_id: owning[0]!.notes[0]!.id,
    } as GitHubReviewCommentNode;
  },

  deleteInlineComment(repo: string, iid: number, commentId: number): void {
    gitlabOperations.deleteNote(repo, iid, commentId);
  },

  reviewThreadPages(repo: string, iid: number): unknown[] {
    const nodes = readDiscussions(repo, iid)
      .filter(
        (discussion) => isDiffDiscussion(discussion) && discussion.resolvable,
      )
      .map((discussion) => threadNode(repo, iid, discussion));
    return [
      {
        data: {
          repository: {
            pullRequest: {
              reviewThreads: {
                nodes,
                pageInfo: { hasNextPage: false, endCursor: null },
              },
            },
          },
        },
      },
    ];
  },

  setThreadResolved(
    repo: string,
    iid: number,
    threadId: string,
    resolved: boolean,
  ): void {
    if (!SHA_RE.test(threadId))
      fail(`GitLab discussion id ${threadId} is malformed`);
    const discussion = object(
      api(
        'PUT',
        `${mrEndpoint(repo, iid)}/discussions/${threadId}?resolved=${resolved}`,
      ),
      'discussion',
    );
    if (discussion['id'] !== threadId) {
      fail(`GitLab did not set review thread ${threadId} resolved=${resolved}`);
    }
  },

  readThread(
    repo: string,
    iid: number,
    threadId: string,
  ): GitHubReviewThreadNode {
    const discussion = findDiscussion(repo, iid, threadId);
    if (!isDiffDiscussion(discussion) || !discussion.resolvable) {
      fail(`GitLab discussion ${threadId} is not a resolvable diff discussion`);
    }
    return threadNode(repo, iid, discussion);
  },

  headPipeline(repo: string, iid: number): HeadPipeline {
    const mr = viewMr(repo, iid);
    const pipeline = mr['head_pipeline'];
    if (pipeline === null || pipeline === undefined) {
      return { sha: null, status: 'none', rawStatus: null, jobs: [] };
    }
    const head = object(pipeline, 'head pipeline');
    const sha = head['sha'];
    const status = head['status'];
    if (
      typeof sha !== 'string' ||
      !SHA_RE.test(sha) ||
      typeof status !== 'string'
    ) {
      fail('GitLab head pipeline has an unexpected shape');
    }
    const id = positiveId(head['id'], 'pipeline id');
    const jobs = list(`${projectEndpoint(repo)}/pipelines/${id}/jobs`).map(
      (job) => {
        if (
          typeof job['name'] !== 'string' ||
          typeof job['status'] !== 'string'
        ) {
          fail('GitLab pipeline job has an unexpected shape');
        }
        return { name: job['name'], status: job['status'] };
      },
    );
    return { sha, status: pipelineStatus(status), rawStatus: status, jobs };
  },
};
