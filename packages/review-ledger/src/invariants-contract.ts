/**
 * The repository-owned invariant contract, `.review/invariants.json`.
 *
 * Pure: parsing, strict validation, hashing, path matching and the
 * base-versus-head comparison. Nothing here reads Git or runs a command.
 */

import { sha256Text } from './hash.js';

export const CONTRACT_PATH = '.review/invariants.json';
export const CONTRACT_VERSION = 1;
export const CONTRACT_MAX_BYTES = 256 * 1024;
export const DEFAULT_TIMEOUT_SECONDS = 60;
export const MAX_TIMEOUT_SECONDS = 3600;
export const RULE_KINDS = ['command'] as const;
export const RULE_SEVERITIES = ['block'] as const;
export const RULE_ID_RE = /^[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?$/;
export const OVERRIDE_TRAILER = 'invariant-override';

export interface CommandRule {
  id: string;
  kind: 'command';
  severity: 'block';
  paths: string[];
  argv: string[];
  timeout_seconds: number;
  description?: string;
}

export interface InvariantContract {
  version: number;
  rules: CommandRule[];
}

/** One schema problem, located by a JSON path such as `rules[2].argv`. */
export interface ContractError {
  path: string;
  message: string;
}

export type ContractParse =
  | { ok: true; contract: InvariantContract; sha256: string }
  | { ok: false; errors: ContractError[] };

const TOP_KEYS = new Set(['version', 'rules']);
const RULE_KEYS = new Set([
  'id',
  'kind',
  'severity',
  'paths',
  'argv',
  'timeout_seconds',
  'description',
]);

function isObject(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

/** Stable JSON: object keys sorted, no whitespace. */
export function canonicalJson(value: unknown): string {
  if (Array.isArray(value)) return `[${value.map(canonicalJson).join(',')}]`;
  if (isObject(value)) {
    return `{${Object.keys(value)
      .sort()
      .map((key) => `${JSON.stringify(key)}:${canonicalJson(value[key])}`)
      .join(',')}}`;
  }
  return JSON.stringify(value);
}

/** The hash that binds a rule's effective definition. */
export function ruleHash(rule: CommandRule): string {
  return sha256Text(canonicalJson(rule));
}

/**
 * Check one path glob. Patterns are anchored at the repository root and use
 * only `*` (within a segment), `**` (any number of whole segments) and `?`.
 */
function globProblem(pattern: string): string | null {
  if (pattern.length === 0) return 'must not be empty';
  if (pattern.startsWith('/')) return 'must be relative to the repository root';
  if (/[\\[\]{}!\0]/.test(pattern))
    return 'may use only `*`, `**` and `?` wildcards';
  const segments = pattern.split('/');
  if (segments.some((s) => s === '' || s === '.' || s === '..'))
    return 'must not contain empty, `.` or `..` segments';
  if (segments.some((s) => s.includes('**') && s !== '**'))
    return '`**` must be a whole path segment';
  return null;
}

const globCache = new Map<string, RegExp>();

function globRegExp(pattern: string): RegExp {
  const cached = globCache.get(pattern);
  if (cached) return cached;
  const segments = pattern.split('/');
  let source = '';
  segments.forEach((segment, index) => {
    const last = index === segments.length - 1;
    if (segment === '**') {
      source += last ? '.*' : '(?:[^/]+/)*';
      return;
    }
    for (const char of segment) {
      if (char === '*') source += '[^/]*';
      else if (char === '?') source += '[^/]';
      else source += char.replace(/[.+^$()|]/g, '\\$&');
    }
    if (!last) source += '/';
  });
  const compiled = new RegExp(`^${source}$`, 's');
  globCache.set(pattern, compiled);
  return compiled;
}

/** True when `path` (repository-relative, `/`-separated) matches any glob. */
export function pathMatches(
  path: string,
  patterns: readonly string[],
): boolean {
  return patterns.some((pattern) => globRegExp(pattern).test(path));
}

function validateRule(
  raw: unknown,
  where: string,
  errors: ContractError[],
): CommandRule | null {
  if (!isObject(raw)) {
    errors.push({ path: where, message: 'must be an object' });
    return null;
  }
  const before = errors.length;
  for (const key of Object.keys(raw)) {
    if (!RULE_KEYS.has(key))
      errors.push({ path: `${where}.${key}`, message: 'is not a known key' });
  }
  const { id, kind, severity, paths, argv, timeout_seconds, description } = raw;
  if (typeof id !== 'string' || !RULE_ID_RE.test(id))
    errors.push({
      path: `${where}.id`,
      message: 'is required: 1-64 lowercase letters, digits and inner hyphens',
    });
  if (kind === undefined)
    errors.push({ path: `${where}.kind`, message: 'is required' });
  else if (!(RULE_KINDS as readonly unknown[]).includes(kind))
    errors.push({
      path: `${where}.kind`,
      message: `must be one of: ${RULE_KINDS.join(', ')}`,
    });
  if (severity === undefined)
    errors.push({ path: `${where}.severity`, message: 'is required' });
  else if (!(RULE_SEVERITIES as readonly unknown[]).includes(severity))
    errors.push({
      path: `${where}.severity`,
      message: `must be one of: ${RULE_SEVERITIES.join(', ')}`,
    });
  if (!Array.isArray(paths) || paths.length === 0)
    errors.push({
      path: `${where}.paths`,
      message: 'is required: a non-empty array of globs',
    });
  else
    paths.forEach((pattern, i) => {
      const problem =
        typeof pattern === 'string' ? globProblem(pattern) : 'must be a string';
      if (problem)
        errors.push({ path: `${where}.paths[${i}]`, message: problem });
    });
  if (!Array.isArray(argv) || argv.length === 0)
    errors.push({
      path: `${where}.argv`,
      message: 'is required: a non-empty array of strings, run without a shell',
    });
  else
    argv.forEach((arg, i) => {
      if (typeof arg !== 'string' || (i === 0 && arg.length === 0))
        errors.push({
          path: `${where}.argv[${i}]`,
          message: i === 0 ? 'must be a non-empty string' : 'must be a string',
        });
      else if (arg.includes('\0'))
        errors.push({
          path: `${where}.argv[${i}]`,
          message: 'must not contain NUL',
        });
    });
  if (
    timeout_seconds !== undefined &&
    (typeof timeout_seconds !== 'number' ||
      !Number.isInteger(timeout_seconds) ||
      timeout_seconds < 1 ||
      timeout_seconds > MAX_TIMEOUT_SECONDS)
  )
    errors.push({
      path: `${where}.timeout_seconds`,
      message: `must be an integer from 1 to ${MAX_TIMEOUT_SECONDS}`,
    });
  if (description !== undefined && typeof description !== 'string')
    errors.push({ path: `${where}.description`, message: 'must be a string' });
  if (errors.length > before) return null;
  const rule: CommandRule = {
    id: id as string,
    kind: 'command',
    severity: 'block',
    paths: [...(paths as string[])],
    argv: [...(argv as string[])],
    timeout_seconds:
      (timeout_seconds as number | undefined) ?? DEFAULT_TIMEOUT_SECONDS,
  };
  if (description !== undefined) rule.description = description as string;
  return rule;
}

/** Parse and strictly validate contract bytes. */
export function parseContract(bytes: Uint8Array): ContractParse {
  if (bytes.byteLength > CONTRACT_MAX_BYTES)
    return {
      ok: false,
      errors: [
        { path: '$', message: `is larger than ${CONTRACT_MAX_BYTES} bytes` },
      ],
    };
  let text: string;
  try {
    text = new TextDecoder('utf-8', { fatal: true }).decode(bytes);
  } catch {
    return { ok: false, errors: [{ path: '$', message: 'is not UTF-8' }] };
  }
  let raw: unknown;
  try {
    raw = JSON.parse(text);
  } catch (error) {
    return {
      ok: false,
      errors: [
        {
          path: '$',
          message: `is not valid JSON: ${(error as Error).message}`,
        },
      ],
    };
  }
  const errors: ContractError[] = [];
  if (!isObject(raw))
    return { ok: false, errors: [{ path: '$', message: 'must be an object' }] };
  for (const key of Object.keys(raw)) {
    if (!TOP_KEYS.has(key))
      errors.push({ path: `$.${key}`, message: 'is not a known key' });
  }
  if (raw['version'] !== CONTRACT_VERSION)
    errors.push({
      path: '$.version',
      message: `is required and must be ${CONTRACT_VERSION}`,
    });
  const rules: CommandRule[] = [];
  if (!Array.isArray(raw['rules']))
    errors.push({ path: '$.rules', message: 'is required: an array of rules' });
  else {
    const seen = new Set<string>();
    raw['rules'].forEach((entry, i) => {
      const rule = validateRule(entry, `rules[${i}]`, errors);
      if (rule === null) return;
      if (seen.has(rule.id))
        errors.push({
          path: `rules[${i}].id`,
          message: `duplicates rule id ${rule.id}`,
        });
      seen.add(rule.id);
      rules.push(rule);
    });
  }
  if (errors.length > 0) return { ok: false, errors };
  const contract = { version: CONTRACT_VERSION, rules };
  return { ok: true, contract, sha256: sha256Text(canonicalJson(contract)) };
}

export type ContractChangeKind = 'added' | 'edited' | 'removed';

export interface ContractChange {
  id: string;
  change: ContractChangeKind;
}

/**
 * Compare the merge-base contract (which authorizes execution) with the head
 * contract (which is only validated and reported). A missing contract is an
 * empty rule set.
 */
export function compareContracts(
  base: InvariantContract | null,
  head: InvariantContract | null,
): ContractChange[] {
  const baseRules = new Map((base?.rules ?? []).map((r) => [r.id, r]));
  const headRules = new Map((head?.rules ?? []).map((r) => [r.id, r]));
  const changes: ContractChange[] = [];
  for (const [id, rule] of headRules) {
    const prior = baseRules.get(id);
    if (prior === undefined) changes.push({ id, change: 'added' });
    else if (ruleHash(prior) !== ruleHash(rule))
      changes.push({ id, change: 'edited' });
  }
  for (const id of baseRules.keys()) {
    if (!headRules.has(id)) changes.push({ id, change: 'removed' });
  }
  return changes.sort((a, b) => a.id.localeCompare(b.id));
}

export interface OverrideRequest {
  id: string;
  reason: string;
  commit: string;
}

/**
 * Read `invariant-override: <id>: <reason>` trailer values. `entries` are
 * (commit, trailer value) pairs, newest commit first; the newest request for
 * a rule wins.
 */
export function overrideRequests(
  entries: ReadonlyArray<{ commit: string; value: string }>,
): Map<string, OverrideRequest> {
  const requests = new Map<string, OverrideRequest>();
  for (const { commit, value } of entries) {
    const match = /^\s*([a-z0-9-]+)\s*:\s*(\S.*?)\s*$/s.exec(value);
    if (!match || !RULE_ID_RE.test(match[1]!)) continue;
    if (!requests.has(match[1]!))
      requests.set(match[1]!, {
        id: match[1]!,
        reason: match[2]!.replace(/\s+/g, ' '),
        commit,
      });
  }
  return requests;
}
