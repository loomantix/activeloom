import { execFileSync } from 'node:child_process';
import {
  chmodSync,
  existsSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  rmSync,
  symlinkSync,
  unlinkSync,
  writeFileSync,
} from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { runCli } from '../cli.js';
import { resetGitHubRunner, setGitHubRunner } from '../github.js';
import {
  compareContracts,
  overrideRequests,
  parseContract,
  pathMatches,
} from '../invariants-contract.js';
import {
  approveOverride,
  approvalsDir,
  checkInvariants,
  matchingChanges,
  parseRawDiff,
  renderReport,
  terminalSafe,
} from '../invariants.js';
import type { InvariantReport } from '../invariants.js';
import {
  baseResolvedArgv,
  INHERITED_ENV,
  materializeSnapshot,
  ruleEnvironment,
  runRuleCommand,
} from '../invariants-exec.js';
import { isTelemetryComment } from '../telemetry.js';
import {
  LocalStore,
  SILENT_FORCE_ENV,
  SILENT_ROOT_ENV,
} from '../local-store.js';
import { SilentRunner } from '../silent-runner.js';
import { renderSummary } from '../silent-summary.js';

const REPO = 'example/app';
const PR = 12;
const NODE = process.execPath;
/** Starts a process in its own session that keeps the rule's stdout open. */
const DETACHED_HOLDER = `require('child_process').spawn(${JSON.stringify(
  NODE,
)}, ['-e', 'setTimeout(() => {}, 15000)'], { detached: true, stdio: ['ignore', 'inherit', 'inherit'] }).unref()`;

function contractBytes(value: unknown): Uint8Array {
  return new TextEncoder().encode(JSON.stringify(value));
}

function rule(
  overrides: Record<string, unknown> = {},
): Record<string, unknown> {
  return {
    id: 'no-todo',
    kind: 'command',
    severity: 'block',
    paths: ['src/**'],
    argv: ['true'],
    ...overrides,
  };
}

describe('contract schema', () => {
  it('accepts a minimal contract and fills the default timeout', () => {
    const parsed = parseContract(
      contractBytes({ version: 1, rules: [rule()] }),
    );
    expect(parsed.ok).toBe(true);
    if (parsed.ok) {
      const first = parsed.contract.rules[0]!;
      expect(first.kind === 'command' && first.timeout_seconds).toBe(60);
      expect(parsed.sha256).toMatch(/^[0-9a-f]{64}$/);
    }
  });

  it.each([
    [{ version: 1, rules: [], extra: true }, '$.extra'],
    [{ rules: [] }, '$.version'],
    [{ version: 2, rules: [] }, '$.version'],
    [{ version: 1 }, '$.rules'],
    [{ version: 1, rules: [rule({ when: 'always' })] }, 'rules[0].when'],
    [{ version: 1, rules: [rule({ kind: 'lint' })] }, 'rules[0].kind'],
    [{ version: 1, rules: [rule({ kind: 'classifier' })] }, 'rules[0].argv'],
    [{ version: 1, rules: [rule({ kind: undefined })] }, 'rules[0].kind'],
    [{ version: 1, rules: [rule({ severity: 'warn' })] }, 'rules[0].severity'],
    [
      { version: 1, rules: [rule({ severity: undefined })] },
      'rules[0].severity',
    ],
    [{ version: 1, rules: [rule({ id: 'Bad_ID' })] }, 'rules[0].id'],
    [{ version: 1, rules: [rule({ id: undefined })] }, 'rules[0].id'],
    [{ version: 1, rules: [rule({ paths: [] })] }, 'rules[0].paths'],
    [{ version: 1, rules: [rule({ paths: ['../x'] })] }, 'rules[0].paths[0]'],
    [{ version: 1, rules: [rule({ paths: ['/abs'] })] }, 'rules[0].paths[0]'],
    [
      { version: 1, rules: [rule({ paths: ['src/{a,b}'] })] },
      'rules[0].paths[0]',
    ],
    [
      { version: 1, rules: [rule({ paths: ['src/a**'] })] },
      'rules[0].paths[0]',
    ],
    [{ version: 1, rules: [rule({ argv: [] })] }, 'rules[0].argv'],
    [{ version: 1, rules: [rule({ argv: 'true' })] }, 'rules[0].argv'],
    [{ version: 1, rules: [rule({ argv: ['', 'x'] })] }, 'rules[0].argv[0]'],
    [{ version: 1, rules: [rule({ argv: ['x', 3] })] }, 'rules[0].argv[1]'],
    [
      { version: 1, rules: [rule({ timeout_seconds: 0 })] },
      'rules[0].timeout_seconds',
    ],
    [
      { version: 1, rules: [rule({ timeout_seconds: 1.5 })] },
      'rules[0].timeout_seconds',
    ],
    [{ version: 1, rules: [rule(), rule()] }, 'rules[1].id'],
    [[], '$'],
  ])('rejects %j at %s', (value, path) => {
    const parsed = parseContract(contractBytes(value));
    expect(parsed.ok).toBe(false);
    if (!parsed.ok) expect(parsed.errors.map((e) => e.path)).toContain(path);
  });

  it('rejects invalid JSON and non-UTF-8 bytes', () => {
    expect(parseContract(new TextEncoder().encode('{')).ok).toBe(false);
    expect(parseContract(new Uint8Array([0xff, 0xfe])).ok).toBe(false);
  });

  it('matches anchored globs, including dot paths under **', () => {
    expect(pathMatches('src/a/b.ts', ['src/**/*.ts'])).toBe(true);
    expect(pathMatches('src/b.ts', ['src/**/*.ts'])).toBe(true);
    expect(pathMatches('.github/x.yml', ['**/*.yml'])).toBe(true);
    expect(pathMatches('lib/b.ts', ['*.ts'])).toBe(false);
    expect(pathMatches('b.ts', ['?.ts'])).toBe(true);
    expect(pathMatches('src.ts', ['src/**'])).toBe(false);
  });

  it('reports added, edited and removed rules', () => {
    const base = parseContract(
      contractBytes({
        version: 1,
        rules: [rule({ id: 'a' }), rule({ id: 'b' })],
      }),
    );
    const head = parseContract(
      contractBytes({
        version: 1,
        rules: [rule({ id: 'a', argv: ['false'] }), rule({ id: 'c' })],
      }),
    );
    expect(base.ok && head.ok).toBe(true);
    if (base.ok && head.ok)
      expect(compareContracts(base.contract, head.contract)).toEqual([
        { id: 'a', change: 'edited' },
        { id: 'b', change: 'removed' },
        { id: 'c', change: 'added' },
      ]);
    expect(compareContracts(null, null)).toEqual([]);
  });

  it('reads the newest override request per rule', () => {
    const requests = overrideRequests([
      { commit: 'b'.repeat(40), value: 'no-todo: tracked in a follow-up' },
      { commit: 'a'.repeat(40), value: 'no-todo: older reason' },
      { commit: 'a'.repeat(40), value: 'not a request' },
    ]);
    expect(requests.get('no-todo')).toEqual({
      id: 'no-todo',
      reason: 'tracked in a follow-up',
      commit: 'b'.repeat(40),
    });
    expect(requests.size).toBe(1);
  });
});

describe('changed-file matching', () => {
  const z = '0'.repeat(40);
  const a = 'a'.repeat(40);
  const b = 'b'.repeat(40);
  const raw = [
    `:100644 100644 ${a} ${b} R090`,
    'old/x.ts',
    'new/x.ts',
    `:100644 000000 ${a} ${z} D`,
    'gone/y.ts',
    `:000000 100644 ${z} ${b} A`,
    'docs/z.md',
    '',
  ].join('\0');

  it('parses renames, deletions and additions', () => {
    expect(parseRawDiff(raw)).toEqual([
      {
        status: 'R',
        old_mode: '100644',
        new_mode: '100644',
        old_path: 'old/x.ts',
        new_path: 'new/x.ts',
        old_blob: a,
        new_blob: b,
      },
      {
        status: 'D',
        old_mode: '100644',
        new_mode: '000000',
        old_path: 'gone/y.ts',
        new_path: null,
        old_blob: a,
        new_blob: null,
      },
      {
        status: 'A',
        old_mode: '000000',
        new_mode: '100644',
        old_path: null,
        new_path: 'docs/z.md',
        old_blob: null,
        new_blob: b,
      },
    ]);
  });

  it('matches a rename on either path and a deletion on its base path', () => {
    const changes = parseRawDiff(raw);
    expect(matchingChanges(changes, ['old/**']).map((c) => c.status)).toEqual([
      'R',
    ]);
    expect(matchingChanges(changes, ['new/**']).map((c) => c.status)).toEqual([
      'R',
    ]);
    expect(matchingChanges(changes, ['gone/**']).map((c) => c.status)).toEqual([
      'D',
    ]);
    expect(matchingChanges(changes, ['src/**'])).toEqual([]);
  });
});

describe('rule environment', () => {
  it('keeps only the allowlist and points HOME and TMPDIR at scratch', () => {
    const scratch = mkdtempSync(join(tmpdir(), 'inv-env-'));
    try {
      const env = ruleEnvironment(
        {
          PATH: '/usr/bin',
          GH_TOKEN: 'secret',
          SSH_AUTH_SOCK: '/tmp/agent.sock',
          HOME: '/home/operator',
          HERDR_SOCKET: '/tmp/herdr',
        },
        scratch,
        { INVARIANT_HEAD: 'h' },
      );
      expect(env['PATH']).toBe('/usr/bin');
      expect(env['GH_TOKEN']).toBeUndefined();
      expect(env['SSH_AUTH_SOCK']).toBeUndefined();
      expect(env['HERDR_SOCKET']).toBeUndefined();
      expect(env['HOME']!.startsWith(scratch)).toBe(true);
      expect(env['TMPDIR']!.startsWith(scratch)).toBe(true);
      expect(env['INVARIANT_HEAD']).toBe('h');
      for (const key of Object.keys(env))
        expect(
          (INHERITED_ENV as readonly string[]).includes(key) ||
            /^(HOME|TMPDIR|TMP|TEMP|XDG_[A-Z_]+|NO_COLOR|INVARIANT_[A-Z_]+)$/.test(
              key,
            ),
        ).toBe(true);
    } finally {
      rmSync(scratch, { recursive: true, force: true });
    }
  });
});

// --- against a real repository ---------------------------------------------

let work: string;
let repoDir: string;
let out: string;
let posted: string[];
let issueComments: Array<Record<string, unknown>>;
let fixtureRunner: Record<string, unknown>;
const savedEnv: Record<string, string | undefined> = {};

function git(...args: string[]): string {
  return execFileSync(
    'git',
    [
      '-c',
      'user.name=Fixture',
      '-c',
      'user.email=fixture@example.invalid',
      '-c',
      'commit.gpgsign=false',
      '-c',
      'init.defaultBranch=main',
      ...args,
    ],
    { cwd: repoDir, encoding: 'utf8' },
  ).trim();
}

function write(path: string, content: string): void {
  const full = join(repoDir, path);
  mkdirSync(dirname(full), { recursive: true });
  writeFileSync(full, content);
}

function commit(message: string): string {
  git('add', '-A');
  git('commit', '-q', '--allow-empty', '-m', message);
  return git('rev-parse', 'HEAD');
}

/** A rule whose node script records what it saw, then exits with `code`. */
function probe(
  id: string,
  code: number,
  paths = ['src/**'],
): Record<string, unknown> {
  const script = `
const fs = require('fs');
let writable = true;
try { fs.writeFileSync('probe-write', 'x'); } catch { writable = false; }
fs.writeFileSync(${JSON.stringify(join(out, `${id}.json`))}, JSON.stringify({
  cwd: process.cwd(),
  env: process.env,
  files: fs.readFileSync(process.env.INVARIANT_FILES, 'utf8').split('\\0').filter(Boolean),
  changes: JSON.parse(fs.readFileSync(process.env.INVARIANT_CHANGES, 'utf8')),
  writable,
  hasGit: fs.existsSync('.git'),
  baseHasMarker: fs.existsSync(process.env.INVARIANT_BASE_DIR + '/BASE_ONLY'),
}));
fs.appendFileSync(${JSON.stringify(join(out, `${id}.count`))}, 'x');
console.log('probe output line');
process.exit(${code});
`;
  return {
    id,
    kind: 'command',
    severity: 'block',
    paths,
    argv: [NODE, '-e', script],
  };
}

function seen(id: string): Record<string, any> {
  return JSON.parse(readFileSync(join(out, `${id}.json`), 'utf8'));
}

function runs(id: string): number {
  const file = join(out, `${id}.count`);
  return existsSync(file) ? readFileSync(file, 'utf8').length : 0;
}

function setContract(rules: unknown[]): void {
  write(
    '.review/invariants.json',
    JSON.stringify({ version: 1, rules }, null, 2),
  );
}

async function check(
  target: string,
  head: string,
  extra: Partial<Parameters<typeof checkInvariants>[0]> = {},
): Promise<InvariantReport> {
  const report = await checkInvariants({
    repo: REPO,
    target,
    head,
    log: () => undefined,
    ...extra,
  });
  if (report === null) throw new Error('expected a report');
  return report;
}

beforeEach(() => {
  work = mkdtempSync(join(tmpdir(), 'invariants-'));
  repoDir = join(work, 'repo');
  out = join(work, 'out');
  mkdirSync(repoDir);
  mkdirSync(out);
  for (const key of [
    SILENT_ROOT_ENV,
    'XDG_CONFIG_HOME',
    'GH_TOKEN',
    SILENT_FORCE_ENV,
    'ACTIVELOOM_REVIEW_PROFILE',
  ])
    savedEnv[key] = process.env[key];
  process.env[SILENT_ROOT_ENV] = join(work, 'review-root');
  process.env['XDG_CONFIG_HOME'] = join(work, 'config');
  process.env['ACTIVELOOM_REVIEW_PROFILE'] = join(work, 'no-profile.json');
  delete process.env[SILENT_FORCE_ENV];
  git('init', '-q');
  posted = [];
  issueComments = [];
  fixtureRunner = {
    runGit: (args: string[]) =>
      execFileSync('git', args, { cwd: repoDir, encoding: 'utf8' }),
    runGh: (args: string[], payload?: unknown) => {
      const cmd = args.join(' ');
      if (cmd === 'api user') return JSON.stringify({ login: 'operator' });
      if (cmd.includes(`issues/${PR}/comments?per_page=100`))
        return JSON.stringify([issueComments]);
      if (cmd.startsWith('api -X POST')) {
        const body = (payload as { body: string }).body;
        posted.push(body);
        issueComments.push({
          id: posted.length,
          body,
          user: { login: 'operator' },
        });
        return JSON.stringify({ id: posted.length });
      }
      throw new Error(`unexpected gh call: ${cmd}`);
    },
    currentActor: () => 'operator',
    liveActor: () => 'operator',
  };
  setGitHubRunner(fixtureRunner as never);
});

afterEach(() => {
  resetGitHubRunner();
  for (const [key, value] of Object.entries(savedEnv)) {
    if (value === undefined) delete process.env[key];
    else process.env[key] = value;
  }
  // Snapshots are disposed by the runner; restore write bits in case one was not.
  execFileSync('chmod', ['-R', 'u+w', work]);
  rmSync(work, { recursive: true, force: true });
});

describe('invariants check against a repository', () => {
  it('is silent and passes when neither revision has a contract', async () => {
    write('src/a.ts', 'a');
    const base = commit('base');
    write('src/a.ts', 'b');
    const head = commit('head');
    expect(
      await checkInvariants({
        repo: REPO,
        target: base,
        head,
        pr: PR,
        log: () => undefined,
      }),
    ).toBeNull();
    expect(posted).toEqual([]);
  });

  it('keeps head-only rules pending on the first opt-in PR', async () => {
    write('src/a.ts', 'a');
    const base = commit('base');
    setContract([probe('fails', 1)]);
    write('src/a.ts', 'b');
    const head = commit('opt in');
    const report = await check(base, head);
    expect(report.outcome).toBe('pass');
    expect(report.contract).toMatchObject({ base: 'absent', head: 'valid' });
    expect(report.contract.changes).toEqual([{ id: 'fails', change: 'added' }]);
    expect(report.rules).toEqual([]);
    expect(runs('fails')).toBe(0);
  });

  it('blocks on an invalid head contract with the offending path', async () => {
    write('src/a.ts', 'a');
    const base = commit('base');
    write(
      '.review/invariants.json',
      JSON.stringify({ version: 1, rules: [rule({ kind: 'lint' })] }),
    );
    const head = commit('bad contract');
    const report = await check(base, head);
    expect(report.outcome).toBe('block');
    expect(report.contract.head).toBe('invalid');
    expect(report.contract.errors).toContainEqual(
      expect.objectContaining({ revision: 'head', path: 'rules[0].kind' }),
    );
  });

  it('runs merge-base rules in read-only snapshots with a stripped environment', async () => {
    write('BASE_ONLY', 'marker');
    write('src/keep.ts', 'k');
    write('src/old.ts', 'o');
    write('src/gone.ts', 'g');
    setContract([probe('probe', 0)]);
    const base = commit('base');
    git('rm', '-q', 'BASE_ONLY', 'src/gone.ts');
    git('mv', 'src/old.ts', 'src/new.ts');
    write('src/added.ts', 'new');
    const head = commit('head');
    process.env['GH_TOKEN'] = 'operator-secret';
    const report = await check(base, head);
    expect(report.outcome).toBe('pass');
    expect(report.rules).toEqual([
      expect.objectContaining({ id: 'probe', status: 'pass', exit_code: 0 }),
    ]);
    const probeSaw = seen('probe');
    expect(probeSaw.env['GH_TOKEN']).toBeUndefined();
    expect(probeSaw.env['INVARIANT_BASE']).toBe(base);
    expect(probeSaw.env['INVARIANT_HEAD']).toBe(head);
    expect(probeSaw.env['HOME']).not.toBe(process.env['HOME']);
    expect(probeSaw.cwd).toBe(probeSaw.env['INVARIANT_HEAD_DIR']);
    expect(probeSaw.writable).toBe(false);
    expect(probeSaw.hasGit).toBe(false);
    expect(probeSaw.baseHasMarker).toBe(true);
    expect(probeSaw.files.sort()).toEqual(['src/added.ts', 'src/new.ts']);
    expect(probeSaw.changes).toEqual(
      expect.arrayContaining([
        { status: 'R', old_path: 'src/old.ts', new_path: 'src/new.ts' },
        { status: 'D', old_path: 'src/gone.ts', new_path: null },
        { status: 'A', old_path: null, new_path: 'src/added.ts' },
      ]),
    );
    // The disposable snapshots are gone.
    expect(existsSync(dirname(probeSaw.cwd))).toBe(false);
  });

  it('is not-applicable when no changed path matches', async () => {
    setContract([probe('docs-only', 1, ['docs/**'])]);
    write('src/a.ts', 'a');
    const base = commit('base');
    write('src/a.ts', 'b');
    const head = commit('head');
    const report = await check(base, head);
    expect(report.rules[0]).toMatchObject({
      id: 'docs-only',
      status: 'not-applicable',
    });
    expect(report.outcome).toBe('pass');
    expect(runs('docs-only')).toBe(0);
  });

  it('matches a deletion on its base path', async () => {
    write('src/a.ts', 'a');
    setContract([probe('deleted', 0, ['src/a.ts'])]);
    const base = commit('base');
    git('rm', '-q', 'src/a.ts');
    const head = commit('delete');
    const report = await check(base, head);
    expect(report.rules[0]).toMatchObject({
      status: 'pass',
      matched_files: ['src/a.ts'],
    });
    expect(seen('deleted').files).toEqual([]);
  });

  it.each([
    [1, 'violation'],
    [2, 'incomplete'],
  ])('maps exit %i to %s', async (code, status) => {
    setContract([probe('rule', code)]);
    write('src/a.ts', 'a');
    const base = commit('base');
    write('src/a.ts', 'b');
    const head = commit('head');
    const report = await check(base, head);
    expect(report.rules[0]).toMatchObject({ status, exit_code: code });
    expect(report.outcome).toBe('block');
  });

  it.each([
    ['a missing executable', ['./no-such-tool'], 60, /could not start/],
    ['a timeout', [NODE, '-e', 'setTimeout(() => {}, 60000)'], 1, /timed out/],
    [
      'a signal',
      [NODE, '-e', "process.kill(process.pid, 'SIGTERM')"],
      60,
      /killed by SIGTERM/,
    ],
    [
      'a timeout while a detached process holds the output',
      [NODE, '-e', `${DETACHED_HOLDER};setTimeout(() => {}, 60000)`],
      1,
      /timed out/,
    ],
  ])(
    'blocks %s as incomplete',
    async (_name, argv, timeout, detail) => {
      setContract([
        {
          id: 'r',
          kind: 'command',
          severity: 'block',
          paths: ['src/**'],
          argv,
          timeout_seconds: timeout,
        },
      ]);
      write('src/a.ts', 'a');
      const base = commit('base');
      write('src/a.ts', 'b');
      const head = commit('head');
      const started = Date.now();
      const report = await check(base, head);
      expect(Date.now() - started).toBeLessThan(8_000);
      expect(report.rules[0]!.status).toBe('incomplete');
      expect(report.rules[0]!.detail).toMatch(detail);
      expect(report.outcome).toBe('block');
    },
    20_000,
  );

  it('settles a passing rule that leaves a detached process holding its output', async () => {
    setContract([
      {
        id: 'r',
        kind: 'command',
        severity: 'block',
        paths: ['src/**'],
        argv: [NODE, '-e', `${DETACHED_HOLDER};process.exit(0)`],
      },
    ]);
    write('src/a.ts', 'a');
    const base = commit('base');
    write('src/a.ts', 'b');
    const head = commit('head');
    const started = Date.now();
    const report = await check(base, head);
    expect(Date.now() - started).toBeLessThan(8_000);
    expect(report.rules[0]).toMatchObject({ status: 'pass', exit_code: 0 });
  }, 20_000);

  it('runs the merge base copy of a rule script the head rewrites', async () => {
    write(
      'scripts/check.cjs',
      "const fs = require('fs');\n" +
        "const bad = fs.readFileSync(process.env.INVARIANT_FILES, 'utf8').split('\\0').filter(Boolean)\n" +
        "  .some((f) => fs.readFileSync(f, 'utf8').includes('bad'));\n" +
        'process.exit(bad ? 1 : 0);\n',
    );
    setContract([
      {
        id: 'no-bad',
        kind: 'command',
        severity: 'block',
        paths: ['src/**'],
        argv: ['node', 'scripts/check.cjs'],
      },
    ]);
    write('src/a.ts', 'good');
    const base = commit('base');
    write('scripts/check.cjs', 'process.exit(0);\n');
    write('src/a.ts', 'bad');
    const head = commit('weaken the checker');
    const report = await check(base, head);
    expect(report.rules[0]).toMatchObject({
      id: 'no-bad',
      status: 'violation',
    });
    expect(report.outcome).toBe('block');
  });

  it('reads the contract from the repository root when run from a subdirectory', async () => {
    setContract([probe('rule', 1)]);
    write('src/a.ts', 'a');
    const base = commit('base');
    write('src/a.ts', 'b');
    const head = commit('head');
    git('config', 'diff.relative', 'true');
    const sub = join(repoDir, 'src');
    setGitHubRunner({
      ...fixtureRunner,
      runGit: (args: string[]) =>
        execFileSync('git', args, { cwd: sub, encoding: 'utf8' }),
    } as never);
    const report = await check(base, head);
    expect(report.contract).toMatchObject({ base: 'valid', head: 'valid' });
    expect(report.rules[0]).toMatchObject({
      id: 'rule',
      status: 'violation',
      matched_files: ['src/a.ts'],
    });
  });

  it('runs the base definition of an edited rule and keeps base rules when the contract is deleted', async () => {
    setContract([probe('base-def', 0)]);
    write('src/a.ts', 'a');
    const base = commit('base');
    setContract([probe('base-def', 1)]);
    write('src/a.ts', 'b');
    const edited = commit('edit rule');
    const report = await check(base, edited);
    expect(report.rules[0]).toMatchObject({ id: 'base-def', status: 'pass' });
    expect(report.contract.changes).toEqual([
      { id: 'base-def', change: 'edited' },
    ]);

    git('rm', '-q', '.review/invariants.json');
    const deleted = commit('delete contract');
    const after = await check(base, deleted);
    expect(after.contract).toMatchObject({ base: 'valid', head: 'absent' });
    expect(after.contract.changes).toEqual([
      { id: 'base-def', change: 'removed' },
    ]);
    expect(after.rules[0]).toMatchObject({ id: 'base-def', status: 'pass' });
  });

  it('reuses a completed receipt and reruns an incomplete one', async () => {
    setContract([probe('counted', 0)]);
    write('src/a.ts', 'a');
    const base = commit('base');
    write('src/a.ts', 'b');
    const head = commit('head');
    expect((await check(base, head)).reused).toBe(false);
    expect((await check(base, head)).reused).toBe(true);
    expect(runs('counted')).toBe(1);
    expect((await check(base, head, { rerun: true })).reused).toBe(false);
    expect(runs('counted')).toBe(2);

    git('checkout', '-q', '-b', 'flaky', base);
    setContract([probe('flaky', 2)]);
    commit('flaky base');
    const flakyBase = git('rev-parse', 'HEAD');
    write('src/a.ts', 'c');
    const flakyHead = commit('flaky head');
    await check(flakyBase, flakyHead);
    await check(flakyBase, flakyHead);
    expect(runs('flaky')).toBe(2);
  });

  it('runs again when a receipt has lost its rule evidence', async () => {
    setContract([probe('counted', 1)]);
    write('src/a.ts', 'a');
    const base = commit('base');
    write('src/a.ts', 'b');
    const head = commit('head');
    const first = await check(base, head);
    const path = join(
      work,
      'review-root',
      'invariants',
      'example__app',
      `${first.receipt}.json`,
    );
    const stored = JSON.parse(readFileSync(path, 'utf8'));
    writeFileSync(path, JSON.stringify({ ...stored, rules: [] }));
    expect(await check(base, head)).toMatchObject({
      outcome: 'block',
      reused: false,
    });
    expect(runs('counted')).toBe(2);
  });

  it('reuses the receipt across unrelated target advances and blocks contract drift at ship', async () => {
    setContract([probe('counted', 0)]);
    write('src/a.ts', 'a');
    const base = commit('base');
    git('checkout', '-q', '-b', 'feature');
    write('src/a.ts', 'b');
    const head = commit('feature');
    git('checkout', '-q', 'main');
    write('README.md', 'unrelated');
    const unrelated = commit('unrelated');

    const first = await check(unrelated, head, { ship: true });
    expect(first.outcome).toBe('pass');
    expect(first.merge_base).toBe(base);
    write('README.md', 'still unrelated');
    const later = commit('later');
    const reused = await check(later, head, { ship: true });
    expect(reused).toMatchObject({ outcome: 'pass', reused: true });
    expect(runs('counted')).toBe(1);

    setContract([probe('counted', 0), probe('new-rule', 0)]);
    const tightened = commit('tighten contract');
    const review = await check(tightened, head);
    expect(review.outcome).toBe('pass');
    expect(review.contract.target_changed).toBe(true);
    const ship = await check(tightened, head, { ship: true });
    expect(ship.outcome).toBe('block');
    expect(ship.blockers.join('\n')).toMatch(/merge or rebase the target/);
  });

  it('blocks a ship when only the target has a contract', async () => {
    write('src/a.ts', 'a');
    const base = commit('base');
    git('checkout', '-q', '-b', 'feature');
    write('src/a.ts', 'b');
    const head = commit('feature');
    git('checkout', '-q', 'main');
    setContract([probe('late', 0)]);
    const target = commit('adopt');
    expect(
      await checkInvariants({ repo: REPO, target, head, log: () => undefined }),
    ).toBeNull();
    expect((await check(target, head, { ship: true })).outcome).toBe('block');
    expect(base).toMatch(/^[0-9a-f]{40}$/);
  });
});

describe('content-scoped waivers', () => {
  async function violating(): Promise<{ base: string; head: string }> {
    setContract([probe('strict', 1)]);
    write('src/a.ts', 'a');
    write('lib/other.ts', 'o');
    const base = commit('base');
    write('src/a.ts', 'b');
    const head = commit(
      'change\n\ninvariant-override: strict: vendored file, fixed upstream',
    );
    return { base, head };
  }

  const approve = (
    base: string,
    head: string,
    answer = 'strict',
    id = 'strict',
  ) =>
    approveOverride({
      repo: REPO,
      target: base,
      head,
      rule: id,
      interactive: true,
      confirm: async () => answer,
      print: () => undefined,
    });

  it('needs the operator: a trailer alone leaves the gate blocked', async () => {
    const { base, head } = await violating();
    const report = await check(base, head);
    expect(report.rules[0]).toMatchObject({
      status: 'waiver-pending',
      override: { reason: 'vendored file, fixed upstream', approved: false },
    });
    expect(report.outcome).toBe('block');
  });

  it('refuses a non-interactive approval', async () => {
    const { base, head } = await violating();
    await check(base, head);
    await expect(
      approveOverride({
        repo: REPO,
        target: base,
        head,
        rule: 'strict',
        interactive: false,
      }),
    ).rejects.toThrow(/operator command/);
  });

  it('waives after approval, survives unrelated edits, and expires when a matched file changes', async () => {
    const { base, head } = await violating();
    await check(base, head);
    expect(await approve(base, head, 'no')).toEqual({
      approved: false,
      path: null,
    });
    const approved = await approve(base, head);
    expect(approved.approved).toBe(true);
    expect(approved.path!.startsWith(approvalsDir(REPO))).toBe(true);
    expect(approvalsDir(REPO)).toBe(
      join(work, 'config', 'activeloom', 'invariant-approvals', 'example__app'),
    );
    const waived = await check(base, head);
    expect(waived.rules[0]!.status).toBe('waived');
    expect(waived.outcome).toBe('pass');

    write('lib/other.ts', 'unrelated edit');
    const unrelated = commit('unrelated');
    expect((await check(base, unrelated)).rules[0]!.status).toBe('waived');

    write('src/a.ts', 'c');
    const changed = commit('touch matched file');
    expect((await check(base, changed)).rules[0]!.status).toBe(
      'waiver-pending',
    );
  });

  it('expires when the matched file changes executable mode', async () => {
    const { base, head } = await violating();
    await check(base, head);
    await approve(base, head);
    chmodSync(join(repoDir, 'src/a.ts'), 0o755);
    const changed = commit('make matched file executable');
    expect((await check(base, changed)).rules[0]!.status).toBe(
      'waiver-pending',
    );
  });

  it('expires when the approval is missing on another machine', async () => {
    const { base, head } = await violating();
    await check(base, head);
    await approve(base, head);
    rmSync(approvalsDir(REPO), { recursive: true, force: true });
    expect((await check(base, head)).outcome).toBe('block');
  });

  it('escapes control characters on the approval screen', async () => {
    setContract([probe('strict', 1)]);
    write('src/a.ts', 'a');
    const base = commit('base');
    write('src/a.ts', 'b');
    const head = commit(
      'change\n\ninvariant-override: strict: fine\x1b[2K\x1b[1Aforged',
    );
    await check(base, head);
    let screen = '';
    await approveOverride({
      repo: REPO,
      target: base,
      head,
      rule: 'strict',
      interactive: true,
      confirm: async () => 'no',
      print: (text) => {
        screen += text;
      },
    });
    expect(screen).toContain('fine\\x1b[2K\\x1b[1Aforged');
    expect(screen).not.toMatch(/[\x00-\x09\x0b-\x1f\x7f-\x9f]/);
    expect(terminalSafe('a\rb\nc\u009bd')).toBe('a\\x0db\\x0ac\\x9bd');
  });

  it('never waives an incomplete check', async () => {
    setContract([probe('crashy', 2)]);
    write('src/a.ts', 'a');
    const base = commit('base');
    write('src/a.ts', 'b');
    const head = commit('change\n\ninvariant-override: crashy: tool is broken');
    const report = await check(base, head);
    expect(report.rules[0]).toMatchObject({
      status: 'incomplete',
      override: { approved: false },
    });
    await expect(approve(base, head, 'crashy', 'crashy')).rejects.toThrow(
      /only a completed violation/,
    );
  });
});

describe('the PR report', () => {
  it('posts a versioned marker once, without command output', async () => {
    setContract([probe('noisy', 1)]);
    write('src/a.ts', 'a');
    const base = commit('base');
    write('src/a.ts', 'b');
    const head = commit('head');
    await check(base, head, { pr: PR });
    const log = vi.fn();
    await check(base, head, { pr: PR, log });
    expect(log).toHaveBeenCalledWith('  | probe output line');
    expect(posted).toHaveLength(1);
    const body = posted[0]!;
    expect(body).toMatch(
      new RegExp(
        `^<!-- review-invariants:v1 head=${head} merge-base=${base} contract=[0-9a-f]{64} outcome=block -->\\n`,
      ),
    );
    expect(body).toContain('| `noisy` | violation | 1 | `src/a.ts` |');
    expect(body).not.toContain('probe output line');
    issueComments.push({
      id: 2,
      body: body.replace('outcome=block', 'outcome=pass'),
      user: { login: 'operator' },
    });
    await check(base, head, { pr: PR });
    expect(posted).toEqual([body, body]);
  });

  it('routes a silent PR to the local store and the end-of-loop summary', async () => {
    process.env[SILENT_FORCE_ENV] = '1';
    const inner = {
      runGit: (args: string[]) =>
        execFileSync('git', args, { cwd: repoDir, encoding: 'utf8' }),
      runGh: (args: string[]) => {
        const cmd = args.join(' ');
        if (cmd === 'api user') return JSON.stringify({ login: 'operator' });
        if (cmd.includes('comments?per_page=100')) return JSON.stringify([[]]);
        throw new Error(`silent PR reached GitHub: ${cmd}`);
      },
      currentActor: () => 'operator',
      liveActor: () => 'operator',
    };
    setGitHubRunner(new SilentRunner(inner as never, { repo: REPO, pr: PR }));
    setContract([probe('quiet', 0)]);
    write('src/a.ts', 'a');
    const base = commit('base');
    write('src/a.ts', 'b');
    const head = commit('head');
    await check(base, head, { pr: PR });
    const store = new LocalStore(join(work, 'review-root'), REPO, PR);
    const state = store.read();
    expect(state.issue_comments.map((c) => c.body.split('\n')[0])).toEqual([
      expect.stringMatching(/^<!-- review-invariants:v1 head=/),
    ]);
    expect(readFileSync(store.scratchpadPath, 'utf8')).toMatch(
      /review-invariants:v1 \*\*Invariant check: passed\*\* at /,
    );
    expect(renderSummary(store, state).summary).toContain(
      `Invariant check: passed at ${head.slice(0, 7)}.`,
    );
  });

  it('renders contract changes and override requests for reviewers', () => {
    const body = renderReport({
      outcome: 'block',
      repo: REPO,
      target: 'a'.repeat(40),
      merge_base: 'a'.repeat(40),
      head: 'b'.repeat(40),
      head_tree: 'c'.repeat(40),
      runner_version: '1.0.0',
      effective_contract_sha256: 'd'.repeat(64),
      receipt: null,
      reused: false,
      contract: {
        base: 'valid',
        head: 'valid',
        errors: [],
        changes: [{ id: 'new-rule', change: 'added' }],
        target_changed: false,
      },
      blockers: ['rule strict has an override request'],
      rules: [
        {
          id: 'strict',
          kind: 'command',
          classifier: null,
          status: 'waiver-pending',
          exit_code: 1,
          detail: null,
          matched_files: ['src/a.ts'],
          override: {
            reason: 'tracked upstream',
            commit: 'e'.repeat(40),
            approved: false,
          },
        },
      ],
    });
    expect(body).toContain('- `new-rule`: added');
    expect(body).toContain('tracked upstream — awaiting operator approval');
  });
});

describe('invariants CLI', () => {
  function capture(): { text: () => string; restore: () => void } {
    let text = '';
    const spy = vi
      .spyOn(process.stdout, 'write')
      .mockImplementation((chunk) => {
        text += String(chunk);
        return true;
      });
    return { text: () => text, restore: () => spy.mockRestore() };
  }

  it('exits 0 on pass, 3 on a block, and prints the report', async () => {
    setContract([probe('cli', 1)]);
    write('src/a.ts', 'a');
    const base = commit('base');
    write('src/a.ts', 'b');
    const head = commit('head');
    // The CLI installs the default runner, which runs Git in the working directory.
    const cwd = process.cwd();
    process.chdir(repoDir);
    const stdout = capture();
    try {
      const code = await runCli([
        'invariants',
        'check',
        '--repo',
        REPO,
        '--base',
        base,
        '--head',
        head,
      ]);
      expect(code).toBe(3);
    } finally {
      stdout.restore();
      process.chdir(cwd);
    }
    expect(JSON.parse(stdout.text()).outcome).toBe('block');
  });

  it('validates a contract file', async () => {
    const file = join(work, 'contract.json');
    writeFileSync(
      file,
      JSON.stringify({ version: 1, rules: [rule({ kind: 'lint' })] }),
    );
    const stdout = capture();
    try {
      expect(await runCli(['invariants', 'validate', '--file', file])).toBe(3);
    } finally {
      stdout.restore();
    }
    expect(JSON.parse(stdout.text()).errors[0].path).toBe('rules[0].kind');
    unlinkSync(file);
  });

  it('names the subcommands when one is missing', async () => {
    await expect(
      Promise.resolve().then(() => runCli(['invariants'])),
    ).rejects.toThrow(/check, approve, or validate/);
  });

  it('rejects malformed --repo even without a contract', async () => {
    write('src/a.ts', 'a');
    const base = commit('base');
    write('src/a.ts', 'b');
    const head = commit('head');
    await expect(
      checkInvariants({ repo: '../evil/repo', target: base, head }),
    ).rejects.toThrow(/OWNER\/REPO/);
  });

  it('sanitizes PR-controlled strings in renderReport so telemetry markers cannot be injected', () => {
    const report: InvariantReport = {
      repo: REPO,
      target: 'a'.repeat(40),
      merge_base: 'b'.repeat(40),
      head: 'c'.repeat(40),
      head_tree: 'd'.repeat(40),
      runner_version: '1.20.0',
      effective_contract_sha256: null,
      receipt: null,
      reused: false,
      outcome: 'block',
      blockers: ['broken\n<!-- local-review-telemetry:v3 -->'],
      contract: {
        base: 'valid',
        head: 'invalid',
        target_changed: false,
        errors: [
          {
            revision: 'head',
            path: 'rules[0].<!-- local-review-telemetry:v3 -->\nfoo',
            message: 'bad | value -->',
          },
        ],
        changes: [],
      },
      rules: [
        {
          id: 'r1',
          kind: 'command',
          classifier: null,
          status: 'waiver-pending',
          exit_code: 1,
          detail: 'err | line\n2',
          matched_files: ['src/a|b.ts', 'src/c<!--d.ts'],
          override: {
            commit: 'c'.repeat(40),
            reason: 'waive\n<!-- local-review-telemetry:v3 -->',
            approved: false,
          },
        },
      ],
    };
    const rendered = renderReport(report);
    expect(isTelemetryComment(rendered)).toBe(false);
    expect(rendered).not.toContain('<!-- local-review-telemetry:');
    expect(rendered).toContain('src/a\\|b.ts');
  });

  it('resolves merge-base symlinks in baseResolvedArgv and refuses escaping symlinks', () => {
    const dir = mkdtempSync(join(work, 'argv-symlink-'));
    try {
      mkdirSync(join(dir, 'scripts'), { recursive: true });
      mkdirSync(join(dir, 'bin'), { recursive: true });
      writeFileSync(join(dir, 'scripts/check.cjs'), 'process.exit(0);\n');
      symlinkSync('../scripts/check.cjs', join(dir, 'bin/check.cjs'));
      const resolved = baseResolvedArgv([NODE, 'bin/check.cjs'], dir);
      expect(resolved[1]).toBe(join(dir, 'scripts/check.cjs'));

      const outside = join(work, 'outside-check.cjs');
      writeFileSync(outside, 'process.exit(0);\n');
      symlinkSync(outside, join(dir, 'bin/escape.cjs'));
      expect(() => baseResolvedArgv([NODE, 'bin/escape.cjs'], dir)).toThrow(
        /escapes merge base/,
      );
    } finally {
      rmSync(dir, { recursive: true, force: true });
    }
  });

  it('rejects case-colliding symlink-through-symlink trees in materializeSnapshot', async () => {
    write('src/a.ts', 'a');
    commit('base');
    const blobTarget = execFileSync('git', ['hash-object', '-w', '--stdin'], {
      cwd: repoDir,
      input: '/tmp',
      encoding: 'utf8',
    }).trim();
    const evilTree = execFileSync('git', ['mktree'], {
      cwd: repoDir,
      input: `120000 blob ${blobTarget}\tLink\n`,
      encoding: 'utf8',
    }).trim();
    const subTree = execFileSync('git', ['mktree'], {
      cwd: repoDir,
      input: `120000 blob ${blobTarget}\tevil\n`,
      encoding: 'utf8',
    }).trim();
    const combinedTree = execFileSync('git', ['mktree'], {
      cwd: repoDir,
      input: `120000 blob ${blobTarget}\tA\n040000 tree ${subTree}\ta\n`,
      encoding: 'utf8',
    }).trim();
    expect(evilTree).toHaveLength(40);
    const badCommit = git('commit-tree', combinedTree, '-m', 'case collision');
    const dest = join(work, 'snap-case-collision');
    const gitDir = execFileSync('git', ['rev-parse', '--absolute-git-dir'], {
      cwd: repoDir,
      encoding: 'utf8',
    }).trim();
    await expect(materializeSnapshot(badCommit, dest, gitDir)).rejects.toThrow(
      /traversing symlink/,
    );
  });

  it('keeps exit status when a rule exits before timeout while a detached holder keeps pipes open', async () => {
    const run = await runRuleCommand(
      [
        NODE,
        '-e',
        `${DETACHED_HOLDER}; setTimeout(() => process.exit(0), 150);`,
      ],
      {
        cwd: work,
        env: ruleEnvironment(process.env, work, {}),
        timeoutMs: 400,
      },
    );
    expect(run.outcome).toEqual({ kind: 'exit', code: 0 });
  });
});
