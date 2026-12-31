import { readFileSync } from 'node:fs';
import {
  DECLINED_LENS_REASONS,
  MODEL_ID_RE,
  OUTAGE_TEXT_RE,
  REFUSAL_TEXT_RE,
  SHA_64_RE,
  SUPPORTED_LENSES,
  engineIdentity,
} from './constants.js';
import { fail, LedgerError } from './errors.js';
import { sha256Bytes } from './hash.js';
import { assertRegularFile } from './io.js';
import type {
  DeclinedLensEntry,
  DeclinedLensReason,
  DeclinedLensSummary,
  LensCoverageInput,
  LensCoveragePass,
  LensCoverageResult,
  SupportedLens,
} from './types.js';

const LENS_SET = new Set<string>(SUPPORTED_LENSES);

/** True when `value` is one of the canonical review lens identifiers. */
export function isSupportedLens(value: unknown): value is SupportedLens {
  return typeof value === 'string' && LENS_SET.has(value);
}

/** Validate and canonicalize a list of completed lens IDs. */
export function validateCompletedLenses(value: unknown): SupportedLens[] {
  if (!Array.isArray(value) || value.length === 0) {
    fail('completedLenses must be a non-empty array of canonical lens IDs');
  }
  const seen = new Set<SupportedLens>();
  const out: SupportedLens[] = [];
  for (const item of value) {
    if (!isSupportedLens(item)) {
      fail(`unknown review lens: ${String(item)}`);
    }
    if (seen.has(item)) {
      fail(`duplicate completed lens: ${item}`);
    }
    seen.add(item);
    out.push(item);
  }
  return out;
}

/** Validate and canonicalize a single declined lens entry. */
export function validateDeclinedLensEntry(value: unknown): DeclinedLensEntry {
  if (typeof value !== 'object' || value === null || Array.isArray(value)) {
    fail('declinedLenses entries must be objects');
  }
  const row = value as Record<string, unknown>;
  const expectedKeys = ['carried', 'lens', 'model', 'reason', 'refusalSha256'];
  const actualKeys = Object.keys(row).sort();
  if (JSON.stringify(actualKeys) !== JSON.stringify(expectedKeys)) {
    fail('declinedLenses entry has missing or unknown fields');
  }
  const lens = row['lens'];
  if (!isSupportedLens(lens)) {
    fail(`unknown declined lens: ${String(lens)}`);
  }
  if (lens === 'code-reviewer') {
    fail(
      'code-reviewer cannot be declined as a lens; use whole-pass refusal or block',
    );
  }
  const reason = row['reason'];
  if (
    typeof reason !== 'string' ||
    !DECLINED_LENS_REASONS.includes(reason as DeclinedLensReason)
  ) {
    fail(`declined lens ${lens} reason must be policy-refusal`);
  }
  const model = row['model'];
  if (typeof model !== 'string' || !MODEL_ID_RE.test(model)) {
    fail(`declined lens ${lens} model must be a valid model ID or unknown`);
  }
  const refusalSha256 = row['refusalSha256'];
  if (typeof refusalSha256 !== 'string' || !SHA_64_RE.test(refusalSha256)) {
    fail(`declined lens ${lens} refusalSha256 must be a lowercase SHA-256 hex`);
  }
  const carried = row['carried'];
  if (typeof carried !== 'boolean') {
    fail(`declined lens ${lens} carried must be a boolean`);
  }
  return {
    lens,
    reason: reason as DeclinedLensReason,
    model,
    refusalSha256,
    carried,
  };
}

/** Validate a full declinedLenses array and reject overlap with completedLenses. */
export function validateDeclinedLenses(
  value: unknown,
  completedLenses: readonly SupportedLens[],
): DeclinedLensEntry[] {
  if (!Array.isArray(value)) {
    fail('declinedLenses must be an array');
  }
  const completedSet = new Set<SupportedLens>(completedLenses);
  const seen = new Set<SupportedLens>();
  const out: DeclinedLensEntry[] = [];
  for (const item of value) {
    const entry = validateDeclinedLensEntry(item);
    if (seen.has(entry.lens)) {
      fail(`duplicate declined lens: ${entry.lens}`);
    }
    if (completedSet.has(entry.lens)) {
      fail(
        `contradictory lens record: ${entry.lens} cannot be both completed and declined`,
      );
    }
    seen.add(entry.lens);
    out.push(entry);
  }
  return out;
}

/**
 * Read and validate private refusal text using #842's shared rules.
 * Raw refusal text stays private; only its SHA-256 digest is published.
 */
export function validateRefusalFile(pathValue: string): {
  refusalSha256: string;
} {
  assertRegularFile(
    pathValue,
    'refusal file must be a regular non-symlink file',
  );
  const raw = readFileSync(pathValue);
  let text: string;
  try {
    text = new TextDecoder('utf-8', { fatal: true }).decode(raw);
  } catch (error) {
    throw new LedgerError('refusal file must be valid UTF-8', { cause: error });
  }
  if (!text.trim()) {
    fail('the saved refusal file is empty');
  }
  if (OUTAGE_TEXT_RE.test(text)) {
    fail('the saved text names an outage or a limit, not a policy refusal');
  }
  if (!REFUSAL_TEXT_RE.test(text)) {
    fail('the saved text states no refusal');
  }
  return { refusalSha256: sha256Bytes(raw) };
}

/** Each engine must carry the original refusal unchanged after its first pass declining a lens. */
export function validateRefusalOrigin(
  entry: DeclinedLensEntry,
  original: DeclinedLensEntry | undefined,
): void {
  if (!original) {
    if (entry.carried)
      fail(`no original refusal for carried lens ${entry.lens}`);
    return;
  }
  if (
    !entry.carried ||
    entry.model !== original.model ||
    entry.refusalSha256 !== original.refusalSha256
  ) {
    fail(`carried refusal must match the original for ${entry.lens}`);
  }
}

/** Serialize declined lenses for a v4 attestation marker. */
export function formatDeclinedLensesMarker(
  declined: readonly DeclinedLensEntry[],
): string {
  if (declined.length === 0) {
    return 'none';
  }
  return [...declined]
    .sort((a, b) => a.lens.localeCompare(b.lens))
    .map(
      (entry) =>
        `${entry.lens}:${entry.reason}:${entry.model}:${entry.refusalSha256}:${entry.carried ? 'carried' : 'original'}`,
    )
    .join(',');
}

/** Parse the `completed=...` attribute of a v4 attestation marker. */
export function parseCompletedLensesMarker(raw: string): SupportedLens[] {
  if (!raw) {
    fail('v4 attestation marker has empty completed lenses');
  }
  return validateCompletedLenses(raw.split(','));
}

/** Parse the `declined=...` attribute of a v4 attestation marker. */
export function parseDeclinedLensesMarker(
  raw: string,
  completedLenses: readonly SupportedLens[],
): DeclinedLensEntry[] {
  if (raw === 'none') {
    return [];
  }
  const entries = raw.split(',').map((token) => {
    const parts = token.split(':');
    if (parts.length !== 5) {
      fail('malformed declined lens token in v4 marker');
    }
    const [lens, reason, model, refusalSha256, status] = parts;
    if (status !== 'original' && status !== 'carried') {
      fail('malformed declined lens carried flag in v4 marker');
    }
    return {
      lens,
      reason,
      model,
      refusalSha256,
      carried: status === 'carried',
    };
  });
  return validateDeclinedLenses(entries, completedLenses);
}

/**
 * Single shared evaluator for `next-pass`, `verify-coverage`, and `finish-run`.
 *
 * Rules:
 * - Refusals are carried per `(engine, lens)` across any model change for the
 *   rest of the run. Later completion claims by that engine fail closed;
 *   omitting a carried refusal in a later v4 pass fails closed.
 * - Final-head lens cover is evaluated strictly from each eligible engine's
 *   latest pass at `head`: requires a v4 `clean` pass at `head` by an eligible
 *   roster reviewer (always excluding last material fixer, and excluding the PR
 *   author only when `excludeAuthor` is enabled).
 * - Solo acknowledgement, blocked, recovery-only, `changed`, and v3/unknown
 *   records never count as cover.
 */
export function evaluateLensCoverage(
  input: LensCoverageInput,
): LensCoverageResult {
  const authorId = input.author ? engineIdentity(input.author) : null;
  const excludeAuthor = input.excludeAuthor ?? false;
  const reviewerSet = new Set(input.reviewers.map(engineIdentity));

  // Track carried refusals per engine across the run.
  const suppressedMap = new Map<
    string,
    Map<SupportedLens, DeclinedLensEntry>
  >();
  const declinedOrigins = new Map<
    SupportedLens,
    Map<
      string,
      {
        engine: string;
        model: string;
        round: number;
        head: string;
        reason: DeclinedLensReason;
        refusalSha256: string;
      }
    >
  >();

  let lastMaterialFixer: string | null = null;
  const latestAtHead = new Map<string, LensCoveragePass>();

  for (const pass of input.passes) {
    const engine = engineIdentity(pass.engine);
    if (pass.classification === 'material') {
      lastMaterialFixer = engine;
    }
    if (pass.head === input.head) {
      latestAtHead.set(engine, pass);
    }

    if (pass.protocolVersion !== 4 || pass.status === 'blocked') {
      continue;
    }

    const completed = validateCompletedLenses(pass.completedLenses ?? []);
    const declined = validateDeclinedLenses(
      pass.declinedLenses ?? [],
      completed,
    );
    const completedSet = new Set<SupportedLens>(completed);
    const declinedMap = new Map<SupportedLens, DeclinedLensEntry>(
      declined.map((entry) => [entry.lens, entry]),
    );

    const prior = suppressedMap.get(engine) ?? new Map();
    for (const [priorLens] of prior) {
      if (completedSet.has(priorLens)) {
        fail(
          `invalid lens evidence: ${engine} previously declined ${priorLens} in this run and cannot claim completion`,
        );
      }
      if (!declinedMap.has(priorLens)) {
        fail(
          `invalid lens evidence: ${engine} omitted carried declined lens ${priorLens} in round ${pass.round}`,
        );
      }
    }

    for (const entry of declined) {
      validateRefusalOrigin(entry, prior.get(entry.lens));
      if (!prior.has(entry.lens)) {
        prior.set(entry.lens, entry);
        let byEngine = declinedOrigins.get(entry.lens);
        if (!byEngine) {
          byEngine = new Map();
          declinedOrigins.set(entry.lens, byEngine);
        }
        byEngine.set(engine, {
          engine,
          model: entry.model,
          round: pass.round,
          head: pass.head,
          reason: entry.reason,
          refusalSha256: entry.refusalSha256,
        });
      }
    }
    if (prior.size > 0) {
      suppressedMap.set(engine, prior);
    }
  }

  const isEligibleCover = (engine: string, lens: SupportedLens): boolean => {
    if (input.soloDeclared) return false;
    if (!reviewerSet.has(engine)) return false;
    if (excludeAuthor && authorId !== null && engine === authorId) return false;
    if (lastMaterialFixer !== null && engine === lastMaterialFixer)
      return false;
    if (suppressedMap.get(engine)?.has(lens)) return false;
    return true;
  };

  const declinedLenses: DeclinedLensSummary[] = [];
  const coveredLenses: Record<string, string[]> = {};
  const uncoveredLenses: SupportedLens[] = [];

  for (const lens of [...declinedOrigins.keys()].sort()) {
    const origins = declinedOrigins.get(lens)!;
    const coveredBy: string[] = [];
    for (const [engine, latest] of [...latestAtHead.entries()].sort(
      ([a], [b]) => a.localeCompare(b),
    )) {
      if (!isEligibleCover(engine, lens)) continue;
      if (latest.protocolVersion !== 4) continue;
      if (latest.status !== 'clean') continue;
      const completed = latest.completedLenses ?? [];
      const declined = latest.declinedLenses ?? [];
      if (
        completed.includes(lens) &&
        !declined.some((entry) => entry.lens === lens)
      ) {
        coveredBy.push(engine);
      }
    }
    const covered = coveredBy.length > 0;
    coveredLenses[lens] = coveredBy;
    if (!covered) {
      uncoveredLenses.push(lens);
    }
    declinedLenses.push({
      lens,
      declinedBy: [...origins.values()].sort((a, b) =>
        a.engine.localeCompare(b.engine),
      ),
      coveredBy,
      covered,
    });
  }

  const suppressedByEngine: Record<string, SupportedLens[]> = {};
  for (const [engine, map] of [...suppressedMap.entries()].sort(([a], [b]) =>
    a.localeCompare(b),
  )) {
    suppressedByEngine[engine] = [...map.keys()].sort();
  }

  const owedByEngine: Record<string, SupportedLens[]> = {};
  const allEngines = new Set<string>([
    ...reviewerSet,
    ...(input.sequence ?? []).map(engineIdentity),
  ]);
  for (const engine of [...allEngines].sort()) {
    const owed = uncoveredLenses.filter((lens) =>
      isEligibleCover(engine, lens),
    );
    if (owed.length > 0) {
      owedByEngine[engine] = owed;
    }
  }

  // Check whether eligible cover is still reachable within the remaining plan/cap.
  let eligibleCoverReachable = uncoveredLenses.length === 0;
  if (!eligibleCoverReachable && input.sequence && input.sequence.length > 0) {
    const seq = input.sequence.map(engineIdentity);
    const planMode = input.planMode ?? 'cycle';
    const maxRounds = input.maxRounds ?? 2;
    const roundCounts = new Map<string, number>();
    for (const pass of input.passes) {
      const eng = engineIdentity(pass.engine);
      roundCounts.set(eng, (roundCounts.get(eng) ?? 0) + 1);
    }
    const remainingEngines = new Set<string>();
    if (planMode === 'chain') {
      for (let idx = input.passes.length; idx < seq.length; idx++) {
        const eng = seq[idx]!;
        const nextCount = (roundCounts.get(eng) ?? 0) + 1;
        if (nextCount > maxRounds) break;
        roundCounts.set(eng, nextCount);
        remainingEngines.add(eng);
      }
    } else {
      let idx = input.passes.length;
      while (true) {
        const eng = seq[idx % seq.length]!;
        const nextCount = (roundCounts.get(eng) ?? 0) + 1;
        if (nextCount > maxRounds) break;
        roundCounts.set(eng, nextCount);
        remainingEngines.add(eng);
        idx++;
      }
    }
    eligibleCoverReachable = uncoveredLenses.some((lens) =>
      [...remainingEngines].some((engine) => isEligibleCover(engine, lens)),
    );
  }

  return {
    declinedLenses,
    coveredLenses,
    uncoveredLenses,
    allDeclinedCovered: uncoveredLenses.length === 0,
    lastMaterialFixer,
    suppressedByEngine,
    owedByEngine,
    eligibleCoverReachable,
  };
}
