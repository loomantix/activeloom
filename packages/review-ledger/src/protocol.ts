import { readFileSync } from 'node:fs';
import {
  DISPOSITION_V3_RE,
  FINDING_V3_RE,
  PSEUDO_V3_RE,
  SEVERITY_V3_RE,
  SUPPORTED_ENGINES,
  SUPPORTED_OUTCOMES,
  SUPPORTED_SEVERITIES,
} from './constants.js';
import { fail, LedgerError } from './errors.js';
import { assertRegularFile } from './io.js';
import { requireSha, requireToken, sha256Text } from './hash.js';
import type {
  DispositionV3Match,
  FindingV3Match,
  PseudoV3Match,
  SeverityV3Match,
  SupportedEngine,
  SupportedOutcome,
  SupportedSeverity,
} from './types.js';

/**
 * Read legacy v1 comment body from file or stdin.
 */
export function readLegacyBody(
  path: string,
  marker: string | readonly string[],
  bodyText?: string,
): string {
  let body: string;
  if (bodyText !== undefined) {
    body = bodyText;
  } else if (path === '-') {
    body = readFileSync(0, 'utf8');
  } else {
    body = readFileSync(path, 'utf8');
  }
  if (!body.trim()) {
    fail('comment body is empty');
  }
  const markers = typeof marker === 'string' ? [marker] : marker;
  const matchesMarker = markers.some((candidate) => body.includes(candidate));
  if (!matchesMarker) {
    fail('comment body lacks the required local-review marker');
  }
  return body.trimEnd();
}

/**
 * Validate that a content string complies with protocol rules (no NUL, not empty, no markers).
 */
export function validateContentString(content: string): string {
  if (!content.trim()) {
    fail('comment content is empty');
  }
  if (content.includes('\x00')) {
    fail('comment content contains NUL');
  }
  if (content.includes('<!-- local-review')) {
    fail('comment content must not contain local-review markers');
  }
  return content;
}

// GitHub has been seen to store a comment body that differs from the bytes
// posted: backslash-u escape text naming a C1 control came back in caret
// notation. The marker hashes the posted bytes, so such a record could never
// verify. Raw C0/C1 controls other than tab, line feed and carriage return
// (CRLF content is preserved), and backslash-u escape text that names one, are
// refused before anything is posted.
const UNSTORABLE_CONTROL_RE = /[\x01-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]/;
const UNSTORABLE_ESCAPE_RE =
  /\\u(?:00(?:[01][0-9a-f]|7f|[89][0-9a-f])|\{0*(?:[01]?[0-9a-f]|7f|[89][0-9a-f])\})/i;

/**
 * Validate content that is about to be posted inside a hashed record.
 *
 * Adds the storability guard to `validateContentString`. Read paths keep using
 * `validateContentString` alone, so records stored before the guard still parse.
 */
export function validateStorableContent(content: string): string {
  validateContentString(content);
  const control = UNSTORABLE_CONTROL_RE.exec(content);
  if (control) {
    const code = control[0].charCodeAt(0).toString(16).padStart(4, '0');
    fail(
      `comment content contains control character U+${code.toUpperCase()}, which GitHub may not store verbatim; remove it before posting`,
    );
  }
  const escape = UNSTORABLE_ESCAPE_RE.exec(content);
  if (escape) {
    fail(
      `comment content contains the escape text ${escape[0]}, which GitHub may not store verbatim; describe the character instead (for example "U+0085")`,
    );
  }
  return content;
}

/**
 * Read v3 comment content from a regular file.
 *
 * Content is checked for storability unless `posted` is false: text that only
 * stays in a local file, such as a blocked result's reason, is not sent to
 * GitHub and keeps the plain protocol checks.
 */
export function readContent(
  path: string,
  options: { posted?: boolean } = {},
): string {
  if (path === '-') {
    fail(
      'v3 content must be a regular file; stdin and heredocs are not accepted',
    );
  }
  assertRegularFile(path, 'content file must be a regular non-symlink file');

  // Decoded strictly: readFileSync(path, 'utf8') never throws on invalid bytes,
  // it substitutes U+FFFD. The marker would then seal text nobody wrote.
  let content: string;
  try {
    content = new TextDecoder('utf-8', { fatal: true }).decode(
      readFileSync(path),
    );
  } catch (error) {
    throw new LedgerError('content file must be valid UTF-8', { cause: error });
  }

  return options.posted === false
    ? validateContentString(content)
    : validateStorableContent(content);
}

/**
 * Resolve v3 content from an inline string or a content file.
 *
 * Returns `undefined` when neither is supplied; callers that require content
 * own the failure message for their own command.
 */
export function resolveContent(params: {
  content?: string | undefined;
  contentFile?: string | undefined;
}): string | undefined {
  if (params.content === undefined && params.contentFile) {
    return readContent(params.contentFile);
  }
  if (params.content !== undefined) {
    return validateStorableContent(params.content);
  }
  return undefined;
}

/**
 * Build finding marker and complete comment body.
 */
export function buildFindingBody(params: {
  engine: SupportedEngine;
  round: number;
  head: string;
  fingerprint: string;
  occurrence: number;
  severity: SupportedSeverity;
  lens: string;
  content: string;
}): { marker: string; body: string } {
  if (!SUPPORTED_ENGINES.includes(params.engine)) {
    fail('engine must be one of: codex, claude, gemini, antigravity');
  }
  if (!Number.isSafeInteger(params.round) || params.round < 1) {
    fail('round must be a positive integer');
  }
  if (!Number.isSafeInteger(params.occurrence) || params.occurrence < 1) {
    fail('occurrence must be a positive integer');
  }
  if (!SUPPORTED_SEVERITIES.includes(params.severity)) {
    fail('severity must be one of: blocking, major, minor, nit');
  }
  const marker =
    `<!-- local-review:v3 engine=${params.engine} round=${params.round} ` +
    `head=${requireSha(params.head, 'head')} fingerprint=${requireToken(params.fingerprint, 'fingerprint')} ` +
    `occurrence=${params.occurrence} severity=${params.severity} ` +
    `lens=${requireToken(params.lens, 'lens')} ` +
    `content-sha256=${sha256Text(params.content)} -->`;
  return { marker, body: `${marker}\n${params.content}` };
}

/**
 * Build disposition marker and complete comment body.
 */
export function buildDispositionBody(params: {
  engine: SupportedEngine;
  round: number;
  head: string;
  fingerprint: string;
  occurrence: number;
  outcome: SupportedOutcome;
  content: string;
}): { marker: string; body: string } {
  if (!SUPPORTED_ENGINES.includes(params.engine)) {
    fail('engine must be one of: codex, claude, gemini, antigravity');
  }
  if (!Number.isSafeInteger(params.round) || params.round < 1) {
    fail('round must be a positive integer');
  }
  if (!Number.isSafeInteger(params.occurrence) || params.occurrence < 1) {
    fail('occurrence must be a positive integer');
  }
  if (!SUPPORTED_OUTCOMES.includes(params.outcome)) {
    fail('outcome must be one of: fixed, dismissed, deferred');
  }
  const marker =
    `<!-- local-review-disposition:v3 engine=${params.engine} round=${params.round} ` +
    `head=${requireSha(params.head, 'head')} fingerprint=${requireToken(params.fingerprint, 'fingerprint')} ` +
    `occurrence=${params.occurrence} outcome=${params.outcome} ` +
    `content-sha256=${sha256Text(params.content)} -->`;
  return { marker, body: `${marker}\n${params.content}` };
}

/**
 * Return true when `to` is strictly higher severity than `from`.
 */
export function isUpwardSeverity(
  from: SupportedSeverity,
  to: SupportedSeverity,
): boolean {
  const fromIndex = SUPPORTED_SEVERITIES.indexOf(from);
  const toIndex = SUPPORTED_SEVERITIES.indexOf(to);
  return fromIndex >= 0 && toIndex >= 0 && toIndex < fromIndex;
}

/**
 * Build upward severity-correction marker and complete comment body.
 */
export function buildSeverityCorrectionBody(params: {
  engine: SupportedEngine;
  round: number;
  head: string;
  fingerprint: string;
  occurrence: number;
  from: SupportedSeverity;
  to: SupportedSeverity;
  content: string;
}): { marker: string; body: string } {
  if (!SUPPORTED_ENGINES.includes(params.engine)) {
    fail('engine must be one of: codex, claude, gemini, antigravity');
  }
  if (!Number.isSafeInteger(params.round) || params.round < 1) {
    fail('round must be a positive integer');
  }
  if (!Number.isSafeInteger(params.occurrence) || params.occurrence < 1) {
    fail('occurrence must be a positive integer');
  }
  if (!SUPPORTED_SEVERITIES.includes(params.from)) {
    fail('from severity must be one of: blocking, major, minor, nit');
  }
  if (!SUPPORTED_SEVERITIES.includes(params.to)) {
    fail('severity must be one of: blocking, major, minor, nit');
  }
  if (!isUpwardSeverity(params.from, params.to)) {
    fail('severity correction must increase severity');
  }
  validateContentString(params.content);
  const marker =
    `<!-- local-review-severity:v3 engine=${params.engine} round=${params.round} ` +
    `head=${requireSha(params.head, 'head')} fingerprint=${requireToken(params.fingerprint, 'fingerprint')} ` +
    `occurrence=${params.occurrence} from=${params.from} to=${params.to} ` +
    `content-sha256=${sha256Text(params.content)} -->`;
  return { marker, body: `${marker}\n${params.content}` };
}

/**
 * Match a protocol marker at the start of a body string and verify its content hash.
 *
 * The marker must be the first complete line of the body. Anything ahead of it
 * would sit outside `content-sha256`, so accepting a marker at a later offset
 * would leave part of an authenticated comment unhashed.
 */
export function matchProtocol(
  body: string,
  pattern: RegExp,
  marker: string,
): RegExpExecArray | null {
  const matched = matchMarkerLine(body, pattern, marker);
  if (matched === null) {
    return null;
  }
  if (sha256Text(matched.content) !== matched.match.groups!['content_sha']) {
    fail(`authenticated ${marker} record has an invalid content hash`);
  }
  return matched.match;
}

/**
 * Enforce the shared marker layout and return the marker with its content.
 *
 * Every authenticated record in this protocol has the same shape: the marker is
 * the first complete line, and everything after it is non-empty content. Only
 * the digest differs — a finding hashes its prose, a roster hashes its prose
 * together with the declaration the prose exists to justify. Splitting the
 * layout rules out here keeps the two digests from drifting apart on which
 * bytes they are defined over.
 */
export function matchMarkerLine(
  body: string,
  pattern: RegExp,
  marker: string,
): { match: RegExpExecArray; content: string } | null {
  if (!body.includes(marker)) {
    return null;
  }
  const match = pattern.exec(body);
  if (!match || !match.groups) {
    fail(`authenticated ${marker} record is malformed`);
  }
  const matchEnd = match.index + match[0].length;
  if (match.index !== 0 || !body.slice(matchEnd).startsWith('\n')) {
    fail(`authenticated ${marker} record is not the first complete line`);
  }
  const content = body.slice(matchEnd + 1);
  if (!content.trim()) {
    fail(`authenticated ${marker} content is empty`);
  }
  return { match, content };
}

/**
 * Legacy tools placed their single marker before or after the prose. Require
 * one standalone marker and non-empty prose without imposing v3's hashed layout.
 */
export function verifyV1Marker(
  body: string,
  match: RegExpExecArray,
  label: string,
): void {
  const matchEnd = match.index + match[0].length;
  if (
    (body.match(/<!-- local-review(?:-disposition)?:v1\b/g) ?? []).length !==
      1 ||
    (match.index > 0 && body[match.index - 1] !== '\n') ||
    (matchEnd < body.length && !body.slice(matchEnd).startsWith('\n'))
  ) {
    fail(`actor-owned v1 ${label} marker is malformed`);
  }
  if (!(body.slice(0, match.index) + body.slice(matchEnd)).trim()) {
    fail(`actor-owned v1 ${label} content is empty`);
  }
}

/**
 * Match historical pseudo v3 marker.
 */
export function matchPseudoV3(body: string): PseudoV3Match | null {
  const regex = new RegExp(PSEUDO_V3_RE.source, 'gm');
  const matches: RegExpExecArray[] = [];
  let m: RegExpExecArray | null;
  while ((m = regex.exec(body)) !== null) {
    matches.push(m);
  }
  if (matches.length === 0) {
    return null;
  }
  const markerCount = (body.match(/<!-- local-review/g) || []).length;
  const first = matches[0]!;
  if (
    matches.length !== 1 ||
    markerCount !== 1 ||
    first.index === 0 ||
    body[first.index - 1] !== '\n' ||
    first.index + first[0].length !== body.length ||
    !body.slice(0, first.index).trim()
  ) {
    fail('authenticated historical local-review:v3 record is malformed');
  }
  return {
    fingerprint: first.groups!['fingerprint']!,
    outcome: first[0].includes('outcome=deferred') ? 'deferred' : undefined,
  };
}

/**
 * Match finding v3 marker in comment body.
 */
export function matchFinding(body: string): FindingV3Match | null {
  if (matchPseudoV3(body) !== null) {
    return null;
  }
  const match = matchProtocol(body, FINDING_V3_RE, '<!-- local-review:v3');
  if (!match || !match.groups) {
    return null;
  }
  return {
    engine: match.groups['engine'] as SupportedEngine,
    round: parseInt(match.groups['round']!, 10),
    head: match.groups['head']!,
    fingerprint: match.groups['fingerprint']!,
    occurrence: parseInt(match.groups['occurrence']!, 10),
    severity: match.groups['severity'] as SupportedSeverity,
    lens: match.groups['lens']!,
    contentSha: match.groups['content_sha']!,
  };
}

/**
 * Match disposition v3 marker in comment body.
 */
export function matchDisposition(body: string): DispositionV3Match | null {
  const match = matchProtocol(
    body,
    DISPOSITION_V3_RE,
    '<!-- local-review-disposition:v3',
  );
  if (!match || !match.groups) {
    return null;
  }
  return {
    engine: match.groups['engine'] as SupportedEngine,
    round: parseInt(match.groups['round']!, 10),
    head: match.groups['head']!,
    fingerprint: match.groups['fingerprint']!,
    occurrence: parseInt(match.groups['occurrence']!, 10),
    outcome: match.groups['outcome'] as SupportedOutcome,
    contentSha: match.groups['content_sha']!,
  };
}

/**
 * Match upward severity-correction v3 marker in comment body.
 */
export function matchSeverityCorrection(body: string): SeverityV3Match | null {
  if (
    body.includes('<!-- local-review-severity:') &&
    !body.includes('<!-- local-review-severity:v3')
  ) {
    fail('authenticated <!-- local-review-severity:v3 record is malformed');
  }
  const match = matchProtocol(
    body,
    SEVERITY_V3_RE,
    '<!-- local-review-severity:v3',
  );
  if (!match || !match.groups) {
    return null;
  }
  const from = match.groups['from'] as SupportedSeverity;
  const to = match.groups['to'] as SupportedSeverity;
  if (!isUpwardSeverity(from, to)) {
    fail(
      'authenticated <!-- local-review-severity:v3 record does not increase severity',
    );
  }
  return {
    engine: match.groups['engine'] as SupportedEngine,
    round: parseInt(match.groups['round']!, 10),
    head: match.groups['head']!,
    fingerprint: match.groups['fingerprint']!,
    occurrence: parseInt(match.groups['occurrence']!, 10),
    from,
    to,
    contentSha: match.groups['content_sha']!,
  };
}
