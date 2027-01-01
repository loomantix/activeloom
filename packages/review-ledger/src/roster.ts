import {
  COMPLETE_V3_RE,
  COMPLETE_V4_RE,
  engineIdentity,
  PASS_V3_RE,
  PASS_V4_RE,
  RECOVERY_V1_RE,
  ROSTER_ANY_MARKER,
  ROSTER_V1_MARKER,
  ROSTER_V1_RE,
  ROSTER_V2_MARKER,
  ROSTER_V2_RE,
  SUPPORTED_ENGINES,
} from './constants.js';
import { fail, LedgerError } from './errors.js';
import {
  assertActor,
  deleteIssueComment,
  findMatchingBody,
  getIssueComments,
  getPostedCommentId,
  postIssueComment,
  readLifecycle,
  verifyHead,
  verifyIssueComment,
} from './github.js';
import { requireSha, sha256Text } from './hash.js';
import {
  evaluateLensCoverage,
  parseCompletedLensesMarker,
  parseDeclinedLensesMarker,
} from './lens-coverage.js';
import { reviewRunForComment, reviewRuns } from './runs.js';
import {
  matchMarkerLine,
  matchProtocol,
  validateContentString,
  validateStorableContent,
} from './protocol.js';
import type {
  AttestationAtHead,
  CoverageParams,
  CoverageResult,
  CoverageTier,
  DeclinedLensEntry,
  LensCoveragePass,
  PostRosterParams,
  PostRosterResult,
  RosterMatch,
  RosterReport,
  SupportedEngine,
  SupportedLens,
} from './types.js';

/** Parse the `reviewers=` field into a validated engine list. */
export function parseReviewers(
  raw: string,
  author: SupportedEngine,
  options?: { excludeAuthor?: boolean | undefined },
): SupportedEngine[] {
  if (raw === 'none') {
    return [];
  }
  const reviewers = validateReviewers(
    raw.split(','),
    author,
    engineIdentity,
    options,
  );
  requireIndependentReviewer(reviewers, author);
  return reviewers;
}

/** Refuse a new roster whose only reviewer is the author: that is solo review. */
function requireIndependentReviewer(
  reviewers: readonly SupportedEngine[],
  author: SupportedEngine,
): void {
  if (
    reviewers.length > 0 &&
    reviewers.every(
      (engine) => engineIdentity(engine) === engineIdentity(author),
    )
  ) {
    fail(
      'the author engine cannot be the only reviewer; declare a solo relay with --reviewers none',
    );
  }
}

/**
 * Validate that reviewers are supported engines, distinct, and respect
 * `excludeAuthor` when enabled.
 *
 * A stored roster passes `sameSpelling`: one naming both spellings of an engine
 * must still parse so that a new roster can supersede it. Coverage refuses it.
 */
function validateReviewers(
  reviewers: readonly string[],
  author: SupportedEngine,
  identity: (engine: string) => string = engineIdentity,
  options?: { excludeAuthor?: boolean | undefined },
): SupportedEngine[] {
  const excludeAuthor = options?.excludeAuthor ?? false;
  const maxReviewers = excludeAuthor ? 2 : 3;
  if (reviewers.length > maxReviewers) {
    fail(
      excludeAuthor
        ? 'a roster may declare at most two reviewers'
        : 'a roster may declare at most three reviewers',
    );
  }
  const validated: SupportedEngine[] = [];
  for (const candidate of reviewers) {
    if (!SUPPORTED_ENGINES.includes(candidate as SupportedEngine)) {
      fail(`reviewer must be one of: ${SUPPORTED_ENGINES.join(', ')}`);
    }
    const engine = candidate as SupportedEngine;
    if (excludeAuthor && identity(engine) === identity(author)) {
      fail(
        engine === author
          ? 'the author engine cannot also be listed as a reviewer'
          : `the author engine cannot also be listed as a reviewer: ${engine} and ${author} are one engine`,
      );
    }
    const twin = validated.find(
      (prior) => identity(prior) === identity(engine),
    );
    if (twin !== undefined) {
      fail(
        twin === engine
          ? 'reviewers must be distinct'
          : `reviewers must be distinct engines: ${twin} and ${engine} are one engine`,
      );
    }
    validated.push(engine);
  }
  return validated;
}

function sameSpelling(engine: string): string {
  return engine;
}

/** Parse the `reviewers=` field of a roster that is already posted. */
function parseStoredReviewers(
  raw: string,
  author: SupportedEngine,
  excludeAuthor: boolean,
): SupportedEngine[] {
  return raw === 'none'
    ? []
    : validateReviewers(raw.split(','), author, sameSpelling, {
        excludeAuthor,
      });
}

/** Refuse an effective roster that counts one engine twice. */
function requireDistinctEngines(roster: RosterReport): void {
  if (roster.author === null) return;
  const reviewerIdentities = roster.reviewers.map(engineIdentity);
  const distinctReviewers =
    new Set(reviewerIdentities).size === reviewerIdentities.length;
  const authorExcluded =
    !roster.excludeAuthor ||
    !reviewerIdentities.includes(engineIdentity(roster.author));
  if (distinctReviewers && authorExcluded) return;
  fail(
    `roster comment ${roster.commentId} names gemini and antigravity, which are one engine; declare a corrected roster with post-roster`,
  );
}

/** Canonical pre-image for a roster:v2 `declaration-sha256`. */
export function rosterDigestInput(fields: {
  author: SupportedEngine;
  reviewers: string;
  head: string;
  supersedes: number | null;
  excludeAuthor?: boolean | undefined;
  content: string;
}): string {
  const lines = [
    'local-review-roster:v2',
    `author=${fields.author}`,
    `reviewers=${fields.reviewers}`,
    `head=${fields.head}`,
    `supersedes=${fields.supersedes === null ? 'none' : fields.supersedes}`,
  ];
  if (fields.excludeAuthor !== undefined) {
    lines.push(`exclude-author=${fields.excludeAuthor}`);
  }
  lines.push('', fields.content);
  return lines.join('\n');
}

/** Render a validated reviewer list as the marker's `reviewers=` value. */
function formatReviewers(reviewers: readonly SupportedEngine[]): string {
  return reviewers.length === 0 ? 'none' : reviewers.join(',');
}

/** Match the roster marker in a comment body and verify its digest. */
export function matchRoster(body: string): RosterMatch | null {
  const occurrences = body.split(ROSTER_ANY_MARKER).length - 1;
  if (occurrences === 0) {
    return null;
  }
  if (occurrences > 1) {
    fail('a comment carries more than one local-review roster marker');
  }
  if (body.includes(ROSTER_V2_MARKER)) {
    return matchRosterV2(body);
  }
  if (body.includes(ROSTER_V1_MARKER)) {
    return matchRosterV1(body);
  }
  fail('local-review roster record is of an unsupported protocol version');
}

function matchRosterV2(body: string): RosterMatch {
  const matched = matchMarkerLine(body, ROSTER_V2_RE, ROSTER_V2_MARKER);
  if (matched === null) {
    fail('local-review roster record is malformed');
  }
  const groups = matched.match.groups!;
  const author = groups['author'] as SupportedEngine;
  const rawSupersedes = groups['supersedes']!;
  const supersedes =
    rawSupersedes === 'none' ? null : parseInt(rawSupersedes, 10);
  if (supersedes !== null && !Number.isSafeInteger(supersedes)) {
    fail('local-review roster supersedes must be a comment id');
  }
  const rawExcludeAuthor = groups['exclude_author'];
  const explicitExcludeAuthor =
    rawExcludeAuthor === undefined ? undefined : rawExcludeAuthor === 'true';
  const expected = sha256Text(
    rosterDigestInput({
      author,
      reviewers: groups['reviewers']!,
      head: groups['head']!,
      supersedes,
      excludeAuthor: explicitExcludeAuthor,
      content: matched.content,
    }),
  );
  if (expected !== groups['declaration_sha']) {
    fail(
      'authenticated local-review-roster:v2 record has an invalid declaration hash',
    );
  }
  // Legacy v2 markers without exclude-author= preserve strict author exclusion.
  const excludeAuthor = explicitExcludeAuthor ?? true;
  return {
    version: 2,
    author,
    reviewers: parseStoredReviewers(
      groups['reviewers']!,
      author,
      excludeAuthor,
    ),
    head: groups['head']!,
    supersedes,
    excludeAuthor,
    digest: groups['declaration_sha']!,
  };
}

function matchRosterV1(body: string): RosterMatch {
  const match = matchProtocol(body, ROSTER_V1_RE, ROSTER_V1_MARKER);
  if (!match?.groups) {
    fail('local-review roster record is malformed');
  }
  const author = match.groups['author'] as SupportedEngine;
  return {
    version: 1,
    author,
    reviewers: parseStoredReviewers(match.groups['reviewers']!, author, true),
    head: null,
    supersedes: null,
    excludeAuthor: true,
    digest: match.groups['content_sha']!,
  };
}

/** Build the roster:v2 marker and its complete comment body. */
export function buildRosterBody(params: {
  author: SupportedEngine;
  reviewers: readonly SupportedEngine[];
  head: string;
  supersedes: number | null;
  excludeAuthor?: boolean | undefined;
  content: string;
}): { marker: string; body: string } {
  if (!SUPPORTED_ENGINES.includes(params.author)) {
    fail(`author must be one of: ${SUPPORTED_ENGINES.join(', ')}`);
  }
  const excludeAuthor = params.excludeAuthor ?? false;
  validateContentString(params.content);
  validateReviewers(params.reviewers, params.author, engineIdentity, {
    excludeAuthor,
  });
  requireIndependentReviewer(params.reviewers, params.author);
  requireSha(params.head, 'head');
  if (
    params.supersedes !== null &&
    (!Number.isSafeInteger(params.supersedes) || params.supersedes < 1)
  ) {
    fail('supersedes must be a positive comment id');
  }
  const reviewers = formatReviewers(params.reviewers);
  const declarationSha = sha256Text(
    rosterDigestInput({
      author: params.author,
      reviewers,
      head: params.head,
      supersedes: params.supersedes,
      excludeAuthor,
      content: params.content,
    }),
  );
  const marker =
    `${ROSTER_V2_MARKER} author=${params.author} reviewers=${reviewers} ` +
    `head=${params.head} ` +
    `supersedes=${params.supersedes === null ? 'none' : params.supersedes} ` +
    `exclude-author=${excludeAuthor} ` +
    `declaration-sha256=${declarationSha} -->`;
  return { marker, body: `${marker}\n${params.content}` };
}

function absentRoster(): RosterReport {
  return {
    present: false,
    version: null,
    author: null,
    reviewers: [],
    head: null,
    commentId: null,
    supersedes: null,
    excludeAuthor: null,
    chain: [],
  };
}

interface RosterCandidate {
  id: number;
  match: RosterMatch;
}

/** Parse every roster-shaped comment in an actor-owned row set. */
function rosterCandidates(
  rows: Array<Record<string, unknown>>,
): RosterCandidate[] {
  const candidates: RosterCandidate[] = [];
  for (const row of rows) {
    const body = String(row['body'] ?? '');
    if (!body.includes(ROSTER_ANY_MARKER)) {
      continue;
    }
    const match = matchRoster(body);
    if (match === null || typeof row['id'] !== 'number') {
      fail('local-review roster record is malformed');
    }
    candidates.push({ id: row['id'] as number, match });
  }
  return candidates.sort((a, b) => a.id - b.id);
}

/** Resolve the effective roster from the append-only supersession chain. */
export function resolveRoster(
  rows: Array<Record<string, unknown>>,
): RosterReport {
  const candidates = rosterCandidates(rows);
  if (candidates.length === 0) {
    return absentRoster();
  }
  const links = candidates.filter((row) => row.match.version === 2);
  if (links.length === 0) {
    return resolveLegacyRoster(candidates);
  }

  const byId = new Map(candidates.map((row) => [row.id, row]));
  const superseded = new Set<number>();
  let roots = 0;
  for (const link of links) {
    const predecessor = link.match.supersedes;
    if (predecessor === null) {
      roots += 1;
      continue;
    }
    const target = byId.get(predecessor);
    if (target === undefined) {
      fail(
        `local-review roster supersedes comment ${predecessor}, which is not a roster on this pull request`,
      );
    }
    if (predecessor >= link.id) {
      fail('local-review roster supersedes a later declaration');
    }
    if (superseded.has(predecessor)) {
      fail('local-review roster supersession chain forks');
    }
    superseded.add(predecessor);
    if (target.match.version !== 2) {
      roots += 1;
    }
  }
  if (roots !== 1) {
    fail(
      roots === 0
        ? 'local-review roster supersession chain has no first declaration'
        : 'local-review roster declares more than one supersession chain',
    );
  }

  const tips = links.filter((link) => !superseded.has(link.id));
  if (tips.length !== 1) {
    fail('local-review roster supersession chain does not resolve to one tip');
  }
  const tip = tips[0]!;

  const chain: number[] = [];
  let cursor: RosterCandidate | undefined = tip;
  while (cursor !== undefined) {
    chain.unshift(cursor.id);
    const predecessor: number | null = cursor.match.supersedes;
    cursor = predecessor === null ? undefined : byId.get(predecessor);
  }
  if (chain.length !== candidates.length) {
    fail('local-review roster supersession chain does not cover every roster');
  }

  return {
    present: true,
    version: 2,
    author: tip.match.author,
    reviewers: tip.match.reviewers,
    head: tip.match.head,
    commentId: tip.id,
    supersedes: tip.match.supersedes,
    excludeAuthor: tip.match.excludeAuthor,
    chain,
  };
}

/** Resolve a pull request that carries only pre-v2 rosters. */
function resolveLegacyRoster(candidates: RosterCandidate[]): RosterReport {
  if (candidates.length !== 1) {
    fail('local-review roster is declared more than once');
  }
  const only = candidates[0]!;
  return {
    present: true,
    version: 1,
    author: only.match.author,
    reviewers: only.match.reviewers,
    head: null,
    commentId: only.id,
    supersedes: null,
    excludeAuthor: true,
    chain: [only.id],
  };
}

/**
 * Read the effective actor-owned roster declared on a pull request.
 */
export function readRoster(params: {
  repo: string;
  pr: number;
  actor?: string | undefined;
}): RosterReport {
  assertActor(params.actor);
  const roster = resolveRoster(getIssueComments(params.repo, params.pr));
  const run = readLifecycle(params.repo, params.pr).run;
  return run?.ownerTransition && (roster.commentId ?? 0) <= run.commentId
    ? resolveRoster([])
    : roster;
}

function reconcileConcurrentRoster(
  repo: string,
  pr: number,
  body: string,
  postedCommentId: number,
): { commentId: number; usedPostedComment: boolean } {
  const rows = getIssueComments(repo, pr).filter(
    (row) => String(row['body'] ?? '') === body,
  );
  if (rows.some((row) => typeof row['id'] !== 'number')) {
    fail('local-review roster conflicts with concurrent evidence');
  }
  if (rows.length === 0) {
    fail('local-review roster conflicts with concurrent evidence');
  }

  const ids = rows.map((row) => row['id'] as number).sort((a, b) => a - b);
  const canonical = ids[0]!;
  for (const duplicate of ids.slice(1)) {
    deleteIssueComment(repo, pr, duplicate);
  }
  return {
    commentId: canonical,
    usedPostedComment: canonical === postedCommentId,
  };
}

/** Declare, or re-declare, the engines participating in this review relay. */
export function postRoster(params: PostRosterParams): PostRosterResult {
  validateStorableContent(params.content);
  assertActor(params.actor);
  requireSha(params.head, 'head');
  verifyHead(params.repo, params.pr, params.head);

  const rows = getIssueComments(params.repo, params.pr);
  const existing = resolveRoster(rows);
  const currentRun = readLifecycle(params.repo, params.pr).run;
  const needsFreshRoster = Boolean(
    currentRun?.ownerTransition &&
    (existing.commentId ?? 0) <= currentRun.commentId,
  );

  // An omitted mode keeps the superseded roster's; only an explicit one changes it.
  const inherited = needsFreshRoster ? null : existing.excludeAuthor;
  const excludeAuthor = params.excludeAuthor ?? inherited ?? false;
  const replayCandidate =
    existing.present && existing.version === 2 && !needsFreshRoster
      ? buildRosterBody({
          author: params.author,
          reviewers: params.reviewers,
          head: params.head,
          supersedes: existing.supersedes,
          excludeAuthor,
          content: params.content,
        })
      : null;
  const effectiveBody =
    existing.commentId === null
      ? null
      : (rows.find((row) => row['id'] === existing.commentId)?.['body'] ??
        null);
  const isReplay =
    replayCandidate !== null && effectiveBody === replayCandidate.body;

  const supersedes = isReplay ? existing.supersedes : existing.commentId;
  const { marker, body } = isReplay
    ? replayCandidate
    : buildRosterBody({
        author: params.author,
        reviewers: params.reviewers,
        head: params.head,
        supersedes,
        excludeAuthor,
        content: params.content,
      });

  let commentId: number;
  let replayed = false;
  let created = false;

  if (isReplay) {
    commentId = existing.commentId!;
    replayed = true;
  } else {
    created = true;
    try {
      const response = postIssueComment(params.repo, params.pr, body);
      commentId = getPostedCommentId(response);
    } catch (error) {
      if (error instanceof LedgerError) {
        const recovered = findMatchingBody(
          getIssueComments(params.repo, params.pr),
          marker,
          body,
        );
        if (recovered === null) throw error;
        commentId = recovered;
        replayed = true;
        created = false;
      } else {
        throw error;
      }
    }
  }

  let chain: number[];
  try {
    if (created) {
      const reconciled = reconcileConcurrentRoster(
        params.repo,
        params.pr,
        body,
        commentId,
      );
      commentId = reconciled.commentId;
      replayed = replayed || !reconciled.usedPostedComment;
      created = reconciled.usedPostedComment;
    }
    verifyIssueComment(params.repo, commentId, body, undefined, params.pr);
    const roster = resolveRoster(getIssueComments(params.repo, params.pr));
    if (roster.commentId !== commentId) {
      fail('could not verify the effective local-review roster after posting');
    }
    chain = roster.chain;
    verifyHead(params.repo, params.pr, params.head);
  } catch (error) {
    if (created) {
      try {
        deleteIssueComment(params.repo, params.pr, commentId);
      } catch (rollbackError) {
        throw new LedgerError(
          `roster verification failed and rollback could not be verified: ${
            (rollbackError as { message?: string }).message ??
            String(rollbackError)
          }`,
          { cause: error },
        );
      }
    }
    throw error;
  }

  return {
    comment_id: commentId,
    author: params.author,
    reviewers: [...params.reviewers],
    head: params.head,
    supersedes,
    superseded: supersedes !== null,
    exclude_author: excludeAuthor,
    chain,
    replayed,
    verified: true,
  };
}

/** Match one attestation whose marker is the first complete line. */
function matchAttestationMarker(
  body: string,
  pattern: RegExp,
): RegExpExecArray | null {
  const match = pattern.exec(body);
  if (!match || !match.groups || match.index !== 0) {
    return null;
  }
  const matchEnd = match[0].length;
  if (!body.slice(matchEnd).startsWith('\n')) {
    return null;
  }
  if (!body.slice(matchEnd + 1).trim()) {
    return null;
  }
  return match;
}

/** Parse one v3 or v4 pass/complete attestation marker at line 1. */
function parseAttestationRow(
  body: string,
): {
  rawMarker: string;
  engine: SupportedEngine;
  round: number;
  head: string;
  status: 'clean' | 'changed';
  classification: 'clean' | 'minor' | 'material';
  protocolVersion: 3 | 4;
  completedLenses?: SupportedLens[] | undefined;
  declinedLenses?: DeclinedLensEntry[] | undefined;
} | null {
  const passV4 = matchAttestationMarker(body, PASS_V4_RE);
  const completeV4 = matchAttestationMarker(body, COMPLETE_V4_RE);
  const passV3 = matchAttestationMarker(body, PASS_V3_RE);
  const completeV3 = matchAttestationMarker(body, COMPLETE_V3_RE);
  const match = passV4 ?? completeV4 ?? passV3 ?? completeV3;
  if (!match?.groups) {
    return null;
  }
  const engine = match.groups['engine'] as SupportedEngine;
  const round = parseInt(match.groups['round']!, 10);
  const head = match.groups['head']!;
  const isV4 = match === passV4 || match === completeV4;
  const isClean = match === passV4 || match === passV3;
  const classification = isClean
    ? 'clean'
    : (match.groups['classification'] as 'minor' | 'material');
  if (isV4) {
    const completedLenses = parseCompletedLensesMarker(
      match.groups['completed']!,
    );
    const declinedLenses = parseDeclinedLensesMarker(
      match.groups['declined']!,
      completedLenses,
    );
    return {
      rawMarker: match[0],
      engine,
      round,
      head,
      status: isClean ? 'clean' : 'changed',
      classification,
      protocolVersion: 4,
      completedLenses,
      declinedLenses,
    };
  }
  return {
    rawMarker: match[0],
    engine,
    round,
    head,
    status: isClean ? 'clean' : 'changed',
    classification,
    protocolVersion: 3,
  };
}

/** Collect actor-owned pass and completion attestations naming an exact head. */
export function attestationsAtHead(
  rows: Array<Record<string, unknown>>,
  head: string,
  minimumCommentId = 0,
): AttestationAtHead[] {
  const found: AttestationAtHead[] = [];
  const identities = new Map<string, string>();
  const runs = reviewRuns(rows);
  for (const row of rows) {
    if (Number(row['id']) <= minimumCommentId) continue;
    const body = String(row['body'] ?? '');
    const parsed = parseAttestationRow(body);
    if (!parsed) {
      continue;
    }
    const run = reviewRunForComment(runs, row['id']);
    if (run?.lensProtocolVersion === 4 && parsed.protocolVersion !== 4) {
      fail(
        'v4 review run rejects downgraded v3 attestation marker; all passes in a v4 run must record structured lenses',
      );
    }
    const identity = `${run?.id ?? 'legacy'}|${engineIdentity(parsed.engine)}|${parsed.round}`;
    const prior = identities.get(identity);
    if (prior !== undefined && prior !== parsed.rawMarker) {
      fail('local-review attestation identity is duplicated');
    }
    if (prior !== undefined) continue;
    identities.set(identity, parsed.rawMarker);
    if (parsed.head === head) {
      found.push({
        engine: parsed.engine,
        round: parsed.round,
        status: parsed.status,
        protocolVersion: parsed.protocolVersion,
        ...(parsed.completedLenses
          ? { completedLenses: parsed.completedLenses }
          : {}),
        ...(parsed.declinedLenses
          ? { declinedLenses: parsed.declinedLenses }
          : {}),
      });
    }
  }
  return found;
}

/** Collect all passes in the active run (or PR if legacy) for lens evaluation. */
export function collectRunLensPasses(
  rows: Array<Record<string, unknown>>,
  minimumCommentId = 0,
): LensCoveragePass[] {
  const runs = reviewRuns(rows);
  const latestRun = runs.at(-1);
  const floorId = Math.max(minimumCommentId, latestRun?.commentId ?? 0);
  const ordered = [...rows].sort((a, b) => Number(a['id']) - Number(b['id']));
  const identities = new Map<string, string>();
  const passes: LensCoveragePass[] = [];
  for (const row of ordered) {
    if (Number(row['id']) <= floorId) continue;
    const body = String(row['body'] ?? '');
    const recovery = RECOVERY_V1_RE.exec(body)?.groups;
    if (recovery && latestRun && recovery['run'] === latestRun.id) {
      // A recovered pass covers nothing and supersedes the engine's earlier pass.
      passes.push({
        engine: recovery['engine'] as SupportedEngine,
        round: Number(recovery['round']),
        head: recovery['head']!,
        status: 'blocked',
        classification: 'blocked',
        protocolVersion: latestRun.lensProtocolVersion,
      });
      continue;
    }
    const parsed = parseAttestationRow(body);
    if (!parsed) continue;
    if (latestRun?.lensProtocolVersion === 4 && parsed.protocolVersion !== 4) {
      fail(
        'v4 review run rejects downgraded v3 attestation marker; all passes in a v4 run must record structured lenses',
      );
    }
    const identity = `${latestRun?.id ?? 'legacy'}|${engineIdentity(parsed.engine)}|${parsed.round}`;
    const prior = identities.get(identity);
    if (prior !== undefined && prior !== parsed.rawMarker) {
      fail('local-review attestation identity is duplicated');
    }
    if (prior !== undefined) continue;
    identities.set(identity, parsed.rawMarker);
    passes.push({
      engine: parsed.engine,
      round: parsed.round,
      head: parsed.head,
      status: parsed.status,
      classification: parsed.classification,
      protocolVersion: parsed.protocolVersion,
      completedLenses: parsed.completedLenses,
      declinedLenses: parsed.declinedLenses,
    });
  }
  return passes;
}

/**
 * Whether a pass from an earlier round recorded v4 lenses. A pull request with
 * no run comment has no version pin, so this stops a later v3 result from
 * dropping an attested refusal.
 */
export function hasEarlierV4Pass(
  rows: Array<Record<string, unknown>>,
  round: number,
): boolean {
  const floorId = reviewRuns(rows).at(-1)?.commentId ?? 0;
  return rows.some((row) => {
    if (Number(row['id']) <= floorId) return false;
    const parsed = parseAttestationRow(String(row['body'] ?? ''));
    return parsed?.protocolVersion === 4 && parsed.round < round;
  });
}

/** Classify how many distinct non-author engines reviewed the exact head. */
export function coverageTier(count: number): CoverageTier {
  if (count === 0) return 'solo';
  if (count === 1) return 'cross';
  return 'full';
}

/** Report cross-model review coverage for the pull request's exact current head. */
export function coverage(params: CoverageParams): CoverageResult {
  assertActor(params.actor);
  verifyHead(params.repo, params.pr, params.head);
  const rows = getIssueComments(params.repo, params.pr);
  const currentRun = readLifecycle(params.repo, params.pr).run;
  const minimumCommentId = currentRun?.ownerTransition
    ? currentRun.commentId
    : 0;
  const resolvedRoster = resolveRoster(rows);
  const roster =
    minimumCommentId && (resolvedRoster.commentId ?? 0) <= minimumCommentId
      ? resolveRoster([])
      : resolvedRoster;
  requireDistinctEngines(roster);
  const attested = attestationsAtHead(rows, params.head, minimumCommentId);
  const runPasses = collectRunLensPasses(rows, minimumCommentId);

  const attestedEngines = [
    ...new Set(attested.map((row) => row.engine)),
  ].sort();
  // A reviewer is matched by engine, not spelling, so either name of one
  // engine attests for it.
  const attestedIdentities = new Set(attestedEngines.map(engineIdentity));
  const attestedBy = (engine: string): boolean =>
    attestedIdentities.has(engineIdentity(engine));
  const nonAuthorAttested = roster.reviewers.filter(
    (engine) =>
      attestedBy(engine) &&
      (roster.author === null ||
        engineIdentity(engine) !== engineIdentity(roster.author)),
  );
  const missingReviewers = roster.reviewers.filter(
    (engine) => !attestedBy(engine),
  );

  const authorAttested = roster.author !== null && attestedBy(roster.author);
  const rosterStale = roster.present && roster.head !== params.head;
  const soloDeclared = roster.present && roster.reviewers.length === 0;
  const soloAcknowledged = soloDeclared && roster.version === 2 && !rosterStale;
  const lensEval = evaluateLensCoverage({
    head: params.head,
    author: roster.author,
    reviewers: roster.reviewers,
    excludeAuthor: roster.excludeAuthor ?? true,
    soloDeclared,
    passes: runPasses,
  });
  const report: CoverageResult = {
    head: params.head,
    rosterPresent: roster.present,
    rosterVersion: roster.version,
    rosterHead: roster.head,
    rosterStale,
    rosterChain: roster.chain,
    author: roster.author,
    reviewers: [...roster.reviewers],
    excludeAuthor: roster.excludeAuthor,
    attestedAtHead: attestedEngines,
    nonAuthorAttested,
    missingReviewers,
    authorAttested,
    tier: coverageTier(nonAuthorAttested.length),
    soloDeclared,
    soloAcknowledged,
    ...(lensEval.declinedLenses.length > 0
      ? {
          declinedLenses: lensEval.declinedLenses,
          uncoveredLenses: lensEval.uncoveredLenses,
          allDeclinedCovered: lensEval.allDeclinedCovered,
        }
      : {}),
    roundComplete:
      roster.present &&
      missingReviewers.length === 0 &&
      (!soloDeclared || (soloAcknowledged && authorAttested)) &&
      lensEval.allDeclinedCovered,
    verified: true,
  };
  verifyHead(params.repo, params.pr, params.head);
  return report;
}

/** Compute coverage and error if the review evidence is invalid or incomplete. */
export function verifyCoverage(params: CoverageParams): CoverageResult {
  const report = coverage(params);
  if (!report.rosterPresent) {
    fail(
      'no local-review roster is declared on this pull request; run post-roster before claiming coverage',
    );
  }
  if (report.missingReviewers.length > 0) {
    fail(
      `declared reviewers have not attested this head: ${report.missingReviewers.join(', ')}`,
    );
  }
  if (report.soloDeclared && report.rosterVersion !== 2) {
    fail(
      'this solo relay is declared in the roster:v1 grammar, whose declaration sits outside its own hash; ' +
        're-post it with post-roster to record the same choice as roster:v2 evidence',
    );
  }
  if (report.soloDeclared && report.rosterStale) {
    fail(
      `this solo relay was declared at ${report.rosterHead ?? '<no head>'}, not at ${report.head}; ` +
        're-post it with post-roster --head ' +
        `${report.head} to declare the same choice over the code that is here now`,
    );
  }
  if (report.soloAcknowledged && !report.authorAttested) {
    fail(
      'a declared solo relay still requires the author engine to attest this head',
    );
  }
  if (report.uncoveredLenses && report.uncoveredLenses.length > 0) {
    fail(
      `declined lenses lack independent clean coverage at ${report.head}: ${report.uncoveredLenses.join(', ')}`,
    );
  }
  return report;
}
