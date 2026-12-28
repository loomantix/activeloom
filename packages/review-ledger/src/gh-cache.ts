import { createHash, randomBytes } from 'node:crypto';
import {
  appendFileSync,
  closeSync,
  constants as fsConstants,
  fstatSync,
  lstatSync,
  mkdirSync,
  openSync,
  readFileSync,
  renameSync,
  unlinkSync,
  writeFileSync,
} from 'node:fs';
import { homedir } from 'node:os';
import { join } from 'node:path';
import { fail } from './errors.js';

/**
 * Conditional GitHub reads.
 *
 * GitHub does not count an authorized `304 Not Modified` against the primary
 * REST rate limit, so a read sent with the ETag of its last response stays
 * live while costing nothing when nothing changed. The last response is kept in
 * a private, owner-only, per-user cache keyed by host, a hash of the account
 * credential and the full request. The token itself is never stored. Every
 * read still goes to GitHub, which decides whether the cached copy is current,
 * so an account switch or a write made a moment earlier is always seen.
 * Anything wrong with the cache falls back to an ordinary request.
 */

/** Overrides the cache directory (tests, or a deliberate relocation). */
export const GH_CACHE_DIR_ENV = 'ACTIVELOOM_GH_CACHE_DIR';
/** Set to `off` to send every read unconditionally. */
export const GH_CACHE_ENV = 'ACTIVELOOM_GH_CACHE';
/** When set to a file path, one JSON line of request counts is appended per command. */
export const GH_REQUEST_LOG_ENV = 'ACTIVELOOM_GH_REQUEST_LOG';

/** The page size every cached list read must request. */
export const CACHED_PAGE_SIZE = 100;
const MAX_PAGES = 1000;
const COMMENT_LIST_RE =
  /^repos\/[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+\/(?:issues|pulls)\/[1-9][0-9]*\/comments\?per_page=100$/;
const ETAG_RE = /^(?:W\/)?"[\x21\x23-\x7e]{0,256}"$/;

/** Outcome of one `gh` run that does not throw on a non-zero exit. */
export interface GhResult {
  status: number;
  stdout: string;
  stderr: string;
}

/** Runs `gh` with the given arguments and reports its exit status and output. */
export type GhExec = (args: string[]) => GhResult;

/** A read this module can answer conditionally. */
export interface CacheableRead {
  endpoint: string;
  paginate: boolean;
}

/** Recognise the exact argument shapes whose reads are cached. */
export function cacheableRead(args: readonly string[]): CacheableRead | null {
  if (args.length === 2 && args[0] === 'api' && args[1] === 'user') {
    return { endpoint: 'user', paginate: false };
  }
  if (
    args.length === 4 &&
    args[0] === 'api' &&
    args[1] === '--paginate' &&
    args[2] === '--slurp' &&
    COMMENT_LIST_RE.test(args[3]!)
  ) {
    return { endpoint: args[3]!, paginate: true };
  }
  return null;
}

/** Per-process request counts: numbers and fixed names only, never content. */
export interface RequestCounts {
  /** `gh` runs by kind; a `--paginate` run counts once however many pages it reads. */
  ghRuns: { rest: number; graphql: number };
  /** Conditional REST requests by outcome; each page is one request. */
  conditional: { modified: number; notModified: number; fallback: number };
  /** Rate-limit headers from the last rejected conditional request, if any. */
  rateLimit: {
    status: number;
    resource: string | null;
    remaining: number | null;
    reset: number | null;
  } | null;
}

function emptyCounts(): RequestCounts {
  return {
    ghRuns: { rest: 0, graphql: 0 },
    conditional: { modified: 0, notModified: 0, fallback: 0 },
    rateLimit: null,
  };
}

let counts: RequestCounts = emptyCounts();

/** Current per-process request counts. */
export function requestCounts(): RequestCounts {
  return counts;
}

/** Clear the per-process request counts. Test seam. */
export function resetRequestCounts(): void {
  counts = emptyCounts();
}

/** Count one ordinary `gh` run by the API it reaches. */
export function countGhRun(args: readonly string[]): void {
  if (args[0] === 'auth') return;
  if (args.includes('graphql') || args[0] === 'pr') counts.ghRuns.graphql += 1;
  else counts.ghRuns.rest += 1;
}

/**
 * Append this command's counts to the file named by the request-log variable.
 * Best effort: a log that cannot be written never fails the command.
 */
export function writeRequestLog(command: string): void {
  const target = process.env[GH_REQUEST_LOG_ENV];
  if (!target) return;
  const record = {
    tool: 'review-ledger',
    command: /^[a-z][a-z0-9-]{0,63}$/.test(command) ? command : 'unknown',
    ...counts,
  };
  try {
    appendFileSync(target, JSON.stringify(record) + '\n', { mode: 0o600 });
  } catch {
    // A measurement aid only.
  }
}

/** Resolve the owner-only cache directory, or null when it is unusable. */
export function cacheDirectory(): string | null {
  if (process.env[GH_CACHE_ENV] === 'off') return null;
  try {
    const base =
      process.env[GH_CACHE_DIR_ENV] ||
      join(
        process.env['XDG_CACHE_HOME'] || join(homedir(), '.cache'),
        'activeloom',
        'gh-conditional',
      );
    mkdirSync(base, { recursive: true, mode: 0o700 });
    const stat = lstatSync(base);
    if (!stat.isDirectory() || stat.isSymbolicLink()) return null;
    if (typeof process.getuid === 'function' && stat.uid !== process.getuid())
      return null;
    if ((stat.mode & 0o077) !== 0) return null;
    return base;
  } catch {
    return null;
  }
}

/** Hash a credential so it can key the cache without being stored. */
export function credentialKey(token: string): string {
  return createHash('sha256').update(token, 'utf8').digest('hex');
}

/** The file name for one request; shared with the Python helper. */
export function entryKey(
  host: string,
  credential: string,
  url: string,
): string {
  return createHash('sha256')
    .update(JSON.stringify(['v1', host, credential, url]), 'utf8')
    .digest('hex');
}

interface Entry {
  etag: string;
  body: string;
}

function readEntry(directory: string, key: string): Entry | null {
  let fd: number | undefined;
  try {
    fd = openSync(
      join(directory, `${key}.json`),
      fsConstants.O_RDONLY | fsConstants.O_NOFOLLOW,
    );
    const stat = fstatSync(fd);
    if (!stat.isFile() || (stat.mode & 0o077) !== 0) return null;
    if (typeof process.getuid === 'function' && stat.uid !== process.getuid())
      return null;
    const value = JSON.parse(readFileSync(fd, 'utf8')) as Record<
      string,
      unknown
    >;
    if (
      value?.['v'] !== 1 ||
      typeof value['etag'] !== 'string' ||
      !ETAG_RE.test(value['etag']) ||
      typeof value['body'] !== 'string'
    )
      return null;
    return { etag: value['etag'], body: value['body'] };
  } catch {
    return null;
  } finally {
    if (fd !== undefined) closeSync(fd);
  }
}

function writeEntry(directory: string, key: string, entry: Entry): void {
  const temporary = join(
    directory,
    `${key}.${randomBytes(8).toString('hex')}.tmp`,
  );
  try {
    const fd = openSync(temporary, 'wx', 0o600);
    try {
      writeFileSync(fd, JSON.stringify({ v: 1, ...entry }), 'utf8');
    } finally {
      closeSync(fd);
    }
    renameSync(temporary, join(directory, `${key}.json`));
  } catch {
    try {
      unlinkSync(temporary);
    } catch {
      // Nothing was left behind.
    }
  }
}

interface Included {
  status: number;
  headers: Map<string, string>;
  body: string;
}

/** Split `gh api --include` output into status, headers and body. */
export function parseIncluded(stdout: string): Included | null {
  const split = /\r?\n\r?\n/.exec(stdout);
  const head = split ? stdout.slice(0, split.index) : stdout;
  const body = split ? stdout.slice(split.index + split[0].length) : '';
  const lines = head.split(/\r?\n/);
  const statusMatch = /^HTTP\/[0-9.]+ ([0-9]{3})(?: |$)/.exec(lines[0] ?? '');
  if (!statusMatch) return null;
  const status = Number(statusMatch[1]);
  if (!split && status !== 304) return null;
  const headers = new Map<string, string>();
  for (const line of lines.slice(1)) {
    const colon = line.indexOf(':');
    if (colon > 0)
      headers.set(
        line.slice(0, colon).trim().toLowerCase(),
        line.slice(colon + 1).trim(),
      );
  }
  return { status, headers, body };
}

function integerHeader(value: string | undefined): number | null {
  return value !== undefined && /^[0-9]{1,15}$/.test(value)
    ? Number(value)
    : null;
}

function recordRejection(response: Included): void {
  if (response.status !== 403 && response.status !== 429) return;
  const resource = response.headers.get('x-ratelimit-resource');
  counts.rateLimit = {
    status: response.status,
    resource:
      resource !== undefined && /^[a-z_]{1,32}$/.test(resource)
        ? resource
        : null,
    remaining: integerHeader(response.headers.get('x-ratelimit-remaining')),
    reset: integerHeader(response.headers.get('x-ratelimit-reset')),
  };
}

function failureDetail(result: GhResult): string {
  return result.stderr.trim() || 'no diagnostic returned';
}

/** Sentinel: the conditional route could not answer; send the plain request. */
const FALLBACK = Symbol('fallback');

function isValidJsonBody(body: string, paginate: boolean): boolean {
  let parsed: unknown;
  try {
    parsed = JSON.parse(body);
  } catch {
    return false;
  }
  if (paginate) return Array.isArray(parsed);
  if (typeof parsed !== 'object' || parsed === null || Array.isArray(parsed))
    return false;
  const login = (parsed as Record<string, unknown>)['login'];
  return typeof login === 'string' && login.trim().length > 0;
}

function fetchOne(
  exec: GhExec,
  directory: string,
  host: string,
  credential: string,
  url: string,
  paginate: boolean,
): string | typeof FALLBACK {
  const key = entryKey(host, credential, url);
  const entry = readEntry(directory, key);
  const args = ['api', url, '--include'];
  if (entry) args.push('-H', `If-None-Match: ${entry.etag}`);
  const result = exec(args);
  const response = parseIncluded(result.stdout);
  if (response === null) {
    // No HTTP response at all: a transport or authentication failure is a
    // real error; anything else is an output shape this route cannot read.
    if (result.status !== 0)
      fail(`GitHub operation failed: ${failureDetail(result)}`);
    return FALLBACK;
  }
  if (response.status === 304) {
    if (!entry) fail('GitHub answered an unconditional read with 304');
    if (!isValidJsonBody(entry.body, paginate)) return FALLBACK;
    counts.conditional.notModified += 1;
    return entry.body;
  }
  // gh may print the headers before a body transfer fails.
  if (result.status === 0 && response.status >= 200 && response.status < 300) {
    if (!isValidJsonBody(response.body, paginate)) return FALLBACK;
    counts.conditional.modified += 1;
    const etag = response.headers.get('etag');
    if (etag !== undefined && ETAG_RE.test(etag))
      writeEntry(directory, key, { etag, body: response.body });
    return response.body;
  }
  recordRejection(response);
  fail(`GitHub operation failed: ${failureDetail(result)}`);
}

/**
 * Answer a cacheable read conditionally, in the same output shape as the plain
 * `gh` call: the body for a single read, the JSON array of pages for a
 * `--paginate --slurp` list. Returns null when the plain request should be
 * sent instead; throws, as the plain call would, on a real GitHub error.
 *
 * Pages are requested one by one, each with its own ETag. A 304 carries no
 * `Link` header, so the next page is requested whenever a page is full: a list
 * that grew by a page is noticed, and the first short page ends the list.
 */
export function conditionalRead(
  exec: GhExec,
  read: CacheableRead,
  credential: string | null | (() => string | null),
): string | null {
  const directory = cacheDirectory();
  if (directory === null) return null;
  if (typeof credential === 'function') credential = credential();
  if (credential === null) return null;
  const host = process.env['GH_HOST'] || 'github.com';
  if (!read.paginate) {
    const body = fetchOne(
      exec,
      directory,
      host,
      credential,
      read.endpoint,
      false,
    );
    if (body === FALLBACK) {
      counts.conditional.fallback += 1;
      return null;
    }
    return body;
  }
  const pages: unknown[][] = [];
  for (let page = 1; ; page += 1) {
    if (page > MAX_PAGES) fail('GitHub list pagination did not end');
    const url =
      page === 1 ? read.endpoint : `${read.endpoint}&page=${String(page)}`;
    const body = fetchOne(exec, directory, host, credential, url, true);
    let rows: unknown;
    try {
      rows = body === FALLBACK ? FALLBACK : JSON.parse(body);
    } catch {
      rows = FALLBACK;
    }
    if (!Array.isArray(rows)) {
      counts.conditional.fallback += 1;
      return null;
    }
    if (rows.length === 0 && page > 1) break;
    pages.push(rows);
    if (rows.length < CACHED_PAGE_SIZE) break;
  }
  return JSON.stringify(pages);
}
