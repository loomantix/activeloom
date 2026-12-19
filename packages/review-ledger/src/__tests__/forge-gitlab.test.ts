import { mkdirSync, readFileSync, mkdtempSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { runCli } from '../cli.js';
import {
  DefaultGitHubRunner,
  fetchReviewThreads,
  getAllIssueComments,
  getAllReviewComments,
  getIssueComments,
  getPrFiles,
  getThreadState,
  headPipeline,
  postIssueComment,
  postReviewComment,
  resetGitHubRunner,
  setGitHubRunner,
  setThreadState,
  verifyHead,
  verifyIssueComment,
} from '../github.js';
import {
  isRepoPath,
  loginPattern,
  parseForgeKeys,
  resolveForgeSettings,
  setForgeSettings,
} from '../forges/config.js';
import { approvalsDir } from '../invariants.js';
import { buildTelemetryRecord, validateTelemetryRecord } from '../telemetry.js';
import {
  gitlabOperations,
  positionLines,
  setGlabRunner,
  type GlabRunner,
} from '../forges/gitlab.js';
import type { GitHubRunner } from '../types.js';

const REPO_ROOT = path.resolve(import.meta.dirname, '../../../..');
const CONTRACT = path.join(
  REPO_ROOT,
  'tests/fixtures/forge-contract/gitlab-merge-request.json',
);
const CONFIG_CASES = path.join(
  REPO_ROOT,
  'tests/fixtures/forge-config-cases.json',
);

type Json = Record<string, any>;

function contract(): Json {
  return JSON.parse(readFileSync(CONTRACT, 'utf8')) as Json;
}

interface Call {
  host: string;
  method: string;
  endpoint: string;
  payload: unknown;
}

/** Fake `glab` answering from the contract's recorded responses. */
class FakeGlab implements GlabRunner {
  calls: Call[] = [];
  handlers = new Map<string, (payload: unknown) => unknown>();

  constructor(public responses: Json) {}

  run(args: string[], input?: string): string {
    expect(args.slice(0, 2)).toEqual(['api', '--hostname']);
    expect(args[3]).toBe('-X');
    const [, , host, , method, endpoint] = args as [
      string,
      string,
      string,
      string,
      string,
      string,
    ];
    const payload = input === undefined ? undefined : JSON.parse(input);
    if (input !== undefined) {
      expect(args.slice(6)).toEqual([
        '-H',
        'Content-Type: application/json',
        '--input',
        '-',
      ]);
    }
    this.calls.push({ host, method, endpoint, payload });
    const key = `${method} ${endpoint}`;
    const handler = this.handlers.get(key);
    if (handler) return JSON.stringify(handler(payload));
    if (!(key in this.responses)) throw new Error(`unexpected glab ${key}`);
    return JSON.stringify(this.responses[key]);
  }
}

/** Any GitHub call while the forge is GitLab is a seam leak. */
const noGitHub: GitHubRunner = {
  runGh(args: string[]): string {
    throw new Error(`unexpected gh ${args.join(' ')}`);
  },
};

let fixture: Json;
let glab: FakeGlab;

function discussions(): any[] {
  return fixture['responses']['POST graphql'].data.project.mergeRequest
    .discussions.nodes;
}

beforeEach(() => {
  fixture = contract();
  glab = new FakeGlab(fixture['responses']);
  setForgeSettings({ kind: 'gitlab', host: 'gitlab.com' });
  setGlabRunner(glab);
  resetGitHubRunner();
  setGitHubRunner(noGitHub);
});

afterEach(() => {
  setForgeSettings(null);
  setGlabRunner(null);
  resetGitHubRunner();
});

const { project, iid } = { project: 'example/dogfood', iid: 7 };

describe('GitLab notes and marker integrity', () => {
  it('returns general notes without system, internal or diff notes', () => {
    const rows = getAllIssueComments(project, iid);
    expect(rows.map((row) => row['id'])).toEqual([101, 106]);
    expect(rows[0]).toMatchObject({
      user: { login: 'review-bot' },
      lastEditedAt: null,
    });
    // Another author's edited note is reported as edited, not rejected.
    expect(rows[1]!['lastEditedAt']).toBe('2026-12-19T12:00:00Z');
  });

  it('keeps only the authenticated author on actor-owned reads', () => {
    expect(getIssueComments(project, iid).map((row) => row['id'])).toEqual([
      101,
    ]);
  });

  it('accepts a resolved but unedited marker note', () => {
    const rows = getAllReviewComments(project, iid);
    expect(rows.map((row) => row.id)).toEqual([102, 103]);
    expect(rows[0]).toMatchObject({
      path: 'src/app.ts',
      line: 12,
      side: 'RIGHT',
      commit_id: fixture['head'],
      lastEditedAt: null,
    });
    expect(rows[0]!['in_reply_to_id']).toBeUndefined();
    expect(rows[1]!['in_reply_to_id']).toBe(102);
  });

  it('rejects an edited ledger marker note by the authenticated author', () => {
    const { discussion_index, note_index, edited_by } =
      fixture['edited_marker'];
    discussions()[discussion_index].notes.nodes[note_index].lastEditedBy = {
      username: edited_by,
    };
    expect(() => getAllReviewComments(project, iid)).toThrow(
      /note 102 carries a ledger marker and was edited/,
    );
    expect(() => getAllIssueComments(project, iid)).toThrow(/note 102/);
  });

  it('allows an edited telemetry record, which is updated in place', () => {
    const note = discussions()[0].notes.nodes[0];
    note.body = '<!-- local-review-telemetry:v1 -->\n{}';
    note.lastEditedBy = { username: 'review-bot' };
    expect(getAllIssueComments(project, iid)[0]!['lastEditedAt']).not.toBe(
      null,
    );
  });

  it('fails closed when a note has no edit metadata', () => {
    delete discussions()[3].notes.nodes[0].lastEditedBy;
    expect(() => getAllIssueComments(project, iid)).toThrow(
      /note 106 has no edit metadata/,
    );
  });

  it('fails closed when a note omits its internal flag', () => {
    delete discussions()[0].notes.nodes[0].internal;
    expect(() => getAllIssueComments(project, iid)).toThrow(
      /system or internal flag/,
    );
  });

  it('fails closed on an incomplete discussion', () => {
    discussions()[1].notes.pageInfo.hasNextPage = true;
    expect(() => getAllReviewComments(project, iid)).toThrow(/incomplete/);
  });

  it('follows discussion pagination cursors', () => {
    const page = fixture['responses']['POST graphql'];
    const first = structuredClone(page);
    first.data.project.mergeRequest.discussions.nodes = discussions().slice(
      0,
      2,
    );
    first.data.project.mergeRequest.discussions.pageInfo = {
      hasNextPage: true,
      endCursor: 'cursor-1',
    };
    const second = structuredClone(page);
    second.data.project.mergeRequest.discussions.nodes = discussions().slice(2);
    glab.handlers.set('POST graphql', (payload) =>
      (payload as Json)['variables'].after === 'cursor-1' ? second : first,
    );
    expect(getAllIssueComments(project, iid).map((row) => row['id'])).toEqual([
      101, 106,
    ]);
  });

  it('rejects a response for another project', () => {
    fixture['responses']['POST graphql'].data.project.fullPath =
      'example/other';
    expect(() => getAllIssueComments(project, iid)).toThrow(
      /different project/,
    );
  });
});

describe('GitLab threads', () => {
  it('maps resolvable diff discussions to sealed-snapshot threads', () => {
    const threads = fetchReviewThreads(project, iid);
    expect(threads).toHaveLength(1);
    expect(threads[0]).toMatchObject({
      id: fixture['threads']['resolved'],
      isResolved: true,
      repository: { nameWithOwner: project },
      pullRequest: { number: iid },
    });
    expect(threads[0]!.comments.nodes.map((node) => node.databaseId)).toEqual([
      102, 103,
    ]);
  });

  it('reads thread state with its root comment and fails without scope', () => {
    const thread = fixture['threads']['resolved'] as string;
    expect(getThreadState(thread, 102, { repo: project, pr: iid })).toBe(true);
    expect(() =>
      getThreadState(thread, 103, { repo: project, pr: iid }),
    ).toThrow(/root comment/);
    expect(() => getThreadState(thread)).toThrow(/without --repo and --pr/);
  });

  it('resolves a discussion and verifies the new state', () => {
    const thread = fixture['threads']['resolved'] as string;
    discussions()[1].resolved = false;
    glab.handlers.set(
      `PUT projects/example%2Fdogfood/merge_requests/7/discussions/${thread}?resolved=true`,
      () => {
        discussions()[1].resolved = true;
        return { id: thread, notes: [] };
      },
    );
    expect(setThreadState(thread, true, 102, { repo: project, pr: iid })).toBe(
      false,
    );
    expect(setThreadState(thread, true, 102, { repo: project, pr: iid })).toBe(
      true,
    );
  });

  it('fails when the resolution does not stick', () => {
    const thread = fixture['threads']['resolved'] as string;
    discussions()[1].resolved = false;
    glab.handlers.set(
      `PUT projects/example%2Fdogfood/merge_requests/7/discussions/${thread}?resolved=true`,
      () => ({ id: thread, notes: [] }),
    );
    expect(() =>
      setThreadState(thread, true, undefined, { repo: project, pr: iid }),
    ).toThrow(/could not verify review thread/);
  });
});

describe('GitLab merge request, diff and pipeline', () => {
  it('verifies the exact head and reads the change files', () => {
    expect(() => verifyHead(project, iid, fixture['head'])).not.toThrow();
    expect(() => verifyHead(project, iid, 'd'.repeat(40))).toThrow(
      /PR head mismatch/,
    );
    const files = getPrFiles(project, iid);
    expect(Object.keys(files)).toEqual(['src/app.ts', 'src/new-name.ts']);
    expect(files['src/new-name.ts']).toBeNull();
  });

  it('reads the head pipeline and its jobs', () => {
    expect(headPipeline(project, iid)).toEqual({
      sha: fixture['head'],
      status: 'pending',
      rawStatus: 'running',
      jobs: [
        { name: 'test', status: 'success' },
        { name: 'lint', status: 'running' },
      ],
    });
  });

  it('reports a merge request without a pipeline', () => {
    fixture['responses'][
      'GET projects/example%2Fdogfood/merge_requests/7'
    ].head_pipeline = null;
    expect(headPipeline(project, iid)).toMatchObject({
      sha: null,
      status: 'none',
    });
  });

  it('maps diff lines to GitLab positions', () => {
    const diff = fixture['responses'][
      'GET projects/example%2Fdogfood/merge_requests/7/diffs?per_page=100&page=1'
    ][0].diff as string;
    expect(positionLines(diff, 10, 'RIGHT')).toEqual({
      new_line: 10,
      old_line: 10,
    });
    expect(positionLines(diff, 11, 'RIGHT')).toEqual({ new_line: 11 });
    expect(positionLines(diff, 11, 'LEFT')).toEqual({ old_line: 11 });
    expect(positionLines(diff, 13, 'RIGHT')).toEqual({
      new_line: 13,
      old_line: 12,
    });
    expect(() => positionLines(diff, 40, 'RIGHT')).toThrow(/outside/);
  });
});

describe('GitLab posting', () => {
  const finding = (head: string) =>
    `<!-- local-review-finding:v3 engine=claude round=1 head=${head} fingerprint=f2 occurrence=1 -->\nSecond finding.`;

  it('posts an inline finding as a positioned diff discussion', () => {
    const head = fixture['head'] as string;
    const body = finding(head);
    const created = {
      id: 201,
      body,
      system: false,
      type: 'DiffNote',
      position: { new_path: 'src/app.ts', new_line: 13 },
      author: { username: 'review-bot' },
    };
    glab.handlers.set(
      'POST projects/example%2Fdogfood/merge_requests/7/discussions',
      () => ({ id: '5'.repeat(40), notes: [created] }),
    );
    glab.responses[
      'GET projects/example%2Fdogfood/merge_requests/7/notes/201'
    ] = created;
    const result = postReviewComment(
      project,
      iid,
      head,
      'fingerprint=f2',
      body,
      { path: 'src/app.ts', line: 13, side: 'RIGHT' },
    );
    expect(result).toEqual({ commentId: 201, replayed: false });
    const post = glab.calls.find(
      (call) =>
        call.method === 'POST' && call.endpoint.endsWith('/discussions'),
    );
    expect(post?.payload).toEqual({
      body,
      position: {
        base_sha: fixture['base'],
        start_sha: fixture['start'],
        head_sha: head,
        old_path: 'src/app.ts',
        new_path: 'src/app.ts',
        position_type: 'text',
        new_line: 13,
        old_line: 12,
      },
    });
  });

  it('refuses an inline finding that GitLab stored without a diff position', () => {
    const head = fixture['head'] as string;
    const body = finding(head);
    for (const stored of [
      { type: null, position: null },
      { type: 'DiffNote', position: null },
      { type: 'DiscussionNote', position: { new_line: 13 } },
    ]) {
      glab.handlers.set(
        'POST projects/example%2Fdogfood/merge_requests/7/discussions',
        () => ({
          id: '5'.repeat(40),
          notes: [
            {
              id: 201,
              body,
              system: false,
              author: { username: 'review-bot' },
              ...stored,
            },
          ],
        }),
      );
      expect(() =>
        gitlabOperations.postInlineComment(project, iid, {
          body,
          commitId: head,
          path: 'src/app.ts',
          line: 13,
          side: 'RIGHT',
        }),
      ).toThrow(/without a diff position/);
    }
  });

  it('refuses a note body GitLab would run as a quick action, before transport', () => {
    const head = fixture['head'] as string;
    const thread = fixture['threads']['resolved'] as string;
    for (const body of [
      '/approve',
      'Major · Security.\n/merge',
      'Quoted:\n  /target_branch main',
    ]) {
      const before = glab.calls.length;
      expect(() => gitlabOperations.postNote(project, iid, body)).toThrow(
        /quick action/,
      );
      expect(() =>
        gitlabOperations.postInlineComment(project, iid, {
          body,
          commitId: head,
          path: 'src/app.ts',
          line: 13,
          side: 'RIGHT',
        }),
      ).toThrow(/quick action/);
      expect(() =>
        gitlabOperations.replyToInlineComment(project, iid, 103, body),
      ).toThrow(/quick action/);
      expect(glab.calls.length).toBe(before);
      expect(glab.calls.some((call) => call.endpoint.includes(thread))).toBe(
        false,
      );
    }
    glab.handlers.set(
      'POST projects/example%2Fdogfood/merge_requests/7/notes',
      (payload) => ({
        id: 101,
        body: (payload as Json)['body'],
        author: { username: 'review-bot' },
      }),
    );
    expect(
      gitlabOperations.postNote(project, iid, 'Paths like a/b and // stay.'),
    ).toMatchObject({ id: 101 });
  });

  it('refuses to anchor on a stale merge request diff', () => {
    expect(() =>
      gitlabOperations.postInlineComment(project, iid, {
        body: 'x',
        commitId: 'd'.repeat(40),
        path: 'src/app.ts',
        line: 11,
        side: 'RIGHT',
      }),
    ).toThrow(/merge request diff is at/);
  });

  it('replies inside the finding discussion', () => {
    const thread = fixture['threads']['resolved'] as string;
    glab.handlers.set(
      `POST projects/example%2Fdogfood/merge_requests/7/discussions/${thread}/notes`,
      (payload) => ({
        id: 202,
        body: (payload as Json)['body'],
        author: { username: 'review-bot' },
      }),
    );
    const reply = gitlabOperations.replyToInlineComment(
      project,
      iid,
      103,
      'outcome=fixed',
    );
    expect(reply).toMatchObject({ id: 202, in_reply_to_id: 102 });
  });

  it('posts and verifies a conversation note', () => {
    const body = fixture['responses'][
      'GET projects/example%2Fdogfood/merge_requests/7/notes/101'
    ].body as string;
    glab.handlers.set(
      'POST projects/example%2Fdogfood/merge_requests/7/notes',
      () => ({ id: 101, body, author: { username: 'review-bot' } }),
    );
    expect(postIssueComment(project, iid, body)).toMatchObject({ id: 101 });
    expect(() =>
      verifyIssueComment(project, 101, body, undefined, iid),
    ).not.toThrow();
    expect(() => verifyIssueComment(project, 101, body)).toThrow(
      /without its merge request/,
    );
    expect(() =>
      verifyIssueComment(project, 101, `${body}!`, undefined, iid),
    ).toThrow(/could not verify PR comment 101/);
  });

  it('rejects an edited actor note even when prefixed with a telemetry marker', () => {
    const note = discussions()[1].notes.nodes[0];
    note.body =
      '<!-- local-review-telemetry:v1 -->\n<!-- local-review-disposition:v1 engine=claude round=1 head=' +
      fixture['head'] +
      ' fingerprint=abc outcome=dismissed -->';
    note.lastEditedBy = { username: 'maintainer' };
    note.lastEditedAt = '2026-04-17T12:05:00Z';
    expect(() => getAllReviewComments(project, iid)).toThrow(
      /edited after posting/,
    );
  });

  it('rejects an actor-edited general note that hides a marker behind the telemetry prefix', () => {
    const note = discussions()[0].notes.nodes[0];
    note.body =
      '<!-- local-review-telemetry:v1 -->\n<!-- local-review-disposition:v1 engine=claude round=1 head=' +
      fixture['head'] +
      ' fingerprint=abc outcome=dismissed -->';
    note.lastEditedBy = { username: 'review-bot' };
    note.lastEditedAt = '2026-04-17T12:05:00Z';
    expect(() => getAllIssueComments(project, iid)).toThrow(
      /edited after posting/,
    );
  });

  it('rejects an actor-edited telemetry body on a diff note', () => {
    const note = discussions()[1].notes.nodes[0];
    note.body = '<!-- local-review-telemetry:v1 -->\n{}';
    note.lastEditedBy = { username: 'review-bot' };
    note.lastEditedAt = '2026-04-17T12:05:00Z';
    expect(() => getAllReviewComments(project, iid)).toThrow(
      /edited after posting/,
    );
  });

  it('accepts GitLab subgroup paths and dot/underscore usernames', () => {
    expect(isRepoPath('group/subgroup/project')).toBe(true);
    expect(isRepoPath('group/../project')).toBe(false);
    expect(loginPattern().test('jane.doe_1')).toBe(true);
    expect(() =>
      validateTelemetryRecord(
        buildTelemetryRecord({
          emittedAt: '2026-04-17T12:00:00Z',
          repo: 'group/subgroup/project',
          pr: 7,
          engine: 'gemini',
          passType: 'review',
          round: 1,
          stance: 'adversarial',
          reviewTier: 'lean',
          trigger: 'interactive',
          status: 'clean',
          baseSha: fixture['base'],
          headSha: fixture['head'],
          tokenSource: 'unavailable',
          truncated: false,
          findings: {
            posted: 0,
            bySeverityAndOutcome: {
              blocking: {
                validFixed: 0,
                validDeferred: 0,
                invalidDismissed: 0,
              },
              major: { validFixed: 0, validDeferred: 0, invalidDismissed: 0 },
              minor: { validFixed: 0, validDeferred: 0, invalidDismissed: 0 },
              nit: { validFixed: 0, validDeferred: 0, invalidDismissed: 0 },
            },
            chainInducedRegressions: 0,
          },
          changeset: {
            classifierVersion: 1,
            reviewSignificantFiles: 1,
            files: { app: 1, test: 0, docsConfig: 0, generated: 0 },
            linesChanged: {
              app: 1,
              test: 0,
              docsConfig: 0,
              generated: 0,
              comment: null,
              blank: 0,
            },
            linesByLanguage: { ts: 1 },
          },
        }),
      ),
    ).not.toThrow();
    expect(approvalsDir('group/subgroup/project')).toContain(
      'group__subgroup__project',
    );
    setForgeSettings({ kind: 'github', host: 'github.com' });
    expect(isRepoPath('group/subgroup/project')).toBe(false);
    expect(loginPattern().test('jane.doe_1')).toBe(false);
  });

  it('rejects a read-back of a system note', () => {
    glab.responses[
      'GET projects/example%2Fdogfood/merge_requests/7/notes/101'
    ].system = true;
    expect(() => gitlabOperations.getNote(project, iid, 101)).toThrow(
      /not a user note/,
    );
  });
});

describe('GitLab CLI mode', () => {
  const scope = ['--repo', 'group/subgroup/project', '--pr', '7'];
  beforeEach(() => {
    const root = mkdtempSync(path.join(tmpdir(), 'gitlab-mode-'));
    vi.stubEnv('ACTIVELOOM_SILENT_ROOT', root);
    vi.stubEnv('ACTIVELOOM_REVIEW_PROFILE', path.join(root, 'no-profile'));
    vi.stubEnv('ACTIVELOOM_REVIEW_SILENT', '0');
    // `dispatchCli` installs a fresh default runner, replacing `noGitHub`, so
    // guard the default runner too: a GitHub call here is a seam leak.
    vi.spyOn(DefaultGitHubRunner.prototype, 'runGh').mockImplementation(
      (args: string[]) => {
        throw new Error(`unexpected gh ${args.join(' ')}`);
      },
    );
  });
  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllEnvs();
  });

  it('reads subgroup status and ledger without a GitHub store', () => {
    fixture['responses']['POST graphql'].data.project.fullPath = scope[1];
    const output = vi.spyOn(process.stdout, 'write').mockReturnValue(true);
    expect(runCli(['silent-status', ...scope])).toBe(0);
    expect(runCli(['read-ledger', ...scope])).toBe(0);
    const rows = output.mock.calls.map(([line]) => JSON.parse(String(line)));
    expect(rows[0]).toEqual({ silent: false });
    expect(rows[1]).toMatchObject({ mode: 'loud' });
    expect(rows[1].threads.length).toBeGreaterThan(0);
  });

  it('refuses explicit and profile-driven silent mode before transport', () => {
    expect(() => runCli(['silent-pin', ...scope])).toThrow(
      /silent mode is not available on GitLab yet; stop and report this refusal rather than reviewing loud/,
    );
    vi.stubEnv('ACTIVELOOM_REVIEW_SILENT', '1');
    expect(() => runCli(['read-ledger', ...scope])).toThrow(
      /stop and report this refusal\. A loud review needs the silent setting/,
    );
    expect(glab.calls).toHaveLength(0);
  });

  it('reports a head pipeline that ran on the reviewed head', () => {
    const output = vi.spyOn(process.stdout, 'write').mockReturnValue(true);
    const pipelineScope = ['--repo', 'example/dogfood', '--pr', '7'];
    expect(
      runCli(['head-pipeline', ...pipelineScope, '--head', fixture['head']]),
    ).toBe(0);
    expect(JSON.parse(String(output.mock.calls[0]![0]))).toMatchObject({
      head: fixture['head'],
      sha: fixture['head'],
      status: 'pending',
    });
  });

  it('refuses a matching pipeline when the MR advances during job reads', () => {
    vi.spyOn(process.stdout, 'write').mockReturnValue(true);
    const key = 'GET projects/example%2Fdogfood/merge_requests/7';
    const mr = glab.responses[key];
    let reads = 0;
    glab.handlers.set(key, () =>
      reads++ === 0 ? mr : { ...mr, sha: 'b'.repeat(40) },
    );
    expect(() =>
      runCli([
        'head-pipeline',
        '--repo',
        'example/dogfood',
        '--pr',
        '7',
        '--head',
        fixture['head'],
      ]),
    ).toThrow(/PR head mismatch/);
  });

  it('refuses a head pipeline that ran on another commit', () => {
    const other = 'b'.repeat(40);
    expect(() =>
      runCli([
        'head-pipeline',
        '--repo',
        'example/dogfood',
        '--pr',
        '7',
        '--head',
        other,
      ]),
    ).toThrow(/head pipeline ran on a{40}, not the reviewed head b{40}/);
  });

  it('verifies MR head when head_pipeline is null and rejects invalid --head', () => {
    const output = vi.spyOn(process.stdout, 'write').mockReturnValue(true);
    glab.responses['GET projects/example%2Fdogfood/merge_requests/7'][
      'head_pipeline'
    ] = null;
    expect(
      runCli([
        'head-pipeline',
        '--repo',
        'example/dogfood',
        '--pr',
        '7',
        '--head',
        fixture['head'],
      ]),
    ).toBe(0);
    expect(JSON.parse(String(output.mock.calls[0]![0]))).toMatchObject({
      head: fixture['head'],
      sha: null,
      status: 'none',
    });
    expect(() =>
      runCli([
        'head-pipeline',
        '--repo',
        'example/dogfood',
        '--pr',
        '7',
        '--head',
        'b'.repeat(40),
      ]),
    ).toThrow(/PR head mismatch/);
    expect(() =>
      runCli([
        'head-pipeline',
        '--repo',
        'example/dogfood',
        '--pr',
        '7',
        '--head',
        'not-a-sha',
      ]),
    ).toThrow(/--head/);
  });

  it('stops before transport when a pin is unreadable', () => {
    const dir = path.join(
      process.env['ACTIVELOOM_SILENT_ROOT']!,
      'group-project-7',
      'silent',
    );
    mkdirSync(dir, { recursive: true });
    writeFileSync(path.join(dir, 'mode.json'), '{');
    expect(() =>
      runCli([
        'head-pipeline',
        '--repo',
        'group/project',
        '--pr',
        '7',
        '--head',
        fixture['head'],
      ]),
    ).toThrow(/pin is unreadable/);
    expect(glab.calls).toHaveLength(0);
  });
});

describe('custom forge_host', () => {
  it('recognizes indented root keys while ignoring deeper substitutions', () => {
    expect(
      parseForgeKeys(
        '---\n  substitutions:\n    forge: github\n  forge: gitlab\n  forge_host: git.example.com\n',
      ),
    ).toEqual({ forge: 'gitlab', forge_host: 'git.example.com' });
  });
  it('sends every request to the configured host', () => {
    setForgeSettings({ kind: 'gitlab', host: fixture['custom_host'] });
    getAllIssueComments(project, iid);
    verifyHead(project, iid, fixture['head']);
    expect(glab.calls.length).toBeGreaterThan(0);
    expect(new Set(glab.calls.map((call) => call.host))).toEqual(
      new Set([fixture['custom_host']]),
    );
  });

  it('resolves the forge and host from repository config', () => {
    const root = mkdtempSync(path.join(tmpdir(), 'forge-config-'));
    writeFileSync(
      path.join(root, '.activeloom-config.yml'),
      `harnesses: [claude]\nforge: gitlab\nforge_host: "${fixture['custom_host']}" # self-managed\n`,
    );
    expect(
      resolveForgeSettings(
        root,
        `git@${fixture['custom_host']}:example/dogfood.git`,
      ),
    ).toEqual({
      kind: 'gitlab',
      host: fixture['custom_host'],
      source: 'config',
    });
  });
});

describe('forge resolution contract', () => {
  const cases = JSON.parse(readFileSync(CONFIG_CASES, 'utf8')) as Json;

  it('selects GitLab only for the default GitLab host or explicit config', () => {
    for (const item of cases['remote_cases'] as Json[]) {
      const root = mkdtempSync(path.join(tmpdir(), 'forge-remote-'));
      const lines = Object.entries(item['config'] as Json).map(
        ([key, value]) => `${key}: ${String(value)}`,
      );
      writeFileSync(
        path.join(root, '.activeloom-config.yml'),
        lines.join('\n'),
      );
      const expected = item['expect'] as Json;
      const settings = resolveForgeSettings(root, item['remote'] ?? null);
      // The ledger keeps its GitHub behaviour wherever the installer reports
      // no forge, because `gh` resolves its own Enterprise hosts.
      expect([item['name'], settings.kind]).toEqual([
        item['name'],
        expected['forge'] ?? 'github',
      ]);
      if (expected['forge'] === 'gitlab') {
        expect([item['name'], settings.host]).toEqual([
          item['name'],
          expected['host'],
        ]);
      }
    }
  });

  it('agrees with the shared config cases on forge and forge_host validity', () => {
    const scalar = (value: unknown) =>
      typeof value === 'string' && /^[A-Za-z0-9.:-]+$/.test(value);
    let checked = 0;
    for (const item of cases['config_cases'] as Json[]) {
      const config = item['config'] as Json;
      const keys = Object.keys(config);
      if (
        !keys.length ||
        keys.some((key) => key !== 'forge' && key !== 'forge_host') ||
        !keys.every((key) => scalar(config[key]))
      )
        continue;
      const root = mkdtempSync(path.join(tmpdir(), 'forge-case-'));
      writeFileSync(
        path.join(root, '.activeloom-config.yml'),
        keys.map((key) => `${key}: ${config[key]}`).join('\n'),
      );
      const valid = (item['errors'] as string[]).length === 0;
      const run = () => resolveForgeSettings(root, null);
      if (valid) expect(run, item['name']).not.toThrow();
      else expect(run, item['name']).toThrow();
      checked++;
    }
    expect(checked).toBeGreaterThanOrEqual(5);
  });

  it('reads only plain or quoted root scalars and fails closed otherwise', () => {
    expect(parseForgeKeys('forge: gitlab\n')).toEqual({ forge: 'gitlab' });
    expect(
      parseForgeKeys("'forge': 'gitlab'\nforge_capabilities: []\n"),
    ).toEqual({ forge: 'gitlab' });
    expect(parseForgeKeys('substitutions:\n  forge: gitlab\n')).toEqual({});
    expect(parseForgeKeys('# forge: gitlab\nharnesses: [claude]\n')).toEqual(
      {},
    );
    for (const text of [
      'forge: |\n  gitlab\n',
      'forge:\n  gitlab\n',
      'forge: &f gitlab\n',
      'forge: gitlab\nforge: github\n',
      '{forge: gitlab}\n',
      '<<: *base\nforge_host: git.example.com\n',
      '---\nharnesses: []\n---\nforge: gitlab\n',
    ]) {
      expect(() => parseForgeKeys(text), text).toThrow(/plain or quoted/);
    }
  });
});
