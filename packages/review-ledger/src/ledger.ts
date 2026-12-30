import { execFileSync } from 'node:child_process';
import {
  revalidatedComments,
  matchRevalidation,
  requireRevalidationRun,
} from './revalidation.js';
import { classifyPath } from './changeset.js';
import {
  COMPLETE_V3_RE,
  COMPLETE_V4_RE,
  engineIdentity,
  DISPOSITION_V1,
  DISPOSITION_V1_RE,
  FINDING_V1,
  FINDING_V1_RE,
  LEGACY_PROTOCOL_VERSION,
  LEGACY_THREAD_MARKER_RE,
  MODEL_ID_RE,
  PASS_V3_RE,
  PASS_V4_RE,
  PROTOCOL_THREAD_MARKER_RE,
  PR_V1_MARKERS,
  PROTOCOL_VERSION,
  SUBPROCESS_MAX_BUFFER,
} from './constants.js';
import {
  formatDeclinedLensesMarker,
  validateCompletedLenses,
  validateDeclinedLenses,
  validateRefusalFile,
  validateRefusalOrigin,
} from './lens-coverage.js';
import { collectRunLensPasses, hasEarlierV4Pass } from './roster.js';
import { classifyRangeEffect } from './effect.js';
import { fail, LedgerError } from './errors.js';
import {
  assertActor,
  assertLiveActor,
  assertThreadScope,
  compareIsForward,
  currentActor,
  deleteIssueComment,
  findMatchingAttestation,
  findMatchingBody,
  findRootThread,
  getGitHubRunner,
  getIssueComments,
  getPostedCommentId,
  getPrFiles,
  getReviewComments,
  getThreadState,
  loadAllowedHeads,
  loadHistoricalCommentIds,
  postInlineComment,
  postIssueComment,
  postReviewComment,
  postReviewReply,
  reviewThreads,
  rowsHaveHistoricalMarkers,
  setThreadState,
  verifyComment,
  verifyGitTransition,
  verifyHead,
  verifyIssueComment,
  verifyPseudoV3History,
  verifyReviewBase,
} from './github.js';
import { sha256Bytes, sha256Text } from './hash.js';
import { validateAnchor } from './diff.js';
import {
  buildDispositionBody,
  buildFindingBody,
  buildSeverityCorrectionBody,
  isUpwardSeverity,
  matchDisposition,
  matchFinding,
  matchPseudoV3,
  matchSeverityCorrection,
  readLegacyBody,
  resolveContent,
  verifyV1Marker,
} from './protocol.js';
import {
  readResult,
  readResultBytes,
  resultHead,
  validateResultData,
  writeResultFile,
} from './result.js';
import { reviewRuns, type ReviewRun } from './runs.js';
import {
  archiveResultRecovery,
  historicalSnapshotDigest,
  readResultRecovery,
  saveResultRecovery,
} from './recovery.js';
import type {
  AttestParams,
  AttestResult,
  CorrectSeverityParams,
  CorrectSeverityResult,
  DisposeParams,
  DisposeResult,
  DispositionV1Match,
  DispositionV3Match,
  FinalizeParams,
  FindingV1Match,
  FindingV3Match,
  GitHubReviewCommentNode,
  GitHubReviewThreadNode,
  LedgerResult,
  PostFindingParams,
  PostFindingResult,
  PostPrCommentParams,
  PreflightAnchorParams,
  PreflightAnchorResult,
  PreflightFixParams,
  PreflightFixResult,
  PreflightPublishParams,
  PreflightPublishResult,
  CheckBlockedRoundParams,
  CheckBlockedRoundResult,
  ReconcileParams,
  ReconcileResult,
  RecoverResultParams,
  ReopenOccurrenceParams,
  ReopenOccurrenceResult,
  SeverityV3Match,
  SupportedSeverity,
  ReplyParams,
  ResolveParams,
  ResolveResult,
  SupportedEngine,
  VerifyLedgerParams,
  VerifyLedgerResult,
  WriteResultParams,
} from './types.js';

/** Read the effective occurrence context while preserving the persisted ledger. */
function ledgerComments(repo: string, pr: number): GitHubReviewCommentNode[] {
  return revalidatedComments(getReviewComments(repo, pr), repo, pr);
}

function requireCarriedFixRun(params: PreflightFixParams) {
  const records = getReviewComments(params.repo, params.pr)
    .map((row) => matchRevalidation(String(row.body ?? '')))
    .filter(
      (record) =>
        record?.fingerprint === params.fingerprint &&
        record.occurrence === params.occurrence,
    );
  const latest = records.at(-1);
  if (latest) {
    const run = requireRevalidationRun(params);
    if (
      run.id !== latest.runId ||
      run.commentId !== latest.runCommentId ||
      run.maxRounds !== latest.maxRounds ||
      latest.engine !== params.engine ||
      latest.round !== params.round
    )
      fail('carried finding belongs to a different active run or pass');
  }
  return latest;
}

/**
 * Extract every actor-owned protocol record from a review thread.
 *
 * A comment that presents itself as a local-review record but does not parse as
 * one is fatal, never skipped: silently ignoring an unparsable marker is how a
 * mangled or forged record disappears from the ledger instead of failing it.
 */
export function threadProtocolRecords(
  thread: GitHubReviewThreadNode,
  historicalCommentIds?: Set<number> | undefined,
): {
  findingsV3: Array<[number, FindingV3Match]>;
  dispositionsV3: Array<[number, DispositionV3Match]>;
  severitiesV3: Array<[number, SeverityV3Match]>;
  findingsV1: Array<[number, FindingV1Match]>;
  dispositionsV1: Array<[number, DispositionV1Match]>;
} {
  verifyPseudoV3History([thread], historicalCommentIds);
  const rawComments = thread.comments.nodes;
  const hasRevalidation = rawComments.some((row) =>
    String(row.body ?? '').includes('<!-- local-review-revalidation:'),
  );
  if (
    hasRevalidation &&
    (!thread.repository?.nameWithOwner ||
      thread.pullRequest?.number === undefined)
  )
    fail('revalidation thread requires repository and PR scope');
  const comments = hasRevalidation
    ? revalidatedComments(
        rawComments,
        thread.repository!.nameWithOwner!,
        thread.pullRequest!.number!,
        true,
      )
    : rawComments;
  const actor = currentActor();

  const findingsV3: Array<[number, FindingV3Match]> = [];
  const dispositionsV3: Array<[number, DispositionV3Match]> = [];
  const severitiesV3: Array<[number, SeverityV3Match]> = [];
  const findingsV1: Array<[number, FindingV1Match]> = [];
  const dispositionsV1: Array<[number, DispositionV1Match]> = [];

  for (let index = 0; index < comments.length; index++) {
    const row = comments[index]!;
    const body = String(row.body ?? '');
    const author = row.author ?? row.user;
    if (!author || typeof author.login !== 'string') {
      if (body.includes('<!-- local-review')) {
        fail('could not establish local-review comment ownership');
      }
      continue;
    }
    if (author.login !== actor) {
      continue;
    }

    const firstLine = body.split('\n', 1)[0]!.replace(/\r$/, '');
    const pseudo = matchPseudoV3(body);
    const findingV3 = matchFinding(body);
    const dispositionV3 = matchDisposition(body);
    const severityV3 = matchSeverityCorrection(body);
    if (body.includes('<!-- local-review:v3') && !findingV3 && !pseudo) {
      fail('actor-owned local-review:v3 marker is malformed or unsupported');
    }

    const findingV1 = FINDING_V1_RE.exec(body);
    const dispositionV1 = DISPOSITION_V1_RE.exec(body);

    if (
      PROTOCOL_THREAD_MARKER_RE.test(firstLine) &&
      !findingV3 &&
      !dispositionV3 &&
      !severityV3 &&
      !findingV1 &&
      !dispositionV1
    ) {
      fail('actor-owned local-review marker is malformed or unsupported');
    }

    if (findingV3) {
      if (typeof row['createdAt'] === 'string') {
        findingV3.postedAt = row['createdAt'];
      }
      findingsV3.push([index, findingV3]);
    }
    if (dispositionV3) {
      dispositionsV3.push([index, dispositionV3]);
    }
    if (severityV3) {
      severitiesV3.push([index, severityV3]);
    }

    const legacyMarker = LEGACY_THREAD_MARKER_RE.test(firstLine);
    if (
      (body.includes(FINDING_V1) ||
        body.includes(DISPOSITION_V1) ||
        legacyMarker) &&
      !findingV1 &&
      !dispositionV1
    ) {
      fail('actor-owned legacy local-review marker is malformed');
    }

    if (findingV1?.groups) {
      verifyV1Marker(body, findingV1, 'finding');
      findingsV1.push([
        index,
        {
          engine: findingV1.groups['engine'] as SupportedEngine,
          round: parseInt(findingV1.groups['round']!, 10),
          head: findingV1.groups['head']!,
          fingerprint: findingV1.groups['fingerprint']!,
        },
      ]);
    }
    if (dispositionV1?.groups) {
      verifyV1Marker(body, dispositionV1, 'disposition');
      dispositionsV1.push([
        index,
        {
          engine: dispositionV1.groups['engine'] as SupportedEngine,
          round: parseInt(dispositionV1.groups['round']!, 10),
          head: dispositionV1.groups['head']!,
          fingerprint: dispositionV1.groups['fingerprint']!,
          outcome: dispositionV1.groups['outcome'] as
            | 'fixed'
            | 'dismissed'
            | 'deferred',
        },
      ]);
    }
  }

  if (findingsV1.length > 0 || dispositionsV1.length > 0) {
    if (thread.isResolved !== true) {
      fail('legacy local-review finding thread is unresolved');
    }
    // V1 tracked root causes, not numbered occurrences. A later pass could
    // confirm the correction for earlier passes (including another engine),
    // and repeated confirmations were normal. These are settled historical
    // threads only; v3 pairing and exact-head coverage remain strict.
    for (const [findingIndex, finding] of findingsV1) {
      const settled = dispositionsV1.some(
        ([index, disposition]) =>
          index > findingIndex &&
          disposition.fingerprint === finding.fingerprint,
      );
      if (!settled) {
        fail(
          'legacy local-review finding lacks a later root-cause disposition',
        );
      }
    }
    for (const [dispositionIndex, disposition] of dispositionsV1) {
      if (
        !findingsV1.some(
          ([index, finding]) =>
            index < dispositionIndex &&
            finding.fingerprint === disposition.fingerprint,
        )
      ) {
        fail('legacy local-review ledger contains an orphan disposition');
      }
    }
  }

  applyThreadSeverityCorrections(findingsV3, dispositionsV3, severitiesV3);

  return {
    findingsV3,
    dispositionsV3,
    severitiesV3,
    findingsV1,
    dispositionsV1,
  };
}

/**
 * Validate and apply upward severity corrections within a review thread.
 *
 * Every correction must follow its target finding in the same thread, precede
 * any disposition or reopened occurrence for that fingerprint, and advance the
 * finding's effective severity upward without conflicts.
 */
function applyThreadSeverityCorrections(
  findingsV3: Array<[number, FindingV3Match]>,
  dispositionsV3: Array<[number, DispositionV3Match]>,
  severitiesV3: Array<[number, SeverityV3Match]>,
): void {
  for (const [correctionIndex, correction] of severitiesV3) {
    const matchingFindings = findingsV3.filter(
      ([findingIndex, finding]) =>
        findingIndex < correctionIndex &&
        finding.engine === correction.engine &&
        finding.round === correction.round &&
        finding.head === correction.head &&
        finding.fingerprint === correction.fingerprint &&
        finding.occurrence === correction.occurrence,
    );
    if (matchingFindings.length !== 1) {
      fail(
        'local-review severity correction does not match an earlier finding in the same thread',
      );
    }
    const [findingIndex, finding] = matchingFindings[0]!;
    if (
      dispositionsV3.some(
        ([dispIndex, disp]) =>
          dispIndex < correctionIndex &&
          disp.engine === finding.engine &&
          disp.round === finding.round &&
          disp.fingerprint === finding.fingerprint &&
          disp.occurrence === finding.occurrence,
      )
    ) {
      fail(
        'local-review severity correction was posted after its finding was disposed',
      );
    }
    if (
      findingsV3.some(
        ([nextIndex, nextFinding]) =>
          nextIndex > findingIndex &&
          nextIndex < correctionIndex &&
          nextFinding.fingerprint === finding.fingerprint,
      )
    ) {
      fail(
        'local-review severity correction was posted after a later occurrence reopened the finding',
      );
    }
    if (
      correction.from !== finding.severity ||
      !isUpwardSeverity(finding.severity, correction.to)
    ) {
      fail(
        'local-review severity correction conflicts with current finding severity',
      );
    }
    finding.severity = correction.to;
  }
}

/**
 * Pair every finding in a thread with its single matching disposition.
 *
 * Enforces the three cardinality rules the ledger depends on: exactly one
 * disposition per finding, no disposition claimed by two findings, and no
 * disposition left over. A recurrence may not be opened before the prior
 * occurrence was disposed.
 */
export function pairDispositions<
  F extends FindingV3Match | FindingV1Match,
  D extends DispositionV3Match | DispositionV1Match,
>(
  findings: Array<[number, F]>,
  dispositions: Array<[number, D]>,
): Array<[F, D]> {
  const matched: Array<[F, D]> = [];
  const used = new Set<number>();

  for (const [findingIndex, finding] of findings) {
    const candidates = dispositions.filter(([index, disposition]) => {
      if (index <= findingIndex) return false;
      if (disposition.engine !== finding.engine) return false;
      if (disposition.round !== finding.round) return false;
      if (disposition.fingerprint !== finding.fingerprint) return false;
      if ('occurrence' in finding && 'occurrence' in disposition) {
        if (finding.occurrence !== disposition.occurrence) return false;
      }
      return true;
    });
    if (candidates.length !== 1) {
      fail('local-review finding lacks exactly one matching disposition');
    }
    const [dispositionIndex, disposition] = candidates[0]!;

    const nextFindingIndexes = findings
      .filter(
        ([nextIndex, nextFinding]) =>
          nextIndex > findingIndex &&
          nextFinding.fingerprint === finding.fingerprint,
      )
      .map(([nextIndex]) => nextIndex);
    if (
      nextFindingIndexes.length > 0 &&
      dispositionIndex >= Math.min(...nextFindingIndexes)
    ) {
      fail('local-review recurrence was opened before the prior disposition');
    }

    if (used.has(dispositionIndex)) {
      fail('local-review disposition matches multiple findings');
    }
    used.add(dispositionIndex);
    matched.push([finding, disposition]);
  }

  if (used.size !== dispositions.length) {
    fail('local-review ledger contains an orphan disposition');
  }
  return matched;
}

/**
 * Return the dispositions that could close a given finding.
 */
export function matchingDispositions<
  T extends FindingV3Match | FindingV1Match,
  D extends DispositionV3Match | DispositionV1Match,
>(
  findingIndex: number,
  finding: T,
  dispositions: Array<[number, D]>,
  expectedHead?: string,
): D[] {
  return dispositions
    .filter(([index, disposition]) => {
      if (index <= findingIndex) return false;
      if (disposition.engine !== finding.engine) return false;
      if (disposition.round !== finding.round) return false;
      if (disposition.fingerprint !== finding.fingerprint) return false;
      if ('occurrence' in finding && 'occurrence' in disposition) {
        if (finding.occurrence !== disposition.occurrence) return false;
      }
      if (expectedHead !== undefined && disposition.head !== expectedHead) {
        return false;
      }
      return true;
    })
    .map(([, disposition]) => disposition);
}

/**
 * Assert `after` is strictly ahead of `before` with `before` as the merge base.
 */
export function verifyForwardTransitionOrFail(
  repo: string,
  before: string,
  after: string,
  message: string,
): void {
  if (!compareIsForward(repo, before, after)) {
    fail(message);
  }
}

/**
 * Assert `after` is strictly ahead of `before` with `before` as merge base.
 */
export function verifyForwardTransition(
  repo: string,
  before: string,
  after: string,
): void {
  if (before === after) {
    fail('superseding fixed occurrence is not a forward transition');
  }
  verifyForwardTransitionOrFail(
    repo,
    before,
    after,
    'superseding local-review occurrence is not forward-only',
  );
}

/**
 * Walk every thread on the PR for malformed or unattributable protocol records.
 *
 * Used before writing a new record: a thread that already fails the protocol
 * must stop the pass rather than have a fresh record appended to it.
 */
export function verifyHistoricalThreads(repo: string, pr: number): void {
  for (const thread of reviewThreads(repo, pr)) {
    threadProtocolRecords(thread);
  }
}

/**
 * Refuse an outstanding blocking deferral.
 *
 * A fingerprint's occurrences are a sequential history of one root cause, so
 * the highest occurrence is its current state. When a later occurrence clears
 * a deferred blocker, the recurrence must move forward. A fix also needs a
 * forward commit; a dismissal can cite evidence at the finding head.
 */
export function verifyBlockingNotDeferred(
  repo: string | undefined,
  matched: Array<[FindingV3Match, DispositionV3Match]>,
): void {
  const grouped = new Map<
    string,
    Array<[number, FindingV3Match, DispositionV3Match]>
  >();
  for (const [finding, disposition] of matched) {
    const list = grouped.get(finding.fingerprint) ?? [];
    list.push([finding.occurrence, finding, disposition]);
    grouped.set(finding.fingerprint, list);
  }

  for (const records of grouped.values()) {
    records.sort((a, b) => a[0] - b[0]);
    const [, finding, disposition] = records[records.length - 1]!;
    if (finding.severity === 'blocking' && disposition.outcome === 'deferred') {
      fail('blocking local-review findings cannot be deferred');
    }

    const priorUnfixedBlockers: number[] = [];
    for (let index = 0; index < records.length - 1; index++) {
      const [, priorFinding, priorDisposition] = records[index]!;
      if (
        priorFinding.severity === 'blocking' &&
        priorDisposition.outcome === 'deferred'
      ) {
        priorUnfixedBlockers.push(index);
      }
    }
    if (priorUnfixedBlockers.length === 0) {
      continue;
    }
    if (disposition.outcome === 'deferred') {
      fail('a deferred blocker must be fixed or dismissed with evidence');
    }
    if (repo === undefined) {
      fail(
        'clearing an unfixed blocker requires a repository to verify against',
      );
    }
    const start = priorUnfixedBlockers[priorUnfixedBlockers.length - 1]!;
    for (let index = start; index < records.length - 1; index++) {
      verifyForwardTransition(
        repo,
        records[index]![2].head,
        records[index + 1]![1].head,
      );
    }
    if (disposition.outcome === 'fixed' || finding.head !== disposition.head) {
      verifyForwardTransition(repo, finding.head, disposition.head);
    }
  }
}

/**
 * Verify that every actor-owned finding thread on the PR is complete: scoped to
 * this PR, resolved, topologically sound, and fully disposed.
 *
 * Returns the matched finding/disposition pairs.
 */
export function verifyThreadDispositions(
  threads: GitHubReviewThreadNode[],
  historicalCommentIds?: Set<number> | undefined,
  options?: { repo?: string | undefined; pr?: number | undefined },
): Array<[FindingV3Match, DispositionV3Match]> {
  if (options?.repo !== undefined && options.pr !== undefined) {
    assertThreadScope(threads, options.repo, options.pr);
  }

  const matched: Array<[FindingV3Match, DispositionV3Match]> = [];
  const topology = new Map<
    string,
    Array<{ threadId: string; findingIndex: number; finding: FindingV3Match }>
  >();

  for (const thread of threads) {
    const { findingsV3, dispositionsV3 } = threadProtocolRecords(
      thread,
      historicalCommentIds,
    );
    if (findingsV3.length === 0 && dispositionsV3.length === 0) {
      continue;
    }
    if (findingsV3.length === 0) {
      fail('local-review ledger contains a disposition without a finding');
    }
    if (typeof thread.id !== 'string' || !thread.id) {
      fail('local-review finding thread has no stable identity');
    }
    for (const [findingIndex, finding] of findingsV3) {
      const list = topology.get(finding.fingerprint) ?? [];
      list.push({ threadId: thread.id, findingIndex, finding });
      topology.set(finding.fingerprint, list);
    }
    if (thread.isResolved !== true) {
      fail(`local-review finding thread ${thread.id} is unresolved`);
    }
    matched.push(...pairDispositions(findingsV3, dispositionsV3));
  }

  for (const records of topology.values()) {
    const threadIds = new Set(records.map((record) => record.threadId));
    const occurrences = records.map((record) => record.finding.occurrence);
    const expected = records.map((_, index) => index + 1);
    const roots = records.filter((record) => record.finding.occurrence === 1);
    if (
      threadIds.size !== 1 ||
      occurrences.length !== expected.length ||
      occurrences.some((value, index) => value !== expected[index]) ||
      roots.length !== 1 ||
      roots[0]!.findingIndex !== 0
    ) {
      fail('local-review fingerprint topology is invalid');
    }
  }

  verifyBlockingNotDeferred(options?.repo, matched);
  return matched;
}

/**
 * Whether a finding was posted before the current run began. Without both
 * timestamps the finding is kept, so evidence is never dropped on a guess.
 */
function postedBeforeRun(
  finding: FindingV3Match,
  runStartedAt: string | undefined,
): boolean {
  if (finding.postedAt === undefined || runStartedAt === undefined) {
    return false;
  }
  const posted = Date.parse(finding.postedAt);
  const started = Date.parse(runStartedAt);
  return (
    Number.isFinite(posted) && Number.isFinite(started) && posted < started
  );
}

/** The PR's current review run, when one is declared. */
function currentRun(repo: string, pr: number): ReviewRun | undefined {
  return reviewRuns(getIssueComments(repo, pr)).at(-1);
}

/** Start time of the PR's current review run, when one is declared. */
function currentRunStartedAt(repo: string, pr: number): string | undefined {
  return currentRun(repo, pr)?.startedAt;
}

/**
 * Derive this round's fix evidence from the verified finding/disposition pairs.
 *
 * Returns `[fingerprint, hasFix, hasMajorFix, hasNonblockingFix]` per fingerprint, sorted.
 *
 * A finding posted before `args.runStartedAt` belongs to an earlier run that
 * reused this engine and round, and is excluded; see `postedBeforeRun`.
 *
 * `hasMajorFix` is reported for callers that summarise a ledger. It is not an
 * input to the `minor` / `material` decision: severity describes a finding and
 * says nothing about what its fix moved, so classification reads the change
 * range instead. See `classifyRangeEffect`.
 */
export function sameRoundDispositions(
  args: {
    engine: SupportedEngine;
    round: number;
    repo?: string | undefined;
    runStartedAt?: string | undefined;
  },
  matched: Array<[FindingV3Match, DispositionV3Match]>,
  allowedHeads: Record<string, number>,
  slips?: string[],
): Array<[string, boolean, boolean, boolean]> {
  const evidence = new Map<string, [boolean, boolean, boolean]>();

  for (const [finding, disposition] of matched) {
    if (finding.engine !== args.engine || finding.round !== args.round) {
      continue;
    }
    if (postedBeforeRun(finding, args.runStartedAt)) {
      // An earlier (ended or aborted) run reuses engine and round labels; its
      // findings never bind the current run's pass.
      continue;
    }
    const findingHead = finding.head;
    const dispositionHead = disposition.head;
    const findingPosition = Object.prototype.hasOwnProperty.call(
      allowedHeads,
      findingHead,
    )
      ? allowedHeads[findingHead]!
      : undefined;

    if (findingPosition === undefined) {
      // Settled historical findings are validated but never become evidence
      // for the current before-to-after transition.
      if (disposition.outcome !== 'fixed') {
        continue;
      }
      if (dispositionHead === findingHead) {
        fail('historical fixed disposition is not a forward transition');
      }
      if (args.repo === undefined) {
        fail('historical fixed disposition is not a forward transition');
      }
      verifyForwardTransitionOrFail(
        args.repo,
        findingHead,
        dispositionHead,
        'historical fixed disposition is not a forward transition',
      );
      continue;
    }

    if (disposition.outcome === 'fixed' && dispositionHead === findingHead) {
      // `checkBlockedRound` collects this ordering slip instead of failing, so a
      // published fix whose finding was posted late can be recovered.
      if (slips === undefined) {
        fail('fixed finding was not posted before its disposition head');
      }
      slips.push(
        `${finding.fingerprint} occurrence ${finding.occurrence} was posted at its fix head`,
      );
    } else {
      const dispositionPosition = Object.prototype.hasOwnProperty.call(
        allowedHeads,
        dispositionHead,
      )
        ? allowedHeads[dispositionHead]!
        : undefined;
      if (
        dispositionPosition === undefined ||
        dispositionPosition < findingPosition ||
        (disposition.outcome === 'fixed' &&
          dispositionPosition === findingPosition)
      ) {
        fail(
          'same-round finding disposition is outside the observed transition',
        );
      }
    }
    if (finding.severity === 'blocking' && disposition.outcome === 'deferred') {
      fail('blocking local-review findings cannot be deferred');
    }

    const fixed = disposition.outcome === 'fixed';
    const fixedMajor =
      fixed &&
      (finding.severity === 'blocking' || finding.severity === 'major');
    const fixedNonblocking = fixed && finding.severity !== 'blocking';
    const previous = evidence.get(finding.fingerprint) ?? [false, false, false];
    evidence.set(finding.fingerprint, [
      previous[0] || fixed,
      previous[1] || fixedMajor,
      previous[2] || fixedNonblocking,
    ]);
  }

  return Array.from(evidence.keys())
    .sort()
    .map(
      (fingerprint) =>
        [fingerprint, ...evidence.get(fingerprint)!] as [
          string,
          boolean,
          boolean,
          boolean,
        ],
    );
}

/**
 * Derive the ordered set of heads the review transition is allowed to span.
 */
export function transitionHeads(params: {
  repo: string;
  before: string;
  head: string;
  resultHead?: string | undefined;
  allowedHeadsFile?: string | undefined;
}): Record<string, number> {
  const target = resultHead(params);
  if (params.allowedHeadsFile !== undefined) {
    return loadAllowedHeads(
      params.allowedHeadsFile,
      params.before,
      target,
      params.repo,
    );
  }
  if (params.before === target) {
    return { [params.before]: 0 };
  }
  const runner = getGitHubRunner();
  const list = runner.gitRevList
    ? runner.gitRevList(params.before, target)
    : execFileSync(
        'git',
        [
          'rev-list',
          '--reverse',
          '--ancestry-path',
          `${params.before}..${target}`,
        ],
        {
          encoding: 'utf8',
          stdio: ['pipe', 'pipe', 'pipe'],
          maxBuffer: SUBPROCESS_MAX_BUFFER,
        },
      )
        .trim()
        .split(/\r?\n/)
        .filter(Boolean);

  const values = [params.before, ...list];
  if (
    values[values.length - 1] !== target ||
    new Set(values).size !== values.length
  ) {
    fail('review result transition is not forward-only');
  }
  const heads: Record<string, number> = {};
  values.forEach((value, index) => {
    heads[value] = index;
  });
  return heads;
}

const ATTESTATION_PREFIXES = [
  '<!-- local-review-pass:v3',
  '<!-- local-review-complete:v3',
  '<!-- local-review-pass:v4',
  '<!-- local-review-complete:v4',
];

/**
 * Whether the history shows this engine already read the change in an earlier
 * round of `run`. Only actor-owned rows posted after the run marker count, so a
 * comment body alone never proves or disproves a read. A row that starts as an
 * attestation but does not parse cannot be attributed, so it counts as a read
 * by every engine: an unreadable history fails closed to convergence.
 */
function readEarlierInRun(
  rows: Array<Record<string, unknown>>,
  run: ReviewRun,
  engine: SupportedEngine,
  round: number,
): boolean {
  const reader = engineIdentity(engine);
  return rows.some((row) => {
    const id = row['id'];
    if (typeof id !== 'number' || !Number.isSafeInteger(id)) return true;
    if (id <= run.commentId) return false;
    const body = row['body'];
    if (typeof body !== 'string') return false;
    if (!ATTESTATION_PREFIXES.some((prefix) => body.startsWith(prefix))) {
      return false;
    }
    const firstLine = body.split('\n', 1)[0]!.replace(/\r$/, '');
    const match =
      PASS_V4_RE.exec(firstLine) ??
      COMPLETE_V4_RE.exec(firstLine) ??
      PASS_V3_RE.exec(firstLine) ??
      COMPLETE_V3_RE.exec(firstLine);
    if (match?.index !== 0 || !match.groups) return true;
    return (
      engineIdentity(match.groups['engine']!) === reader &&
      parseInt(match.groups['round']!, 10) < round
    );
  });
}

/**
 * Whether this engine's pass in `round` runs under the convergence rules.
 * Lean spends its second and final round in convergence mode; Deep and legacy
 * PRs without a run marker start convergence at round 3. Within a declared run,
 * an engine with no earlier authenticated pass or completion attestation is
 * joining late and gets one adversarial cold read whatever the round. Legacy
 * PRs have no run scope to read that from, so they stay on the round number.
 */
function isConvergenceRound(params: {
  repo: string;
  pr: number;
  engine: SupportedEngine;
  round: number;
}): boolean {
  const rows = getIssueComments(params.repo, params.pr);
  const run = reviewRuns(rows).at(-1);
  if (params.round < (run?.tier === 'lean' ? 2 : 3)) return false;
  if (run === undefined) return true;
  return readEarlierInRun(rows, run, params.engine, params.round);
}

/**
 * Verify that a review result is exactly backed by this round's ledger evidence.
 */
export function verifyResultEvidence(
  args: {
    repo: string;
    pr: number;
    head: string;
    engine: SupportedEngine;
    round: number;
    base: string;
    before: string;
    resultFile: string;
    resultHead?: string | undefined;
    allowedHeadsFile?: string | undefined;
  },
  threads: GitHubReviewThreadNode[],
  options?: {
    data?: LedgerResult | undefined;
    allowedHeads?: Record<string, number> | undefined;
    historicalCommentIds?: Set<number> | undefined;
  },
): LedgerResult {
  const data =
    options?.data ?? validateResultData(args, readResultBytes(args.resultFile));
  if (data.status !== 'clean' && data.status !== 'changed') {
    fail('ledger result evidence requires a clean or changed review result');
  }

  verifyReviewBase(args.repo, args.pr, args.base, args.before);
  verifyGitTransition(args.before, resultHead(args), args.head);

  const matched = verifyThreadDispositions(
    threads,
    options?.historicalCommentIds,
    { repo: args.repo, pr: args.pr },
  );
  const allowedHeads = options?.allowedHeads ?? transitionHeads(args);
  const evidence = sameRoundDispositions(
    { ...args, runStartedAt: currentRunStartedAt(args.repo, args.pr) },
    matched,
    allowedHeads,
  );

  const evidenceFingerprints = evidence.map(([fingerprint]) => fingerprint);
  const expected = [...data.findingFingerprints].sort();
  if (
    evidenceFingerprints.length !== expected.length ||
    evidenceFingerprints.some((value, index) => value !== expected[index])
  ) {
    fail(
      'review result fingerprints do not equal the complete same-round disposition set',
    );
  }

  if (data.status === 'clean') {
    if (evidence.some(([, hasFix]) => hasFix)) {
      fail('clean review results cannot have same-round fixes');
    }
    return data;
  }

  if (evidence.length === 0) {
    fail('changed review results require ledger evidence');
  }
  if (
    data.classification === 'minor' &&
    classifyRangeEffect(args.before, resultHead(args)) === 'behavioral'
  ) {
    fail('minor classification requires a non-behavioral change range');
  }
  if (!evidence.some(([, hasFix]) => hasFix)) {
    fail('changed review results require a fixed ledger finding');
  }
  const convergence = isConvergenceRound(args);
  if (convergence && data.classification !== 'material') {
    fail('convergence changed review results require material classification');
  }
  if (
    convergence &&
    evidence.some(([, , , hasNonblockingFix]) => hasNonblockingFix)
  ) {
    fail('convergence review results cannot fix non-blocking findings');
  }

  return data;
}

/**
 * Derive and persist a review result from the verified ledger state.
 */
export function writeResult(params: WriteResultParams): LedgerResult {
  const actor = assertActor(params.actor);
  const historicalSha256 = historicalSnapshotDigest(params);
  verifyReviewBase(params.repo, params.pr, params.base, params.before);
  verifyGitTransition(params.before, params.head, params.head);
  // Result derivation always reads live threads. A snapshot's seal proves only
  // that the file did not change after capture, never where it came from.
  const threads = reviewThreads(params.repo, params.pr);
  const historicalCommentIds = loadHistoricalCommentIds(
    params.historicalCommentIdsFile,
  );

  const matched = verifyThreadDispositions(threads, historicalCommentIds, {
    repo: params.repo,
    pr: params.pr,
  });

  const allowedHeads = transitionHeads({
    repo: params.repo,
    before: params.before,
    head: params.head,
    allowedHeadsFile: params.allowedHeadsFile,
  });

  const dispositions = sameRoundDispositions(
    { ...params, runStartedAt: currentRunStartedAt(params.repo, params.pr) },
    matched,
    allowedHeads,
  );

  const changed = params.before !== params.head;
  if (!changed && dispositions.some(([, hasFix]) => hasFix)) {
    fail('clean review results cannot have same-round fixes');
  }
  if (
    changed &&
    params.classification !== 'minor' &&
    params.classification !== 'material'
  ) {
    fail('changed review result requires --classification');
  }
  if (!changed && params.classification !== undefined) {
    fail('clean review result cannot have a classification');
  }
  const convergence = isConvergenceRound(params);
  // A consequence of the convergence rule below, not an independent judgement:
  // a convergence round may only fix a `blocking` finding, and no `blocking`
  // defect can be cleared by a comment or test edit, so any legitimate
  // convergence fix moves behavior. Re-derive this if the blocking-only rule
  // ever relaxes.
  if (changed && convergence && params.classification !== 'material') {
    fail('convergence changed review results require material classification');
  }
  if (changed && dispositions.length === 0) {
    fail('changed review results require ledger evidence');
  }
  if (changed && !dispositions.some(([, hasFix]) => hasFix)) {
    fail('changed review results require a fixed ledger finding');
  }
  // This one reads severity on purpose. It enforces a disposition rule — what a
  // convergence round may change — not a classification, so decoupling
  // classification from severity leaves it alone. A convergence round therefore
  // still cannot fix a wrong comment; that is intended, because convergence
  // exists to land the change.
  if (
    changed &&
    convergence &&
    dispositions.some(([, , , hasNonblockingFix]) => hasNonblockingFix)
  ) {
    fail('convergence review results cannot fix non-blocking findings');
  }
  const issueCommentsForRun = getIssueComments(params.repo, params.pr);
  const runsForWrite = reviewRuns(issueCommentsForRun);
  const currentRun = runsForWrite.at(-1);
  const hasExplicitLenses =
    (params.completedLenses !== undefined &&
      params.completedLenses.length > 0) ||
    (params.declinedLenses !== undefined && params.declinedLenses.length > 0);
  const targetVersion =
    currentRun?.lensProtocolVersion === 4 ||
    hasExplicitLenses ||
    hasEarlierV4Pass(issueCommentsForRun, params.round)
      ? PROTOCOL_VERSION
      : LEGACY_PROTOCOL_VERSION;

  let value: Record<string, unknown>;
  if (targetVersion === PROTOCOL_VERSION) {
    const completedLenses = validateCompletedLenses(
      params.completedLenses ?? [],
    );
    const model = params.model ?? 'unknown';
    if (!MODEL_ID_RE.test(model)) {
      fail('review result model must be a valid model ID or unknown');
    }
    requireCodeReviewer(params.repo, params.pr, completedLenses);

    // Collect carried refusals for this engine from earlier passes in this run.
    const priorPasses = collectRunLensPasses(issueCommentsForRun);
    const myEngine = engineIdentity(params.engine);
    const carriedMap = new Map<
      string,
      {
        lens: (typeof completedLenses)[number];
        reason: 'policy-refusal';
        model: string;
        refusalSha256: string;
        carried: boolean;
      }
    >();
    for (const pass of priorPasses) {
      if (engineIdentity(pass.engine) !== myEngine) continue;
      if (pass.round >= params.round) continue;
      for (const entry of pass.declinedLenses ?? []) {
        if (!carriedMap.has(entry.lens)) {
          carriedMap.set(entry.lens, {
            lens: entry.lens,
            reason: entry.reason,
            model: entry.model,
            refusalSha256: entry.refusalSha256,
            carried: true,
          });
        }
      }
    }

    for (const lens of completedLenses) {
      if (carriedMap.has(lens)) {
        fail(
          `${myEngine} previously declined ${lens} in this run and cannot claim completion`,
        );
      }
    }

    const declinedEntries = [...carriedMap.values()];
    const declinedSeen = new Set<string>(carriedMap.keys());
    for (const item of params.declinedLenses ?? []) {
      if (item.lens === 'code-reviewer') {
        fail(
          'code-reviewer cannot be declined as a lens; use whole-pass refusal or block',
        );
      }
      if (declinedSeen.has(item.lens)) {
        fail(`duplicate declined lens: ${item.lens}`);
      }
      const { refusalSha256 } = validateRefusalFile(item.refusalFile);
      declinedSeen.add(item.lens);
      declinedEntries.push({
        lens: item.lens as (typeof completedLenses)[number],
        reason: 'policy-refusal',
        model,
        refusalSha256,
        carried: false,
      });
    }

    const validatedDeclined = validateDeclinedLenses(
      declinedEntries.sort((a, b) => a.lens.localeCompare(b.lens)),
      completedLenses,
    );

    value = {
      version: PROTOCOL_VERSION,
      status: changed ? 'changed' : 'clean',
      engine: params.engine,
      round: params.round,
      baseSha: params.base,
      beforeSha: params.before,
      afterSha: params.head,
      classification: changed ? params.classification : null,
      findingFingerprints: dispositions.map(([fingerprint]) => fingerprint),
      finalLaneComplete: true,
      completedLenses,
      declinedLenses: validatedDeclined,
    };
  } else {
    value = {
      version: LEGACY_PROTOCOL_VERSION,
      status: changed ? 'changed' : 'clean',
      engine: params.engine,
      round: params.round,
      baseSha: params.base,
      beforeSha: params.before,
      afterSha: params.head,
      classification: changed ? params.classification : null,
      findingFingerprints: dispositions.map(([fingerprint]) => fingerprint),
      finalLaneComplete: true,
    };
  }

  const candidate = validateResultData(params, JSON.stringify(value));
  try {
    verifyResultEvidence(params, threads, {
      data: candidate,
      allowedHeads,
      historicalCommentIds,
    });
  } catch (error) {
    saveResultRecovery(params, candidate, actor, historicalSha256);
    throw error;
  }
  if (historicalSnapshotDigest(params) !== historicalSha256) {
    fail('pre-pass comment snapshot changed during result derivation');
  }
  writeResultFile(params.resultFile, value);
  archiveResultRecovery(params.resultFile);
  const raw = readResultBytes(params.resultFile);
  const resultSha256 = sha256Bytes(raw);

  return { ...candidate, resultSha256 };
}

/**
 * Decide whether a blocked round's published fix can be kept and reviewed again
 * in the next round. It can only when the ledger is otherwise complete and the
 * result failed solely on bookkeeping slips: a finding posted at its fix head,
 * or a non-blocking finding fixed in convergence. Anything else, including a
 * published change with no fixed same-round finding, is refused.
 */
export function checkBlockedRound(
  params: CheckBlockedRoundParams,
): CheckBlockedRoundResult {
  if (params.before === params.head) {
    fail('a blocked round that published nothing has no fix to recover');
  }
  verifyHead(params.repo, params.pr, params.head);
  verifyReviewBase(params.repo, params.pr, params.base, params.before);
  verifyGitTransition(params.before, params.head, params.head);
  const threads = reviewThreads(params.repo, params.pr);
  const matched = verifyThreadDispositions(
    threads,
    loadHistoricalCommentIds(params.historicalCommentIdsFile),
    { repo: params.repo, pr: params.pr },
  );
  const allowedHeads = transitionHeads(params);
  const slips: string[] = [];
  const dispositions = sameRoundDispositions(
    { ...params, runStartedAt: currentRunStartedAt(params.repo, params.pr) },
    matched,
    allowedHeads,
    slips,
  );
  if (!dispositions.some(([, hasFix]) => hasFix)) {
    fail(
      'the blocked round published a change with no fixed same-round finding; it was not reviewed',
    );
  }
  if (isConvergenceRound(params)) {
    for (const [fingerprint, , , hasNonblockingFix] of dispositions) {
      if (hasNonblockingFix) {
        slips.push(
          `${fingerprint} is a non-blocking fix in a convergence round`,
        );
      }
    }
  }
  if (slips.length === 0) {
    fail(
      'the blocked round has no label or ordering slip to recover; reconcile its ledger',
    );
  }
  verifyHead(params.repo, params.pr, params.head);
  return {
    engine: params.engine,
    round: params.round,
    before: params.before,
    head: params.head,
    slips,
    recoverable: true,
  };
}

/**
 * Retry finalization of a saved completed review without running a reviewer.
 * A range classified behavioral may promote a saved minor label to material;
 * identity, findings, and round remain pinned. Ordinary attest still verifies
 * and publishes the result after the caller's validation gates.
 */
export function recoverResult(params: RecoverResultParams): LedgerResult {
  const actor = assertLiveActor(assertActor(params.actor));
  verifyHead(params.repo, params.pr, params.head);
  const candidate = readResultRecovery(params, actor);
  const threads = reviewThreads(params.repo, params.pr);
  const historicalCommentIds = loadHistoricalCommentIds(
    params.historicalCommentIdsFile,
  );
  verifyResultEvidence(params, threads, {
    data: candidate,
    historicalCommentIds,
  });
  // Recheck the sealed local inputs after network verification, before writing.
  const confirmed = readResultRecovery(params, actor);
  if (confirmed.classification !== candidate.classification) {
    fail('result recovery classification changed during finalization');
  }
  verifyHead(params.repo, params.pr, params.head);
  assertLiveActor(actor);
  writeResultFile(params.resultFile, { ...candidate });
  return {
    ...candidate,
    resultSha256: sha256Bytes(readResultBytes(params.resultFile)),
  };
}

/**
 * Assert a finding anchor lands on a real line of the PR diff.
 */
export function preflightAnchor(
  params: PreflightAnchorParams,
): PreflightAnchorResult {
  verifyHead(params.repo, params.pr, params.head);
  const files = getPrFiles(params.repo, params.pr);
  const line = params.fileLevel ? null : params.line;
  const side = params.fileLevel ? null : (params.side ?? 'RIGHT');
  validateAnchor(files, params.path, line, side);
  return {
    anchor: params.fileLevel
      ? 'file'
      : `${params.side ?? 'RIGHT'}:${params.line}`,
    path: params.path,
    verified: true,
  };
}

/**
 * Check the posted finding before a controller hands it to a fixer.
 */
export function preflightFix(params: PreflightFixParams): PreflightFixResult {
  requireCarriedFixRun(params);
  verifyHead(params.repo, params.pr, params.head);
  const comments = ledgerComments(params.repo, params.pr);
  const stance = roundStance(params);
  const severity = fixableFindingSeverity(comments, params, stance);
  verifyHead(params.repo, params.pr, params.head);
  return { ...params, severity, stance, verified: true };
}

/**
 * Check every finding a review push fixes before the wrapper publishes it, so a
 * slip the result would reject is refused while the reviewer can still correct
 * it instead of after the head has moved.
 */
export function preflightPublish(
  params: PreflightPublishParams,
): PreflightPublishResult {
  if (params.findings.length === 0) {
    fail(
      'preflight-publish requires the finding identity of every fix in the push; post each finding before publishing its fix',
    );
  }
  const keys = params.findings.map(
    ({ fingerprint, occurrence }) => `${fingerprint}#${occurrence}`,
  );
  if (new Set(keys).size !== keys.length) {
    fail('preflight-publish findings must not repeat');
  }
  verifyHead(params.repo, params.pr, params.head);
  const comments = ledgerComments(params.repo, params.pr);
  const stance = roundStance(params);
  for (const finding of params.findings)
    requireCarriedFixRun({ ...params, ...finding });
  const findings = params.findings.map((finding) => ({
    ...finding,
    severity: fixableFindingSeverity(
      comments,
      { ...params, ...finding },
      stance,
    ),
  }));
  verifyHead(params.repo, params.pr, params.head);
  return { ...params, findings, stance, verified: true };
}

function roundStance(params: {
  repo: string;
  pr: number;
  engine: SupportedEngine;
  round: number;
}): 'adversarial' | 'convergence' {
  return isConvergenceRound(params) ? 'convergence' : 'adversarial';
}

/**
 * Severity of the one authenticated, latest, undisposed finding at this head,
 * or a failure naming what the reviewer must correct before fixing it.
 */
function fixableFindingSeverity(
  comments: GitHubReviewCommentNode[],
  params: Omit<PreflightFixParams, 'repo' | 'pr'>,
  stance: 'adversarial' | 'convergence',
): SupportedSeverity {
  const label = `${params.fingerprint} occurrence ${params.occurrence}`;
  const records = findingRows(comments, params.fingerprint);
  const matches = records.filter(
    ({ match }) =>
      match.engine === params.engine &&
      match.round === params.round &&
      match.head === params.head &&
      match.occurrence === params.occurrence,
  );
  if (matches.length !== 1) {
    fail(
      `fixing ${label} requires exactly one authenticated finding at this head, engine, round, fingerprint, and occurrence; post the finding before its fix is published`,
    );
  }
  if (records.some(({ match }) => match.occurrence > params.occurrence)) {
    fail(`fixing ${label} requires the latest finding occurrence`);
  }
  if (
    comments.some((row) => {
      const disposition = matchDisposition(String(row.body ?? ''));
      return (
        disposition?.engine === params.engine &&
        disposition.round === params.round &&
        disposition.fingerprint === params.fingerprint &&
        disposition.occurrence === params.occurrence
      );
    })
  ) {
    fail(`fixing ${label} requires an undisposed finding`);
  }
  const severity = matches[0]!.match.severity;
  if (stance === 'convergence' && severity !== 'blocking') {
    fail(
      `convergence fixes require a posted blocking finding; ${label} is ${severity}: defer it and leave its change out of the push`,
    );
  }
  return severity;
}

/** Parse each comment once, validate severity corrections, and keep matching finding rows. */
function findingRows(
  comments: GitHubReviewCommentNode[],
  fingerprint: string | undefined,
): Array<{ row: GitHubReviewCommentNode; match: FindingV3Match }> {
  const findings: Array<{
    index: number;
    row: GitHubReviewCommentNode;
    match: FindingV3Match;
  }> = [];
  const dispositions: Array<{
    index: number;
    row: GitHubReviewCommentNode;
    match: DispositionV3Match;
  }> = [];
  const corrections: Array<{
    index: number;
    row: GitHubReviewCommentNode;
    match: SeverityV3Match;
  }> = [];

  for (let index = 0; index < comments.length; index++) {
    const row = comments[index]!;
    const body = String(row.body ?? '');
    const finding = matchFinding(body);
    const disposition = matchDisposition(body);
    const correction = matchSeverityCorrection(body);
    if (finding !== null && finding.fingerprint === fingerprint) {
      findings.push({ index, row, match: { ...finding } });
    }
    if (disposition !== null && disposition.fingerprint === fingerprint) {
      dispositions.push({ index, row, match: disposition });
    }
    if (correction !== null && correction.fingerprint === fingerprint) {
      corrections.push({ index, row, match: correction });
    }
  }

  const rootEntries = findings.filter((entry) => entry.match.occurrence === 1);
  const rootId =
    rootEntries.length === 1
      ? (rootEntries[0]!.row.databaseId ?? rootEntries[0]!.row.id)
      : undefined;

  for (const corr of corrections) {
    const inReplyTo = (corr.row as Record<string, unknown>)['in_reply_to_id'];
    if (
      typeof rootId === 'number' &&
      typeof inReplyTo === 'number' &&
      inReplyTo !== rootId
    ) {
      fail(
        'local-review severity correction does not belong to the finding root thread',
      );
    }
    const matching = findings.filter(
      (f) =>
        f.index < corr.index &&
        f.match.engine === corr.match.engine &&
        f.match.round === corr.match.round &&
        f.match.head === corr.match.head &&
        f.match.fingerprint === corr.match.fingerprint &&
        f.match.occurrence === corr.match.occurrence,
    );
    if (matching.length !== 1) {
      fail(
        'local-review severity correction does not match an earlier finding in the same thread',
      );
    }
    const target = matching[0]!;
    if (
      dispositions.some(
        (d) =>
          d.index < corr.index &&
          d.match.engine === target.match.engine &&
          d.match.round === target.match.round &&
          d.match.fingerprint === target.match.fingerprint &&
          d.match.occurrence === target.match.occurrence,
      )
    ) {
      fail(
        'local-review severity correction was posted after its finding was disposed',
      );
    }
    if (
      findings.some(
        (f) =>
          f.index > target.index &&
          f.index < corr.index &&
          f.match.fingerprint === target.match.fingerprint,
      )
    ) {
      fail(
        'local-review severity correction was posted after a later occurrence reopened the finding',
      );
    }
    if (
      corr.match.from !== target.match.severity ||
      !isUpwardSeverity(target.match.severity, corr.match.to)
    ) {
      fail(
        'local-review severity correction conflicts with current finding severity',
      );
    }
    target.match.severity = corr.match.to;
  }

  return findings.map(({ row, match }) => ({ row, match }));
}

/**
 * Assert exactly one occurrence-1 record exists and that it is `commentId`.
 */
function assertRootComment(
  rows: Array<{ row: GitHubReviewCommentNode; match: FindingV3Match }>,
  commentId: number,
): void {
  const roots = rows.filter((entry) => entry.match.occurrence === 1);
  if (
    roots.length !== 1 ||
    (roots[0]?.row.databaseId ?? roots[0]?.row.id) !== commentId
  ) {
    fail('--comment-id does not identify the fingerprint root comment');
  }
}

/**
 * Post a new finding and verify it landed as written.
 */
export function postFinding(params: PostFindingParams): PostFindingResult {
  const content = resolveContent(params);

  let marker: string;
  let body: string;
  const isV3 = content !== undefined;

  if (isV3) {
    if (
      !params.engine ||
      params.round === undefined ||
      !params.fingerprint ||
      !params.severity ||
      !params.lens
    ) {
      fail(
        'v3 content mode requires --engine, --round, --fingerprint, --severity, --lens',
      );
    }
    const contentStr = content!;
    const built = buildFindingBody({
      engine: params.engine,
      round: params.round,
      head: params.head,
      fingerprint: params.fingerprint,
      occurrence: params.occurrence ?? 1,
      severity: params.severity,
      lens: params.lens,
      content: contentStr,
    });
    marker = built.marker;
    body = built.body;
  } else {
    marker = FINDING_V1;
    body = readLegacyBody(params.bodyFile ?? '-', marker, params.content);
  }

  verifyHead(params.repo, params.pr, params.head);
  const files = getPrFiles(params.repo, params.pr);
  const line = params.fileLevel ? null : params.line;
  const side = params.fileLevel ? null : (params.side ?? 'RIGHT');
  validateAnchor(files, params.path, line, side);

  let commentId: number;
  let replayed = false;

  if (isV3) {
    const comments = ledgerComments(params.repo, params.pr);
    if (rowsHaveHistoricalMarkers(comments)) {
      verifyHistoricalThreads(params.repo, params.pr);
    }
    const existing = findMatchingBody(
      comments as unknown as Array<Record<string, unknown>>,
      marker,
      body,
    );
    const records = findingRows(comments, params.fingerprint);

    if (existing === null && records.length > 0) {
      fail('fingerprint already has a root thread; use reopen-occurrence');
    }
    if ((params.occurrence ?? 1) !== 1) {
      fail('post-finding creates occurrence 1; use reopen-occurrence later');
    }

    const res = postReviewComment(
      params.repo,
      params.pr,
      params.head,
      marker,
      body,
      {
        path: params.path,
        line: params.fileLevel ? undefined : params.line,
        side: params.fileLevel ? undefined : (params.side ?? 'RIGHT'),
        fileLevel: params.fileLevel,
      },
    );
    commentId = res.commentId;
    replayed = res.replayed;
  } else {
    const response = postInlineComment(params.repo, params.pr, {
      body,
      commitId: params.head,
      path: params.path,
      line: params.line,
      side: params.side ?? 'RIGHT',
      fileLevel: params.fileLevel,
    });
    commentId = getPostedCommentId(response);
    verifyComment(params.repo, commentId, body, undefined, params.pr);
    verifyHead(params.repo, params.pr, params.head);
  }

  return {
    comment_id: commentId,
    verified: true,
    ...(isV3 ? { replayed } : {}),
  };
}

/**
 * Reopen a fingerprint as a new occurrence on an existing thread.
 */
export function reopenOccurrence(
  params: ReopenOccurrenceParams,
): ReopenOccurrenceResult {
  const content = resolveContent(params);
  if (content === undefined) {
    fail('reopen-occurrence requires content or content-file');
  }

  const { marker, body } = buildFindingBody({
    engine: params.engine,
    round: params.round,
    head: params.head,
    fingerprint: params.fingerprint,
    occurrence: params.occurrence,
    severity: params.severity,
    lens: params.lens,
    content,
  });

  verifyHead(params.repo, params.pr, params.head);
  const comments = ledgerComments(params.repo, params.pr);
  if (rowsHaveHistoricalMarkers(comments)) {
    verifyHistoricalThreads(params.repo, params.pr);
  }

  const records = findingRows(comments, params.fingerprint);
  const existing = findMatchingBody(
    comments as unknown as Array<Record<string, unknown>>,
    marker,
    body,
  );

  if (params.occurrence < 2) {
    fail('reopen-occurrence requires occurrence 2 or later');
  }

  assertRootComment(records, params.commentId);

  // Verify prior occurrences disposed
  const dispositions = comments
    .map((row) => matchDisposition(String(row.body ?? '')))
    .filter((d): d is DispositionV3Match => d !== null);

  for (const { match: finding } of records) {
    if (finding.occurrence >= params.occurrence) {
      continue;
    }
    const matches = dispositions.filter(
      (disp) =>
        disp.engine === finding.engine &&
        disp.round === finding.round &&
        disp.fingerprint === finding.fingerprint &&
        disp.occurrence === finding.occurrence,
    );
    if (matches.length !== 1) {
      fail('every prior finding occurrence must have exactly one disposition');
    }
  }

  // Checked on the replay path as well: a retry after a lost response is the
  // most likely moment for the occurrence history to be partially written.
  const occurrences = records
    .map((entry) => entry.match.occurrence)
    .sort((a, b) => a - b);
  const expectedLength = params.occurrence - (existing === null ? 1 : 0);
  const matchSeq =
    occurrences.length === expectedLength &&
    occurrences.every((v, i) => v === i + 1);
  if (!matchSeq) {
    fail('finding occurrences are missing, duplicated, or out of sequence');
  }

  const { commentId, replayed } = postReviewComment(
    params.repo,
    params.pr,
    params.head,
    marker,
    body,
    { replyTo: params.commentId },
  );

  const threadReplayed = setThreadState(
    params.threadId,
    false,
    params.commentId,
    { repo: params.repo, pr: params.pr },
  );
  verifyHead(params.repo, params.pr, params.head);

  return {
    comment_id: commentId,
    replayed,
    thread_replayed: threadReplayed,
    resolved: false,
    verified: true,
  };
}

/**
 * Record the outcome of a finding and resolve its thread.
 */
export function dispose(params: DisposeParams): DisposeResult {
  const carried = requireCarriedFixRun({
    ...params,
    occurrence: params.occurrence ?? 1,
  });
  if (carried && params.outcome === 'fixed') {
    if (carried.head === params.head)
      fail(
        'a carried finding requires a published forward fix head before a fixed disposition',
      );
    verifyForwardTransitionOrFail(
      params.repo,
      carried.head,
      params.head,
      'a carried finding requires a published forward fix head before a fixed disposition',
    );
  }
  const content = resolveContent(params);
  if (content === undefined) {
    fail('dispose requires content or content-file');
  }

  const occurrence = params.occurrence ?? 1;
  const { marker, body } = buildDispositionBody({
    engine: params.engine,
    round: params.round,
    head: params.head,
    fingerprint: params.fingerprint,
    occurrence,
    outcome: params.outcome,
    content,
  });

  verifyHead(params.repo, params.pr, params.head);
  const comments = ledgerComments(params.repo, params.pr);
  if (rowsHaveHistoricalMarkers(comments)) {
    verifyHistoricalThreads(params.repo, params.pr);
  }

  const records = findingRows(comments, params.fingerprint);
  assertRootComment(records, params.commentId);

  const matches = records
    .map((entry) => entry.match)
    .filter(
      (match) =>
        match.engine === params.engine &&
        match.round === params.round &&
        match.occurrence === occurrence,
    );

  if (matches.length !== 1) {
    fail(
      'disposition does not identify exactly one existing finding occurrence',
    );
  }

  const finding = matches[0]!;
  if (finding.severity === 'blocking' && params.outcome === 'deferred') {
    fail('blocking local-review findings cannot be deferred');
  }

  // Consistency check
  const dispMatches = comments.filter((row) => {
    const match = matchDisposition(String(row.body ?? ''));
    return (
      match !== null &&
      match.engine === params.engine &&
      match.round === params.round &&
      match.fingerprint === params.fingerprint &&
      match.occurrence === occurrence
    );
  });
  if (dispMatches.length > 1) {
    fail('disposition identity is duplicated');
  }
  if (dispMatches.length === 1 && dispMatches[0]?.body !== body) {
    fail(
      'disposition identity already exists with conflicting content or outcome',
    );
  }

  const { commentId, replayed } = postReviewComment(
    params.repo,
    params.pr,
    params.head,
    marker,
    body,
    { replyTo: params.commentId },
  );

  const threadReplayed = setThreadState(
    params.threadId,
    true,
    params.commentId,
    { repo: params.repo, pr: params.pr },
  );
  verifyHead(params.repo, params.pr, params.head);

  return {
    comment_id: commentId,
    replayed,
    thread_replayed: threadReplayed,
    resolved: true,
    verified: true,
  };
}

/**
 * Append a verified upward severity correction for an unresolved current occurrence.
 */
export function correctSeverity(
  params: CorrectSeverityParams,
): CorrectSeverityResult {
  const content = resolveContent(params);
  if (content === undefined) {
    fail('correct-severity requires content or content-file');
  }

  const occurrence = params.occurrence ?? 1;
  if (!Number.isSafeInteger(occurrence) || occurrence < 1) {
    fail('occurrence must be a positive integer');
  }
  if (
    params.from !== undefined &&
    !isUpwardSeverity(params.from, params.severity)
  ) {
    fail('severity correction must increase severity');
  }

  const actor = assertLiveActor(assertActor());
  verifyHead(params.repo, params.pr, params.head);
  assertLiveActor(actor);

  const comments = ledgerComments(params.repo, params.pr);
  if (rowsHaveHistoricalMarkers(comments)) {
    verifyHistoricalThreads(params.repo, params.pr);
  }

  const resolved = getThreadState(params.threadId, params.commentId, {
    repo: params.repo,
    pr: params.pr,
  });
  if (resolved) {
    fail('cannot correct severity on a resolved review thread');
  }

  const rawFindings: Array<{
    index: number;
    row: GitHubReviewCommentNode;
    match: FindingV3Match;
  }> = [];
  const rawDispositions: Array<{
    index: number;
    row: GitHubReviewCommentNode;
    match: DispositionV3Match;
  }> = [];
  const rawCorrections: Array<{
    index: number;
    row: GitHubReviewCommentNode;
    body: string;
    match: SeverityV3Match;
  }> = [];

  for (let index = 0; index < comments.length; index++) {
    const row = comments[index]!;
    const body = String(row.body ?? '');
    const finding = matchFinding(body);
    const disposition = matchDisposition(body);
    const correction = matchSeverityCorrection(body);
    if (finding !== null && finding.fingerprint === params.fingerprint) {
      rawFindings.push({ index, row, match: { ...finding } });
    }
    if (
      disposition !== null &&
      disposition.fingerprint === params.fingerprint
    ) {
      rawDispositions.push({ index, row, match: disposition });
    }
    if (correction !== null && correction.fingerprint === params.fingerprint) {
      rawCorrections.push({ index, row, body, match: correction });
    }
  }

  assertRootComment(rawFindings, params.commentId);

  const targetFindings = rawFindings.filter(
    ({ match }) =>
      match.engine === params.engine &&
      match.round === params.round &&
      match.head === params.head &&
      match.occurrence === occurrence,
  );
  if (targetFindings.length !== 1) {
    fail(
      'severity correction does not identify an existing finding occurrence at this head, engine, and round',
    );
  }
  if (rawFindings.some(({ match }) => match.occurrence > occurrence)) {
    fail('severity correction requires the latest finding occurrence');
  }
  if (
    rawDispositions.some(
      ({ match }) =>
        match.engine === params.engine &&
        match.round === params.round &&
        match.fingerprint === params.fingerprint &&
        match.occurrence === occurrence,
    )
  ) {
    fail('cannot correct severity of a disposed finding');
  }

  const targetCorrections = rawCorrections.filter(
    ({ match }) =>
      match.engine === params.engine &&
      match.round === params.round &&
      match.head === params.head &&
      match.occurrence === occurrence,
  );
  const lastCorrection = targetCorrections.at(-1);
  let fromSeverity: SupportedSeverity;
  let marker: string;
  let body: string;

  if (
    lastCorrection !== undefined &&
    lastCorrection.match.to === params.severity &&
    (params.from === undefined || lastCorrection.match.from === params.from)
  ) {
    const priorRecords = findingRows(
      comments.slice(0, lastCorrection.index),
      params.fingerprint,
    );
    const priorTarget = priorRecords.find(
      ({ match }) =>
        match.engine === params.engine &&
        match.round === params.round &&
        match.head === params.head &&
        match.occurrence === occurrence,
    );
    if (
      !priorTarget ||
      priorTarget.match.severity !== lastCorrection.match.from ||
      rawCorrections.some((corr) => corr.index > lastCorrection.index)
    ) {
      fail(
        'local-review severity correction conflicts with current finding severity',
      );
    }
    fromSeverity = lastCorrection.match.from;
    const built = buildSeverityCorrectionBody({
      engine: params.engine,
      round: params.round,
      head: params.head,
      fingerprint: params.fingerprint,
      occurrence,
      from: fromSeverity,
      to: params.severity,
      content,
    });
    marker = built.marker;
    body = built.body;
    if (lastCorrection.body !== body) {
      fail(
        'severity correction identity already exists with conflicting content or severity',
      );
    }
  } else {
    const records = findingRows(comments, params.fingerprint);
    const targetRecord = records.find(
      ({ match }) =>
        match.engine === params.engine &&
        match.round === params.round &&
        match.head === params.head &&
        match.occurrence === occurrence,
    )!;
    const currentSeverity = targetRecord.match.severity;
    fromSeverity = params.from ?? currentSeverity;
    if (fromSeverity !== currentSeverity) {
      fail(
        `severity correction from=${fromSeverity} does not match current finding severity ${currentSeverity}`,
      );
    }
    const built = buildSeverityCorrectionBody({
      engine: params.engine,
      round: params.round,
      head: params.head,
      fingerprint: params.fingerprint,
      occurrence,
      from: fromSeverity,
      to: params.severity,
      content,
    });
    marker = built.marker;
    body = built.body;
  }

  const { commentId, replayed } = postReviewComment(
    params.repo,
    params.pr,
    params.head,
    marker,
    body,
    { replyTo: params.commentId },
  );

  const threadReplayed = setThreadState(
    params.threadId,
    false,
    params.commentId,
    { repo: params.repo, pr: params.pr },
  );
  verifyHead(params.repo, params.pr, params.head);
  assertLiveActor(actor);

  return {
    comment_id: commentId,
    from_severity: fromSeverity,
    severity: params.severity,
    replayed,
    thread_replayed: threadReplayed,
    resolved: false,
    verified: true,
  };
}

/**
 * Post a plain reply to an existing review comment.
 */
export function reply(params: ReplyParams): {
  comment_id: number;
  verified: true;
} {
  const content = resolveContent(params);
  let body: string;
  if (content !== undefined) {
    if (
      !params.engine ||
      params.round === undefined ||
      !params.fingerprint ||
      !params.outcome
    ) {
      fail(
        'legacy reply content requires engine, round, fingerprint, and outcome',
      );
    }
    // Reuse canonical field validation; only the historical wire layout differs.
    buildDispositionBody({
      engine: params.engine,
      round: params.round,
      head: params.head,
      fingerprint: params.fingerprint,
      outcome: params.outcome,
      occurrence: 1,
      content,
    });
    body = `${DISPOSITION_V1}engine=${params.engine} round=${params.round} head=${params.head} fingerprint=${params.fingerprint} outcome=${params.outcome} -->\n${content}`;
  } else {
    body = readLegacyBody(params.bodyFile ?? '-', DISPOSITION_V1, params.body);
  }
  const actor = assertLiveActor(assertActor());
  verifyHead(params.repo, params.pr, params.head);
  assertLiveActor(actor);
  if (content !== undefined) {
    const thread = reviewThreads(params.repo, params.pr).find(
      (candidate) =>
        candidate.comments.nodes[0]?.databaseId === params.commentId,
    );
    assertLiveActor(actor);
    if (
      !thread?.comments.nodes.some((row) => {
        if ((row.author ?? row.user)?.login !== actor) return false;
        const match = FINDING_V1_RE.exec(String(row.body ?? ''));
        if (!match || match.groups?.['fingerprint'] !== params.fingerprint)
          return false;
        verifyV1Marker(String(row.body), match, 'finding');
        return true;
      })
    ) {
      fail(
        'legacy reply must name an actor-owned finding in the target thread',
      );
    }
  }
  assertLiveActor(actor);
  const response = postReviewReply(
    params.repo,
    params.pr,
    params.commentId,
    body,
  );
  const commentId = getPostedCommentId(response);
  verifyComment(params.repo, commentId, body, actor, params.pr);
  verifyHead(params.repo, params.pr, params.head);
  assertLiveActor(actor);
  return { comment_id: commentId, verified: true };
}

/**
 * Post a plain conversation comment on the PR.
 */
export function postPrComment(params: PostPrCommentParams): {
  comment_id: number;
  verified: true;
} {
  const body = readLegacyBody(
    params.bodyFile ?? '-',
    PR_V1_MARKERS,
    params.body,
  );
  verifyHead(params.repo, params.pr, params.head);
  const response = postIssueComment(params.repo, params.pr, body);
  const commentId = getPostedCommentId(response);
  verifyIssueComment(params.repo, commentId, body, undefined, params.pr);
  verifyHead(params.repo, params.pr, params.head);
  return { comment_id: commentId, verified: true };
}

/** Every v4 pass over changed app or test source must complete `code-reviewer`. */
function requireCodeReviewer(
  repo: string,
  pr: number,
  completedLenses: readonly string[],
): void {
  if (completedLenses.includes('code-reviewer')) return;
  const sourceChanged = Object.keys(getPrFiles(repo, pr)).some((filename) =>
    ['app', 'test'].includes(classifyPath(filename).class),
  );
  if (sourceChanged) {
    fail(
      'code-reviewer is required in completedLenses when source code changed',
    );
  }
}

/**
 * Publish the round's completion marker once the ledger backs the result.
 */
export function attest(params: AttestParams): AttestResult {
  const raw = readResultBytes(params.resultFile);
  const data = validateResultData(params, raw);
  assertActor(params.actor);
  const resultHash = sha256Bytes(raw);

  if (resultHash !== params.expectedResultSha256) {
    fail('review result changed before attestation');
  }

  if (data.status === 'blocked') {
    fail('blocked review results cannot be attested as complete');
  }

  const threads = reviewThreads(
    params.repo,
    params.pr,
    params.threadsFile,
    params.expectedThreadsSha256,
  );
  const historicalCommentIds = loadHistoricalCommentIds(
    params.historicalCommentIdsFile,
  );

  verifyResultEvidence(params, threads, { data, historicalCommentIds });

  let content =
    resolveContent(params) ??
    (data.status === 'clean'
      ? 'No new material findings.'
      : 'Review fixes completed and ledger dispositions verified.');

  const issueComments = getIssueComments(params.repo, params.pr);
  const runs = reviewRuns(issueComments);
  const run = runs.at(-1);
  if (run && (run.base !== params.base || params.round > run.maxRounds)) {
    fail(
      'saved review result does not belong to the current run base and round budget',
    );
  }
  if (run?.lensProtocolVersion === 4 && data.version !== PROTOCOL_VERSION) {
    fail(
      'this run pins v4 structured lens recording; v3 result downgrade is rejected',
    );
  }
  if (
    data.version !== PROTOCOL_VERSION &&
    hasEarlierV4Pass(issueComments, params.round)
  ) {
    fail(
      'an earlier pass recorded v4 structured lenses; v3 result downgrade is rejected',
    );
  }

  let marker: string;
  if (data.version === PROTOCOL_VERSION) {
    const completed = data.completedLenses ?? [];
    const declined = data.declinedLenses ?? [];
    requireCodeReviewer(params.repo, params.pr, completed);
    // Verify carried refusals from prior passes of this engine in this run.
    const priorPasses = collectRunLensPasses(issueComments);
    const myEngine = engineIdentity(params.engine);
    const priorDeclined = new Map<string, (typeof declined)[number]>();
    for (const pass of priorPasses) {
      if (engineIdentity(pass.engine) !== myEngine) continue;
      if (pass.round >= params.round) continue;
      for (const entry of pass.declinedLenses ?? []) {
        if (!priorDeclined.has(entry.lens))
          priorDeclined.set(entry.lens, entry);
      }
    }
    for (const entry of declined) {
      validateRefusalOrigin(entry, priorDeclined.get(entry.lens));
    }
    for (const lens of priorDeclined.keys()) {
      if (completed.includes(lens as (typeof completed)[number])) {
        fail(
          `${myEngine} previously declined ${lens} in this run and cannot claim completion`,
        );
      }
      if (!declined.some((entry) => entry.lens === lens)) {
        fail(
          `saved result omitted carried declined lens ${lens} for ${myEngine}`,
        );
      }
    }
    const completedStr = completed.join(',');
    const declinedStr = formatDeclinedLensesMarker(declined);
    if (data.status === 'clean') {
      marker = `<!-- local-review-pass:v4 engine=${params.engine} round=${params.round} base=${params.base} head=${params.head} completed=${completedStr} declined=${declinedStr} result-sha256=${resultHash} -->`;
    } else {
      const fingerprints = data.findingFingerprints.join(',');
      marker = `<!-- local-review-complete:v4 engine=${params.engine} round=${params.round} base=${params.base} before=${params.before} head=${params.head} classification=${data.classification} fingerprints=${fingerprints} completed=${completedStr} declined=${declinedStr} result-sha256=${resultHash} -->`;
    }
    if (declined.length > 0) {
      const details = declined
        .map(
          (entry) =>
            `${entry.lens} (${entry.reason}, model=${entry.model}, ${entry.carried ? 'carried' : 'original'})`,
        )
        .join(', ');
      content = `${content}\n\nCompleted lenses: ${completed.join(', ')}. Declined lenses: ${details}.`;
    }
  } else if (data.status === 'clean') {
    marker = `<!-- local-review-pass:v3 engine=${params.engine} round=${params.round} base=${params.base} head=${params.head} result-sha256=${resultHash} -->`;
  } else {
    const fingerprints = data.findingFingerprints.join(',');
    marker = `<!-- local-review-complete:v3 engine=${params.engine} round=${params.round} base=${params.base} before=${params.before} head=${params.head} classification=${data.classification} fingerprints=${fingerprints} result-sha256=${resultHash} -->`;
  }

  let body = `${marker}\n${content}`;
  verifyHead(params.repo, params.pr, params.head);
  const existing = findMatchingAttestation(
    issueComments,
    runs,
    params.engine,
    params.round,
    body,
  );
  let commentId: number;
  let replayed = existing !== null;
  let created = existing === null;

  if (existing === null) {
    try {
      const response = postIssueComment(params.repo, params.pr, body);
      commentId = getPostedCommentId(response);
    } catch (error) {
      if (error instanceof LedgerError) {
        const refetched = getIssueComments(params.repo, params.pr);
        const recovered = findMatchingAttestation(
          refetched,
          reviewRuns(refetched),
          params.engine,
          params.round,
          body,
        );
        if (recovered === null) throw error;
        commentId = recovered.id;
        body = recovered.body;
        replayed = true;
        created = false;
      } else {
        throw error;
      }
    }
  } else {
    commentId = existing.id;
    // Explanatory prose is not evidence identity. Preserve it on recovery.
    body = existing.body;
  }

  // An attestation that fails its own read-back must not survive: the marker is
  // what later rounds read to decide whether this round happened.
  try {
    verifyIssueComment(params.repo, commentId, body, undefined, params.pr);
    if (
      reviewRuns(getIssueComments(params.repo, params.pr)).at(-1)?.id !==
      run?.id
    ) {
      fail(
        'review run changed during finalization; retry from the saved result after reconciling the current run',
      );
    }
    verifyReviewBase(params.repo, params.pr, params.base, params.before);
    verifyHead(params.repo, params.pr, params.head);
  } catch (error) {
    if (created) {
      try {
        deleteIssueComment(params.repo, params.pr, commentId);
      } catch (rollbackError) {
        throw new LedgerError(
          `attestation verification failed and rollback could not be verified: ${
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
    replayed,
    result_sha256: resultHash,
    verified: true,
  };
}

/**
 * Finish an interrupted pass from its original result, without another model
 * invocation or manually copied SHAs/digests. All attest checks still apply.
 */
export function finalize(params: FinalizeParams): AttestResult {
  const result = readResult(params.resultFile);
  return attest({
    ...params,
    head: result.afterSha,
    engine: result.engine,
    round: result.round,
    base: result.baseSha,
    before: result.beforeSha,
    expectedResultSha256: result.resultSha256,
  });
}

/**
 * Resolve a single review thread.
 */
export function resolve(params: ResolveParams): ResolveResult {
  verifyHead(params.repo, params.pr, params.head);
  assertThreadIdsInScope(params.repo, params.pr, [params.threadId]);
  setThreadState(params.threadId, true, undefined, {
    repo: params.repo,
    pr: params.pr,
  });
  verifyHead(params.repo, params.pr, params.head);
  return { thread_id: params.threadId, resolved: true };
}

/**
 * Resolve several review threads and report what changed.
 */
export function resolveThreads(params: {
  repo: string;
  pr: number;
  head: string;
  threadIds: string[];
}): { threadIds: string[]; resolved: true } {
  verifyHead(params.repo, params.pr, params.head);
  assertThreadIdsInScope(params.repo, params.pr, params.threadIds);
  for (const threadId of params.threadIds) {
    setThreadState(threadId, true, undefined, {
      repo: params.repo,
      pr: params.pr,
    });
  }
  verifyHead(params.repo, params.pr, params.head);
  return { threadIds: params.threadIds, resolved: true };
}

function assertThreadIdsInScope(
  repo: string,
  pr: number,
  threadIds: string[],
): void {
  const scopedIds = new Set(reviewThreads(repo, pr).map((thread) => thread.id));
  if (threadIds.some((threadId) => !scopedIds.has(threadId))) {
    fail('review thread does not belong to the requested PR');
  }
}

/**
 * Report the ledger state of one fingerprint and the next valid action.
 */
export function reconcile(params: ReconcileParams): ReconcileResult {
  verifyHead(params.repo, params.pr, params.head);
  const comments = ledgerComments(params.repo, params.pr);
  if (rowsHaveHistoricalMarkers(comments)) {
    verifyHistoricalThreads(params.repo, params.pr);
  }

  const findingRows: Array<Record<string, unknown>> = [];
  const dispositionRows: Array<Record<string, unknown>> = [];
  const severityCorrectionRows: Array<Record<string, unknown>> = [];
  const findingEntries: Array<{
    index: number;
    rowObj: Record<string, unknown>;
    match: FindingV3Match;
  }> = [];
  const dispositionEntries: Array<{
    index: number;
    match: DispositionV3Match;
  }> = [];
  const correctionEntries: Array<{
    index: number;
    inReplyTo: unknown;
    match: SeverityV3Match;
  }> = [];

  for (let index = 0; index < comments.length; index++) {
    const row = comments[index]!;
    const body = String(row.body ?? '');
    const finding = matchFinding(body);
    const disposition = matchDisposition(body);
    const correction = matchSeverityCorrection(body);
    if (finding && finding.fingerprint === params.fingerprint) {
      const rowObj: Record<string, unknown> = {
        id: row.databaseId ?? row.id,
        ...finding,
      };
      findingRows.push(rowObj);
      findingEntries.push({ index, rowObj, match: { ...finding } });
    }
    if (disposition && disposition.fingerprint === params.fingerprint) {
      dispositionRows.push({ id: row.databaseId ?? row.id, ...disposition });
      dispositionEntries.push({ index, match: disposition });
    }
    if (correction && correction.fingerprint === params.fingerprint) {
      severityCorrectionRows.push({
        id: row.databaseId ?? row.id,
        ...correction,
      });
      correctionEntries.push({
        index,
        inReplyTo: (row as Record<string, unknown>)['in_reply_to_id'],
        match: correction,
      });
    }
  }

  const occurrences = findingRows
    .map((row) => row['occurrence'] as number)
    .sort((a, b) => a - b);
  // An empty occurrence list is a valid sequence: it is what a fingerprint that
  // has never been posted looks like, which is the case reconcile exists for.
  const sequenceValid = occurrences.every((val, idx) => val === idx + 1);

  const rootIds = findingRows
    .filter((row) => (row['occurrence'] as number) === 1)
    .map((row) => row['id'])
    .filter((id): id is number => typeof id === 'number');
  const rootCommentId = rootIds.length === 1 ? rootIds[0] : undefined;

  let correctionsValid = true;
  for (const corr of correctionEntries) {
    if (
      rootCommentId !== undefined &&
      typeof corr.inReplyTo === 'number' &&
      corr.inReplyTo !== rootCommentId
    ) {
      correctionsValid = false;
      break;
    }
    const matching = findingEntries.filter(
      (f) =>
        f.index < corr.index &&
        f.match.engine === corr.match.engine &&
        f.match.round === corr.match.round &&
        f.match.head === corr.match.head &&
        f.match.fingerprint === corr.match.fingerprint &&
        f.match.occurrence === corr.match.occurrence,
    );
    if (matching.length !== 1) {
      correctionsValid = false;
      break;
    }
    const target = matching[0]!;
    if (
      dispositionEntries.some(
        (d) =>
          d.index < corr.index &&
          d.match.engine === target.match.engine &&
          d.match.round === target.match.round &&
          d.match.fingerprint === target.match.fingerprint &&
          d.match.occurrence === target.match.occurrence,
      ) ||
      findingEntries.some(
        (f) =>
          f.index > target.index &&
          f.index < corr.index &&
          f.match.fingerprint === target.match.fingerprint,
      ) ||
      corr.match.from !== target.match.severity ||
      !isUpwardSeverity(target.match.severity, corr.match.to)
    ) {
      correctionsValid = false;
      break;
    }
    target.match.severity = corr.match.to;
    target.rowObj['severity'] = corr.match.to;
  }

  const identity = (row: Record<string, unknown>): string =>
    `${String(row['engine'])}|${String(row['round'])}|${String(row['fingerprint'])}|${String(row['occurrence'])}`;
  const findingKeys = new Set(findingRows.map(identity));
  const dispositionKeys = dispositionRows.map(identity);

  const disposed = new Set(
    dispositionRows.map((row) => row['occurrence'] as number),
  );
  const ledgerValid =
    sequenceValid &&
    correctionsValid &&
    new Set(dispositionKeys).size === dispositionKeys.length &&
    dispositionKeys.every((key) => findingKeys.has(key));

  const undisposed = occurrences.filter((occ) => !disposed.has(occ));
  const nextAction = !ledgerValid
    ? 'repair-sequence'
    : undisposed.length > 0
      ? 'dispose'
      : occurrences.length > 0
        ? 'reopen-occurrence'
        : 'post-finding';

  // reconcile is the recovery path after an uncertain mutation, so it has to
  // return something the caller can act on: resolving or replying to the thread
  // needs its node id, and whether it is already resolved decides which of
  // those two is correct. Deriving it here is what keeps recovery from
  // improvising an API call against a thread it has not identified.
  let threadId: string | null = null;
  let threadResolved: boolean | null = null;
  if (ledgerValid && rootIds.length === 1) {
    const candidate = findRootThread(params.repo, params.pr, rootIds[0]!);
    if (candidate === null) {
      fail('could not identify exactly one root review thread');
    }
    if (
      typeof candidate.id !== 'string' ||
      typeof candidate.isResolved !== 'boolean'
    ) {
      fail('root review thread has an unexpected shape');
    }
    threadId = candidate.id;
    threadResolved = candidate.isResolved;
  }

  return {
    findings: findingRows,
    dispositions: dispositionRows,
    severityCorrections: severityCorrectionRows,
    revalidations: getReviewComments(params.repo, params.pr).flatMap((row) => {
      const record = matchRevalidation(String(row.body ?? ''));
      return record?.fingerprint === params.fingerprint
        ? [{ id: row.databaseId ?? row.id, ...record }]
        : [];
    }),
    sequenceValid,
    ledgerValid,
    nextOccurrence: sequenceValid ? occurrences.length + 1 : null,
    undisposedOccurrences: undisposed,
    nextAction,
    threadId,
    threadResolved,
    verified: true,
  };
}

/**
 * Verify the complete ledger state of a PR, optionally against a review result.
 */
export function verifyLedger(params: VerifyLedgerParams): VerifyLedgerResult {
  const actor = assertActor(params.actor);
  verifyHead(params.repo, params.pr, params.head);

  const threads = reviewThreads(
    params.repo,
    params.pr,
    params.threadsFile,
    params.expectedThreadsSha256,
  );
  const historicalCommentIds = loadHistoricalCommentIds(
    params.historicalCommentIdsFile,
  );
  const matched = verifyThreadDispositions(threads, historicalCommentIds, {
    repo: params.repo,
    pr: params.pr,
  });

  if (params.resultFile !== undefined) {
    if (
      !params.engine ||
      params.round === undefined ||
      !params.base ||
      !params.before
    ) {
      fail(
        'verify-ledger result evidence requires --engine, --round, --base, --before, and --result-file',
      );
    }
    verifyResultEvidence(
      {
        repo: params.repo,
        pr: params.pr,
        head: params.head,
        engine: params.engine,
        round: params.round,
        base: params.base,
        before: params.before,
        resultFile: params.resultFile,
        resultHead: params.resultHead,
        allowedHeadsFile: params.allowedHeadsFile,
      },
      threads,
      { historicalCommentIds },
    );
  }

  // Re-check the head after verification: a head that moved mid-verification
  // means the state just verified is no longer the state on the PR.
  verifyHead(params.repo, params.pr, params.head);

  return { actor, dispositions: matched.length, verified: true };
}
