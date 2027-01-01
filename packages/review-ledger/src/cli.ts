/**
 * CLI interface for @loomantix/review-ledger.
 * Create, reconcile, and disposition deterministic local-review ledger entries.
 */

import { readFileSync, writeFileSync } from 'node:fs';
import { revalidateOccurrence } from './revalidation.js';
import {
  PACKAGE_VERSION,
  PROTOCOL_VERSION,
  SHA_64_RE,
  SUPPORTED_CLASSIFICATIONS,
  SUPPORTED_ENGINES,
  SUPPORTED_OUTCOMES,
  SUPPORTED_SEVERITIES,
  SUPPORTED_SIDES,
  TELEMETRY_PASS_TYPES,
  TELEMETRY_REVIEW_TIERS,
  TELEMETRY_STANCES,
  TELEMETRY_STATUSES,
  TELEMETRY_TOKEN_SOURCES,
  TELEMETRY_TRIGGERS,
  TOKEN_RE,
} from './constants.js';
import { fail } from './errors.js';
import { forgeSettings, onGitLab } from './forges/config.js';
import {
  evaluatePipelineGate,
  getGeneralNote,
  gitlabOperations,
  labelHistory,
  mergeRequestState,
  pipelinePolicy,
  pipelineSnapshot,
  scopeInputs,
  setMergeRequestDraft,
} from './forges/gitlab.js';
import {
  UsageError,
  commandHelp,
  commandSynopsis,
  failUsage,
  overviewHelp,
  usageHint,
} from './usage.js';
import { classifyRangeEffect } from './effect.js';
import { assertRegularFile, parseJsonOrFail } from './io.js';
import { readContent } from './protocol.js';
import { requireSha, sha256Bytes } from './hash.js';
import {
  attest,
  correctSeverity,
  finalize,
  dispose,
  postFinding,
  postPrComment,
  preflightAnchor,
  preflightFix,
  preflightPublish,
  checkBlockedRound,
  reconcile,
  reopenOccurrence,
  reply,
  resolve,
  verifyLedger,
  writeResult,
  recoverResult,
} from './ledger.js';
import { readResult, validateResult, writeBlockedResult } from './result.js';
import { retractRecord } from './retract.js';
import {
  SMALL_CHANGE_LINE_LIMIT,
  classifyFiles,
  classifyRange,
  parseDiffPatch,
} from './changeset.js';
import {
  buildTelemetryBody,
  buildTelemetryRecord,
  emitTelemetry,
  enrichTelemetryDuration,
  configuredTelemetrySink,
  telemetryRecorded,
  validateTelemetryRecord,
  validateFindings,
} from './telemetry.js';
import {
  coverage,
  parseReviewers,
  postRoster,
  readRoster,
  verifyCoverage,
} from './roster.js';
import { evaluateLensCoverage } from './lens-coverage.js';
import {
  exportTelemetry,
  parseAllowedLogins,
  parseExportBound,
  parsePullRequestNumbers,
  prCommentSource,
  storeIssueSource,
} from './export.js';
import { setupMetricsStore } from './telemetry-store.js';
import {
  approveOverride,
  checkInvariants,
  validateContractFile,
} from './invariants.js';
import { metricsReport } from './metrics-report.js';
import type { ExportLine } from './export.js';
import { formatFindings } from './format.js';
import {
  DefaultGitHubRunner,
  currentActor,
  fetchReviewThreadPages,
  fetchReviewThreads,
  getAllIssueComments,
  getGitHubRunner,
  getReviewComments,
  headPipeline,
  loadReviewThreads,
  readLifecycle,
  resetGitHubRunner,
  setGitHubRunner,
  verifyHead,
} from './github.js';
import { SilentRunner, isReadOnlyGhCall } from './silent-runner.js';
import { postSummary, renderSummary } from './silent-summary.js';
import type {
  Changeset,
  ChangesetReport,
  DeclinedLensInput,
  EmitTelemetryResult,
  LensCoverageInput,
  ReviewFinding,
  TelemetryDeclinedLens,
  TelemetryLaneInput,
  TelemetryPassType,
  TelemetryReviewTier,
  TelemetryStance,
  TelemetryStatus,
  TelemetryTokenBucketInput,
  TelemetryTokenSource,
  TelemetryTrigger,
  SupportedClassification,
  SupportedEngine,
  SupportedLens,
  SupportedOutcome,
  SupportedSeverity,
  SupportedSide,
} from './types.js';

interface CliArgs {
  command?: string | undefined;
  protocolVersion?: boolean | undefined;
  version?: boolean | undefined;
  repo?: string | undefined;
  pr?: number | undefined;
  head?: string | undefined;
  base?: string | undefined;
  before?: string | undefined;
  engine?: SupportedEngine | undefined;
  round?: number | undefined;
  fingerprint?: string | undefined;
  occurrence?: number | undefined;
  fromSeverity?: SupportedSeverity | undefined;
  severity?: SupportedSeverity | undefined;
  lens?: string | undefined;
  outcome?: SupportedOutcome | undefined;
  commentId?: number | undefined;
  threadId?: string | undefined;
  path?: string | undefined;
  line?: number | undefined;
  fileLevel?: boolean | undefined;
  side?: SupportedSide | undefined;
  contentFile?: string | undefined;
  bodyFile?: string | undefined;
  resultFile?: string | undefined;
  resultHead?: string | undefined;
  allowedHeadsFile?: string | undefined;
  threadsFile?: string | undefined;
  actor?: string | undefined;
  historicalCommentIdsFile?: string | undefined;
  expectedResultSha256?: string | undefined;
  expectedRecoverySha256?: string | undefined;
  expectedThreadsSha256?: string | undefined;
  blockerFile?: string | undefined;
  classification?: SupportedClassification | undefined;
  jsonFile?: string | undefined;
  author?: SupportedEngine | undefined;
  reviewers?: string | undefined;
  excludeAuthor?: boolean | undefined;
  file?: string | undefined;
  /**
   * The raw `--engine` value.
   *
   * Telemetry accepts an open engine token while every other command accepts
   * only the closed protocol enum, and the command is not reliably known until
   * the whole argument vector has been read.
   */
  engineRaw?: string | undefined;
  engineVersion?: string | undefined;
  passType?: TelemetryPassType | undefined;
  reviewTier?: TelemetryReviewTier | undefined;
  trigger?: TelemetryTrigger | undefined;
  stance?: TelemetryStance | undefined;
  status?: TelemetryStatus | undefined;
  tokenSource?: TelemetryTokenSource | undefined;
  tokensFile?: string | undefined;
  lanesFile?: string | undefined;
  findingsFile?: string | undefined;
  changesetFile?: string | undefined;
  diffFile?: string | undefined;
  promptStackSha256?: string | undefined;
  promptStackVersion?: string | undefined;
  repoInstructionsSha256?: string | undefined;
  durationSeconds?: string | undefined;
  emittedAt?: string | undefined;
  idempotencyKey?: string | undefined;
  telemetryRunId?: string | undefined;
  promptSurfaces?: string[] | undefined;
  truncated?: boolean | undefined;
  dryRun?: boolean | undefined;
  forceReview?: boolean | undefined;
  prs?: string | undefined;
  since?: string | undefined;
  until?: string | undefined;
  allowedLogins?: string | undefined;
  expectedSummarySha256?: string | undefined;
  confirmed?: boolean | undefined;
  /** The second word of a two-word command such as `invariants check`. */
  subcommand?: string | undefined;
  rule?: string | undefined;
  ship?: boolean | undefined;
  rerun?: boolean | undefined;
  /** `mr-set-draft --state`. */
  draftState?: 'draft' | 'ready' | undefined;
  /** `pipeline-gate --job`, repeatable. */
  jobs?: string[] | undefined;
  /** `write-result` / `emit-telemetry` `--completed-lens`, repeatable or comma-separated. */
  completedLenses?: string[] | undefined;
  /** `write-result` `--declined-lens <lens>=<refusal-file>`, repeatable. */
  declinedLenses?: DeclinedLensInput[] | undefined;
  /** `write-result` `--model <id>` (defaults to `unknown`). */
  model?: string | undefined;
  /** `emit-telemetry` `--declined-lenses-file <file>`. */
  declinedLensesFile?: string | undefined;
  /** `emit-telemetry` `--model-id <id>`. */
  modelId?: string | undefined;
}

function writeSortedJson(value: unknown): void {
  const source = value as Record<string, unknown>;
  const sorted: Record<string, unknown> = {};
  for (const key of Object.keys(source).sort()) {
    sorted[key] = source[key];
  }
  process.stdout.write(JSON.stringify(sorted) + '\n');
}

function readJsonFile(pathValue: string, label: string): unknown {
  assertRegularFile(pathValue, `${label} must be a regular non-symlink file`);
  return parseJsonOrFail(
    readFileSync(pathValue, 'utf8'),
    `${label} must contain valid UTF-8 JSON`,
  );
}

function readJsonArray(pathValue: string, label: string): unknown[] {
  const parsed = readJsonFile(pathValue, label);
  if (!Array.isArray(parsed)) {
    fail(`${label} must contain a JSON array`);
  }
  return parsed;
}

/** Read the `[{fingerprint, occurrence}]` identities a review push fixes. */
function readPublishFindings(
  pathValue: string,
): Array<{ fingerprint: string; occurrence: number }> {
  return readJsonArray(pathValue, 'publish findings file').map((entry) => {
    const row = entry as Record<string, unknown> | null;
    if (
      typeof row !== 'object' ||
      row === null ||
      Array.isArray(row) ||
      Object.keys(row).sort().join(',') !== 'fingerprint,occurrence' ||
      typeof row.fingerprint !== 'string' ||
      !TOKEN_RE.test(row.fingerprint) ||
      !Number.isSafeInteger(row.occurrence) ||
      (row.occurrence as number) < 1
    ) {
      fail(
        'publish findings must be objects with a fingerprint token and a positive occurrence',
      );
    }
    return {
      fingerprint: row.fingerprint as string,
      occurrence: row.occurrence as number,
    };
  });
}

/**
 * Resolve the classified changeset for the pinned review range.
 *
 * A caller that already classified the range passes the result back rather than
 * paying for it twice; otherwise the range is read from the local clone. The
 * working tree is never the source: a classifier reading uncommitted state
 * would report a changeset no reviewer saw.
 */
function resolveChangesetReport(args: CliArgs): ChangesetReport {
  const options = {
    ...(args.promptSurfaces === undefined
      ? {}
      : { promptSurfaces: args.promptSurfaces }),
    ...(args.forceReview === true ? { forceReview: true } : {}),
  };
  if (args.diffFile) {
    assertRegularFile(
      args.diffFile,
      'diff file must be a regular non-symlink file',
    );
    return classifyFiles(
      parseDiffPatch(readFileSync(args.diffFile, 'utf8')),
      options,
    );
  }
  if (!args.base || !args.head) {
    failUsage(
      'changeset classification requires --diff-file or --base and --head',
    );
  }
  return classifyRange({ base: args.base, head: args.head, options });
}

function parseDurationSeconds(raw: string | undefined): number | null {
  if (raw === undefined) {
    return null;
  }
  if (!/^\d+(\.\d+)?$/.test(raw)) {
    fail('--duration-seconds must be a non-negative number');
  }
  return Number(raw);
}

/**
 * Accept either a bare changeset or the classifier's full report.
 *
 * `classify-changeset` prints the report, so a caller that stored its output
 * can hand the same file straight back rather than editing a sub-object out of
 * it first.
 */
function normalizeChangesetInput(value: unknown): Changeset {
  if (typeof value !== 'object' || value === null || Array.isArray(value)) {
    fail('changeset file must contain a JSON object');
  }
  const source = value as Record<string, unknown>;
  const nested = source['changeset'];
  if (typeof nested === 'object' && nested !== null && !Array.isArray(nested)) {
    return nested as Changeset;
  }
  return source as unknown as Changeset;
}

/**
 * Current time as the record's RFC 3339 UTC second.
 *
 * Sub-second precision is noise a review pass cannot support, and trimming it
 * here keeps every emitted timestamp one shape for the join to a dated rate
 * table downstream.
 */
function nowUtcSecond(): string {
  return new Date().toISOString().replace(/\.\d{3}Z$/, 'Z');
}

function parsePositiveInteger(value: string, name: string): number {
  if (!/^[1-9]\d*$/.test(value)) {
    failUsage(`${name} must be a positive integer`);
  }
  const parsed = Number(value);
  if (!Number.isSafeInteger(parsed)) {
    failUsage(`${name} must be a positive safe integer`);
  }
  return parsed;
}

function parseEnum<T extends string>(
  arg: string,
  value: string,
  allowed: readonly T[],
): T {
  if (!allowed.includes(value as T)) {
    failUsage(`${arg} must be one of: ${allowed.join(', ')}`);
  }
  return value as T;
}

export function parseCliArgs(argv: string[]): CliArgs {
  const args: CliArgs = {};
  let i = 0;

  while (i < argv.length) {
    const arg = argv[i]!;

    if (arg === '--protocol-version') {
      args.protocolVersion = true;
      i++;
      continue;
    }

    if (arg === '--version') {
      args.version = true;
      i++;
      continue;
    }

    if (!arg.startsWith('-') && args.command === undefined) {
      args.command = arg;
      i++;
      continue;
    }

    if (
      !arg.startsWith('-') &&
      args.command === 'invariants' &&
      args.subcommand === undefined
    ) {
      args.subcommand = arg;
      i++;
      continue;
    }

    if (arg === '--ship') {
      args.ship = true;
      i++;
      continue;
    }

    if (arg === '--rerun') {
      args.rerun = true;
      i++;
      continue;
    }

    if (arg === '--file-level') {
      args.fileLevel = true;
      i++;
      continue;
    }

    if (arg === '--exclude-author') {
      args.excludeAuthor = true;
      i++;
      continue;
    }

    if (arg === '--no-exclude-author') {
      args.excludeAuthor = false;
      i++;
      continue;
    }

    if (arg === '--truncated') {
      args.truncated = true;
      i++;
      continue;
    }

    if (arg === '--dry-run') {
      args.dryRun = true;
      i++;
      continue;
    }

    if (arg === '--force-review') {
      args.forceReview = true;
      i++;
      continue;
    }

    if (arg === '--confirmed') {
      args.confirmed = true;
      i++;
      continue;
    }

    const next = argv[i + 1];
    const parseVal = (name: string): string => {
      if (next === undefined || next.startsWith('--')) {
        failUsage(`missing argument for ${name}`);
      }
      i += 2;
      return next;
    };

    switch (arg) {
      case '--repo':
        args.repo = parseVal(arg);
        break;
      case '--pr':
        args.pr = parsePositiveInteger(parseVal(arg), arg);
        break;
      case '--head':
        args.head = parseVal(arg);
        break;
      case '--base':
        args.base = parseVal(arg);
        break;
      case '--before':
        args.before = parseVal(arg);
        break;
      case '--engine':
        args.engineRaw = parseVal(arg);
        break;
      case '--engine-version':
        args.engineVersion = parseVal(arg);
        break;
      case '--telemetry-run-id':
        args.telemetryRunId = parseVal(arg);
        break;
      case '--pass-type':
        args.passType = parseEnum(arg, parseVal(arg), TELEMETRY_PASS_TYPES);
        break;
      case '--review-tier':
        args.reviewTier = parseEnum(arg, parseVal(arg), TELEMETRY_REVIEW_TIERS);
        break;
      case '--trigger':
        args.trigger = parseEnum(arg, parseVal(arg), TELEMETRY_TRIGGERS);
        break;
      case '--stance':
        args.stance = parseEnum(arg, parseVal(arg), TELEMETRY_STANCES);
        break;
      case '--status':
        args.status = parseEnum(arg, parseVal(arg), TELEMETRY_STATUSES);
        break;
      case '--token-source':
        args.tokenSource = parseEnum(
          arg,
          parseVal(arg),
          TELEMETRY_TOKEN_SOURCES,
        );
        break;
      case '--tokens-file':
        args.tokensFile = parseVal(arg);
        break;
      case '--lanes-file':
        args.lanesFile = parseVal(arg);
        break;
      case '--findings-file':
        args.findingsFile = parseVal(arg);
        break;
      case '--changeset-file':
        args.changesetFile = parseVal(arg);
        break;
      case '--diff-file':
        args.diffFile = parseVal(arg);
        break;
      case '--prompt-stack-sha256':
        args.promptStackSha256 = parseVal(arg);
        break;
      case '--prompt-stack-version':
        args.promptStackVersion = parseVal(arg);
        break;
      case '--repo-instructions-sha256':
        args.repoInstructionsSha256 = parseVal(arg);
        break;
      case '--duration-seconds':
        args.durationSeconds = parseVal(arg);
        break;
      case '--emitted-at':
        args.emittedAt = parseVal(arg);
        break;
      case '--idempotency-key':
        args.idempotencyKey = parseVal(arg);
        break;
      case '--prompt-surface':
        args.promptSurfaces = [...(args.promptSurfaces ?? []), parseVal(arg)];
        break;
      case '--round':
        args.round = parsePositiveInteger(parseVal(arg), arg);
        break;
      case '--fingerprint':
        args.fingerprint = parseVal(arg);
        break;
      case '--occurrence':
        args.occurrence = parsePositiveInteger(parseVal(arg), arg);
        break;
      case '--from-severity':
        args.fromSeverity = parseEnum(arg, parseVal(arg), SUPPORTED_SEVERITIES);
        break;
      case '--severity':
      case '--to-severity':
        args.severity = parseEnum(arg, parseVal(arg), SUPPORTED_SEVERITIES);
        break;
      case '--lens':
        args.lens = parseVal(arg);
        break;
      case '--outcome':
        args.outcome = parseEnum(arg, parseVal(arg), SUPPORTED_OUTCOMES);
        break;
      case '--comment-id':
        args.commentId = parsePositiveInteger(parseVal(arg), arg);
        break;
      case '--thread-id':
        args.threadId = parseVal(arg);
        break;
      case '--path':
        args.path = parseVal(arg);
        break;
      case '--line':
        args.line = parsePositiveInteger(parseVal(arg), arg);
        break;
      case '--side':
        args.side = parseEnum(arg, parseVal(arg), SUPPORTED_SIDES);
        break;
      case '--content-file':
        args.contentFile = parseVal(arg);
        break;
      case '--body-file':
        args.bodyFile = parseVal(arg);
        break;
      case '--result-file':
        args.resultFile = parseVal(arg);
        break;
      case '--result-head':
        args.resultHead = parseVal(arg);
        break;
      case '--allowed-heads-file':
        args.allowedHeadsFile = parseVal(arg);
        break;
      case '--threads-file':
        args.threadsFile = parseVal(arg);
        break;
      case '--actor':
        args.actor = parseVal(arg);
        break;
      case '--historical-comment-ids-file':
        args.historicalCommentIdsFile = parseVal(arg);
        break;
      case '--expected-result-sha256':
        args.expectedResultSha256 = parseVal(arg);
        break;
      case '--expected-recovery-sha256':
        args.expectedRecoverySha256 = parseVal(arg);
        break;
      case '--expected-threads-sha256':
        args.expectedThreadsSha256 = parseVal(arg);
        break;
      case '--blocker-file':
        args.blockerFile = parseVal(arg);
        break;
      case '--classification':
        args.classification = parseEnum(
          arg,
          parseVal(arg),
          SUPPORTED_CLASSIFICATIONS,
        );
        break;
      case '--completed-lens':
      case '--completed-lenses': {
        const raw = parseVal(arg);
        const parts = raw
          .split(',')
          .map((item) => item.trim())
          .filter(Boolean);
        if (parts.length === 0) {
          failUsage(`${arg} requires at least one canonical lens ID`);
        }
        args.completedLenses = [...(args.completedLenses ?? []), ...parts];
        break;
      }
      case '--declined-lens': {
        const raw = parseVal(arg);
        const sep = raw.indexOf('=');
        if (sep <= 0 || sep === raw.length - 1) {
          failUsage(
            '--declined-lens must be formatted as <lens>=<refusal-file>',
          );
        }
        const lens = raw.slice(0, sep);
        const refusalFile = raw.slice(sep + 1);
        args.declinedLenses = [
          ...(args.declinedLenses ?? []),
          { lens, refusalFile },
        ];
        break;
      }
      case '--model':
        args.model = parseVal(arg);
        break;
      case '--declined-lenses-file':
        args.declinedLensesFile = parseVal(arg);
        break;
      case '--model-id':
        args.modelId = parseVal(arg);
        break;
      case '--file':
        args.file = parseVal(arg);
        break;
      case '--json-file':
        args.jsonFile = parseVal(arg);
        break;
      case '--author':
        args.author = parseEnum(arg, parseVal(arg), SUPPORTED_ENGINES);
        break;
      case '--reviewers': {
        args.reviewers = parseVal(arg);
        break;
      }
      case '--prs':
        args.prs = parseVal(arg);
        break;
      case '--since':
        args.since = parseVal(arg);
        break;
      case '--until':
        args.until = parseVal(arg);
        break;
      case '--allowed-logins':
        args.allowedLogins = parseVal(arg);
        break;
      case '--expected-summary-sha256':
        args.expectedSummarySha256 = parseVal(arg);
        break;
      case '--rule':
        args.rule = parseVal(arg);
        break;
      case '--state':
        args.draftState = parseEnum(arg, parseVal(arg), [
          'draft',
          'ready',
        ] as const);
        break;
      case '--job':
        (args.jobs ??= []).push(parseVal(arg));
        break;
      default:
        failUsage(`unknown argument: ${arg}`);
    }
  }

  return args;
}

function validateArgs(args: CliArgs): void {
  if (args.protocolVersion) {
    return;
  }
  if (!args.command) {
    failUsage('subcommand required');
  }

  // Telemetry records an open engine token; every other command is bound to the
  // protocol enum, where an unknown engine claiming a clean pass would be a
  // forgery vector rather than a junk row.
  if (
    args.engineRaw !== undefined &&
    ![
      'emit-telemetry',
      'enrich-telemetry-duration',
      'replay-telemetry',
    ].includes(args.command ?? '')
  ) {
    args.engine = parseEnum('--engine', args.engineRaw, SUPPORTED_ENGINES);
  }

  for (const name of ['head', 'base', 'before', 'resultHead'] as const) {
    const val = args[name];
    if (val !== undefined) {
      requireSha(val, name === 'resultHead' ? 'result-head' : name);
    }
  }

  if (
    args.expectedResultSha256 !== undefined &&
    !SHA_64_RE.test(args.expectedResultSha256)
  ) {
    fail('--expected-result-sha256 must be a lowercase SHA-256 digest');
  }

  if (
    args.contentFile &&
    (args.command === 'post-finding' ||
      args.command === 'reopen-occurrence' ||
      args.command === 'correct-severity' ||
      args.command === 'dispose')
  ) {
    const required: Array<keyof CliArgs> = ['engine', 'round', 'fingerprint'];
    if (args.command === 'post-finding') {
      required.push('severity', 'lens');
    } else if (args.command === 'correct-severity') {
      required.push('severity');
    }
    const missing = required.filter((r) => args[r] === undefined);
    if (missing.length > 0) {
      const names = missing.map(
        (m) =>
          `--${String(m)
            .replace(/([A-Z])/g, '-$1')
            .toLowerCase()}`,
      );
      failUsage(`v3 content mode requires ${names.join(', ')}`);
    }
  }

  if (args.command === 'verify-ledger') {
    const resultFields: Array<keyof CliArgs> = [
      'engine',
      'round',
      'base',
      'before',
      'resultFile',
    ];
    const present = resultFields.map((f) => args[f] !== undefined);
    if (present.some(Boolean) && !present.every(Boolean)) {
      failUsage(
        'verify-ledger result evidence requires --engine, --round, --base, --before, and --result-file',
      );
    }
  }
}

/**
 * Parse argv, dispatch the requested subcommand, and return an exit code.
 */
function telemetryFailure(error: unknown): EmitTelemetryResult {
  return {
    emitted: false,
    sink: null,
    reference: null,
    idempotencyKey: null,
    error: error instanceof Error ? error.message : String(error),
  };
}

/** The commands that read GitLab merge request state have no GitHub path. */
function requireGitLab(command: string): void {
  if (!onGitLab()) {
    fail(
      `${command} reads GitLab merge requests; this repository is not on GitLab`,
    );
  }
}

function runCliCommand(argv: string[]): number | Promise<number> {
  const args = parseCliArgs(argv);

  if (args.version) {
    process.stdout.write(`${PACKAGE_VERSION}\n`);
    return 0;
  }

  if (args.protocolVersion) {
    process.stdout.write(`${PROTOCOL_VERSION}\n`);
    return 0;
  }

  validateArgs(args);

  switch (args.command) {
    case 'lifecycle-state': {
      if (!args.repo || args.pr === undefined)
        failUsage('lifecycle-state requires --repo and --pr');
      writeSortedJson(readLifecycle(args.repo, args.pr));
      break;
    }
    case 'head-pipeline': {
      if (!args.repo || args.pr === undefined || !args.head)
        failUsage('head-pipeline requires --repo, --pr, and --head');
      const head = requireSha(args.head, '--head');
      const pipeline = headPipeline(args.repo, args.pr);
      if (pipeline.sha !== null && pipeline.sha !== head) {
        fail(
          `head pipeline ran on ${pipeline.sha}, not the reviewed head ${head}`,
        );
      }
      // The source branch may have advanced while we fetched pipeline jobs.
      verifyHead(args.repo, args.pr, head);
      writeSortedJson({ ...pipeline, head });
      break;
    }
    case 'forge': {
      writeSortedJson({ ...forgeSettings() });
      break;
    }
    case 'whoami': {
      process.stdout.write(JSON.stringify({ login: currentActor() }) + '\n');
      break;
    }
    case 'mr-view':
    case 'mr-label-history':
    case 'mr-scope-inputs':
    case 'mr-notes': {
      if (!args.repo || args.pr === undefined)
        failUsage(`${args.command} requires --repo and --pr`);
      requireGitLab(args.command);
      const read = {
        'mr-view': mergeRequestState,
        'mr-label-history': labelHistory,
        'mr-scope-inputs': scopeInputs,
        'mr-notes': gitlabOperations.listNotes,
      }[args.command];
      process.stdout.write(JSON.stringify(read(args.repo, args.pr)) + '\n');
      break;
    }
    case 'mr-note': {
      if (!args.repo || args.pr === undefined || args.commentId === undefined)
        failUsage('mr-note requires --repo, --pr, and --comment-id');
      requireGitLab(args.command);
      process.stdout.write(
        JSON.stringify(getGeneralNote(args.repo, args.pr, args.commentId)) +
          '\n',
      );
      break;
    }
    case 'mr-post-note': {
      if (!args.repo || args.pr === undefined || !args.bodyFile)
        failUsage('mr-post-note requires --repo, --pr, and --body-file');
      requireGitLab(args.command);
      assertRegularFile(args.bodyFile, '--body-file must be a regular file');
      const body = readFileSync(args.bodyFile, 'utf8');
      if (!body.trim()) fail('--body-file is empty');
      process.stdout.write(
        JSON.stringify(gitlabOperations.postNote(args.repo, args.pr, body)) +
          '\n',
      );
      break;
    }
    case 'mr-set-draft': {
      if (!args.repo || args.pr === undefined || !args.head || !args.draftState)
        failUsage('mr-set-draft requires --repo, --pr, --head, and --state');
      requireGitLab(args.command);
      writeSortedJson(
        setMergeRequestDraft(
          args.repo,
          args.pr,
          args.head,
          args.draftState === 'draft',
        ),
      );
      break;
    }
    case 'pipeline-gate': {
      if (!args.repo || args.pr === undefined || !args.head)
        failUsage('pipeline-gate requires --repo, --pr, and --head');
      requireGitLab(args.command);
      const policy = pipelinePolicy(args.repo);
      const { mr, pipeline } = pipelineSnapshot(args.repo, args.pr, args.head);
      const decision = evaluatePipelineGate(pipeline, args.head, {
        ...policy,
        jobs: args.jobs,
      });
      writeSortedJson({
        ...decision,
        head: args.head,
        jobs: args.jobs ?? [],
        mergeStatus: mr.mergeStatus,
        pipeline,
        policy,
      });
      break;
    }
    case 'preflight-fix': {
      if (
        !args.repo ||
        args.pr === undefined ||
        !args.head ||
        !args.engine ||
        args.round === undefined ||
        !args.fingerprint ||
        args.occurrence === undefined
      ) {
        failUsage(
          'preflight-fix requires --repo, --pr, --head, --engine, --round, --fingerprint, and --occurrence',
        );
      }
      process.stdout.write(
        JSON.stringify(
          preflightFix({
            repo: args.repo,
            pr: args.pr,
            head: args.head,
            engine: args.engine,
            round: args.round,
            fingerprint: args.fingerprint,
            occurrence: args.occurrence,
          }),
        ) + '\n',
      );
      break;
    }
    case 'preflight-publish': {
      if (
        !args.repo ||
        args.pr === undefined ||
        !args.head ||
        !args.engine ||
        args.round === undefined ||
        !args.findingsFile
      ) {
        failUsage(
          'preflight-publish requires --repo, --pr, --head, --engine, --round, and --findings-file',
        );
      }
      process.stdout.write(
        JSON.stringify(
          preflightPublish({
            repo: args.repo,
            pr: args.pr,
            head: args.head,
            engine: args.engine,
            round: args.round,
            findings: readPublishFindings(args.findingsFile),
          }),
        ) + '\n',
      );
      break;
    }
    case 'preflight-anchor': {
      if (!args.repo || args.pr === undefined || !args.head || !args.path) {
        failUsage('preflight-anchor requires --repo, --pr, --head, and --path');
      }
      if (args.line === undefined && !args.fileLevel) {
        failUsage('preflight-anchor requires --line or --file-level');
      }
      const out = preflightAnchor({
        repo: args.repo,
        pr: args.pr,
        head: args.head,
        path: args.path,
        line: args.line,
        fileLevel: args.fileLevel,
        side: args.side,
      });
      process.stdout.write(JSON.stringify(out) + '\n');
      break;
    }
    case 'post-finding': {
      if (!args.repo || args.pr === undefined || !args.head || !args.path) {
        failUsage('post-finding requires --repo, --pr, --head, and --path');
      }
      if (args.line === undefined && !args.fileLevel) {
        failUsage('post-finding requires --line or --file-level');
      }
      if (!args.contentFile && !args.bodyFile) {
        failUsage('post-finding requires --content-file or --body-file');
      }
      const out = postFinding({
        repo: args.repo,
        pr: args.pr,
        head: args.head,
        path: args.path,
        line: args.line,
        fileLevel: args.fileLevel,
        side: args.side,
        contentFile: args.contentFile,
        bodyFile: args.bodyFile,
        engine: args.engine,
        round: args.round,
        fingerprint: args.fingerprint,
        occurrence: args.occurrence,
        severity: args.severity,
        lens: args.lens,
      });
      process.stdout.write(JSON.stringify(out) + '\n');
      break;
    }
    case 'revalidate-occurrence': {
      if (
        !args.repo ||
        args.pr === undefined ||
        !args.head ||
        !args.engine ||
        args.round === undefined ||
        !args.fingerprint ||
        args.occurrence === undefined ||
        args.commentId === undefined ||
        !args.threadId ||
        !args.contentFile
      ) {
        failUsage(
          'revalidate-occurrence requires --repo, --pr, --head, --engine, --round, --fingerprint, --occurrence, --comment-id, --thread-id, and --content-file',
        );
      }
      writeSortedJson(
        revalidateOccurrence({
          repo: args.repo,
          pr: args.pr,
          head: args.head,
          engine: args.engine,
          round: args.round,
          fingerprint: args.fingerprint,
          occurrence: args.occurrence,
          commentId: args.commentId,
          threadId: args.threadId,
          contentFile: args.contentFile,
        }),
      );
      break;
    }
    case 'reopen-occurrence': {
      if (
        !args.repo ||
        args.pr === undefined ||
        !args.head ||
        !args.engine ||
        args.round === undefined ||
        !args.fingerprint ||
        args.occurrence === undefined ||
        !args.severity ||
        !args.lens ||
        args.commentId === undefined ||
        !args.threadId ||
        !args.contentFile
      ) {
        failUsage('reopen-occurrence missing required parameters');
      }
      const out = reopenOccurrence({
        repo: args.repo,
        pr: args.pr,
        head: args.head,
        engine: args.engine,
        round: args.round,
        fingerprint: args.fingerprint,
        occurrence: args.occurrence,
        severity: args.severity,
        lens: args.lens,
        commentId: args.commentId,
        threadId: args.threadId,
        contentFile: args.contentFile,
      });
      process.stdout.write(JSON.stringify(out) + '\n');
      break;
    }
    case 'correct-severity': {
      if (
        !args.repo ||
        args.pr === undefined ||
        !args.head ||
        !args.engine ||
        args.round === undefined ||
        !args.fingerprint ||
        args.occurrence === undefined ||
        !args.severity ||
        args.commentId === undefined ||
        !args.threadId ||
        !args.contentFile
      ) {
        failUsage('correct-severity missing required parameters');
      }
      const out = correctSeverity({
        repo: args.repo,
        pr: args.pr,
        head: args.head,
        engine: args.engine,
        round: args.round,
        fingerprint: args.fingerprint,
        occurrence: args.occurrence,
        from: args.fromSeverity,
        severity: args.severity,
        commentId: args.commentId,
        threadId: args.threadId,
        contentFile: args.contentFile,
      });
      process.stdout.write(JSON.stringify(out) + '\n');
      break;
    }
    case 'dispose': {
      if (
        !args.repo ||
        args.pr === undefined ||
        !args.head ||
        !args.engine ||
        args.round === undefined ||
        !args.fingerprint ||
        !args.outcome ||
        args.commentId === undefined ||
        !args.threadId ||
        !args.contentFile
      ) {
        failUsage('dispose missing required parameters');
      }
      const out = dispose({
        repo: args.repo,
        pr: args.pr,
        head: args.head,
        engine: args.engine,
        round: args.round,
        fingerprint: args.fingerprint,
        occurrence: args.occurrence ?? 1,
        outcome: args.outcome,
        commentId: args.commentId,
        threadId: args.threadId,
        contentFile: args.contentFile,
      });
      process.stdout.write(JSON.stringify(out) + '\n');
      break;
    }
    case 'reply': {
      if (
        !args.repo ||
        args.pr === undefined ||
        !args.head ||
        args.commentId === undefined ||
        (!args.bodyFile && !args.contentFile)
      ) {
        failUsage(
          'reply requires --repo, --pr, --head, --comment-id, and --body-file or --content-file',
        );
      }
      const out = reply({
        repo: args.repo,
        pr: args.pr,
        head: args.head,
        commentId: args.commentId,
        bodyFile: args.bodyFile,
        contentFile: args.contentFile,
        engine: args.engine,
        round: args.round,
        fingerprint: args.fingerprint,
        outcome: args.outcome,
      });
      process.stdout.write(JSON.stringify(out) + '\n');
      break;
    }
    case 'retract-record': {
      if (!args.repo || args.pr === undefined || args.commentId === undefined) {
        failUsage('retract-record requires --repo, --pr, and --comment-id');
      }
      const out = retractRecord({
        repo: args.repo,
        pr: args.pr,
        commentId: args.commentId,
        actor: args.actor,
      });
      process.stdout.write(JSON.stringify(out) + '\n');
      break;
    }
    case 'post-pr-comment': {
      if (!args.repo || args.pr === undefined || !args.head || !args.bodyFile) {
        failUsage(
          'post-pr-comment requires --repo, --pr, --head, and --body-file',
        );
      }
      const out = postPrComment({
        repo: args.repo,
        pr: args.pr,
        head: args.head,
        bodyFile: args.bodyFile,
      });
      process.stdout.write(JSON.stringify(out) + '\n');
      break;
    }
    case 'classify-effect': {
      if (!args.base || !args.head) {
        failUsage('classify-effect requires --base and --head');
      }
      writeSortedJson({ effect: classifyRangeEffect(args.base, args.head) });
      break;
    }
    case 'validate-result': {
      if (
        !args.head ||
        !args.engine ||
        args.round === undefined ||
        !args.base ||
        !args.before ||
        !args.resultFile
      ) {
        failUsage('validate-result missing required arguments');
      }
      const out = validateResult({
        head: args.head,
        engine: args.engine,
        round: args.round,
        base: args.base,
        before: args.before,
        resultFile: args.resultFile,
        resultHead: args.resultHead,
      });
      writeSortedJson(out);
      break;
    }
    case 'recover-result':
    case 'write-result': {
      if (
        !args.head ||
        !args.engine ||
        args.round === undefined ||
        !args.base ||
        !args.before ||
        !args.resultFile ||
        !args.repo ||
        args.pr === undefined
      ) {
        failUsage('write-result missing required arguments');
      }
      const params = {
        head: args.head,
        engine: args.engine,
        round: args.round,
        base: args.base,
        before: args.before,
        resultFile: args.resultFile,
        repo: args.repo,
        pr: args.pr,
        allowedHeadsFile: args.allowedHeadsFile,
        actor: args.actor,
        historicalCommentIdsFile: args.historicalCommentIdsFile,
        classification: args.classification,
        completedLenses: args.completedLenses,
        declinedLenses: args.declinedLenses,
        model: args.model,
      };
      if (
        args.command === 'recover-result' &&
        (!args.expectedRecoverySha256 || args.classification !== undefined)
      ) {
        failUsage(
          'recover-result requires --expected-recovery-sha256 and reads classification from the saved candidate',
        );
      }
      const out =
        args.command === 'recover-result'
          ? recoverResult({
              ...params,
              expectedRecoverySha256: args.expectedRecoverySha256!,
            })
          : writeResult(params);
      writeSortedJson(out);
      break;
    }
    case 'check-blocked-round': {
      if (
        !args.repo ||
        args.pr === undefined ||
        !args.head ||
        !args.engine ||
        args.round === undefined ||
        !args.base ||
        !args.before
      ) {
        failUsage(
          'check-blocked-round requires --repo, --pr, --head, --engine, --round, --base, and --before',
        );
      }
      writeSortedJson(
        checkBlockedRound({
          repo: args.repo,
          pr: args.pr,
          head: args.head,
          engine: args.engine,
          round: args.round,
          base: args.base,
          before: args.before,
          allowedHeadsFile: args.allowedHeadsFile,
          historicalCommentIdsFile: args.historicalCommentIdsFile,
        }),
      );
      break;
    }
    case 'write-blocked-result': {
      if (
        !args.head ||
        !args.engine ||
        args.round === undefined ||
        !args.base ||
        !args.before ||
        !args.resultFile ||
        !args.blockerFile
      ) {
        failUsage('write-blocked-result missing required arguments');
      }
      const out = writeBlockedResult({
        head: args.head,
        engine: args.engine,
        round: args.round,
        base: args.base,
        before: args.before,
        resultFile: args.resultFile,
        blockerFile: args.blockerFile,
      });
      writeSortedJson(out);
      break;
    }
    case 'finalize': {
      if (!args.repo || args.pr === undefined || !args.resultFile) {
        failUsage(
          'finalize requires --repo, --pr, and --result-file; reuse the original pre-pass historical-comment-ids file when present',
        );
      }
      if (
        args.head ||
        args.base ||
        args.before ||
        args.engine ||
        args.round !== undefined ||
        args.expectedResultSha256
      ) {
        failUsage(
          'finalize reads identity and digest from the saved result; use attest for explicit identity checks',
        );
      }
      const out = finalize({
        repo: args.repo,
        pr: args.pr,
        resultFile: args.resultFile,
        threadsFile: args.threadsFile,
        allowedHeadsFile: args.allowedHeadsFile,
        actor: args.actor,
        historicalCommentIdsFile: args.historicalCommentIdsFile,
        expectedThreadsSha256: args.expectedThreadsSha256,
        contentFile: args.contentFile,
      });
      process.stdout.write(JSON.stringify(out) + '\n');
      break;
    }
    case 'attest': {
      if (
        !args.repo ||
        args.pr === undefined ||
        !args.head ||
        !args.engine ||
        args.round === undefined ||
        !args.base ||
        !args.before ||
        !args.resultFile ||
        !args.expectedResultSha256
      ) {
        failUsage(
          'attest requires --repo, --pr, --head, --engine, --round, --base, --before, --result-file, and --expected-result-sha256',
        );
      }
      const out = attest({
        repo: args.repo,
        pr: args.pr,
        head: args.head,
        engine: args.engine,
        round: args.round,
        base: args.base,
        before: args.before,
        resultFile: args.resultFile,
        threadsFile: args.threadsFile,
        allowedHeadsFile: args.allowedHeadsFile,
        actor: args.actor,
        historicalCommentIdsFile: args.historicalCommentIdsFile,
        expectedResultSha256: args.expectedResultSha256,
        expectedThreadsSha256: args.expectedThreadsSha256,
        contentFile: args.contentFile,
      });
      process.stdout.write(JSON.stringify(out) + '\n');
      break;
    }
    case 'resolve': {
      if (!args.repo || args.pr === undefined || !args.head || !args.threadId) {
        failUsage('resolve requires --repo, --pr, --head, and --thread-id');
      }
      const out = resolve({
        repo: args.repo,
        pr: args.pr,
        head: args.head,
        threadId: args.threadId,
      });
      process.stdout.write(JSON.stringify(out) + '\n');
      break;
    }
    case 'reconcile': {
      if (
        !args.repo ||
        args.pr === undefined ||
        !args.head ||
        !args.fingerprint
      ) {
        failUsage('reconcile requires --repo, --pr, --head, and --fingerprint');
      }
      const out = reconcile({
        repo: args.repo,
        pr: args.pr,
        head: args.head,
        fingerprint: args.fingerprint,
      });
      writeSortedJson(out);
      break;
    }
    case 'verify-ledger': {
      if (!args.repo || args.pr === undefined || !args.head) {
        failUsage('verify-ledger requires --repo, --pr, and --head');
      }
      const out = verifyLedger({
        repo: args.repo,
        pr: args.pr,
        head: args.head,
        threadsFile: args.threadsFile,
        actor: args.actor,
        historicalCommentIdsFile: args.historicalCommentIdsFile,
        engine: args.engine,
        round: args.round,
        base: args.base,
        before: args.before,
        resultHead: args.resultHead,
        resultFile: args.resultFile,
        allowedHeadsFile: args.allowedHeadsFile,
        expectedThreadsSha256: args.expectedThreadsSha256,
      });
      writeSortedJson(out);
      break;
    }
    case 'post-roster': {
      if (
        !args.repo ||
        args.pr === undefined ||
        !args.head ||
        !args.author ||
        args.reviewers === undefined ||
        !args.contentFile
      ) {
        failUsage(
          'post-roster requires --repo, --pr, --head, --author, --reviewers, and --content-file',
        );
      }
      const excludeAuthor = args.excludeAuthor;
      const out = postRoster({
        repo: args.repo,
        pr: args.pr,
        head: args.head,
        actor: args.actor,
        author: args.author,
        reviewers: parseReviewers(args.reviewers, args.author, {
          excludeAuthor,
        }),
        excludeAuthor,
        content: readContent(args.contentFile),
      });
      writeSortedJson(out);
      break;
    }
    case 'read-roster': {
      if (!args.repo || args.pr === undefined) {
        failUsage('read-roster requires --repo and --pr');
      }
      const out = readRoster({
        repo: args.repo,
        pr: args.pr,
        actor: args.actor,
      });
      writeSortedJson(out);
      break;
    }
    case 'coverage':
    case 'verify-coverage': {
      if (!args.repo || args.pr === undefined || !args.head) {
        failUsage(`${args.command} requires --repo, --pr, and --head`);
      }
      const run = args.command === 'coverage' ? coverage : verifyCoverage;
      const out = run({
        repo: args.repo,
        pr: args.pr,
        head: args.head,
        actor: args.actor,
      });
      writeSortedJson(out);
      break;
    }
    case 'evaluate-lenses': {
      if (!args.jsonFile) {
        failUsage('evaluate-lenses requires --json-file');
      }
      const input = readJsonFile(
        args.jsonFile,
        'lens evaluation input',
      ) as LensCoverageInput;
      const out = evaluateLensCoverage(input);
      writeSortedJson(out);
      break;
    }
    case 'classify-changeset': {
      const report = resolveChangesetReport(args);
      writeSortedJson({
        ...report.changeset,
        skip: report.skip,
        smallChange: report.smallChange,
        smallChangeLines: report.smallChangeLines,
        smallChangeLimit: SMALL_CHANGE_LINE_LIMIT,
        dependencyUpdate: report.dependencyUpdate,
        dependencyPaths: report.dependencyPaths,
        dependencyReviewForced: report.dependencyReviewForced,
        derivedChecks: report.derivedChecks,
        derivedPaths: report.derivedPaths,
        reviewSignificantFiles: report.reviewSignificantFiles,
        classifications: report.classifications,
      });
      break;
    }
    case 'enrich-telemetry-duration': {
      if (args.dryRun)
        failUsage('enrich-telemetry-duration does not support --dry-run');
      const durationSeconds = parseDurationSeconds(args.durationSeconds);
      if (
        !args.repo ||
        args.pr === undefined ||
        !args.idempotencyKey ||
        !args.engineRaw ||
        args.round === undefined ||
        !args.base ||
        !args.head ||
        durationSeconds === null
      ) {
        failUsage(
          'enrich-telemetry-duration requires --repo, --pr, --idempotency-key, --engine, --round, --base, --head, and --duration-seconds',
        );
      }
      writeSortedJson(
        enrichTelemetryDuration({
          repo: args.repo,
          pr: args.pr,
          actor: args.actor,
          idempotencyKey: args.idempotencyKey,
          engine: args.engineRaw,
          round: args.round,
          base: args.base,
          head: args.head,
          durationSeconds,
        }),
      );
      break;
    }
    case 'replay-telemetry': {
      if (!args.repo || !args.file)
        failUsage('replay-telemetry requires --repo and --file');
      const record = validateTelemetryRecord(
        readJsonFile(args.file, 'metrics recovery record'),
      );
      if (record.repo !== args.repo)
        fail('recovery record belongs to another repository');
      if (args.dryRun) {
        process.stdout.write(buildTelemetryBody(record) + '\n');
        break;
      }
      writeSortedJson(
        emitTelemetry({
          record,
          sink: configuredTelemetrySink({
            repo: args.repo,
            pr: record.pr,
            actor: args.actor,
          }),
        }),
      );
      break;
    }
    case 'metrics-setup':
    case 'metrics-rotate': {
      if (!args.repo || args.dryRun)
        failUsage(
          'metrics setup/rotation requires --repo and does not support --dry-run',
        );
      process.stderr.write(
        'Review metrics store subscribers receive notifications for every record. No repository configuration is changed.\n',
      );
      writeSortedJson(
        setupMetricsStore(args.repo, args.command === 'metrics-rotate'),
      );
      break;
    }
    case 'telemetry-recorded': {
      if (!args.repo || args.pr === undefined || !args.idempotencyKey)
        failUsage(
          'telemetry-recorded requires --repo, --pr, and --idempotency-key',
        );
      writeSortedJson({
        recorded: telemetryRecorded({
          repo: args.repo,
          pr: args.pr,
          actor: args.actor,
          idempotencyKey: args.idempotencyKey,
        }),
      });
      break;
    }
    case 'emit-telemetry': {
      // Emission never fails the pass that produced the record. A telemetry
      // defect must not block a review that found real defects, so every error
      // on this path is reported on stdout and the command still exits 0.
      let outcome: EmitTelemetryResult;
      try {
        if (!args.repo || args.pr === undefined || !args.engineRaw) {
          fail('emit-telemetry requires --repo, --pr, and --engine');
        }
        if (
          !args.passType ||
          !args.trigger ||
          !args.stance ||
          !args.status ||
          !args.tokenSource ||
          args.round === undefined ||
          !args.base ||
          !args.head
        ) {
          fail(
            'emit-telemetry requires --pass-type, --trigger, --stance, --status, --token-source, --round, --base, and --head',
          );
        }
        if (!args.findingsFile) {
          fail(
            'emit-telemetry requires --findings-file; omitted measurements are not zero findings',
          );
        }
        const changeset = args.changesetFile
          ? (readJsonFile(args.changesetFile, 'changeset file') as {
              changeset?: unknown;
            })
          : resolveChangesetReport(args).changeset;
        const record = buildTelemetryRecord({
          emittedAt: args.emittedAt ?? nowUtcSecond(),
          repo: args.repo,
          pr: args.pr,
          idempotencyKey: args.idempotencyKey,
          runId: args.telemetryRunId,
          engine: args.engineRaw,
          engineVersion: args.engineVersion ?? null,
          passType: args.passType,
          reviewTier: args.reviewTier ?? null,
          trigger: args.trigger,
          round: args.round,
          stance: args.stance,
          status: args.status,
          baseSha: args.base,
          headSha: args.head,
          promptStackSha256: args.promptStackSha256 ?? null,
          promptStackVersion: args.promptStackVersion ?? null,
          repoInstructionsSha256: args.repoInstructionsSha256 ?? null,
          tokenSource: args.tokenSource,
          tokens: args.tokensFile
            ? (readJsonArray(
                args.tokensFile,
                'tokens file',
              ) as TelemetryTokenBucketInput[])
            : [],
          lanes: args.lanesFile
            ? (readJsonArray(
                args.lanesFile,
                'lanes file',
              ) as TelemetryLaneInput[])
            : undefined,
          completedLenses: args.completedLenses
            ? (args.completedLenses as SupportedLens[])
            : undefined,
          declinedLenses: args.declinedLensesFile
            ? (readJsonArray(
                args.declinedLensesFile,
                'declined lenses file',
              ) as TelemetryDeclinedLens[])
            : undefined,
          modelId: args.modelId,
          truncated: args.truncated === true,
          durationSeconds: parseDurationSeconds(args.durationSeconds),
          changeset: normalizeChangesetInput(changeset),
          findings: validateFindings(
            readJsonFile(args.findingsFile, 'findings file'),
          ),
        });

        if (args.dryRun) {
          process.stdout.write(buildTelemetryBody(record) + '\n');
          return 0;
        }

        outcome = emitTelemetry({
          record,
          sink: configuredTelemetrySink({
            repo: args.repo,
            pr: args.pr,
            actor: args.actor,
          }),
        });
      } catch (error) {
        outcome = telemetryFailure(error);
      }
      writeSortedJson(outcome);
      break;
    }
    case 'report':
    case 'export': {
      if (!args.repo) {
        failUsage('export requires --repo');
      }
      const byNumber = args.pr !== undefined || args.prs !== undefined;
      const byDate = args.since !== undefined || args.until !== undefined;
      if (
        byNumber === byDate ||
        (args.pr !== undefined && args.prs !== undefined)
      ) {
        failUsage(
          'export requires exactly one selection: --pr, --prs, or --since and/or --until',
        );
      }
      const since =
        args.since === undefined
          ? undefined
          : parseExportBound(args.since, '--since');
      const until =
        args.until === undefined
          ? undefined
          : parseExportBound(args.until, '--until');
      if (since !== undefined && until !== undefined && since > until) {
        failUsage('export --since must not be later than --until');
      }
      const selection = byNumber
        ? {
            numbers:
              args.pr !== undefined
                ? [args.pr]
                : parsePullRequestNumbers(args.prs!),
          }
        : { since, until };
      const reportLines: ExportLine[] = [];
      const trailer = exportTelemetry({
        repo: args.repo,
        sources: [
          prCommentSource({ repo: args.repo, selection }),
          storeIssueSource(args.repo),
        ],
        select: (record) =>
          byNumber
            ? selection.numbers!.includes(record.pr)
            : (since === undefined || record.emittedAt >= since) &&
              (until === undefined || record.emittedAt <= until),
        allowedLogins:
          args.allowedLogins === undefined
            ? undefined
            : parseAllowedLogins(args.allowedLogins),
        write: (line) => {
          if (args.command === 'export') process.stdout.write(`${line}\n`);
          else {
            const parsed = JSON.parse(line) as ExportLine;
            if (parsed.record) reportLines.push(parsed);
          }
        },
        warn: (message) =>
          process.stderr.write(`review-ledger export: ${message}\n`),
      });
      if (args.command === 'report')
        process.stdout.write(metricsReport(reportLines, trailer));
      if (!trailer.complete) {
        process.stderr.write(
          'review-ledger export: incomplete; see the trailer for the sources that fell short\n',
        );
        return 1;
      }
      break;
    }
    case 'read-result': {
      const targetFile = args.file ?? args.resultFile;
      if (!targetFile) {
        failUsage('read-result requires --file or --result-file');
      }
      const out = readResult(targetFile);
      process.stdout.write(JSON.stringify(out, null, 2) + '\n');
      break;
    }
    case 'format-findings': {
      const jsonPath = args.jsonFile ?? args.file;
      if (!jsonPath) {
        failUsage('format-findings requires --json-file or --file');
      }
      assertRegularFile(
        jsonPath,
        'findings file must be a regular non-symlink file',
      );
      const parsed = parseJsonOrFail(
        readFileSync(jsonPath, 'utf8'),
        'findings file must contain valid UTF-8 JSON',
      );
      if (
        !Array.isArray(parsed) ||
        parsed.some(
          (row) =>
            typeof row !== 'object' || row === null || Array.isArray(row),
        )
      ) {
        fail('findings file must contain a JSON array of finding objects');
      }
      const formatted = formatFindings(parsed as ReviewFinding[]);
      process.stdout.write(formatted + '\n');
      break;
    }
    case 'silent-pin':
    case 'silent-status':
    case 'summary':
    case 'post-summary': {
      if (!args.repo || args.pr === undefined)
        failUsage(`${args.command} requires --repo and --pr`);
      writeSortedJson(silentCommand(args.command, args.repo, args.pr, args));
      break;
    }
    case 'export-threads': {
      if (!args.repo || args.pr === undefined || !args.threadsFile)
        failUsage('export-threads requires --repo, --pr, and --threads-file');
      const bytes = Buffer.from(
        JSON.stringify(fetchReviewThreadPages(args.repo, args.pr)) + '\n',
        'utf8',
      );
      const sha256 = sha256Bytes(bytes);
      // `wx` refuses an existing path, symlinks included, so the snapshot is
      // always a fresh owner-only file this command wrote. Reading it back
      // through the attest loader proves it is a snapshot attest accepts.
      writeFileSync(args.threadsFile, bytes, { flag: 'wx', mode: 0o600 });
      const threads = loadReviewThreads(args.threadsFile, sha256);
      writeSortedJson({
        path: args.threadsFile,
        sha256,
        threads: threads.length,
      });
      break;
    }
    case 'invariants':
      return runInvariants(args);
    case 'read-ledger': {
      if (!args.repo || args.pr === undefined)
        failUsage('read-ledger requires --repo and --pr');
      writeSortedJson({
        mode:
          !onGitLab() && silentRunner().storeFor(args.repo, args.pr)
            ? 'silent'
            : 'loud',
        review_comments: getReviewComments(args.repo, args.pr),
        issue_comments: getAllIssueComments(args.repo, args.pr),
        threads: fetchReviewThreads(args.repo, args.pr),
      });
      break;
    }
    default:
      failUsage(`unknown command: ${args.command}`);
  }

  return 0;
}

/**
 * `invariants check|approve|validate`. Exit 0 passes (or there is no
 * contract), 3 means the gate blocks; any other failure throws.
 */
async function runInvariants(args: CliArgs): Promise<number> {
  const sub = args.subcommand;
  if (sub === 'check') {
    if (!args.repo || !args.base || !args.head)
      failUsage('invariants check requires --repo, --base, and --head');
    const report = await checkInvariants({
      repo: args.repo,
      target: args.base,
      head: args.head,
      pr: args.pr,
      ship: args.ship === true,
      rerun: args.rerun === true,
    });
    if (report === null) return 0;
    writeSortedJson(report);
    return report.outcome === 'pass' ? 0 : 3;
  }
  if (sub === 'approve') {
    if (!args.repo || !args.base || !args.head || !args.rule)
      failUsage(
        'invariants approve requires --repo, --base, --head, and --rule',
      );
    const out = await approveOverride({
      repo: args.repo,
      target: args.base,
      head: args.head,
      rule: args.rule,
    });
    return out.approved ? 0 : 3;
  }
  if (sub === 'validate') {
    if (!args.file) failUsage('invariants validate requires --file');
    assertRegularFile(args.file, 'contract must be a regular non-symlink file');
    const out = validateContractFile(args.file);
    writeSortedJson(out);
    return out.valid ? 0 : 3;
  }
  failUsage('invariants requires a subcommand: check, approve, or validate');
}

function silentRunner(): SilentRunner {
  const runner = getGitHubRunner();
  if (!(runner instanceof SilentRunner)) fail('silent runner is not installed');
  return runner;
}

function silentCommand(
  command: string,
  repo: string,
  pr: number,
  args: CliArgs,
): unknown {
  if (onGitLab()) {
    if (command === 'silent-status') return { silent: false };
    fail(
      'silent mode is not available on GitLab yet; stop and report this refusal rather than reviewing loud',
    );
  }
  const runner = silentRunner();
  if (command === 'silent-pin') return runner.pin(repo, pr, 'run-arg');
  const store = runner.storeFor(repo, pr);
  if (command === 'silent-status') {
    return store === null
      ? { silent: false }
      : { silent: true, pin: store.pin(), scratchpad: store.scratchpadPath };
  }
  if (store === null) fail(`${repo}#${pr} is not in silent mode`);
  if (command === 'summary') return renderSummary(store, store.read());
  if (!args.confirmed)
    fail(
      'post-summary requires --confirmed, given only after the user approved the summary',
    );
  if (
    !args.expectedSummarySha256 ||
    !SHA_64_RE.test(args.expectedSummarySha256)
  )
    fail('post-summary requires --expected-summary-sha256 from `summary`');
  return postSummary(
    new DefaultGitHubRunner(),
    store,
    args.expectedSummarySha256,
  );
}

/** Read `--repo`/`--pr` without validating the rest of the command. */
function scopeFromArgv(
  argv: readonly string[],
): { repo: string; pr: number } | undefined {
  if (!argv.includes('--repo') || !argv.includes('--pr')) return undefined;
  const repo = argv[argv.indexOf('--repo') + 1];
  const pr = Number(argv[argv.indexOf('--pr') + 1]);
  if (repo === undefined || !Number.isSafeInteger(pr) || pr < 1)
    return undefined;
  return { repo, pr };
}

/**
 * `local-gh --repo R --pr P -- <gh args>`: run one gh call through the silent
 * runner, for callers outside this package (the run controller). A JSON body,
 * when the args carry `--input -`, is read from stdin.
 *
 * It is internal plumbing, not a posting route. On a PR whose ledger is hosted
 * it only reads: a write there would skip every check the helper's own writers
 * make, and a hand-built ledger marker posted that way poisons the run. Writes
 * pass only for a silent PR, whose store keeps them local.
 */
function localGh(argv: string[]): number {
  const split = argv.indexOf('--');
  if (split < 0) fail('local-gh requires -- before the gh arguments');
  let ghArgs = argv.slice(split + 1);
  let payload: unknown;
  const input = ghArgs.indexOf('--input');
  if (input >= 0 && ghArgs[input + 1] === '-') {
    payload = parseJsonOrFail(
      readFileSync(0, 'utf8'),
      'local-gh stdin must be JSON',
    );
    ghArgs = [...ghArgs.slice(0, input), ...ghArgs.slice(input + 2)];
  }
  const runner = getGitHubRunner();
  const scope = scopeFromArgv(argv.slice(0, split));
  const silent =
    scope !== undefined &&
    runner instanceof SilentRunner &&
    runner.storeFor(scope.repo, scope.pr) !== null;
  if (!silent && !isReadOnlyGhCall(ghArgs, payload))
    fail(
      'local-gh only reads on a PR whose ledger is hosted; record findings, replies, results and markers with the command the skill step names (post-finding, dispose, write-result, attest), never through local-gh',
    );
  process.stdout.write(runner.runGh(ghArgs, payload));
  return 0;
}

/** Locate the command token without validating command-specific arguments. */
function commandFromArgv(argv: readonly string[]): string | undefined {
  const booleanFlags = new Set([
    '--protocol-version',
    '--version',
    '--file-level',
    '--truncated',
    '--dry-run',
    '--force-review',
    '--confirmed',
    '--ship',
    '--rerun',
    '--help',
    '-h',
  ]);
  for (let i = 0; i < argv.length; ) {
    const arg = argv[i]!;
    if (!arg.startsWith('-')) {
      return arg;
    }
    i += booleanFlags.has(arg) ? 1 : 2;
  }
  return undefined;
}

/** Parse argv, dispatch the requested subcommand, and return an exit code. */
export function runCli(
  argv: string[] = process.argv.slice(2),
): number | Promise<number> {
  const help = helpRequest(argv);
  if (help !== undefined) {
    process.stdout.write(help);
    return 0;
  }
  const withUsage = (error: unknown): never => {
    if (error instanceof UsageError) {
      throw new UsageError(
        `${error.message}\n${usageHint(commandFromArgv(argv))}`,
      );
    }
    throw error;
  };
  try {
    const result = dispatchCli(argv);
    return typeof result === 'number' ? result : result.catch(withUsage);
  } catch (error) {
    return withUsage(error);
  }
}

/**
 * The help text `argv` asks for: `--help` or `-h` anywhere before `--`, or
 * `help [subcommand]`. Undefined when it asks for none.
 */
function helpRequest(argv: readonly string[]): string | undefined {
  const own = argv.includes('--') ? argv.slice(0, argv.indexOf('--')) : argv;
  const first = commandFromArgv(own);
  const asked =
    own.includes('--help') || own.includes('-h') || first === 'help';
  if (!asked) return undefined;
  const command =
    first === 'help'
      ? commandFromArgv(own.slice(own.indexOf('help') + 1))
      : first;
  if (command === undefined) return overviewHelp();
  if (commandSynopsis(command) === undefined)
    return `unknown subcommand: ${command}\n${overviewHelp()}`;
  return commandHelp(command);
}

function dispatchCli(argv: string[]): number | Promise<number> {
  resetGitHubRunner();
  const silent = new SilentRunner(
    getGitHubRunner() as DefaultGitHubRunner,
    scopeFromArgv(
      argv.slice(0, argv.includes('--') ? argv.indexOf('--') : argv.length),
    ),
  );
  setGitHubRunner(silent);
  // GitLab operations do not pass through the silent runner, so a silent
  // review there would write to the merge request.
  if (onGitLab() && silent.silentRequested()) {
    fail(
      'silent mode is not available on GitLab yet; stop and report this refusal. A loud review needs the silent setting (review profile, environment or pin) cleared first',
    );
  }
  if (argv[0] === 'local-gh') return localGh(argv);
  if (
    ![
      'emit-telemetry',
      'enrich-telemetry-duration',
      'replay-telemetry',
    ].includes(commandFromArgv(argv) ?? '')
  ) {
    return runCliCommand(argv);
  }
  try {
    return runCliCommand(argv);
  } catch (error) {
    writeSortedJson(telemetryFailure(error));
    return 0;
  }
}
