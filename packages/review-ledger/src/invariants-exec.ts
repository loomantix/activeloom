/**
 * Invariant execution: the audited exception to this package's
 * "network only through gh, subprocesses only git" architecture
 * (see `__tests__/network-boundary.test.ts`).
 *
 * It does exactly five things: read Git objects, materialize a read-only
 * snapshot of one commit's tree, run one rule's argv without a shell in such a
 * snapshot with a stripped environment, diff two private files with Git, and
 * run the configured classifier checker CLI (an argv the classifier module
 * builds, never one from the contract) with its input on stdin. It opens no
 * network route of its own; the checker CLI reaches its own model provider.
 * OS-level network and filesystem containment is not provided here; a rule
 * command keeps the operator's network and can read outside the snapshot.
 * That is a documented, deliberate deferral.
 */

import { execFileSync, spawn } from 'node:child_process';
import {
  chmodSync,
  lstatSync,
  mkdirSync,
  mkdtempSync,
  readdirSync,
  realpathSync,
  rmSync,
  statSync,
  symlinkSync,
  writeFileSync,
} from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve, sep } from 'node:path';
import { fail } from './errors.js';

export const OUTPUT_TAIL_LINES = 40;
const TAIL_BYTES = 64 * 1024;
/** How long output may keep arriving after the command exits or times out. */
const PIPE_GRACE_MS = 1000;
const GIT_MAX_BUFFER = 64 * 1024 * 1024;

/** Environment variables a rule command inherits; everything else is dropped. */
export const INHERITED_ENV = [
  'PATH',
  'LANG',
  'LANGUAGE',
  'LC_ALL',
  'LC_CTYPE',
  'LC_MESSAGES',
  'TZ',
  'SYSTEMROOT',
  'WINDIR',
  'PATHEXT',
  'COMSPEC',
] as const;

/** Read a Git object's bytes; `gitDir` is the repository's absolute Git directory. */
export function gitBlobBytes(oid: string, gitDir: string): Buffer {
  if (!/^[0-9a-f]{40}$/.test(oid)) fail('invalid blob id');
  return execFileSync('git', ['cat-file', 'blob', oid], {
    cwd: gitDir,
    stdio: ['ignore', 'pipe', 'pipe'],
    maxBuffer: GIT_MAX_BUFFER,
  });
}

export function gitBlobSize(oid: string, gitDir: string): number {
  if (!/^[0-9a-f]{40}$/.test(oid)) fail('invalid blob id');
  const size = execFileSync('git', ['cat-file', '-s', oid], {
    cwd: gitDir,
    encoding: 'utf8',
  }).trim();
  if (!/^\d+$/.test(size)) fail('invalid blob size');
  return Number(size);
}

interface TreeEntry {
  mode: string;
  type: string;
  oid: string;
  path: string;
}

function treeEntries(commit: string, gitDir: string): TreeEntry[] {
  const out = execFileSync(
    'git',
    ['ls-tree', '-r', '-z', '--full-tree', commit],
    {
      cwd: gitDir,
      encoding: 'utf8',
      stdio: ['ignore', 'pipe', 'pipe'],
      maxBuffer: GIT_MAX_BUFFER,
    },
  );
  return out
    .split('\0')
    .filter((line) => line.length > 0)
    .map((line) => {
      const tab = line.indexOf('\t');
      const [mode, type, oid] = line.slice(0, tab).split(' ') as [
        string,
        string,
        string,
      ];
      return { mode, type, oid, path: line.slice(tab + 1) };
    });
}

function safeTarget(root: string, path: string): string {
  const segments = path.split('/');
  if (
    path.length === 0 ||
    path.startsWith('/') ||
    segments.some((s) => s === '' || s === '.' || s === '..' || s === '.git')
  )
    fail(`refusing unsafe tree path in snapshot: ${JSON.stringify(path)}`);
  const absRoot = resolve(root);
  const target = resolve(absRoot, ...segments);
  if (!target.startsWith(absRoot + sep)) fail('tree path escapes the snapshot');
  return target;
}

/**
 * Stream blob contents with one `git cat-file --batch` process, in the order
 * requested, handing each object to `sink`.
 */
function streamBlobs(
  oids: string[],
  gitDir: string,
  sink: (oid: string, bytes: Buffer) => void,
): Promise<void> {
  return new Promise((done, reject) => {
    if (oids.length === 0) {
      done();
      return;
    }
    const child = spawn('git', ['cat-file', '--batch'], {
      cwd: gitDir,
      stdio: ['pipe', 'pipe', 'pipe'],
      shell: false,
    });
    let pending: Buffer = Buffer.alloc(0);
    let index = 0;
    let error: Error | null = null;
    let stderr = '';
    child.stdin.on('error', () => {
      // Ignore EPIPE when git exits early or is killed before stdin drains.
    });
    child.stderr.on('data', (chunk: Buffer) => {
      if (stderr.length < 4096) stderr += chunk.toString('utf8');
    });
    child.stdout.on('data', (chunk: Buffer) => {
      if (error !== null) return;
      pending = pending.length === 0 ? chunk : Buffer.concat([pending, chunk]);
      try {
        for (;;) {
          const newline = pending.indexOf(0x0a);
          if (newline < 0) break;
          const header = pending.subarray(0, newline).toString('utf8');
          const match = /^([0-9a-f]{40}) blob (\d+)$/.exec(header);
          if (!match)
            throw new Error(`unexpected git object header: ${header}`);
          const size = Number(match[2]);
          if (pending.length < newline + 1 + size + 1) break;
          const bytes = pending.subarray(newline + 1, newline + 1 + size);
          if (match[1] !== oids[index])
            throw new Error('git returned objects out of order');
          sink(match[1]!, Buffer.from(bytes));
          index += 1;
          pending = pending.subarray(newline + 1 + size + 1);
        }
      } catch (caught) {
        error = caught as Error;
        child.kill('SIGKILL');
      }
    });
    child.on('error', reject);
    child.on('close', (code) => {
      if (error) reject(error);
      else if (code !== 0 || index !== oids.length)
        reject(
          new Error(`git cat-file failed: ${stderr.trim() || `exit ${code}`}`),
        );
      else done();
    });
    child.stdin.end(oids.join('\n') + '\n');
  });
}

function setTreeMode(root: string, writable: boolean): void {
  const walk = (dir: string): void => {
    if (writable) chmodSync(dir, 0o700);
    for (const entry of readdirSync(dir, { withFileTypes: true })) {
      const full = join(dir, entry.name);
      if (entry.isDirectory()) walk(full);
      else if (entry.isFile() && !writable) {
        const exec = (lstatSync(full).mode & 0o100) !== 0;
        chmodSync(full, exec ? 0o555 : 0o444);
      }
    }
    if (!writable) chmodSync(dir, 0o555);
  };
  walk(root);
}

/**
 * Write `commit`'s tree into a new empty directory `root` from Git objects
 * alone (no `.git`, no checkout filters), then make it read-only.
 */
export async function materializeSnapshot(
  commit: string,
  root: string,
  gitDir: string,
): Promise<void> {
  mkdirSync(root, { recursive: false, mode: 0o700 });
  const entries = treeEntries(commit, gitDir);
  const files = new Map<string, TreeEntry[]>();
  const links: TreeEntry[] = [];
  const seenFolded = new Set<string>();
  const symlinkFolded = new Set<string>();
  for (const entry of entries) {
    safeTarget(root, entry.path);
    const folded = entry.path.toLowerCase();
    if (seenFolded.has(folded))
      fail(
        `refusing case-colliding tree path in snapshot: ${JSON.stringify(entry.path)}`,
      );
    seenFolded.add(folded);
    if (entry.type === 'blob' && entry.mode === '120000')
      symlinkFolded.add(folded);
  }
  for (const entry of entries) {
    const parts = entry.path.toLowerCase().split('/');
    for (let i = 1; i < parts.length; i += 1) {
      if (symlinkFolded.has(parts.slice(0, i).join('/')))
        fail(
          `refusing tree path traversing symlink in snapshot: ${JSON.stringify(entry.path)}`,
        );
    }
    const target = safeTarget(root, entry.path);
    if (entry.type === 'commit') {
      mkdirSync(target, { recursive: true, mode: 0o700 });
      continue;
    }
    if (entry.type !== 'blob') fail(`unexpected tree entry type ${entry.type}`);
    if (entry.mode === '120000') links.push(entry);
    else {
      const list = files.get(entry.oid) ?? [];
      list.push(entry);
      files.set(entry.oid, list);
    }
  }
  const linkOids = new Set(links.map((l) => l.oid));
  const linkTargets = new Map<string, string>();
  const wanted = [...new Set([...files.keys(), ...linkOids])];
  await streamBlobs(wanted, gitDir, (oid, bytes) => {
    for (const entry of files.get(oid) ?? []) {
      const target = safeTarget(root, entry.path);
      mkdirSync(join(target, '..'), { recursive: true, mode: 0o700 });
      writeFileSync(target, bytes, {
        flag: 'wx',
        mode: entry.mode === '100755' ? 0o700 : 0o600,
      });
    }
    if (linkOids.has(oid)) linkTargets.set(oid, bytes.toString('utf8'));
  });
  // Links last, so no file write can pass through a link made earlier.
  const absRoot = resolve(root);
  for (const entry of links) {
    const target = safeTarget(absRoot, entry.path);
    const segments = entry.path.split('/');
    let cur = absRoot;
    for (let i = 0; i < segments.length - 1; i += 1) {
      cur = join(cur, segments[i]!);
      let existing;
      try {
        existing = lstatSync(cur);
      } catch {
        mkdirSync(cur, { mode: 0o700 });
        continue;
      }
      if (existing.isSymbolicLink())
        fail(
          `refusing symlink creation through symlink ancestor: ${JSON.stringify(entry.path)}`,
        );
    }
    symlinkSync(linkTargets.get(entry.oid)!, target);
  }
  setTreeMode(root, false);
}

/**
 * Pin a rule's own code to the merge base. The command runs in the head
 * snapshot, so a relative argv path such as `scripts/check.mjs` would
 * otherwise execute the head's copy, which the change under review can
 * rewrite. An argument naming a regular file tracked at the merge base
 * resolves to that snapshot instead. A bare program name (argv[0] with no
 * slash) stays a PATH lookup; options, absolute paths and paths that are
 * absent at the merge base are unchanged. Data arguments that exist at the
 * merge base resolve there too, and directories are never pinned: rules read
 * head content through INVARIANT_FILES / INVARIANT_HEAD_DIR (see the
 * learning-loop doc's "How a rule runs").
 */
export function baseResolvedArgv(
  argv: readonly string[],
  baseDir: string,
): string[] {
  return argv.map((arg, index) => {
    if (arg.length === 0 || arg.startsWith('-') || arg.startsWith('/'))
      return arg;
    if (index === 0 && !arg.includes('/')) return arg;
    const segments = arg.split('/').filter((s) => s !== '' && s !== '.');
    if (segments.length === 0 || segments.some((s) => s === '..')) return arg;
    const candidate = join(baseDir, ...segments);
    let stat;
    try {
      stat = lstatSync(candidate);
    } catch {
      return arg;
    }
    if (stat.isFile()) return candidate;
    if (stat.isSymbolicLink()) {
      const realBase = realpathSync(baseDir);
      let realTarget: string;
      try {
        realTarget = realpathSync(candidate);
      } catch {
        fail(`rule argument symlink is broken at merge base: ${arg}`);
      }
      if (!realTarget.startsWith(realBase + sep))
        fail(`rule argument symlink escapes merge base: ${arg}`);
      if (!statSync(realTarget).isFile())
        fail(`rule argument symlink does not point to a regular file: ${arg}`);
      return realTarget;
    }
    return arg;
  });
}

/** A disposable working area: two snapshots plus writable scratch space. */
export interface Workspace {
  root: string;
  baseDir: string;
  headDir: string;
  scratch: string;
  dispose(): void;
}

export async function createWorkspace(
  base: string,
  head: string,
  gitDir: string,
): Promise<Workspace> {
  const root = mkdtempSync(join(tmpdir(), 'review-invariants-'));
  const dispose = (): void => {
    try {
      setTreeMode(root, true);
    } catch {
      // Removal below still reports a real problem.
    }
    rmSync(root, { recursive: true, force: true });
  };
  try {
    const baseDir = join(root, 'base');
    const headDir = join(root, 'head');
    const scratch = join(root, 'scratch');
    mkdirSync(scratch, { mode: 0o700 });
    await materializeSnapshot(base, baseDir, gitDir);
    await materializeSnapshot(head, headDir, gitDir);
    return { root, baseDir, headDir, scratch, dispose };
  } catch (error) {
    dispose();
    throw error;
  }
}

/** The environment one rule runs with: an allowlist plus private scratch. */
export function ruleEnvironment(
  source: NodeJS.ProcessEnv,
  scratch: string,
  extra: Record<string, string>,
): Record<string, string> {
  const env: Record<string, string> = {};
  for (const name of INHERITED_ENV) {
    const value = source[name];
    if (value !== undefined) env[name] = value;
  }
  const home = join(scratch, 'home');
  const tmp = join(scratch, 'tmp');
  mkdirSync(home, { recursive: true, mode: 0o700 });
  mkdirSync(tmp, { recursive: true, mode: 0o700 });
  return {
    ...env,
    HOME: home,
    TMPDIR: tmp,
    TMP: tmp,
    TEMP: tmp,
    XDG_CONFIG_HOME: join(home, '.config'),
    XDG_CACHE_HOME: join(home, '.cache'),
    XDG_DATA_HOME: join(home, '.local', 'share'),
    XDG_STATE_HOME: join(home, '.local', 'state'),
    NO_COLOR: '1',
    ...extra,
  };
}

export type CommandOutcome =
  | { kind: 'exit'; code: number }
  | { kind: 'signal'; signal: string }
  | { kind: 'timeout' }
  | { kind: 'spawn-error'; message: string };

export interface CommandRun {
  outcome: CommandOutcome;
  tail: string[];
  durationMs: number;
}

function killGroup(pid: number | undefined): void {
  if (pid === undefined) return;
  try {
    process.kill(-pid, 'SIGKILL');
  } catch {
    // The group is already gone.
  }
}

/**
 * Run one rule's argv with no shell. The command runs in its own process
 * group so a timeout stops everything it started.
 */
export function runRuleCommand(
  argv: readonly string[],
  options: { cwd: string; env: Record<string, string>; timeoutMs: number },
): Promise<CommandRun> {
  const started = Date.now();
  return new Promise((done) => {
    let tail: Buffer = Buffer.alloc(0);
    const keep = (chunk: Buffer): void => {
      tail = Buffer.concat([tail, chunk]);
      if (tail.length > TAIL_BYTES)
        tail = tail.subarray(tail.length - TAIL_BYTES);
    };
    let settled = false;
    let timedOut = false;
    const finish = (outcome: CommandOutcome): void => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      clearTimeout(grace);
      const lines = tail
        .toString('utf8')
        .replace(/\n$/, '')
        .split('\n')
        .slice(-OUTPUT_TAIL_LINES);
      done({
        outcome,
        tail: lines.length === 1 && lines[0] === '' ? [] : lines,
        durationMs: Date.now() - started,
      });
    };
    const child = spawn(argv[0]!, argv.slice(1), {
      cwd: options.cwd,
      env: options.env,
      stdio: ['ignore', 'pipe', 'pipe'],
      detached: true,
      shell: false,
      windowsHide: true,
    });
    const conclude = (status: {
      code: number | null;
      signal: string | null;
    }): void => {
      if (timedOut) finish({ kind: 'timeout' });
      else if (status.signal !== null)
        finish({ kind: 'signal', signal: status.signal });
      else finish({ kind: 'exit', code: status.code ?? -1 });
    };
    // A process that left the group (setsid, a daemonised server) survives
    // killGroup and can hold the pipes open, so `close` may never come. Stop
    // reading after a short grace period and settle on what is known.
    let grace: NodeJS.Timeout | undefined;
    const release = (status: {
      code: number | null;
      signal: string | null;
    }): void => {
      if (grace !== undefined) return;
      grace = setTimeout(() => {
        child.stdout?.destroy();
        child.stderr?.destroy();
        conclude(status);
      }, PIPE_GRACE_MS);
    };
    const timer = setTimeout(() => {
      if (exited !== null) return;
      timedOut = true;
      killGroup(child.pid);
      release({ code: null, signal: null });
    }, options.timeoutMs);
    child.stdout?.on('data', keep);
    child.stderr?.on('data', keep);
    child.on('error', (error) =>
      finish({ kind: 'spawn-error', message: error.message }),
    );
    let exited: { code: number | null; signal: string | null } | null = null;
    child.on('exit', (code, signal) => {
      clearTimeout(timer);
      exited = { code, signal };
      // Anything the command left running would hold its pipes open.
      killGroup(child.pid);
      release(exited);
    });
    child.on('close', (code, signal) => {
      conclude(exited ?? { code, signal });
    });
  });
}

/**
 * Unified diff of two private files with Git, `-U3`, no external drivers, no
 * colour and a fixed algorithm, so the same pair always diffs the same way.
 * Returns only the hunks (from the first `@@`), or '' when they are equal;
 * the caller writes its own header with repository paths.
 */
export function gitDiffFiles(
  oldFile: string,
  newFile: string,
  cwd: string,
): string {
  const args = [
    '-c',
    'core.quotePath=false',
    'diff',
    '--no-index',
    '--no-color',
    '--no-ext-diff',
    '--no-textconv',
    '--text',
    '--diff-algorithm=myers',
    '--unified=3',
    '--',
    oldFile,
    newFile,
  ];
  const env: Record<string, string> = {
    PATH: process.env['PATH'] ?? '',
    HOME: cwd,
    GIT_CONFIG_NOSYSTEM: '1',
    GIT_CONFIG_GLOBAL: '/dev/null',
    LC_ALL: 'C',
  };
  let out: string;
  try {
    out = execFileSync('git', args, {
      cwd,
      env,
      encoding: 'utf8',
      stdio: ['ignore', 'pipe', 'pipe'],
      maxBuffer: GIT_MAX_BUFFER,
    });
  } catch (error) {
    const failure = error as { status?: number; stdout?: string };
    // --no-index exits 1 when the files differ; anything else is an error.
    if (failure.status !== 1 || typeof failure.stdout !== 'string') throw error;
    out = failure.stdout;
  }
  const first = out.indexOf('\n@@');
  if (out.startsWith('@@')) return out;
  return first < 0 ? '' : out.slice(first + 1);
}

/** Bytes of checker stdout kept: the answer is its first line. */
const CHECKER_STDOUT_BYTES = 16 * 1024;

export type CheckerOutcome =
  | { kind: 'exit'; code: number; stdout: string }
  | { kind: 'signal'; signal: string }
  | { kind: 'timeout' }
  | { kind: 'spawn-error'; code: string | null; message: string };

/**
 * Run the classifier checker CLI once with no shell, `input` on stdin, in its
 * own process group so a timeout stops everything it started. Only the start
 * of stdout is kept; stderr is drained and dropped.
 */
export function runCheckerCommand(
  argv: readonly string[],
  options: {
    cwd: string;
    env: Record<string, string>;
    timeoutMs: number;
    input: string;
  },
): Promise<CheckerOutcome> {
  return new Promise((done) => {
    let stdout: Buffer = Buffer.alloc(0);
    let settled = false;
    let timedOut = false;
    let exited: { code: number | null; signal: string | null } | null = null;
    let grace: NodeJS.Timeout | undefined;
    const finish = (outcome: CheckerOutcome): void => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      clearTimeout(grace);
      done(outcome);
    };
    const conclude = (status: {
      code: number | null;
      signal: string | null;
    }): void => {
      if (timedOut) finish({ kind: 'timeout' });
      else if (status.signal !== null)
        finish({ kind: 'signal', signal: status.signal });
      else
        finish({
          kind: 'exit',
          code: status.code ?? -1,
          stdout: stdout.toString('utf8'),
        });
    };
    const child = spawn(argv[0]!, argv.slice(1), {
      cwd: options.cwd,
      env: options.env,
      stdio: ['pipe', 'pipe', 'pipe'],
      detached: true,
      shell: false,
      windowsHide: true,
    });
    const release = (status: {
      code: number | null;
      signal: string | null;
    }): void => {
      if (grace !== undefined) return;
      grace = setTimeout(() => {
        child.stdout?.destroy();
        child.stderr?.destroy();
        conclude(status);
      }, PIPE_GRACE_MS);
    };
    const timer = setTimeout(() => {
      if (exited !== null) return;
      timedOut = true;
      killGroup(child.pid);
      release({ code: null, signal: null });
    }, options.timeoutMs);
    child.stdout?.on('data', (chunk: Buffer) => {
      if (stdout.length < CHECKER_STDOUT_BYTES)
        stdout = Buffer.concat([stdout, chunk]).subarray(
          0,
          CHECKER_STDOUT_BYTES,
        );
    });
    child.stderr?.on('data', () => {
      // Dropped: checker diagnostics may echo the input or model prose.
    });
    child.stdin?.on('error', () => {
      // EPIPE when the CLI exits before reading all of its input.
    });
    child.on('error', (error: NodeJS.ErrnoException) =>
      finish({
        kind: 'spawn-error',
        code: typeof error.code === 'string' ? error.code : null,
        message: error.message,
      }),
    );
    child.on('exit', (code, signal) => {
      clearTimeout(timer);
      exited = { code, signal };
      killGroup(child.pid);
      release(exited);
    });
    child.on('close', (code, signal) => {
      conclude(exited ?? { code, signal });
    });
    child.stdin?.end(options.input);
  });
}
