import { mkdtempSync, readFileSync, symlinkSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { runCli } from '../cli.js';
import { resetGitHubRunner, setGitHubRunner } from '../github.js';
import { setForgeSettings } from '../forges/config.js';
import {
  draftTitle,
  evaluatePipelineGate,
  labelHistory,
  mergeRequestState,
  scopeInputs,
  setGlabRunner,
  setMergeRequestDraft,
  type GlabRunner,
} from '../forges/gitlab.js';
import type { HeadPipeline } from '../forges/types.js';
import type { GitHubRunner } from '../types.js';

const REPO_ROOT = path.resolve(import.meta.dirname, '../../../..');
const CONTRACT = path.join(
  REPO_ROOT,
  'tests/fixtures/forge-contract/gitlab-merge-request-lifecycle.json',
);

type Json = Record<string, any>;

const MR = 'GET projects/example%2Fdogfood/merge_requests/7';
const PUT_MR = 'PUT projects/example%2Fdogfood/merge_requests/7';
const EVENTS =
  'GET projects/example%2Fdogfood/merge_requests/7/resource_label_events';

/** Fake `glab api` answering from the lifecycle contract. */
class FakeGlab implements GlabRunner {
  calls: Array<{ method: string; endpoint: string; payload: unknown }> = [];
  handlers = new Map<string, (payload: unknown) => unknown>();

  constructor(public responses: Json) {}

  run(args: string[], input?: string): string {
    const [, , , , method, endpoint] = args as string[];
    const payload = input === undefined ? undefined : JSON.parse(input);
    this.calls.push({ method: method!, endpoint: endpoint!, payload });
    const key = `${method} ${endpoint}`;
    const handler = this.handlers.get(key);
    if (handler) return JSON.stringify(handler(payload));
    if (!(key in this.responses)) throw new Error(`unexpected glab ${key}`);
    return JSON.stringify(this.responses[key]);
  }
}

const noGitHub: GitHubRunner = {
  runGh(args: string[]): string {
    throw new Error(`unexpected gh ${args.join(' ')}`);
  },
};

let fixture: Json;
let glab: FakeGlab;
const project = 'example/dogfood';
const iid = 7;

function mr(): Json {
  return fixture['responses'][MR];
}

/** Serve the MR as a sequence of reads: each read takes the next state. */
function mrReads(...states: Json[]): void {
  let index = 0;
  glab.handlers.set(MR, () => states[Math.min(index++, states.length - 1)]);
}

function captureStdout(run: () => number | Promise<number>): Json {
  const writes: string[] = [];
  const spy = vi
    .spyOn(process.stdout, 'write')
    .mockImplementation((chunk: string | Uint8Array) => {
      writes.push(String(chunk));
      return true;
    });
  try {
    expect(run()).toBe(0);
  } finally {
    spy.mockRestore();
  }
  return JSON.parse(writes.join('')) as Json;
}

beforeEach(() => {
  fixture = JSON.parse(readFileSync(CONTRACT, 'utf8')) as Json;
  glab = new FakeGlab(fixture['responses']);
  setForgeSettings({ kind: 'gitlab', host: 'gitlab.example.com' });
  setGlabRunner(glab);
  resetGitHubRunner();
  setGitHubRunner(noGitHub);
});

afterEach(() => {
  setForgeSettings(null);
  setGlabRunner(null);
  resetGitHubRunner();
});

describe('GitLab merge request state', () => {
  it('maps the merge request into the GitHub vocabulary', () => {
    expect(mergeRequestState(project, iid)).toEqual({
      iid: 7,
      state: 'OPEN',
      draft: true,
      title: 'Draft: Add the parser',
      description: null,
      changesCount: '2',
      head: fixture['head'],
      base: 'c'.repeat(40),
      headRef: 'feat/parser',
      baseRef: 'main',
      author: 'dev-one',
      labels: ['review: full'],
      crossProject: false,
      mergeStatus: 'draft_status',
    });
  });

  it('reports a merge request from a fork as cross-project', () => {
    mr()['source_project_id'] = 4;
    expect(mergeRequestState(project, iid).crossProject).toBe(true);
    delete mr()['source_project_id'];
    expect(() => mergeRequestState(project, iid)).toThrow(/source project id/);
  });

  it.each([
    ['merged', 'MERGED'],
    ['closed', 'CLOSED'],
  ])('reports a %s merge request', (raw, mapped) => {
    mr()['state'] = raw;
    expect(mergeRequestState(project, iid).state).toBe(mapped);
  });

  it('allows null diff_refs SHAs on empty or pending merge requests', () => {
    mr()['diff_refs'] = { base_sha: null, start_sha: null, head_sha: null };
    expect(mergeRequestState(project, iid).base).toBeNull();
    mr()['diff_refs'] = {
      base_sha: null,
      start_sha: 'not-a-sha',
      head_sha: null,
    };
    expect(() => mergeRequestState(project, iid)).toThrow(
      /diff refs are incomplete/,
    );
  });

  it('refuses an unknown state or missing draft flag', () => {
    mr()['state'] = 'reopened';
    expect(() => mergeRequestState(project, iid)).toThrow(/unexpected shape/);
    mr()['state'] = 'opened';
    delete mr()['draft'];
    expect(() => mergeRequestState(project, iid)).toThrow(/unexpected shape/);
  });

  it('is reachable through mr-view and refuses a GitHub repository', () => {
    const out = captureStdout(() =>
      runCli(['mr-view', '--repo', project, '--pr', '7']),
    );
    expect(out).toMatchObject({ state: 'OPEN', draft: true });
    setForgeSettings({ kind: 'github', host: 'github.com' });
    expect(() => runCli(['mr-view', '--repo', 'a/b', '--pr', '7'])).toThrow(
      /not on GitLab/,
    );
  });
});

describe('GitLab draft and ready transitions', () => {
  it.each([
    ['Draft: Add the parser', false, 'Add the parser'],
    ['[Draft] (draft) draft: Add the parser', false, 'Add the parser'],
    ['DRAFT:Add the parser', false, 'Add the parser'],
    ['Add the parser', true, 'Draft: Add the parser'],
    ['Draft: Add the parser', true, 'Draft: Add the parser'],
    ['Drafting notes', false, 'Drafting notes'],
  ])('rewrites %j to draft=%s as %j', (title, draft, expected) => {
    expect(draftTitle(title, draft)).toBe(expected);
  });

  it('marks ready by rewriting the title and reads the flip back', () => {
    const ready = { ...mr(), title: 'Add the parser', draft: false };
    mrReads(mr(), ready);
    glab.handlers.set(PUT_MR, () => ready);
    const result = setMergeRequestDraft(project, iid, fixture['head'], false);
    expect(result).toMatchObject({ draft: false, changed: true });
    expect(glab.calls.filter((c) => c.method === 'PUT')).toEqual([
      {
        method: 'PUT',
        endpoint: 'projects/example%2Fdogfood/merge_requests/7',
        payload: { title: 'Add the parser' },
      },
    ]);
  });

  it('marks draft through mr-set-draft and is idempotent', () => {
    const ready = { ...mr(), title: 'Add the parser', draft: false };
    mrReads(ready, mr());
    glab.handlers.set(PUT_MR, () => mr());
    const out = captureStdout(() =>
      runCli([
        'mr-set-draft',
        '--repo',
        project,
        '--pr',
        '7',
        '--head',
        fixture['head'],
        '--state',
        'draft',
      ]),
    );
    expect(out).toMatchObject({ draft: true, changed: true });
    mrReads(mr());
    expect(
      setMergeRequestDraft(project, iid, fixture['head'], true),
    ).toMatchObject({ draft: true, changed: false });
  });

  it('refuses a stale head before changing anything', () => {
    expect(() =>
      setMergeRequestDraft(project, iid, fixture['moved_head'], false),
    ).toThrow(/MR head mismatch/);
    expect(glab.calls.some((c) => c.method === 'PUT')).toBe(false);
  });

  it('refuses a merge request that is not open', () => {
    mr()['state'] = 'merged';
    expect(() =>
      setMergeRequestDraft(project, iid, fixture['head'], false),
    ).toThrow(/is MERGED, not open/);
  });

  it('puts a ready flip back to draft when the head moved meanwhile', () => {
    const moved = {
      ...mr(),
      title: 'Add the parser',
      draft: false,
      sha: fixture['moved_head'],
    };
    mrReads(mr(), moved, { ...moved, draft: true });
    const titles: unknown[] = [];
    glab.handlers.set(PUT_MR, (payload) => {
      titles.push((payload as Json)['title']);
      return moved;
    });
    expect(() =>
      setMergeRequestDraft(project, iid, fixture['head'], false),
    ).toThrow(/head moved .* put back to draft/);
    expect(titles).toEqual(['Add the parser', 'Draft: Add the parser']);
  });

  it('does not claim a rollback that still reads ready', () => {
    const moved = { ...mr(), draft: false, sha: fixture['moved_head'] };
    mrReads(mr(), moved);
    glab.handlers.set(PUT_MR, () => moved);
    expect(() =>
      setMergeRequestDraft(project, iid, fixture['head'], false),
    ).toThrow(/could not confirm draft/);
  });

  it('reports rollback failure clearly when draft restoration throws', () => {
    const moved = { ...mr(), draft: false, sha: fixture['moved_head'] };
    mrReads(mr(), moved);
    let puts = 0;
    glab.handlers.set(PUT_MR, () => {
      puts += 1;
      if (puts === 1) return moved;
      throw new Error('503 Service Unavailable');
    });
    expect(() =>
      setMergeRequestDraft(project, iid, fixture['head'], false),
    ).toThrow(/head moved .* draft restoration failed: .*503/);
  });

  it('refuses a merge request that closes or merges during the flip', () => {
    const merged = { ...mr(), state: 'merged', draft: false };
    mrReads(mr(), merged);
    glab.handlers.set(PUT_MR, () => merged);
    expect(() =>
      setMergeRequestDraft(project, iid, fixture['head'], false),
    ).toThrow(/became MERGED, not open/);
    expect(glab.calls.filter((c) => c.method === 'PUT')).toHaveLength(1);
  });

  it('fails when GitLab does not record the requested state', () => {
    mrReads(mr(), mr());
    glab.handlers.set(PUT_MR, () => mr());
    expect(() =>
      setMergeRequestDraft(project, iid, fixture['head'], false),
    ).toThrow(/did not record the merge request as ready/);
  });

  it('refuses a title that is only a draft prefix', () => {
    mr()['title'] = 'Draft:';
    expect(() =>
      setMergeRequestDraft(project, iid, fixture['head'], false),
    ).toThrow(/only a draft prefix/);
  });
});

function labelEvent(id: number, action: string, name: string): Json {
  return {
    id,
    action,
    created_at: '2026-12-18T09:00:00Z',
    user: { username: 'maintainer' },
    label: { id: 1, name },
  };
}

describe('GitLab label history', () => {
  it('replays the events and reports every label ever applied', () => {
    const history = labelHistory(project, iid);
    expect(history.events.map((e) => [e.id, e.action, e.label])).toEqual([
      [501, 'add', 'review: human-glance'],
      [502, 'remove', 'review: human-glance'],
      [503, 'add', 'review: full'],
    ]);
    expect(history.current).toEqual(['review: full']);
    expect(history.everApplied).toEqual([
      'review: full',
      'review: human-glance',
    ]);
  });

  it('reads every page', () => {
    const first = Array.from({ length: 100 }, (_, i) =>
      labelEvent(1000 + i, i % 2 ? 'remove' : 'add', 'review: human-glance'),
    );
    glab.responses[`${EVENTS}?per_page=100&page=1`] = first;
    glab.responses[`${EVENTS}?per_page=100&page=2`] = [
      labelEvent(2000, 'add', 'review: full'),
    ];
    const history = labelHistory(project, iid);
    expect(history.events).toHaveLength(101);
    expect(history.everApplied).toEqual([
      'review: full',
      'review: human-glance',
    ]);
    expect(glab.calls.map((c) => c.endpoint)).toContain(
      'projects/example%2Fdogfood/merge_requests/7/resource_label_events?per_page=100&page=2',
    );
  });

  it('rejects a removal with no recorded addition', () => {
    mr()['labels'] = [];
    glab.responses[`${EVENTS}?per_page=100&page=1`] = [
      labelEvent(1, 'remove', 'review: full'),
    ];
    expect(() => labelHistory(project, iid)).toThrow(/incomplete/);
  });

  it('fails closed on an event for a deleted label', () => {
    glab.responses[`${EVENTS}?per_page=100&page=1`][0].label = null;
    expect(() => labelHistory(project, iid)).toThrow(/deleted label/);
  });

  it('fails closed when pages overlap', () => {
    const first = Array.from({ length: 100 }, (_, i) =>
      labelEvent(1000 + i, i % 2 ? 'remove' : 'add', 'review: human-glance'),
    );
    glab.responses[`${EVENTS}?per_page=100&page=1`] = first;
    glab.responses[`${EVENTS}?per_page=100&page=2`] = [first[99]];
    expect(() => labelHistory(project, iid)).toThrow(/pages overlap/);
  });

  it('fails closed when the events do not explain the current labels', () => {
    mr()['labels'] = ['review: full', 'review: human-glance'];
    expect(() => labelHistory(project, iid)).toThrow(
      /does not account for the current labels \(review: human-glance\)/,
    );
    mr()['labels'] = [];
    expect(() => labelHistory(project, iid)).toThrow(/review: full/);
  });

  it('is reachable through mr-label-history', () => {
    const out = captureStdout(() =>
      runCli(['mr-label-history', '--repo', project, '--pr', '7']),
    );
    expect(out['everApplied']).toEqual([
      'review: full',
      'review: human-glance',
    ]);
  });
});

describe('GitLab scope inputs', () => {
  it('keeps both paths of a rename for split coverage', () => {
    const file = glab.responses[`${MR}/diffs?per_page=100&page=1`][0];
    file.renamed_file = true;
    file.old_path = 'src/old.ts';
    expect(scopeInputs(project, iid).files[0]).toMatchObject({
      path: 'src/parser.ts',
      previousPath: 'src/old.ts',
    });
  });

  it.each([
    ['a pure rename', { renamed_file: true, old_path: 'src/old.ts' }],
    ['an empty new file', { new_file: true }],
  ])('does not flag %s with an empty diff as patchless', (_case, extra) => {
    const file = glab.responses[`${MR}/diffs?per_page=100&page=1`][0];
    Object.assign(file, extra, { diff: '' });
    expect(scopeInputs(project, iid).files[0]).toMatchObject({
      path: 'src/parser.ts',
      patch: true,
    });
  });

  it('flags a collapsed diff as patchless', () => {
    const file = glab.responses[`${MR}/diffs?per_page=100&page=1`][0];
    Object.assign(file, { collapsed: true, diff: '' });
    expect(scopeInputs(project, iid).files[0]).toMatchObject({ patch: false });
  });

  it('reads commits with parent counts and flags a patchless file', () => {
    expect(scopeInputs(project, iid)).toEqual({
      commits: [
        {
          sha: 'a'.repeat(40),
          parents: 1,
          headline: 'feat(parser): add the parser',
        },
        {
          sha: 'e'.repeat(40),
          parents: 2,
          headline: "Merge branch 'main' into feat/parser",
        },
      ],
      files: [
        { path: 'src/parser.ts', deleted: false, patch: true },
        { path: 'data/large.json', deleted: false, patch: false },
      ],
    });
  });

  it.each(['1000+', null])(
    'refuses a capped or missing changed-file count (%j)',
    (count) => {
      mr()['changes_count'] = count;
      expect(() => scopeInputs(project, iid)).toThrow(
        /incomplete changed-file count/,
      );
    },
  );

  it('refuses a short file read', () => {
    mr()['changes_count'] = '3';
    expect(() => scopeInputs(project, iid)).toThrow(
      /reported 3 changed files but returned 2/,
    );
  });

  it('refuses commits without parent ids', () => {
    delete glab.responses[
      'GET projects/example%2Fdogfood/merge_requests/7/commits?per_page=100&page=1'
    ][0].parent_ids;
    expect(() => scopeInputs(project, iid)).toThrow(
      /malformed merge request commits/,
    );
  });
});

const HEAD = 'a'.repeat(40);

function pipeline(
  status: HeadPipeline['status'],
  rawStatus: string | null,
  jobs: HeadPipeline['jobs'] = [],
  sha: string | null = HEAD,
): HeadPipeline {
  return { sha, status, rawStatus, jobs };
}

describe('exact-head pipeline gate', () => {
  const strict = { skippedPasses: false, pipelineMustSucceed: true };

  it.each([
    ['green', pipeline('success', 'success'), 'green'],
    ['red', pipeline('failed', 'failed'), 'red'],
    ['canceled', pipeline('canceled', 'canceled'), 'red'],
    ['pending', pipeline('pending', 'running'), 'pending'],
    ['manual', pipeline('pending', 'manual'), 'red'],
    ['skipped', pipeline('skipped', 'skipped'), 'red'],
    ['stale head', pipeline('success', 'success', [], 'd'.repeat(40)), 'stale'],
    ['no pipeline', pipeline('none', null, [], null), 'none'],
  ])('decides a %s pipeline', (_name, input, verdict) => {
    expect(evaluatePipelineGate(input, HEAD, strict).verdict).toBe(verdict);
  });

  it('passes a skipped pipeline only when the project counts it successful', () => {
    expect(
      evaluatePipelineGate(pipeline('skipped', 'skipped'), HEAD, {
        ...strict,
        skippedPasses: true,
      }).verdict,
    ).toBe('green');
  });

  it('decides from the allowlisted jobs only', () => {
    const optional = { ...strict, pipelineMustSucceed: false };
    const jobs = [
      { name: 'test', status: 'success' },
      { name: 'deploy-preview', status: 'failed' },
      { name: 'lint', status: 'running' },
    ];
    const failed = pipeline('failed', 'failed', jobs);
    expect(
      evaluatePipelineGate(failed, HEAD, { ...optional, jobs: ['test'] })
        .verdict,
    ).toBe('green');
    expect(
      evaluatePipelineGate(failed, HEAD, {
        ...optional,
        jobs: ['test', 'lint'],
      }).verdict,
    ).toBe('pending');
    expect(
      evaluatePipelineGate(failed, HEAD, {
        ...optional,
        jobs: ['test', 'deploy-preview'],
      }),
    ).toEqual({
      verdict: 'red',
      reason: 'required job deploy-preview is failed',
    });
  });

  it.each([
    [[], /is not in the head pipeline/],
    [
      [
        { name: 'test', status: 'success' },
        { name: 'test', status: 'failed' },
      ],
      /appears 2 times/,
    ],
    [[{ name: 'test', status: 'skipped' }], /is skipped/],
    [[{ name: 'test', status: 'manual' }], /is manual/],
  ])(
    'refuses a missing, ambiguous, skipped or manual required job',
    (jobs, reason) => {
      const decision = evaluatePipelineGate(
        pipeline('success', 'success', jobs),
        HEAD,
        { ...strict, jobs: ['test'] },
      );
      expect(decision.verdict).toBe('red');
      expect(decision.reason).toMatch(reason);
    },
  );

  it('keeps a stale head stale even with an allowlist', () => {
    expect(
      evaluatePipelineGate(
        pipeline(
          'success',
          'success',
          [{ name: 'test', status: 'success' }],
          'd'.repeat(40),
        ),
        HEAD,
        { ...strict, jobs: ['test'] },
      ).verdict,
    ).toBe('stale');
  });

  it.each(['created', 'preparing'])(
    'treats missing required jobs as pending while pipeline is %s',
    (rawStatus) => {
      expect(
        evaluatePipelineGate(pipeline('pending', rawStatus, []), HEAD, {
          ...strict,
          jobs: ['test'],
        }).verdict,
      ).toBe('pending');
      expect(
        evaluatePipelineGate(
          pipeline('pending', rawStatus, [{ name: 'lint', status: 'failed' }]),
          HEAD,
          { ...strict, jobs: ['test', 'lint'] },
        ).verdict,
      ).toBe('red');
    },
  );

  it('fails closed to red on an unrecognized pipeline status', () => {
    expect(
      evaluatePipelineGate(
        pipeline('pending', 'unknown_future_state'),
        HEAD,
        strict,
      ),
    ).toEqual({
      verdict: 'red',
      reason: 'the head pipeline is unknown_future_state',
    });
  });

  const gate = (...extra: string[]): string[] => [
    'pipeline-gate',
    '--repo',
    project,
    '--pr',
    '7',
    '--head',
    HEAD,
    ...extra,
  ];

  it('reads policy, pipeline and head through pipeline-gate', () => {
    const out = captureStdout(() => runCli(gate('--job', 'test')));
    expect(out).toMatchObject({
      verdict: 'green',
      head: HEAD,
      jobs: ['test'],
      mergeStatus: 'draft_status',
      policy: { pipelineMustSucceed: true, skippedPasses: false },
    });
  });

  it.each([
    [true, 'failed', 'red'],
    [true, 'running', 'pending'],
    [false, 'failed', 'green'],
  ] as const)(
    'checks successful jobs with pipelineMustSucceed=%s and pipeline status %s',
    (required, status, verdict) => {
      mr()['head_pipeline'].status = status;
      glab.responses[
        'GET projects/example%2Fdogfood'
      ].only_allow_merge_if_pipeline_succeeds = required;
      expect(
        captureStdout(() => runCli(gate('--job', 'test')))['verdict'],
      ).toBe(verdict);
    },
  );

  it('reports a skipped pipeline as green under the project setting', () => {
    mr()['head_pipeline'].status = 'skipped';
    glab.responses[
      'GET projects/example%2Fdogfood'
    ].allow_merge_on_skipped_pipeline = true;
    expect(captureStdout(() => runCli(gate()))['verdict']).toBe('green');
  });

  it('reports a stale head pipeline without failing', () => {
    mr()['head_pipeline'].sha = 'd'.repeat(40);
    expect(captureStdout(() => runCli(gate()))['verdict']).toBe('stale');
  });

  it.each([{ id: 56 }, { status: 'failed' }])(
    'refuses a changed pipeline on the same commit (%j)',
    (change) => {
      mrReads(mr(), {
        ...mr(),
        head_pipeline: { ...mr()['head_pipeline'], ...change },
      });
      expect(() => runCli(gate('--job', 'test'))).toThrow(/pipeline changed/);
    },
  );

  it('fails when the head moves while the jobs are read', () => {
    const moved = { ...mr(), sha: 'd'.repeat(40) };
    mrReads(mr(), moved);
    expect(() => runCli(gate())).toThrow(/MR head mismatch/);
  });

  it('fails when the project merge settings are unreadable', () => {
    delete glab.responses['GET projects/example%2Fdogfood']
      .only_allow_merge_if_pipeline_succeeds;
    expect(() => runCli(gate())).toThrow(/merge settings are unreadable/);
  });
});

describe('forge identity and notes for the run controller', () => {
  it('prints the resolved forge', () => {
    expect(captureStdout(() => runCli(['forge']))).toEqual({
      kind: 'gitlab',
      host: 'gitlab.example.com',
      source: 'override',
    });
  });

  it('fails when the head moves while reading scope inputs', () => {
    mrReads(mr(), { ...mr(), sha: 'd'.repeat(40) });
    expect(() => scopeInputs(project, 7)).toThrow(/MR head mismatch/);
  });

  it('prints whoami, mr-notes, mr-note, mr-scope-inputs, and mr-post-note via runCli', () => {
    glab.responses['GET user'] = { username: 'reviewer.one' };
    expect(captureStdout(() => runCli(['whoami']))).toEqual({
      login: 'reviewer.one',
    });

    glab.responses['POST graphql'] = {
      data: {
        project: {
          fullPath: project,
          mergeRequest: {
            iid: '7',
            discussions: {
              pageInfo: { hasNextPage: false, endCursor: null },
              nodes: [
                {
                  id: `gid://gitlab/Discussion/${'1'.repeat(40)}`,
                  resolvable: false,
                  resolved: false,
                  notes: {
                    pageInfo: { hasNextPage: false, endCursor: null },
                    nodes: [
                      {
                        id: 'gid://gitlab/Note/41',
                        body: 'general note',
                        createdAt: '2026-01-01T00:00:00Z',
                        updatedAt: '2026-01-01T00:00:00Z',
                        lastEditedAt: null,
                        lastEditedBy: null,
                        system: false,
                        internal: false,
                        confidential: false,
                        author: { username: 'reviewer.one' },
                        position: null,
                      },
                    ],
                  },
                },
              ],
            },
          },
        },
      },
    };
    const notes = captureStdout(() =>
      runCli(['mr-notes', '--repo', project, '--pr', '7']),
    );
    expect(notes).toHaveLength(1);
    expect(notes[0].id).toBe(41);

    glab.responses['GET projects/example%2Fdogfood/merge_requests/7/notes/41'] =
      {
        id: 41,
        body: 'general note',
        author: { username: 'reviewer.one' },
        created_at: '2026-01-01T00:00:00Z',
        updated_at: '2026-01-01T00:00:00Z',
        system: false,
        internal: false,
        confidential: false,
        type: null,
        position: null,
      };
    const note = captureStdout(() =>
      runCli(['mr-note', '--repo', project, '--pr', '7', '--comment-id', '41']),
    );
    expect(note.id).toBe(41);
    expect(note.body).toBe('general note');

    glab.responses['GET projects/example%2Fdogfood/merge_requests/7/notes/42'] =
      {
        id: 42,
        body: 'inline diff note',
        author: { username: 'reviewer.one' },
        created_at: '2026-01-01T00:00:00Z',
        updated_at: '2026-01-01T00:00:00Z',
        system: false,
        internal: false,
        confidential: false,
        type: 'DiffNote',
        position: { new_path: 'src/app.ts', new_line: 1 },
      };
    expect(() =>
      runCli(['mr-note', '--repo', project, '--pr', '7', '--comment-id', '42']),
    ).toThrow(/diff note/);

    const scope = captureStdout(() =>
      runCli(['mr-scope-inputs', '--repo', project, '--pr', '7']),
    );
    expect(scope.commits).toHaveLength(2);
    expect(scope.files).toHaveLength(2);

    const dir = mkdtempSync(path.join(tmpdir(), 'mr-note-'));
    const bodyFile = path.join(dir, 'body.md');
    writeFileSync(bodyFile, 'Plain MR note\n');
    glab.responses['POST projects/example%2Fdogfood/merge_requests/7/notes'] = {
      id: 99,
      body: 'Plain MR note\n',
      author: { username: 'reviewer.one' },
      created_at: '2026-01-01T00:00:00Z',
      updated_at: '2026-01-01T00:00:00Z',
      system: false,
      internal: false,
      confidential: false,
    };
    const posted = captureStdout(() =>
      runCli([
        'mr-post-note',
        '--repo',
        project,
        '--pr',
        '7',
        '--body-file',
        bodyFile,
      ]),
    );
    expect(posted.id).toBe(99);

    const emptyFile = path.join(dir, 'empty.md');
    writeFileSync(emptyFile, '   \n');
    expect(() =>
      runCli([
        'mr-post-note',
        '--repo',
        project,
        '--pr',
        '7',
        '--body-file',
        emptyFile,
      ]),
    ).toThrow(/--body-file is empty/);

    const linkFile = path.join(dir, 'link.md');
    symlinkSync(bodyFile, linkFile);
    expect(() =>
      runCli([
        'mr-post-note',
        '--repo',
        project,
        '--pr',
        '7',
        '--body-file',
        linkFile,
      ]),
    ).toThrow(/--body-file must be a regular file/);
  });

  it('refuses a note body GitLab would run as a quick action', () => {
    const file = path.join(
      mkdtempSync(path.join(tmpdir(), 'mr-note-')),
      'body.md',
    );
    writeFileSync(file, 'Handoff\n/merge\n');
    expect(() =>
      runCli([
        'mr-post-note',
        '--repo',
        project,
        '--pr',
        '7',
        '--body-file',
        file,
      ]),
    ).toThrow(/quick action/);
    expect(glab.calls).toEqual([]);
  });
});
