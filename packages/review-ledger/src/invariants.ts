/**
 * The invariant gate: `review-ledger invariants check|approve|validate`.
 *
 * The merge base's `.review/invariants.json` authorizes which commands run
 * and which classifier questions are sent to the configured checker; the
 * head's contract is validated and its changes are reported as pending until
 * they merge. One receipt check serves every workflow entry: a valid local
 * receipt is reused, otherwise the rules run again.
 */

import {
  existsSync,
  lstatSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  renameSync,
  rmSync,
  writeFileSync,
} from 'node:fs';
import { availableParallelism, homedir, tmpdir } from 'node:os';
import { isAbsolute, join } from 'node:path';
import { createInterface } from 'node:readline';
import { PACKAGE_VERSION, SHA_RE } from './constants.js';
import { fail, LedgerError } from './errors.js';
import { isRepoPath, onGitLab } from './forges/config.js';
import {
  currentActor,
  getAllIssueComments,
  getGitHubRunner,
  postIssueComment,
  runGit,
} from './github.js';
import { sha256Text } from './hash.js';
import {
  CONTRACT_PATH,
  OVERRIDE_TRAILER,
  canonicalJson,
  compareContracts,
  overrideRequests,
  parseContract,
  pathMatches,
  ruleHash,
} from './invariants-contract.js';
import type {
  ClassifierRule,
  CommandRule,
  ContractChange,
  ContractError,
  InvariantContract,
  InvariantRule,
} from './invariants-contract.js';
import {
  CHECKER_CONCURRENCY,
  CHECKER_TIMEOUT_MS,
  createLimiter,
  evaluateClassifierRule,
  readCheckerSettings,
} from './invariants-classifier.js';
import type {
  CheckerSettings,
  CheckerState,
  FileEvaluation,
} from './invariants-classifier.js';
import {
  OUTPUT_TAIL_LINES,
  baseResolvedArgv,
  createWorkspace,
  gitBlobBytes,
  ruleEnvironment,
  runRuleCommand,
} from './invariants-exec.js';
import type { CommandOutcome } from './invariants-exec.js';
import { reviewRoot } from './local-store.js';
import { SilentRunner } from './silent-runner.js';

export const REPORT_MARKER = 'review-invariants:v1';
export const RECEIPT_VERSION = 3;
export const APPROVALS_ENV_ROOT = 'XDG_CONFIG_HOME';
const MAX_LISTED_FILES = 20;
const MAX_VERDICT_ROWS = 50;

/** One changed file, as `git diff --raw -M` reports it. */
export interface FileChange {
  status: string;
  old_mode: string;
  new_mode: string;
  old_path: string | null;
  new_path: string | null;
  old_blob: string | null;
  new_blob: string | null;
}

export type RawStatus = 'pass' | 'violation' | 'incomplete' | 'not-applicable';
export type RuleStatus = RawStatus | 'waived' | 'waiver-pending';

/** A classifier rule's per-file, per-variant verdicts. Never model prose. */
export interface ClassifierRun {
  checker: CheckerSettings | null;
  files: FileEvaluation[];
}

export interface RuleRun {
  id: string;
  kind: InvariantRule['kind'];
  rule_sha256: string;
  status: RawStatus;
  exit_code: number | null;
  detail: string | null;
  matched_files: string[];
  matched_content_sha256: string | null;
  duration_ms: number;
  output_tail: string[];
  classifier: ClassifierRun | null;
}

/** Local evidence bound to the exact comparison it describes. */
export interface Receipt {
  version: number;
  key: string;
  repo: string;
  merge_base: string;
  head: string;
  head_tree: string;
  effective_contract_sha256: string;
  runner_version: string;
  checker: CheckerSettings | null;
  base_contract_blob: string | null;
  created_at: string;
  rules: RuleRun[];
}

export interface RuleReport {
  id: string;
  kind: InvariantRule['kind'];
  status: RuleStatus;
  exit_code: number | null;
  detail: string | null;
  matched_files: string[];
  classifier: ClassifierRun | null;
  override: { reason: string; commit: string; approved: boolean } | null;
}

export interface InvariantReport {
  outcome: 'pass' | 'block';
  repo: string;
  target: string;
  merge_base: string;
  head: string;
  head_tree: string;
  runner_version: string;
  effective_contract_sha256: string | null;
  receipt: string | null;
  reused: boolean;
  contract: {
    base: 'absent' | 'valid' | 'invalid';
    head: 'absent' | 'valid' | 'invalid';
    errors: Array<ContractError & { revision: 'base' | 'head' }>;
    changes: ContractChange[];
    target_changed: boolean;
  };
  blockers: string[];
  rules: RuleReport[];
}

interface ContractAt {
  state: 'absent' | 'valid' | 'invalid';
  blob: string | null;
  contract: InvariantContract | null;
  sha256: string | null;
  errors: ContractError[];
}

function gitDir(): string {
  return runGit(['rev-parse', '--absolute-git-dir']).trim();
}

function readContractAt(commit: string, dir: string): ContractAt {
  // --full-tree: the pathspec is repo-relative even when run from a subdirectory.
  const listing = runGit([
    'ls-tree',
    '-z',
    '--full-tree',
    commit,
    '--',
    CONTRACT_PATH,
  ]);
  const entry = listing.split('\0').find((line) => line.length > 0);
  if (entry === undefined)
    return {
      state: 'absent',
      blob: null,
      contract: null,
      sha256: null,
      errors: [],
    };
  const [mode, type, oid] = entry.slice(0, entry.indexOf('\t')).split(' ');
  if (type !== 'blob' || (mode !== '100644' && mode !== '100755'))
    return {
      state: 'invalid',
      blob: oid ?? null,
      contract: null,
      sha256: null,
      errors: [
        { path: '$', message: `${CONTRACT_PATH} must be a regular file` },
      ],
    };
  const parsed = parseContract(gitBlobBytes(oid!, dir));
  return parsed.ok
    ? {
        state: 'valid',
        blob: oid!,
        contract: parsed.contract,
        sha256: parsed.sha256,
        errors: [],
      }
    : {
        state: 'invalid',
        blob: oid!,
        contract: null,
        sha256: null,
        errors: parsed.errors,
      };
}

function resolveCommit(rev: string, label: string): string {
  if (!SHA_RE.test(rev))
    fail(`--${label} must be a full 40-character lowercase commit SHA`);
  const resolved = runGit([
    'rev-parse',
    '--verify',
    '--end-of-options',
    `${rev}^{commit}`,
  ]).trim();
  if (resolved !== rev)
    fail(`--${label} does not name a commit in this repository`);
  return resolved;
}

export function parseRawDiff(raw: string): FileChange[] {
  const parts = raw.split('\0');
  const changes: FileChange[] = [];
  for (let i = 0; i < parts.length; ) {
    const meta = parts[i]!;
    if (meta === '') {
      i += 1;
      continue;
    }
    const match =
      /^:(\d{6}) (\d{6}) ([0-9a-f]{40}) ([0-9a-f]{40}) ([A-Z])\d*$/.exec(meta);
    if (!match) fail(`unexpected git diff output: ${meta}`);
    const status = match[5]!;
    const modes = { old_mode: match[1]!, new_mode: match[2]! };
    const zero = /^0{40}$/;
    const oldBlob = zero.test(match[3]!) ? null : match[3]!;
    const newBlob = zero.test(match[4]!) ? null : match[4]!;
    if (status === 'R' || status === 'C') {
      changes.push({
        ...modes,
        status,
        old_path: parts[i + 1]!,
        new_path: parts[i + 2]!,
        old_blob: oldBlob,
        new_blob: newBlob,
      });
      i += 3;
    } else {
      const path = parts[i + 1]!;
      changes.push({
        ...modes,
        status,
        old_path: status === 'A' ? null : path,
        new_path: status === 'D' ? null : path,
        old_blob: oldBlob,
        new_blob: newBlob,
      });
      i += 2;
    }
  }
  return changes;
}

function changedFiles(mergeBase: string, head: string): FileChange[] {
  return parseRawDiff(
    runGit([
      '-c',
      'core.quotePath=false',
      'diff',
      '--raw',
      '-z',
      '--no-relative',
      '--no-abbrev',
      '-M',
      '--no-ext-diff',
      '--no-textconv',
      mergeBase,
      head,
      '--',
    ]),
  );
}

/** A rename matches on either path; a deletion matches on its base path. */
export function matchingChanges(
  changes: readonly FileChange[],
  patterns: readonly string[],
): FileChange[] {
  return changes.filter(
    (change) =>
      (change.old_path !== null && pathMatches(change.old_path, patterns)) ||
      (change.new_path !== null && pathMatches(change.new_path, patterns)),
  );
}

function matchedContentSha256(matched: readonly FileChange[]): string {
  return sha256Text(
    canonicalJson(
      matched.map((c) => [
        c.status,
        c.old_mode,
        c.new_mode,
        c.old_path,
        c.new_path,
        c.old_blob,
        c.new_blob,
      ]),
    ),
  );
}

function trailerEntries(
  mergeBase: string,
  head: string,
): Array<{ commit: string; value: string }> {
  const raw = runGit([
    'log',
    '-z',
    `--format=%H%x1f%(trailers:key=${OVERRIDE_TRAILER},valueonly,unfold,separator=%x1e)`,
    `${mergeBase}..${head}`,
  ]);
  const entries: Array<{ commit: string; value: string }> = [];
  for (const record of raw.split('\0')) {
    const [commit, values] = record.replace(/^\n/, '').split('\x1f');
    if (!commit || !SHA_RE.test(commit) || !values) continue;
    for (const value of values.split('\x1e')) {
      if (value.trim()) entries.push({ commit, value: value.trim() });
    }
  }
  return entries;
}

// --- stores ------------------------------------------------------------------

function repoKey(repo: string): string {
  if (!isRepoPath(repo)) fail('--repo must be OWNER/REPO');
  return repo.toLowerCase().replaceAll('/', '__');
}

function receiptDir(repo: string): string {
  const root = reviewRoot(() => runGit(['rev-parse', '--git-common-dir']));
  return join(root, 'invariants', repoKey(repo));
}

/**
 * Where valid classifier verdicts are cached: a silent PR's own store, so
 * nothing about it lands in the shared one, otherwise the repository's.
 */
export function verdictDir(repo: string, pr: number | undefined): string {
  const runner = getGitHubRunner();
  const store =
    !onGitLab() && pr !== undefined && runner instanceof SilentRunner
      ? runner.storeFor(repo, pr)
      : null;
  return store !== null
    ? join(store.dir, 'invariant-verdicts')
    : join(receiptDir(repo), 'verdicts');
}

/** `$XDG_CONFIG_HOME/activeloom/invariant-approvals/<owner>__<repo>`. */
export function approvalsDir(repo: string): string {
  const configured = process.env[APPROVALS_ENV_ROOT];
  const base =
    configured && isAbsolute(configured)
      ? configured
      : join(homedir(), '.config');
  return join(base, 'activeloom', 'invariant-approvals', repoKey(repo));
}

function writePrivate(dir: string, name: string, value: unknown): string {
  mkdirSync(dir, { recursive: true, mode: 0o700 });
  const target = join(dir, name);
  const temp = `${target}.${process.pid}.tmp`;
  writeFileSync(temp, `${JSON.stringify(value, null, 2)}\n`, {
    mode: 0o600,
    flag: 'w',
  });
  renameSync(temp, target);
  return target;
}

function readPrivateJson(path: string): unknown {
  if (!existsSync(path)) return null;
  const stat = lstatSync(path);
  if (!stat.isFile()) fail(`${path} must be a regular file`);
  try {
    return JSON.parse(readFileSync(path, 'utf8'));
  } catch {
    return null;
  }
}

export interface ApprovalBinding {
  rule_id: string;
  rule_sha256: string;
  reason: string;
  matched_content_sha256: string;
}

function approvalName(binding: ApprovalBinding): string {
  return `${sha256Text(canonicalJson(binding))}.json`;
}

function isApproved(repo: string, binding: ApprovalBinding): boolean {
  const stored = readPrivateJson(
    join(approvalsDir(repo), approvalName(binding)),
  );
  if (stored === null || typeof stored !== 'object') return false;
  const record = stored as Record<string, unknown>;
  return (
    record['rule_id'] === binding.rule_id &&
    record['rule_sha256'] === binding.rule_sha256 &&
    record['reason'] === binding.reason &&
    record['matched_content_sha256'] === binding.matched_content_sha256
  );
}

// --- comparison --------------------------------------------------------------

interface Comparison {
  gitDir: string;
  repo: string;
  target: string;
  mergeBase: string;
  head: string;
  headTree: string;
  base: ContractAt;
  headContract: ContractAt;
  targetContract: ContractAt;
  changes: ContractChange[];
  effectiveSha256: string | null;
  checker: CheckerState | null;
  key: string | null;
}

function resolveComparison(
  repo: string,
  target: string,
  head: string,
): Comparison {
  if (!isRepoPath(repo)) fail('--repo must be OWNER/REPO');
  resolveCommit(target, 'base');
  resolveCommit(head, 'head');
  let mergeBase: string;
  try {
    mergeBase = runGit(['merge-base', target, head]).trim();
  } catch (error) {
    throw new LedgerError('--base and --head share no merge base', {
      cause: error,
    });
  }
  const headTree = runGit(['rev-parse', `${head}^{tree}`]).trim();
  const dir = gitDir();
  const base = readContractAt(mergeBase, dir);
  const headContract = readContractAt(head, dir);
  const targetContract =
    target === mergeBase ? base : readContractAt(target, dir);
  const changes =
    base.state === 'invalid' || headContract.state === 'invalid'
      ? []
      : compareContracts(base.contract, headContract.contract);
  const effectiveSha256 =
    base.state === 'invalid' || headContract.state === 'invalid'
      ? null
      : sha256Text(
          canonicalJson({ base: base.sha256, head: headContract.sha256 }),
        );
  // Only a contract with classifier rules depends on the checker, so only
  // then does a checker change make an existing receipt stale.
  const checker = (base.contract?.rules ?? []).some(
    (r) => r.kind === 'classifier',
  )
    ? readCheckerSettings()
    : null;
  const key =
    effectiveSha256 === null
      ? null
      : sha256Text(
          canonicalJson({
            repo: repo.toLowerCase(),
            merge_base: mergeBase,
            head,
            head_tree: headTree,
            effective_contract_sha256: effectiveSha256,
            runner_version: PACKAGE_VERSION,
            checker: checkerSettings(checker),
          }),
        );
  return {
    gitDir: dir,
    repo,
    target,
    mergeBase,
    head,
    headTree,
    base,
    headContract,
    targetContract,
    changes,
    effectiveSha256,
    checker,
    key,
  };
}

function checkerSettings(state: CheckerState | null): CheckerSettings | null {
  return state?.ok === true ? state.settings : null;
}

function validClassifierRun(
  run: RuleRun,
  rule: ClassifierRule,
  checker: CheckerSettings | null,
): boolean {
  const c = run.classifier;
  if (
    run.exit_code !== null ||
    run.output_tail.length !== 0 ||
    c === null ||
    typeof c !== 'object' ||
    !Array.isArray(c.files)
  )
    return false;
  if (run.status === 'incomplete')
    return typeof run.detail === 'string' && run.detail.length > 0;
  if (
    (run.status !== 'pass' && run.status !== 'violation') ||
    run.detail !== null ||
    checker === null ||
    canonicalJson(c.checker) !== canonicalJson(checker) ||
    c.files.length !== run.matched_files.length
  )
    return false;
  let violated = false;
  for (const [index, file] of c.files.entries()) {
    if (
      file?.path !== run.matched_files[index] ||
      file.detail !== null ||
      !Array.isArray(file.variants)
    )
      return false;
    const stripped = file.strip === 'stripped';
    if (
      !stripped &&
      (rule.strip_required ||
        (file.strip !== 'unsupported' && file.strip !== 'error'))
    )
      return false;
    if (file.variants.length !== (stripped ? 2 : 1)) return false;
    for (const [i, variant] of file.variants.entries()) {
      if (
        variant?.variant !== (i === 0 ? 'raw' : 'stripped') ||
        variant.detail !== null ||
        typeof variant.cached !== 'boolean'
      )
        return false;
      if (variant.result === 'yes') violated = true;
      else if (
        variant.result !== 'no' &&
        !(i === 1 && variant.result === 'unchanged')
      )
        return false;
    }
  }
  return violated === (run.status === 'violation');
}

function validRuleRun(
  run: RuleRun,
  rule: InvariantRule,
  checker: CheckerSettings | null,
): boolean {
  if (
    !run ||
    run.id !== rule.id ||
    run.kind !== rule.kind ||
    run.rule_sha256 !== ruleHash(rule) ||
    !Array.isArray(run.matched_files) ||
    !run.matched_files.every((p) => typeof p === 'string') ||
    !Array.isArray(run.output_tail) ||
    !run.output_tail.every((line) => typeof line === 'string') ||
    !Number.isSafeInteger(run.duration_ms) ||
    run.duration_ms < 0
  )
    return false;
  if (run.status === 'not-applicable')
    return (
      run.matched_files.length === 0 &&
      run.matched_content_sha256 === null &&
      run.exit_code === null &&
      run.detail === null &&
      run.classifier === null
    );
  if (
    !run.matched_files.length ||
    typeof run.matched_content_sha256 !== 'string' ||
    !/^[a-f0-9]{64}$/.test(run.matched_content_sha256)
  )
    return false;
  if (rule.kind === 'classifier') return validClassifierRun(run, rule, checker);
  if (run.classifier !== null) return false;
  if (run.status === 'incomplete')
    return (
      typeof run.detail === 'string' &&
      (run.exit_code === null ||
        (Number.isInteger(run.exit_code) &&
          run.exit_code !== 0 &&
          run.exit_code !== 1))
    );
  return (
    run.detail === null &&
    ((run.status === 'pass' && run.exit_code === 0) ||
      (run.status === 'violation' && run.exit_code === 1))
  );
}

function loadReceipt(
  cmp: Comparison,
  options: { allowIncomplete?: boolean } = {},
): Receipt | null {
  if (cmp.key === null) return null;
  const stored = readPrivateJson(join(receiptDir(cmp.repo), `${cmp.key}.json`));
  if (stored === null || typeof stored !== 'object') return null;
  const receipt = stored as Receipt;
  const rules = cmp.base.contract?.rules ?? [];
  const valid =
    receipt.version === RECEIPT_VERSION &&
    receipt.key === cmp.key &&
    receipt.repo === cmp.repo.toLowerCase() &&
    receipt.merge_base === cmp.mergeBase &&
    receipt.head === cmp.head &&
    receipt.head_tree === cmp.headTree &&
    receipt.effective_contract_sha256 === cmp.effectiveSha256 &&
    receipt.runner_version === PACKAGE_VERSION &&
    canonicalJson(receipt.checker ?? null) ===
      canonicalJson(checkerSettings(cmp.checker)) &&
    Array.isArray(receipt.rules) &&
    receipt.rules.length === rules.length &&
    rules.every((rule, index) =>
      validRuleRun(receipt.rules[index]!, rule, checkerSettings(cmp.checker)),
    ) &&
    // Only completed evidence is reused; an incomplete check runs again.
    (options.allowIncomplete === true ||
      receipt.rules.every((r) => r.status !== 'incomplete'));
  return valid ? receipt : null;
}

function describeOutcome(outcome: CommandOutcome): {
  status: RawStatus;
  exit: number | null;
  detail: string | null;
} {
  switch (outcome.kind) {
    case 'exit':
      if (outcome.code === 0) return { status: 'pass', exit: 0, detail: null };
      if (outcome.code === 1)
        return { status: 'violation', exit: 1, detail: null };
      return {
        status: 'incomplete',
        exit: outcome.code,
        detail: `exit ${outcome.code}: only 0 (pass) and 1 (violation) are results`,
      };
    case 'signal':
      return {
        status: 'incomplete',
        exit: null,
        detail: `killed by ${outcome.signal}`,
      };
    case 'timeout':
      return { status: 'incomplete', exit: null, detail: 'timed out' };
    case 'spawn-error':
      return {
        status: 'incomplete',
        exit: null,
        detail: `could not start: ${outcome.message}`,
      };
  }
}

async function pool<T>(
  items: readonly T[],
  limit: number,
  work: (item: T) => Promise<void>,
): Promise<void> {
  let next = 0;
  const lanes = Array.from(
    { length: Math.min(limit, items.length) },
    async () => {
      while (next < items.length) {
        const item = items[next]!;
        next += 1;
        await work(item);
      }
    },
  );
  const results = await Promise.allSettled(lanes);
  const rejected = results.find(
    (r): r is PromiseRejectedResult => r.status === 'rejected',
  );
  if (rejected) throw rejected.reason;
}

interface ClassifierRunOptions {
  cacheDir: string;
  timeoutMs: number;
}

async function runClassifierRules(
  cmp: Comparison,
  applicable: ReadonlyArray<{ rule: ClassifierRule; matched: FileChange[] }>,
  runs: Map<string, RuleRun>,
  options: ClassifierRunOptions,
): Promise<void> {
  if (applicable.length === 0) return;
  const workRoot = mkdtempSync(join(tmpdir(), 'review-invariants-classifier-'));
  const limit = createLimiter(CHECKER_CONCURRENCY);
  try {
    const settled = await Promise.allSettled(
      applicable.map(async ({ rule, matched }) => {
        const started = Date.now();
        const outcome = await evaluateClassifierRule(rule, matched, {
          gitDir: cmp.gitDir,
          checker: cmp.checker ?? readCheckerSettings(),
          cacheDir: options.cacheDir,
          workRoot,
          timeoutMs: options.timeoutMs,
          limit,
        });
        runs.set(rule.id, {
          id: rule.id,
          kind: 'classifier',
          rule_sha256: ruleHash(rule),
          status: outcome.status,
          exit_code: null,
          detail: outcome.detail,
          matched_files: matched.map((c) => c.new_path ?? c.old_path!),
          matched_content_sha256: matchedContentSha256(matched),
          duration_ms: Date.now() - started,
          output_tail: [],
          classifier: { checker: outcome.checker, files: outcome.files },
        });
      }),
    );
    const rejected = settled.find(
      (r): r is PromiseRejectedResult => r.status === 'rejected',
    );
    if (rejected) throw rejected.reason;
  } finally {
    rmSync(workRoot, { recursive: true, force: true });
  }
}

async function runRules(
  cmp: Comparison,
  classifierOptions: ClassifierRunOptions,
): Promise<Receipt> {
  const rules = cmp.base.contract?.rules ?? [];
  const changes = changedFiles(cmp.mergeBase, cmp.head);
  const runs = new Map<string, RuleRun>();
  const applicable: Array<{ rule: CommandRule; matched: FileChange[] }> = [];
  const classifiers: Array<{ rule: ClassifierRule; matched: FileChange[] }> =
    [];
  for (const rule of rules) {
    const matched = matchingChanges(changes, rule.paths);
    if (matched.length === 0)
      runs.set(rule.id, {
        id: rule.id,
        kind: rule.kind,
        rule_sha256: ruleHash(rule),
        status: 'not-applicable',
        exit_code: null,
        detail: null,
        matched_files: [],
        matched_content_sha256: null,
        duration_ms: 0,
        output_tail: [],
        classifier: null,
      });
    else if (rule.kind === 'classifier') classifiers.push({ rule, matched });
    else applicable.push({ rule, matched });
  }
  const runCommands = async (): Promise<void> => {
    if (applicable.length === 0) return;
    const workspace = await createWorkspace(
      cmp.mergeBase,
      cmp.head,
      cmp.gitDir,
    );
    try {
      await pool(
        applicable,
        Math.max(1, availableParallelism()),
        async ({ rule, matched }) => {
          const dir = join(workspace.scratch, rule.id);
          mkdirSync(dir, { mode: 0o700 });
          const files = matched
            .map((c) => c.new_path)
            .filter((p): p is string => p !== null);
          const filesPath = join(dir, 'files');
          writeFileSync(filesPath, files.map((f) => `${f}\0`).join(''), {
            mode: 0o600,
          });
          const manifestPath = join(dir, 'changes.json');
          writeFileSync(
            manifestPath,
            `${JSON.stringify(
              matched.map((c) => ({
                status: c.status,
                old_path: c.old_path,
                new_path: c.new_path,
              })),
              null,
              2,
            )}\n`,
            { mode: 0o600 },
          );
          const env = ruleEnvironment(process.env, dir, {
            INVARIANT_RULE_ID: rule.id,
            INVARIANT_TARGET: cmp.target,
            INVARIANT_BASE: cmp.mergeBase,
            INVARIANT_HEAD: cmp.head,
            INVARIANT_BASE_DIR: workspace.baseDir,
            INVARIANT_HEAD_DIR: workspace.headDir,
            INVARIANT_FILES: filesPath,
            INVARIANT_CHANGES: manifestPath,
          });
          const run = await runRuleCommand(
            baseResolvedArgv(rule.argv, workspace.baseDir),
            {
              cwd: workspace.headDir,
              env,
              timeoutMs: rule.timeout_seconds * 1000,
            },
          );
          const described = describeOutcome(run.outcome);
          runs.set(rule.id, {
            id: rule.id,
            kind: 'command',
            rule_sha256: ruleHash(rule),
            status: described.status,
            exit_code: described.exit,
            detail: described.detail,
            matched_files: matched.map((c) => c.new_path ?? c.old_path!),
            matched_content_sha256: matchedContentSha256(matched),
            duration_ms: run.durationMs,
            output_tail: run.tail,
            classifier: null,
          });
        },
      );
    } finally {
      workspace.dispose();
    }
  };
  // Commands and classifier calls run side by side; both finish before a
  // failure in either is reported, so neither leaves work running.
  const settled = await Promise.allSettled([
    runCommands(),
    runClassifierRules(cmp, classifiers, runs, classifierOptions),
  ]);
  const rejected = settled.find(
    (r): r is PromiseRejectedResult => r.status === 'rejected',
  );
  if (rejected) throw rejected.reason;
  return {
    version: RECEIPT_VERSION,
    key: cmp.key!,
    repo: cmp.repo.toLowerCase(),
    merge_base: cmp.mergeBase,
    head: cmp.head,
    head_tree: cmp.headTree,
    effective_contract_sha256: cmp.effectiveSha256!,
    runner_version: PACKAGE_VERSION,
    checker: checkerSettings(cmp.checker),
    base_contract_blob: cmp.base.blob,
    created_at: new Date().toISOString().replace(/\.\d{3}Z$/, 'Z'),
    rules: rules.map((rule) => runs.get(rule.id)!),
  };
}

function evaluate(
  cmp: Comparison,
  receipt: Receipt | null,
  options: { ship: boolean; reused: boolean },
): InvariantReport {
  const blockers: string[] = [];
  const errors = [
    ...cmp.base.errors.map((e) => ({ ...e, revision: 'base' as const })),
    ...cmp.headContract.errors.map((e) => ({
      ...e,
      revision: 'head' as const,
    })),
  ];
  if (cmp.base.state === 'invalid')
    blockers.push(
      `the merge base's ${CONTRACT_PATH} is invalid, so no rule is authorized`,
    );
  if (cmp.headContract.state === 'invalid')
    blockers.push(`the head's ${CONTRACT_PATH} is invalid`);
  const targetChanged = cmp.targetContract.blob !== cmp.base.blob;
  if (options.ship && targetChanged)
    blockers.push(
      `the target's ${CONTRACT_PATH} changed since the merge base; merge or rebase the target into the PR, then check again`,
    );
  const requests =
    receipt === null
      ? new Map()
      : overrideRequests(trailerEntries(cmp.mergeBase, cmp.head));
  const rules: RuleReport[] = (receipt?.rules ?? []).map((run) => {
    const request = requests.get(run.id);
    let status: RuleStatus = run.status;
    let override: RuleReport['override'] = null;
    if (request !== undefined) {
      const approved =
        run.status === 'violation' &&
        isApproved(cmp.repo, {
          rule_id: run.id,
          rule_sha256: run.rule_sha256,
          reason: request.reason,
          matched_content_sha256: run.matched_content_sha256!,
        });
      override = { reason: request.reason, commit: request.commit, approved };
      if (run.status === 'violation')
        status = approved ? 'waived' : 'waiver-pending';
    }
    if (status === 'violation')
      blockers.push(`rule ${run.id} reported a violation`);
    else if (status === 'incomplete')
      blockers.push(
        `rule ${run.id} did not complete (${run.detail}); incomplete checks cannot be waived`,
      );
    else if (status === 'waiver-pending')
      blockers.push(
        `rule ${run.id} has an override request that needs the operator's local approval`,
      );
    return {
      id: run.id,
      kind: run.kind,
      status,
      exit_code: run.exit_code,
      detail: run.detail,
      matched_files: run.matched_files,
      classifier: run.classifier,
      override,
    };
  });
  return {
    outcome: blockers.length === 0 ? 'pass' : 'block',
    repo: cmp.repo,
    target: cmp.target,
    merge_base: cmp.mergeBase,
    head: cmp.head,
    head_tree: cmp.headTree,
    runner_version: PACKAGE_VERSION,
    effective_contract_sha256: cmp.effectiveSha256,
    receipt: receipt?.key ?? null,
    reused: options.reused,
    contract: {
      base: cmp.base.state,
      head: cmp.headContract.state,
      errors,
      changes: cmp.changes,
      target_changed: targetChanged,
    },
    blockers,
    rules,
  };
}

// --- terminal ----------------------------------------------------------------

/**
 * Make author-influenced text safe to print to a terminal: every C0/C1
 * control character (ESC, CR, LF, BEL, ...) becomes a visible `\\xNN` escape,
 * so trailer reasons, file names and rule output cannot move the cursor,
 * erase or forge lines, or send terminal commands.
 */
export function terminalSafe(text: string): string {
  return text.replace(
    /[\x00-\x1f\x7f-\x9f]/g,
    (c) => `\\x${c.charCodeAt(0).toString(16).padStart(2, '0')}`,
  );
}

// --- report ------------------------------------------------------------------

function sanitizeReportText(
  text: string,
  options?: { table?: boolean; code?: boolean },
): string {
  let clean = text
    .replace(/[\r\n\x00-\x1f\x7f]+/g, ' ')
    .replace(/<!--/g, '< !--')
    .replace(/-->/g, '-- >')
    .trim();
  if (options?.code) clean = clean.replace(/`/g, "'");
  if (options?.table) clean = clean.replace(/\|/g, '\\|');
  return clean;
}

/** A detail can quote a repository path, so it is never live Markdown. */
function detailSpan(text: string): string {
  return `\`${sanitizeReportText(text, { table: true, code: true })}\``;
}

function listFiles(files: readonly string[]): string {
  if (files.length === 0) return '—';
  const shown = files
    .slice(0, MAX_LISTED_FILES)
    .map((f) => `\`${sanitizeReportText(f, { table: true, code: true })}\``);
  const more = files.length - shown.length;
  return `${shown.join(', ')}${more > 0 ? ` and ${more} more` : ''}`;
}

/** The PR report: rule IDs, statuses, exit codes, matched files, contract changes and overrides. Never command output. */
export function renderReport(report: InvariantReport): string {
  const short = (sha: string): string => sha.slice(0, 12);
  const lines = [
    `<!-- ${REPORT_MARKER} head=${report.head} merge-base=${report.merge_base} contract=${report.effective_contract_sha256 ?? 'invalid'} outcome=${report.outcome} -->`,
    `**Invariant check: ${report.outcome === 'pass' ? 'passed' : 'blocked'}** at \`${short(report.head)}\` (merge base \`${short(report.merge_base)}\`, runner ${report.runner_version})`,
    '',
  ];
  if (report.rules.length > 0) {
    lines.push(
      '| Rule | Status | Exit | Matched files |',
      '| --- | --- | --- | --- |',
    );
    for (const rule of report.rules)
      lines.push(
        `| \`${sanitizeReportText(rule.id, { table: true, code: true })}\` | ${rule.status}${rule.detail ? ` (${detailSpan(rule.detail)})` : ''} | ${rule.exit_code ?? '—'} | ${listFiles(rule.matched_files)} |`,
      );
    lines.push('');
  }
  const verdictRows = report.rules.flatMap((rule) =>
    (rule.classifier?.files ?? []).map((file) => ({ rule, file })),
  );
  if (verdictRows.length > 0) {
    lines.push(
      'Classifier verdicts (YES means violated):',
      '',
      '| Rule | File | Comments stripped | Raw | Stripped |',
      '| --- | --- | --- | --- | --- |',
    );
    for (const { rule, file } of verdictRows.slice(0, MAX_VERDICT_ROWS)) {
      const cell = (variant: 'raw' | 'stripped'): string => {
        if (file.detail !== null)
          return variant === 'raw'
            ? `blocked (${detailSpan(file.detail)})`
            : '—';
        const v = file.variants.find((x) => x.variant === variant);
        if (v === undefined) return '—';
        if (v.result === 'incomplete')
          return `incomplete (${detailSpan(v.detail ?? '')})`;
        return v.result === 'unchanged' ? 'unchanged' : v.result.toUpperCase();
      };
      lines.push(
        `| \`${sanitizeReportText(rule.id, { table: true, code: true })}\` | \`${sanitizeReportText(file.path, { table: true, code: true })}\` | ${file.strip ?? '—'} | ${cell('raw')} | ${cell('stripped')} |`,
      );
    }
    if (verdictRows.length > MAX_VERDICT_ROWS)
      lines.push(
        '',
        `${verdictRows.length - MAX_VERDICT_ROWS} more files are in the local receipt.`,
      );
    lines.push('');
  }
  if (report.contract.errors.length > 0) {
    lines.push('Contract errors:');
    for (const e of report.contract.errors)
      lines.push(
        `- ${e.revision} \`${sanitizeReportText(e.path, { code: true })}\`: ${sanitizeReportText(e.message)}`,
      );
    lines.push('');
  }
  if (report.contract.changes.length > 0) {
    lines.push(
      'Contract changes, pending until merged (reviewers: audit these):',
      ...report.contract.changes.map(
        (c) => `- \`${sanitizeReportText(c.id, { code: true })}\`: ${c.change}`,
      ),
      '',
    );
  }
  const overrides = report.rules.filter((r) => r.override !== null);
  if (overrides.length > 0) {
    lines.push('Override requests (reviewers: audit these):');
    for (const r of overrides)
      lines.push(
        `- \`${sanitizeReportText(r.id, { code: true })}\` in ${short(r.override!.commit)}: ${sanitizeReportText(r.override!.reason)} — ${r.override!.approved ? 'approved by the operator' : r.status === 'waiver-pending' ? 'awaiting operator approval' : 'not applied'}`,
      );
    lines.push('');
  }
  if (report.blockers.length > 0)
    lines.push(
      'Blocking:',
      ...report.blockers.map(
        (b) => `- \`${sanitizeReportText(b, { code: true })}\``,
      ),
      '',
    );
  return `${lines.join('\n').trimEnd()}\n`;
}

function postReport(repo: string, pr: number, body: string): void {
  const actor = currentActor();
  const latest = getAllIssueComments(repo, pr).findLast(
    (row) =>
      typeof row['body'] === 'string' &&
      row['body'].startsWith(`<!-- ${REPORT_MARKER} head=`) &&
      (row['user'] as { login?: string } | undefined)?.login === actor,
  );
  if (latest?.['body'] === body) return;
  postIssueComment(repo, pr, body);
}

// --- commands ----------------------------------------------------------------

export interface CheckOptions {
  repo: string;
  target: string;
  head: string;
  pr?: number | undefined;
  ship?: boolean | undefined;
  rerun?: boolean | undefined;
  log?: ((line: string) => void) | undefined;
  /** Overrides the classifier verdict cache; tests only. */
  verdictDir?: string | undefined;
  /** Per-call checker timeout; tests shorten it. */
  checkerTimeoutMs?: number | undefined;
}

/**
 * The shared receipt check. Returns null when neither the merge base nor the
 * head carries a contract (and, at ship time, nor does the target).
 */
export async function checkInvariants(
  options: CheckOptions,
): Promise<InvariantReport | null> {
  const log =
    options.log ?? ((line: string) => process.stderr.write(`${line}\n`));
  const cmp = resolveComparison(options.repo, options.target, options.head);
  const targetMatters =
    options.ship === true && cmp.targetContract.state !== 'absent';
  if (
    cmp.base.state === 'absent' &&
    cmp.headContract.state === 'absent' &&
    !targetMatters
  )
    return null;
  let receipt: Receipt | null = null;
  let reused = false;
  if (cmp.key !== null) {
    receipt = options.rerun ? null : loadReceipt(cmp);
    reused = receipt !== null;
    if (receipt === null) {
      receipt = await runRules(cmp, {
        cacheDir: options.verdictDir ?? verdictDir(cmp.repo, options.pr),
        timeoutMs: options.checkerTimeoutMs ?? CHECKER_TIMEOUT_MS,
      });
      writePrivate(receiptDir(cmp.repo), `${cmp.key}.json`, receipt);
    }
  }
  for (const run of receipt?.rules ?? []) {
    if (run.status !== 'violation' && run.status !== 'incomplete') continue;
    if (run.classifier !== null) {
      log(
        `invariant ${run.id}: ${run.status}${run.detail ? ` (${terminalSafe(run.detail)})` : ''}; verdicts:`,
      );
      for (const file of run.classifier.files) {
        const variants = file.variants
          .map((v) => `${v.variant}=${v.result}${v.cached ? ' (cached)' : ''}`)
          .join(' ');
        log(
          `  | ${terminalSafe(file.path)} strip=${file.strip ?? '-'} ${file.detail ? `blocked: ${terminalSafe(file.detail)}` : variants}`,
        );
      }
      continue;
    }
    log(
      `invariant ${run.id}: ${run.status}${run.detail ? ` (${terminalSafe(run.detail)})` : ''}; last ${OUTPUT_TAIL_LINES} lines of output:`,
    );
    for (const line of run.output_tail) log(`  | ${terminalSafe(line)}`);
  }
  const report = evaluate(cmp, receipt, {
    ship: options.ship === true,
    reused,
  });
  if (options.pr !== undefined)
    postReport(options.repo, options.pr, renderReport(report));
  return report;
}

function promptLine(question: string): Promise<string> {
  const rl = createInterface({ input: process.stdin, output: process.stdout });
  return new Promise((done) => {
    let settled = false;
    const finish = (answer: string): void => {
      if (settled) return;
      settled = true;
      rl.close();
      done(answer);
    };
    rl.once('close', () => finish(''));
    rl.question(question, (answer) => finish(answer.trim()));
  });
}

/**
 * Operator-only: record local approval of one override request. It runs no
 * rule; it reads the receipt `check` wrote for this exact comparison.
 */
export async function approveOverride(options: {
  repo: string;
  target: string;
  head: string;
  rule: string;
  interactive?: boolean | undefined;
  confirm?: ((question: string) => Promise<string>) | undefined;
  print?: ((text: string) => void) | undefined;
}): Promise<{ approved: boolean; path: string | null }> {
  const interactive =
    options.interactive ??
    (process.stdin.isTTY === true && process.stdout.isTTY === true);
  if (!interactive)
    fail(
      'invariants approve is an operator command: run it yourself in an interactive terminal. Agents never run it.',
    );
  const print = options.print ?? ((text: string) => process.stdout.write(text));
  const cmp = resolveComparison(options.repo, options.target, options.head);
  const receipt = loadReceipt(cmp, { allowIncomplete: true });
  if (receipt === null)
    fail(
      'no receipt for this comparison: run `review-ledger invariants check` first',
    );
  const run = receipt.rules.find((r) => r.id === options.rule);
  if (run === undefined)
    fail(`rule ${options.rule} is not in the merge base's contract`);
  if (run.status !== 'violation')
    fail(
      `rule ${options.rule} is ${run.status}; only a completed violation can be waived`,
    );
  const request = overrideRequests(trailerEntries(cmp.mergeBase, cmp.head)).get(
    options.rule,
  );
  if (request === undefined)
    fail(
      `no "${OVERRIDE_TRAILER}: ${options.rule}: <reason>" commit trailer between the merge base and the head`,
    );
  const rule = cmp.base.contract!.rules.find((r) => r.id === options.rule)!;
  const yes = (run.classifier?.files ?? []).flatMap((file) =>
    file.variants
      .filter((v) => v.result === 'yes')
      .map((v) => `${terminalSafe(file.path)} (${v.variant})`),
  );
  print(
    [
      `Repository: ${cmp.repo}`,
      `Target:     ${cmp.target}`,
      `Merge base: ${cmp.mergeBase}`,
      `Head:       ${cmp.head}`,
      `Rule:       ${rule.id}${rule.description ? ` — ${terminalSafe(rule.description)}` : ''}`,
      ...(rule.kind === 'command'
        ? [`  argv:     ${JSON.stringify(rule.argv)}`]
        : [`  question: ${terminalSafe(rule.question)}`]),
      `  paths:    ${JSON.stringify(rule.paths)}`,
      rule.kind === 'command'
        ? `Result:     violation (exit ${run.exit_code}) on ${run.matched_files.length} file(s): ${run.matched_files.map(terminalSafe).join(', ')}`
        : `Result:     violation: the checker answered YES for ${yes.join(', ')}`,
      `Reason:     ${terminalSafe(request.reason)}  (commit ${request.commit})`,
      ...(rule.kind === 'command'
        ? [
            'Output (last lines):',
            ...run.output_tail.map((line) => `  | ${terminalSafe(line)}`),
          ]
        : []),
      '',
      'The approval stays valid while the rule definition, the reason and the matched',
      'files are unchanged; editing any of them needs a new approval.',
      '',
    ].join('\n'),
  );
  const answer = await (options.confirm ?? promptLine)(
    `Type the rule id (${rule.id}) to approve, anything else to cancel: `,
  );
  if (answer !== rule.id) {
    print('Not approved.\n');
    return { approved: false, path: null };
  }
  const binding: ApprovalBinding = {
    rule_id: run.id,
    rule_sha256: run.rule_sha256,
    reason: request.reason,
    matched_content_sha256: run.matched_content_sha256!,
  };
  const path = writePrivate(approvalsDir(cmp.repo), approvalName(binding), {
    ...binding,
    approved_at: new Date().toISOString().replace(/\.\d{3}Z$/, 'Z'),
    approved_for: {
      target: cmp.target,
      merge_base: cmp.mergeBase,
      head: cmp.head,
    },
  });
  print(`Approved. Recorded ${path}\n`);
  return { approved: true, path };
}

/** Validate a contract file on disk, for authors. */
export function validateContractFile(path: string): {
  valid: boolean;
  errors: ContractError[];
  rules: string[];
} {
  const parsed = parseContract(readFileSync(path));
  return parsed.ok
    ? { valid: true, errors: [], rules: parsed.contract.rules.map((r) => r.id) }
    : { valid: false, errors: parsed.errors, rules: [] };
}
