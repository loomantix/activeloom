import {
  chmodSync,
  mkdirSync,
  mkdtempSync,
  readdirSync,
  readFileSync,
  rmSync,
  statSync,
  writeFileSync,
} from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import {
  cacheableRead,
  conditionalRead,
  credentialKey,
  entryKey,
  GH_CACHE_DIR_ENV,
  GH_CACHE_ENV,
  parseIncluded,
  requestCounts,
  resetRequestCounts,
  type GhExec,
} from '../gh-cache.js';
import { DefaultGitHubRunner } from '../github.js';

/**
 * A fake GitHub behind `gh api --include`: it answers 304 only when the
 * request's If-None-Match equals the current ETag of what this credential
 * would see, the way GitHub validates conditional requests.
 */
class FakeServer {
  resources = new Map<string, unknown>();
  token = 'token-a';
  requests: Array<{ url: string; etag: string | null }> = [];
  failWith: { status: number; headers: Record<string, string> } | null = null;

  exec: GhExec = (args) => {
    expect(args[0]).toBe('api');
    expect(args[2]).toBe('--include');
    const url = args[1]!;
    const etag =
      args[3] === '-H' ? args[4]!.replace(/^If-None-Match: /, '') : null;
    this.requests.push({ url, etag });
    if (this.failWith) {
      const headers = Object.entries(this.failWith.headers)
        .map(([name, value]) => `${name}: ${value}`)
        .join('\r\n');
      return {
        status: 1,
        stdout: `HTTP/2.0 ${String(this.failWith.status)} Error\r\n${headers}\r\n\r\n{}`,
        stderr: `gh: HTTP ${String(this.failWith.status)}`,
      };
    }
    const body = JSON.stringify(this.body(url));
    const current = `W/"${credentialKey(`${this.token}\0${body}`)}"`;
    if (etag === current) {
      return {
        status: 1,
        stdout: `HTTP/2.0 304 Not Modified\r\nEtag: ${current.slice(2)}\r\n\r\n`,
        stderr: 'gh: HTTP 304',
      };
    }
    return {
      status: 0,
      stdout: `HTTP/2.0 200 OK\r\nEtag: ${current}\r\nContent-Type: application/json\r\n\r\n${body}`,
      stderr: '',
    };
  };

  /** Page-based list pagination, 100 rows a page. */
  private body(url: string): unknown {
    const [path, query = ''] = url.split('?');
    const value = this.resources.get(path!);
    if (!Array.isArray(value)) return value;
    const page = Number(/(?:^|&)page=([0-9]+)/.exec(query)?.[1] ?? '1');
    return value.slice((page - 1) * 100, page * 100);
  }
}

const COMMENTS = 'repos/o/r/issues/7/comments';
const LIST = { endpoint: `${COMMENTS}?per_page=100`, paginate: true };
const USER = { endpoint: 'user', paginate: false };
const rows = (count: number, from = 1): Array<{ id: number }> =>
  Array.from({ length: count }, (_, index) => ({ id: from + index }));

describe('conditional GitHub reads', () => {
  let directory: string;
  let server: FakeServer;
  let originalGhHost: string | undefined;
  const read = (target: typeof LIST | typeof USER): string | null =>
    conditionalRead(server.exec, target, credentialKey(server.token));

  beforeEach(() => {
    directory = join(mkdtempSync(join(tmpdir(), 'gh-cache-')), 'cache');
    originalGhHost = process.env['GH_HOST'];
    delete process.env['GH_HOST'];
    process.env[GH_CACHE_DIR_ENV] = directory;
    delete process.env[GH_CACHE_ENV];
    server = new FakeServer();
    server.resources.set('user', { login: 'alice' });
    resetRequestCounts();
  });

  afterEach(() => {
    rmSync(join(directory, '..'), { recursive: true, force: true });
    if (originalGhHost === undefined) delete process.env['GH_HOST'];
    else process.env['GH_HOST'] = originalGhHost;
    delete process.env[GH_CACHE_DIR_ENV];
    process.env[GH_CACHE_ENV] = 'off';
  });

  it('recognises only the cached argument shapes', () => {
    expect(cacheableRead(['api', 'user'])).toEqual(USER);
    expect(
      cacheableRead(['api', '--paginate', '--slurp', LIST.endpoint]),
    ).toEqual(LIST);
    expect(
      cacheableRead([
        'api',
        '--paginate',
        '--slurp',
        'repos/o/r/pulls/7/comments?per_page=100',
      ]),
    ).not.toBeNull();
    for (const args of [
      ['api', 'user', '--jq', '.login'],
      ['api', '-X', 'POST', 'user'],
      ['api', '--paginate', '--slurp', `${COMMENTS}?per_page=30`],
      ['api', '--paginate', '--slurp', 'repos/o/r/pulls/7/files?per_page=100'],
      ['api', '--paginate', LIST.endpoint],
      ['api', 'graphql'],
    ])
      expect(cacheableRead(args), args.join(' ')).toBeNull();
  });

  it('serves an unchanged read from a 304 that does not count', () => {
    expect(JSON.parse(read(USER)!)).toEqual({ login: 'alice' });
    expect(JSON.parse(read(USER)!)).toEqual({ login: 'alice' });
    expect(server.requests.map((request) => request.etag === null)).toEqual([
      true,
      false,
    ]);
    expect(requestCounts().conditional).toEqual({
      modified: 1,
      notModified: 1,
      fallback: 0,
    });
  });

  it('returns a changed response and replaces the cached copy', () => {
    read(USER);
    server.resources.set('user', { login: 'alice', name: 'changed' });
    expect(JSON.parse(read(USER)!)).toEqual({
      login: 'alice',
      name: 'changed',
    });
    expect(JSON.parse(read(USER)!)).toEqual({
      login: 'alice',
      name: 'changed',
    });
    expect(requestCounts().conditional.notModified).toBe(1);
  });

  it('keeps one ETag per page and notices a page added to a full list', () => {
    server.resources.set(COMMENTS, rows(100));
    expect(JSON.parse(read(LIST)!)).toEqual([rows(100)]);
    // A full page may be followed by more, so the empty page 2 was read too.
    expect(server.requests.map((request) => request.url)).toEqual([
      LIST.endpoint,
      `${LIST.endpoint}&page=2`,
    ]);

    server.resources.set(COMMENTS, rows(101));
    server.requests = [];
    expect(JSON.parse(read(LIST)!)).toEqual([rows(100), rows(1, 101)]);
    expect(server.requests.map((request) => request.etag !== null)).toEqual([
      true,
      true,
    ]);
    expect(requestCounts().conditional.notModified).toBe(1);

    server.requests = [];
    expect(JSON.parse(read(LIST)!)).toEqual([rows(100), rows(1, 101)]);
    expect(server.requests).toHaveLength(2);
  });

  it('notices a list that shrank by a page', () => {
    server.resources.set(COMMENTS, rows(150));
    expect(JSON.parse(read(LIST)!)).toEqual([rows(100), rows(50, 101)]);
    server.resources.set(COMMENTS, rows(60));
    expect(JSON.parse(read(LIST)!)).toEqual([rows(60)]);
  });

  it('matches the plain --paginate --slurp shape for an empty list', () => {
    server.resources.set(COMMENTS, []);
    expect(JSON.parse(read(LIST)!)).toEqual([[]]);
  });

  it('sees a write made just before the read', () => {
    server.resources.set(COMMENTS, rows(3));
    read(LIST);
    server.resources.set(COMMENTS, [...rows(3), { id: 99 }]);
    expect(JSON.parse(read(LIST)!)).toEqual([[...rows(3), { id: 99 }]]);
  });

  it('never serves one account the cached reads of another', () => {
    read(USER);
    server.token = 'token-b';
    server.resources.set('user', { login: 'bob' });
    expect(JSON.parse(read(USER)!)).toEqual({ login: 'bob' });
    // A different credential has its own cache entry, so nothing was offered.
    expect(server.requests.at(-1)?.etag).toBeNull();

    // A credential that changes inside one process keeps the old key, and
    // GitHub still refuses the old account's ETag.
    server.token = 'token-c';
    server.resources.set('user', { login: 'carol' });
    expect(
      JSON.parse(conditionalRead(server.exec, USER, credentialKey('token-b'))!),
    ).toEqual({ login: 'carol' });
    expect(server.requests.at(-1)?.etag).not.toBeNull();
  });

  it('stores no token, with owner-only permissions', () => {
    read(USER);
    expect(statSync(directory).mode & 0o777).toBe(0o700);
    const files = readdirSync(directory);
    expect(files).toEqual([
      `${entryKey('github.com', credentialKey('token-a'), 'user')}.json`,
    ]);
    expect(statSync(join(directory, files[0]!)).mode & 0o777).toBe(0o600);
  });

  it('falls back to a plain conditional-free request on a damaged cache', () => {
    read(USER);
    const file = join(directory, readdirSync(directory)[0]!);
    for (const damage of [
      '{not json',
      '{"v":1,"etag":"bad\\r\\nX: y","body":""}',
      '{"v":1,"etag":"bad\\u0000etag","body":"{\\"login\\":\\"alice\\"}"}',
      '[]',
    ]) {
      writeFileSync(file, damage);
      server.requests = [];
      expect(JSON.parse(read(USER)!)).toEqual({ login: 'alice' });
      expect(server.requests).toEqual([{ url: 'user', etag: null }]);
    }
    // A copy others could have written is not trusted either.
    chmodSync(file, 0o644);
    server.requests = [];
    read(USER);
    expect(server.requests[0]?.etag).toBeNull();
  });

  it('declines when the cache directory is unusable or disabled', () => {
    read(USER);
    chmodSync(directory, 0o770);
    expect(read(USER)).toBeNull();
    chmodSync(directory, 0o700);
    process.env[GH_CACHE_ENV] = 'off';
    expect(read(USER)).toBeNull();
    expect(conditionalRead(server.exec, USER, null)).toBeNull();
  });

  it('rejects a transfer that failed after printing 200 headers', () => {
    const interrupted: GhExec = () => ({
      status: 1,
      stdout: 'HTTP/2.0 200 OK\r\nEtag: "partial"\r\n\r\n{"log',
      stderr: 'unexpected EOF',
    });
    expect(() =>
      conditionalRead(interrupted, USER, credentialKey(server.token)),
    ).toThrow(/unexpected EOF/);
    expect(requestCounts().conditional.modified).toBe(0);
    expect(readdirSync(directory)).toEqual([]);
  });

  it('fails closed on real errors and records rate-limit numbers', () => {
    server.failWith = {
      status: 403,
      headers: {
        'X-RateLimit-Resource': 'core',
        'X-RateLimit-Remaining': '0',
        'X-RateLimit-Reset': '1798437486',
      },
    };
    expect(() => read(USER)).toThrow(/GitHub operation failed: gh: HTTP 403/);
    expect(requestCounts().rateLimit).toEqual({
      status: 403,
      resource: 'core',
      remaining: 0,
      reset: 1798437486,
    });
    server.failWith = { status: 404, headers: {} };
    expect(() => read(LIST)).toThrow(/GitHub operation failed/);
    expect(() =>
      conditionalRead(
        () => ({ status: 1, stdout: '', stderr: 'connection refused' }),
        USER,
        credentialKey('t'),
      ),
    ).toThrow(/connection refused/);
  });

  it('falls back when the output is not an HTTP response', () => {
    expect(
      conditionalRead(
        () => ({ status: 0, stdout: '{"login":"x"}', stderr: '' }),
        USER,
        credentialKey('t'),
      ),
    ).toBeNull();
    expect(requestCounts().conditional.fallback).toBe(1);
  });

  it('falls back without caching on malformed or unseparated 200 bodies', () => {
    for (const stdout of [
      'HTTP/2.0 200 OK\r\nEtag: "no-sep"',
      'HTTP/2.0 200 OK\r\nEtag: "bad-json"\r\n\r\n{truncated',
      'HTTP/2.0 200 OK\r\nEtag: "wrong-shape"\r\n\r\n{}',
    ]) {
      expect(
        conditionalRead(
          () => ({ status: 0, stdout, stderr: '' }),
          USER,
          credentialKey('t'),
        ),
      ).toBeNull();
    }
    expect(
      conditionalRead(
        () => ({
          status: 0,
          stdout: 'HTTP/2.0 200 OK\r\nEtag: "not-list"\r\n\r\n{}',
          stderr: '',
        }),
        LIST,
        credentialKey('t'),
      ),
    ).toBeNull();
    expect(requestCounts().conditional).toEqual({
      modified: 0,
      notModified: 0,
      fallback: 4,
    });
    expect(readdirSync(directory)).toEqual([]);
  });

  it('parses gh --include output', () => {
    expect(
      parseIncluded('HTTP/2.0 304 Not Modified\r\nEtag: "a"\r\n\r\n'),
    ).toEqual({ status: 304, headers: new Map([['etag', '"a"']]), body: '' });
    expect(parseIncluded('HTTP/1.1 200 OK\nA: b\n\n[1]')?.body).toBe('[1]');
    expect(parseIncluded('HTTP/2.0 200 OK\r\nEtag: "a"')).toBeNull();
    expect(parseIncluded('[1]')).toBeNull();
  });
});

describe('DefaultGitHubRunner conditional route', () => {
  let root: string;
  let originalPath: string | undefined;
  let originalGhHost: string | undefined;

  beforeEach(() => {
    root = mkdtempSync(join(tmpdir(), 'gh-cache-runner-'));
    originalGhHost = process.env['GH_HOST'];
    delete process.env['GH_HOST'];
    const bin = join(root, 'bin');
    mkdirSync(bin);
    // Answers like gh: 304 (exit 1) for the current ETag, 200 otherwise.
    writeFileSync(
      join(bin, 'gh'),
      `#!/usr/bin/env node
const args = process.argv.slice(2);
const fs = require('node:fs');
fs.appendFileSync(${JSON.stringify(join(root, 'calls'))}, JSON.stringify(args) + '\\n');
if (args[0] === 'auth') { process.stdout.write('tok\\n'); process.exit(0); }
if (args.join(' ') === 'api user --include -H If-None-Match: W/"e1"') {
  process.stdout.write('HTTP/2.0 304 Not Modified\\r\\nEtag: "e1"\\r\\n\\r\\n');
  process.stderr.write('gh: HTTP 304\\n'); process.exit(1);
}
if (args.join(' ') === 'api user --include') {
  process.stdout.write('HTTP/2.0 200 OK\\r\\nEtag: W/"e1"\\r\\n\\r\\n{"login":"alice"}'); process.exit(0);
}
process.stderr.write('unexpected'); process.exit(97);
`,
    );
    chmodSync(join(bin, 'gh'), 0o755);
    originalPath = process.env['PATH'];
    process.env['PATH'] = `${bin}:${originalPath ?? ''}`;
    process.env[GH_CACHE_DIR_ENV] = join(root, 'cache');
    delete process.env[GH_CACHE_ENV];
    resetRequestCounts();
  });

  afterEach(() => {
    process.env['PATH'] = originalPath;
    if (originalGhHost === undefined) delete process.env['GH_HOST'];
    else process.env['GH_HOST'] = originalGhHost;
    delete process.env[GH_CACHE_DIR_ENV];
    process.env[GH_CACHE_ENV] = 'off';
    rmSync(root, { recursive: true, force: true });
  });

  it('reads no credential and sends the plain call when the cache is off', () => {
    process.env[GH_CACHE_ENV] = 'off';
    expect(() => new DefaultGitHubRunner().liveActor()).toThrow(/unexpected/);
    expect(readFileSync(join(root, 'calls'), 'utf8')).toBe('["api","user"]\n');
  });

  it('keeps every live actor check live while a repeat costs a 304', () => {
    const runner = new DefaultGitHubRunner();
    expect(runner.liveActor()).toBe('alice');
    expect(runner.liveActor()).toBe('alice');
    const calls = readFileSync(join(root, 'calls'), 'utf8')
      .trim()
      .split('\n')
      .map((line) => JSON.parse(line) as string[]);
    expect(calls).toEqual([
      ['auth', 'token'],
      ['api', 'user', '--include'],
      ['api', 'user', '--include', '-H', 'If-None-Match: W/"e1"'],
    ]);
    expect(requestCounts().conditional).toEqual({
      modified: 1,
      notModified: 1,
      fallback: 0,
    });
  });
});
