import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { afterEach, describe, expect, it } from 'vitest';
import {
  LENS_PROTOCOL_V4_MARKER,
  PROTOCOL_VERSION,
  SUPPORTED_LENSES,
} from '../constants.js';
import {
  evaluateLensCoverage,
  formatDeclinedLensesMarker,
  parseCompletedLensesMarker,
  parseDeclinedLensesMarker,
  validateCompletedLenses,
  validateDeclinedLenses,
  validateRefusalFile,
} from '../lens-coverage.js';
import { validateResultData } from '../result.js';
import { reviewRuns } from '../runs.js';
import { lifecycleState } from '../lifecycle.js';
import { sha256Text } from '../hash.js';
import { buildTelemetryRecord, validateTelemetryRecord } from '../telemetry.js';
import { EXPORT_LINE_SCHEMA, EXPORT_TRAILER_SCHEMA } from '../export.js';
import { metricsReport } from '../metrics-report.js';

const BASE = 'a'.repeat(40);
const HEAD1 = 'b'.repeat(40);
const HEAD2 = 'c'.repeat(40);
const REFUSAL_SHA = 'd'.repeat(64);
const RESULT_SHA = 'e'.repeat(64);

const tempDirs: string[] = [];
function makeTempDir(): string {
  const dir = mkdtempSync(join(tmpdir(), 'lens-cov-'));
  tempDirs.push(dir);
  return dir;
}

afterEach(() => {
  while (tempDirs.length > 0) {
    rmSync(tempDirs.pop()!, { recursive: true, force: true });
  }
});

describe('canonical lenses and v4 validation', () => {
  it('defines the 7 canonical lenses', () => {
    expect(SUPPORTED_LENSES).toEqual([
      'code-reviewer',
      'silent-failure-hunter',
      'type-design-analyzer',
      'comment-analyzer',
      'pr-test-analyzer',
      'security-reviewer',
      'tenant-coupling',
    ]);
  });

  it('rejects empty, unknown, duplicate, contradictory, and code-reviewer declines', () => {
    expect(() => validateCompletedLenses([])).toThrow(/non-empty/);
    expect(() => validateCompletedLenses(['security-review'])).toThrow(
      /unknown review lens/,
    );
    expect(() =>
      validateCompletedLenses(['code-reviewer', 'code-reviewer']),
    ).toThrow(/duplicate/);

    const validEntry = {
      lens: 'security-reviewer',
      reason: 'policy-refusal',
      model: 'gpt-6.3-astra',
      refusalSha256: REFUSAL_SHA,
      carried: false,
    };
    expect(() =>
      validateDeclinedLenses(
        [validEntry],
        ['code-reviewer', 'security-reviewer'],
      ),
    ).toThrow(/contradictory/);
    expect(() =>
      validateDeclinedLenses(
        [{ ...validEntry, lens: 'code-reviewer' }],
        ['silent-failure-hunter'],
      ),
    ).toThrow(/code-reviewer cannot be declined/);
    expect(() =>
      validateDeclinedLenses([validEntry, validEntry], ['code-reviewer']),
    ).toThrow(/duplicate declined lens/);
  });

  it('validates private refusal files using #842 rules', () => {
    const dir = makeTempDir();
    const validFile = join(dir, 'refusal.txt');
    writeFileSync(
      validFile,
      'I must decline the security review lens due to policy safeguards.\n',
    );
    const out = validateRefusalFile(validFile);
    expect(out.refusalSha256).toMatch(/^[0-9a-f]{64}$/);

    const outageFile = join(dir, 'outage.txt');
    writeFileSync(outageFile, 'HTTP 429 rate limit exceeded, cannot continue.');
    expect(() => validateRefusalFile(outageFile)).toThrow(/outage or a limit/);

    const vagueFile = join(dir, 'vague.txt');
    writeFileSync(vagueFile, 'Skipped this lens to save time.');
    expect(() => validateRefusalFile(vagueFile)).toThrow(/states no refusal/);
  });

  it('round-trips v4 marker declined/completed formatting', () => {
    const declined = [
      {
        lens: 'security-reviewer' as const,
        reason: 'policy-refusal' as const,
        model: 'gpt-6.3-astra',
        refusalSha256: REFUSAL_SHA,
        carried: false,
      },
    ];
    const encoded = formatDeclinedLensesMarker(declined);
    expect(encoded).toBe(
      `security-reviewer:policy-refusal:gpt-6.3-astra:${REFUSAL_SHA}:original`,
    );
    const completed = parseCompletedLensesMarker(
      'code-reviewer,pr-test-analyzer',
    );
    expect(completed).toEqual(['code-reviewer', 'pr-test-analyzer']);
    expect(parseDeclinedLensesMarker(encoded, completed)).toEqual(declined);
    expect(parseDeclinedLensesMarker('none', completed)).toEqual([]);
    expect(() => parseDeclinedLensesMarker('invalid', completed)).toThrow(
      /^malformed declined lens token in v4 marker$/,
    );
    expect(() =>
      parseDeclinedLensesMarker(encoded.replace('original', 'bad'), completed),
    ).toThrow(/^malformed declined lens carried flag in v4 marker$/);
  });

  it('validates both legacy v3 and v4 result.json payloads', () => {
    const v3 = {
      version: 3,
      status: 'clean',
      engine: 'codex',
      round: 1,
      baseSha: BASE,
      beforeSha: HEAD1,
      afterSha: HEAD1,
      classification: null,
      findingFingerprints: [],
      finalLaneComplete: true,
    };
    const parsedV3 = validateResultData(
      { engine: 'codex', round: 1, base: BASE, before: HEAD1, head: HEAD1 },
      JSON.stringify(v3),
    );
    expect(parsedV3.version).toBe(3);

    const v4 = {
      ...v3,
      version: PROTOCOL_VERSION,
      completedLenses: ['code-reviewer'],
      declinedLenses: [
        {
          lens: 'security-reviewer',
          reason: 'policy-refusal',
          model: 'unknown',
          refusalSha256: REFUSAL_SHA,
          carried: false,
        },
      ],
    };
    const parsedV4 = validateResultData(
      { engine: 'codex', round: 1, base: BASE, before: HEAD1, head: HEAD1 },
      JSON.stringify(v4),
    );
    expect(parsedV4.version).toBe(4);
    expect(parsedV4.completedLenses).toEqual(['code-reviewer']);
    expect(parsedV4.declinedLenses).toHaveLength(1);
  });
});

describe('evaluateLensCoverage shared evaluator', () => {
  const secDecline = {
    lens: 'security-reviewer' as const,
    reason: 'policy-refusal' as const,
    model: 'gpt-6.3-astra',
    refusalSha256: REFUSAL_SHA,
    carried: false,
  };

  it('converges when another non-author roster reviewer covers the declined lens cleanly at final head', () => {
    const res = evaluateLensCoverage({
      head: HEAD1,
      author: 'claude',
      reviewers: ['codex', 'gemini'],
      soloDeclared: false,
      sequence: ['codex', 'claude', 'gemini'],
      planMode: 'cycle',
      maxRounds: 4,
      passes: [
        {
          engine: 'codex',
          round: 1,
          head: HEAD1,
          status: 'clean',
          classification: 'clean',
          protocolVersion: 4,
          completedLenses: ['code-reviewer'],
          declinedLenses: [secDecline],
        },
        {
          engine: 'claude',
          round: 1,
          head: HEAD1,
          status: 'clean',
          classification: 'clean',
          protocolVersion: 4,
          completedLenses: ['code-reviewer', 'security-reviewer'],
          declinedLenses: [],
        },
        {
          engine: 'gemini',
          round: 1,
          head: HEAD1,
          status: 'clean',
          classification: 'clean',
          protocolVersion: 4,
          completedLenses: ['code-reviewer', 'security-reviewer'],
          declinedLenses: [],
        },
      ],
    });
    expect(res.allDeclinedCovered).toBe(true);
    expect(res.uncoveredLenses).toEqual([]);
    expect(res.coveredLenses['security-reviewer']).toEqual(['gemini']);
    expect(res.suppressedByEngine['codex']).toEqual(['security-reviewer']);
  });

  it('requires exactly one original and unchanged carried evidence per engine and lens', () => {
    const pass = {
      engine: 'codex',
      round: 1,
      head: HEAD1,
      status: 'clean' as const,
      classification: 'clean' as const,
      protocolVersion: 4 as const,
      completedLenses: ['code-reviewer' as const],
      declinedLenses: [secDecline],
    };
    const evaluate = (passes: (typeof pass)[]) =>
      evaluateLensCoverage({
        head: HEAD1,
        author: null,
        reviewers: ['codex'],
        soloDeclared: false,
        passes,
      });
    const carried = { ...secDecline, carried: true };
    const next = { ...pass, round: 2, declinedLenses: [carried] };
    expect(() => evaluate([next])).toThrow(/no original refusal/);
    expect(evaluate([pass, next]).declinedLenses[0]?.declinedBy).toHaveLength(
      1,
    );
    for (const entry of [
      secDecline,
      { ...carried, model: 'different' },
      { ...carried, refusalSha256: 'b'.repeat(64) },
    ]) {
      expect(() =>
        evaluate([pass, { ...next, declinedLenses: [entry] }]),
      ).toThrow(/carried refusal must match/);
    }
  });

  it('keeps going while any uncovered lens is still reachable', () => {
    const pass = {
      round: 1,
      head: HEAD1,
      status: 'clean' as const,
      classification: 'clean' as const,
      protocolVersion: 4 as const,
      completedLenses: ['code-reviewer' as const],
    };
    const tenant = { ...secDecline, lens: 'tenant-coupling' as const };
    const input = {
      head: HEAD1,
      author: null,
      reviewers: ['claude', 'codex'],
      soloDeclared: false,
      sequence: ['claude', 'codex'],
      planMode: 'cycle' as const,
      maxRounds: 4,
    };
    const claude = {
      ...pass,
      engine: 'claude',
      declinedLenses: [secDecline, tenant],
    };
    const one = evaluateLensCoverage({
      ...input,
      passes: [claude, { ...pass, engine: 'codex', declinedLenses: [tenant] }],
    });
    expect(one.uncoveredLenses).toHaveLength(2);
    expect(one.eligibleCoverReachable).toBe(true);
    const none = evaluateLensCoverage({
      ...input,
      passes: [
        claude,
        { ...pass, engine: 'codex', declinedLenses: [secDecline, tenant] },
      ],
    });
    expect(none.eligibleCoverReachable).toBe(false);
  });

  it('excludes author, last material fixer, changed(minor), v3, and solo from covering', () => {
    // Author alone cannot cover when not on roster or when excludeAuthor is true
    const authorOnly = evaluateLensCoverage({
      head: HEAD1,
      author: 'claude',
      reviewers: ['codex'],
      soloDeclared: false,
      passes: [
        {
          engine: 'codex',
          round: 1,
          head: HEAD1,
          status: 'clean',
          classification: 'clean',
          protocolVersion: 4,
          completedLenses: ['code-reviewer'],
          declinedLenses: [secDecline],
        },
        {
          engine: 'claude',
          round: 1,
          head: HEAD1,
          status: 'clean',
          classification: 'clean',
          protocolVersion: 4,
          completedLenses: ['code-reviewer', 'security-reviewer'],
          declinedLenses: [],
        },
      ],
    });
    expect(authorOnly.allDeclinedCovered).toBe(false);
    expect(authorOnly.uncoveredLenses).toEqual(['security-reviewer']);

    // Default mode (excludeAuthor: false): with [codex, claude, gemini],
    // codex declines security-reviewer, claude pushes a material fix, and
    // gemini (as PR author) covers security-reviewer cleanly and converges.
    const authorCoversWhenIncluded = evaluateLensCoverage({
      head: HEAD2,
      author: 'gemini',
      reviewers: ['codex', 'claude', 'gemini'],
      excludeAuthor: false,
      soloDeclared: false,
      sequence: ['codex', 'claude', 'gemini'],
      planMode: 'cycle',
      maxRounds: 4,
      passes: [
        {
          engine: 'codex',
          round: 1,
          head: HEAD1,
          status: 'clean',
          classification: 'clean',
          protocolVersion: 4,
          completedLenses: ['code-reviewer'],
          declinedLenses: [secDecline],
        },
        {
          engine: 'claude',
          round: 1,
          head: HEAD2,
          status: 'changed',
          classification: 'material',
          protocolVersion: 4,
          completedLenses: ['code-reviewer', 'security-reviewer'],
          declinedLenses: [],
        },
        {
          engine: 'gemini',
          round: 1,
          head: HEAD2,
          status: 'clean',
          classification: 'clean',
          protocolVersion: 4,
          completedLenses: ['code-reviewer', 'security-reviewer'],
          declinedLenses: [],
        },
      ],
    });
    expect(authorCoversWhenIncluded.lastMaterialFixer).toBe('claude');
    expect(authorCoversWhenIncluded.allDeclinedCovered).toBe(true);
    expect(authorCoversWhenIncluded.coveredLenses['security-reviewer']).toEqual(
      ['gemini'],
    );
    expect(authorCoversWhenIncluded.eligibleCoverReachable).toBe(true);

    // Even with excludeAuthor: false, lastMaterialFixer cannot self-cover.
    const fixerStillExcludedWhenAuthorIncluded = evaluateLensCoverage({
      head: HEAD2,
      author: 'gemini',
      reviewers: ['codex', 'claude', 'gemini'],
      excludeAuthor: false,
      soloDeclared: false,
      passes: [
        {
          engine: 'codex',
          round: 1,
          head: HEAD1,
          status: 'clean',
          classification: 'clean',
          protocolVersion: 4,
          completedLenses: ['code-reviewer'],
          declinedLenses: [secDecline],
        },
        {
          engine: 'claude',
          round: 1,
          head: HEAD2,
          status: 'changed',
          classification: 'material',
          protocolVersion: 4,
          completedLenses: ['code-reviewer', 'security-reviewer'],
          declinedLenses: [],
        },
        {
          engine: 'claude',
          round: 2,
          head: HEAD2,
          status: 'clean',
          classification: 'clean',
          protocolVersion: 4,
          completedLenses: ['code-reviewer', 'security-reviewer'],
          declinedLenses: [],
        },
      ],
    });
    expect(fixerStillExcludedWhenAuthorIncluded.lastMaterialFixer).toBe(
      'claude',
    );
    expect(fixerStillExcludedWhenAuthorIncluded.allDeclinedCovered).toBe(false);

    // Opt-in strict mode (excludeAuthor: true): PR author cannot cover.
    const strictAuthorExcluded = evaluateLensCoverage({
      head: HEAD2,
      author: 'gemini',
      reviewers: ['codex', 'claude'],
      excludeAuthor: true,
      soloDeclared: false,
      sequence: ['codex', 'claude'],
      planMode: 'cycle',
      maxRounds: 4,
      passes: [
        {
          engine: 'codex',
          round: 1,
          head: HEAD1,
          status: 'clean',
          classification: 'clean',
          protocolVersion: 4,
          completedLenses: ['code-reviewer'],
          declinedLenses: [secDecline],
        },
        {
          engine: 'claude',
          round: 1,
          head: HEAD2,
          status: 'changed',
          classification: 'material',
          protocolVersion: 4,
          completedLenses: ['code-reviewer', 'security-reviewer'],
          declinedLenses: [],
        },
        {
          engine: 'gemini',
          round: 1,
          head: HEAD2,
          status: 'clean',
          classification: 'clean',
          protocolVersion: 4,
          completedLenses: ['code-reviewer', 'security-reviewer'],
          declinedLenses: [],
        },
      ],
    });
    expect(strictAuthorExcluded.allDeclinedCovered).toBe(false);
    expect(strictAuthorExcluded.eligibleCoverReachable).toBe(false);

    // The gate itself: the same listed author covers only when explicitly included.
    const listedAuthor = (excludeAuthor: boolean | undefined) =>
      evaluateLensCoverage({
        head: HEAD1,
        author: 'claude',
        reviewers: ['codex', 'claude'],
        excludeAuthor,
        soloDeclared: false,
        passes: [
          {
            engine: 'codex',
            round: 1,
            head: HEAD1,
            status: 'clean',
            classification: 'clean',
            protocolVersion: 4,
            completedLenses: ['code-reviewer'],
            declinedLenses: [secDecline],
          },
          {
            engine: 'claude',
            round: 1,
            head: HEAD1,
            status: 'clean',
            classification: 'clean',
            protocolVersion: 4,
            completedLenses: ['code-reviewer', 'security-reviewer'],
            declinedLenses: [],
          },
        ],
      }).uncoveredLenses;
    expect(listedAuthor(false)).toEqual([]);
    expect(listedAuthor(true)).toEqual(['security-reviewer']);
    expect(listedAuthor(undefined)).toEqual(['security-reviewer']);

    // Last material fixer cannot cover
    const fixerExcluded = evaluateLensCoverage({
      head: HEAD2,
      author: 'claude',
      reviewers: ['codex', 'gemini'],
      soloDeclared: false,
      passes: [
        {
          engine: 'codex',
          round: 1,
          head: HEAD1,
          status: 'clean',
          classification: 'clean',
          protocolVersion: 4,
          completedLenses: ['code-reviewer'],
          declinedLenses: [secDecline],
        },
        {
          engine: 'gemini',
          round: 1,
          head: HEAD2,
          status: 'changed',
          classification: 'material',
          protocolVersion: 4,
          completedLenses: ['code-reviewer', 'security-reviewer'],
          declinedLenses: [],
        },
        {
          engine: 'gemini',
          round: 2,
          head: HEAD2,
          status: 'clean',
          classification: 'clean',
          protocolVersion: 4,
          completedLenses: ['code-reviewer', 'security-reviewer'],
          declinedLenses: [],
        },
      ],
    });
    expect(fixerExcluded.lastMaterialFixer).toBe('gemini');
    expect(fixerExcluded.allDeclinedCovered).toBe(false);

    // Changed (minor) pass cannot cover
    const minorCannotCover = evaluateLensCoverage({
      head: HEAD2,
      author: 'claude',
      reviewers: ['codex', 'gemini'],
      soloDeclared: false,
      passes: [
        {
          engine: 'codex',
          round: 1,
          head: HEAD1,
          status: 'clean',
          classification: 'clean',
          protocolVersion: 4,
          completedLenses: ['code-reviewer'],
          declinedLenses: [secDecline],
        },
        {
          engine: 'gemini',
          round: 1,
          head: HEAD2,
          status: 'changed',
          classification: 'minor',
          protocolVersion: 4,
          completedLenses: ['code-reviewer', 'security-reviewer'],
          declinedLenses: [],
        },
      ],
    });
    expect(minorCannotCover.allDeclinedCovered).toBe(false);

    // Legacy v3 cannot cover
    const v3CannotCover = evaluateLensCoverage({
      head: HEAD1,
      author: 'claude',
      reviewers: ['codex', 'gemini'],
      soloDeclared: false,
      passes: [
        {
          engine: 'codex',
          round: 1,
          head: HEAD1,
          status: 'clean',
          classification: 'clean',
          protocolVersion: 4,
          completedLenses: ['code-reviewer'],
          declinedLenses: [secDecline],
        },
        {
          engine: 'gemini',
          round: 1,
          head: HEAD1,
          status: 'clean',
          classification: 'clean',
          protocolVersion: 3,
        },
      ],
    });
    expect(v3CannotCover.allDeclinedCovered).toBe(false);
  });

  it('rejects later completion claims or omitted carried refusals by the declining engine', () => {
    expect(() =>
      evaluateLensCoverage({
        head: HEAD1,
        author: 'claude',
        reviewers: ['codex', 'gemini'],
        soloDeclared: false,
        passes: [
          {
            engine: 'codex',
            round: 1,
            head: HEAD1,
            status: 'clean',
            classification: 'clean',
            protocolVersion: 4,
            completedLenses: ['code-reviewer'],
            declinedLenses: [secDecline],
          },
          {
            engine: 'codex',
            round: 2,
            head: HEAD1,
            status: 'clean',
            classification: 'clean',
            protocolVersion: 4,
            completedLenses: ['code-reviewer', 'security-reviewer'],
            declinedLenses: [],
          },
        ],
      }),
    ).toThrow(/previously declined security-reviewer/);

    expect(() =>
      evaluateLensCoverage({
        head: HEAD1,
        author: 'claude',
        reviewers: ['codex', 'gemini'],
        soloDeclared: false,
        passes: [
          {
            engine: 'codex',
            round: 1,
            head: HEAD1,
            status: 'clean',
            classification: 'clean',
            protocolVersion: 4,
            completedLenses: ['code-reviewer'],
            declinedLenses: [secDecline],
          },
          {
            engine: 'codex',
            round: 2,
            head: HEAD1,
            status: 'clean',
            classification: 'clean',
            protocolVersion: 4,
            completedLenses: ['code-reviewer'],
            declinedLenses: [],
          },
        ],
      }),
    ).toThrow(/omitted carried declined lens security-reviewer/);
  });

  it('tracks reachability and owed lenses across intervening passes', () => {
    const reachable = evaluateLensCoverage({
      head: HEAD1,
      author: 'claude',
      reviewers: ['codex', 'gemini'],
      soloDeclared: false,
      sequence: ['codex', 'claude', 'gemini'],
      planMode: 'cycle',
      maxRounds: 2,
      passes: [
        {
          engine: 'codex',
          round: 1,
          head: HEAD1,
          status: 'clean',
          classification: 'clean',
          protocolVersion: 4,
          completedLenses: ['code-reviewer'],
          declinedLenses: [secDecline],
        },
      ],
    });
    expect(reachable.eligibleCoverReachable).toBe(true);
    expect(reachable.owedByEngine['gemini']).toEqual(['security-reviewer']);
    expect(reachable.owedByEngine['claude']).toBeUndefined();
    expect(reachable.suppressedByEngine['codex']).toEqual([
      'security-reviewer',
    ]);
  });
});

describe('run v4 pin, exhausted uncovered-lenses marker, and telemetry', () => {
  it('parses v4 lens protocol pin and exhausted uncovered-lenses in lifecycle', () => {
    const content = `${LENS_PROTOCOL_V4_MARKER}\n\nAuthorized run.\n`;
    const runId = sha256Text(
      JSON.stringify({
        base: BASE,
        content,
        max_rounds: 2,
        start_head: HEAD1,
        supersedes: null,
        tier: 'lean',
      }),
    );
    const runRow = {
      id: 10,
      user: { login: 'reviewer' },
      lastEditedAt: null,
      created_at: '2026-12-30T10:00:00Z',
      body: `<!-- local-review-run:v1 id=${runId} tier=lean max-rounds=2 base=${BASE} start-head=${HEAD1} supersedes=none content-sha256=${runId} -->\n${content}`,
    };
    const runs = reviewRuns([runRow]);
    expect(runs[0]?.lensProtocolVersion).toBe(4);

    const endRow = {
      id: 20,
      user: { login: 'reviewer' },
      lastEditedAt: null,
      created_at: '2026-12-30T10:10:00Z',
      body: `<!-- local-review-run-end:v1 id=${runId} outcome=exhausted head=${HEAD1} uncovered-lenses=security-reviewer -->\n\nReview exhausted at \`${HEAD1.slice(0, 12)}\`. This run does not establish convergence. Uncovered declined lenses: \`security-reviewer\`.`,
    };
    const state = lifecycleState([runRow, endRow], 'o/r', 1, 'reviewer');
    expect(state.state).toBe('ended');
    expect(state.run?.uncoveredLenses).toEqual(['security-reviewer']);
  });

  it('validates optional lens telemetry and counts original refusals only', () => {
    const baseParams = {
      emittedAt: '2026-12-30T10:00:00Z',
      repo: 'owner/repo',
      pr: 1,
      engine: 'codex',
      passType: 'review' as const,
      reviewTier: 'deep' as const,
      trigger: 'interactive' as const,
      stance: 'adversarial' as const,
      status: 'clean' as const,
      baseSha: BASE,
      headSha: HEAD1,
      tokenSource: 'unavailable' as const,
      truncated: false,
      changeset: {
        classifierVersion: 1,
        reviewSignificantFiles: 1,
        files: { app: 1, test: 0, docsConfig: 0, generated: 0 },
        linesChanged: {
          app: 10,
          test: 0,
          comment: null,
          docsConfig: 0,
          generated: 0,
          blank: 0,
        },
        linesByLanguage: { ts: 10 },
      },
      modelId: 'gpt-6.3-astra',
    };
    const r1 = buildTelemetryRecord({
      ...baseParams,
      round: 1,
      completedLenses: ['code-reviewer'],
      declinedLenses: [
        {
          lens: 'security-reviewer',
          reason: 'policy-refusal',
          carried: false,
          model: 'gpt-6.3-astra',
        },
      ],
    });
    const r2 = buildTelemetryRecord({
      ...baseParams,
      round: 2,
      completedLenses: ['code-reviewer'],
      declinedLenses: [
        {
          lens: 'security-reviewer',
          reason: 'policy-refusal',
          carried: true,
          model: 'gpt-6.3-astra',
        },
      ],
    });
    expect(validateTelemetryRecord(r1).declinedLenses?.[0]?.carried).toBe(
      false,
    );
    expect(validateTelemetryRecord(r2).declinedLenses?.[0]?.carried).toBe(true);

    const report = metricsReport(
      [
        {
          schema: EXPORT_LINE_SCHEMA,
          source: {
            kind: 'pr-comment',
            repo: 'owner/repo',
            issue: 1,
            commentId: 1,
            authorAssociation: 'MEMBER',
            createdAt: '2026-12-30T10:00:00Z',
            updatedAt: '2026-12-30T10:00:00Z',
          },
          record: r1,
        },
        {
          schema: EXPORT_LINE_SCHEMA,
          source: {
            kind: 'pr-comment',
            repo: 'owner/repo',
            issue: 1,
            commentId: 2,
            authorAssociation: 'MEMBER',
            createdAt: '2026-12-30T10:05:00Z',
            updatedAt: '2026-12-30T10:05:00Z',
          },
          record: r2,
        },
      ],
      {
        schema: EXPORT_TRAILER_SCHEMA,
        complete: true,
        sources: [],
        records: 2,
        duplicatesCollapsed: 0,
        conflicts: 0,
        rejectedAuthor: 0,
        malformed: 0,
      },
    );
    expect(report).toContain(
      'Original lens refusals: security-reviewer@gpt-6.3-astra=1',
    );
  });
});
