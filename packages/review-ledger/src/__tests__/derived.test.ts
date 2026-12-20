import { execFileSync } from 'node:child_process';
import {
  mkdirSync,
  mkdtempSync,
  readFileSync,
  rmSync,
  writeFileSync,
} from 'node:fs';
import { tmpdir } from 'node:os';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';
import { afterEach, describe, expect, it } from 'vitest';
import {
  DERIVED_MANIFEST_PATH,
  classifyFiles,
  classifyRange,
  parseDerivedManifest,
  parseDiffPatch,
} from '../index.js';
import type {
  ChangedFile,
  ClassifyOptions,
  DerivedArtifactManifest,
} from '../types.js';

const BUNDLE = '.claude/skills/critique/scripts/review-ledger.js';
const INTEGRITY = '.claude/skills/critique/scripts/review-ledger.integrity';
const PIN_FILE = '.claude/skills/critique/scripts/agy-surface.sha';

const MANIFEST: DerivedArtifactManifest = {
  version: 1,
  artifacts: [
    {
      name: 'ledger bundle',
      paths: [BUNDLE, INTEGRITY],
      sources: [
        'packages/review-ledger/src/',
        'packages/review-ledger/tsup.config.ts',
      ],
      checks: ['Review-ledger package'],
    },
    {
      name: 'relay pin',
      paths: [PIN_FILE],
      sources: ['scripts/check-agy-surface.py'],
      checks: ['Python types + tests'],
      commitPin: true,
    },
  ],
};

const lockfile: ChangedFile = {
  path: 'packages/review-ledger/pnpm-lock.yaml',
  added: 4,
  deleted: 4,
  blank: 0,
  changedLines: ['  esbuild: 0.25.0', '  esbuild: 0.25.1'],
};

function changed(path: string, extra: Partial<ChangedFile> = {}): ChangedFile {
  return { path, added: 3, deleted: 3, blank: 0, ...extra };
}

function options(
  verifiedPins: string[] = [],
  extra: ClassifyOptions = {},
): ClassifyOptions {
  return { derivedArtifacts: { manifest: MANIFEST, verifiedPins }, ...extra };
}

describe('parseDerivedManifest', () => {
  it('accepts a valid manifest', () => {
    expect(parseDerivedManifest(JSON.stringify(MANIFEST))).toEqual(MANIFEST);
  });

  it.each([
    ['not JSON', '{'],
    ['wrong version', JSON.stringify({ ...MANIFEST, version: 2 })],
    ['extra root key', JSON.stringify({ ...MANIFEST, extra: true })],
    ['no artifacts', JSON.stringify({ version: 1, artifacts: [] })],
    [
      'unknown entry key',
      JSON.stringify({
        version: 1,
        artifacts: [{ ...MANIFEST.artifacts[0], skip: 1 }],
      }),
    ],
    [
      'empty checks',
      JSON.stringify({
        version: 1,
        artifacts: [{ ...MANIFEST.artifacts[0], checks: [] }],
      }),
    ],
    [
      'path escapes the repository',
      JSON.stringify({
        version: 1,
        artifacts: [{ ...MANIFEST.artifacts[0], paths: ['../x'] }],
      }),
    ],
    [
      'derived path under its own source',
      JSON.stringify({
        version: 1,
        artifacts: [
          {
            ...MANIFEST.artifacts[0],
            paths: ['packages/review-ledger/src/x.ts'],
          },
        ],
      }),
    ],
    [
      'the manifest declared as derived',
      JSON.stringify({
        version: 1,
        artifacts: [
          { ...MANIFEST.artifacts[0], paths: [DERIVED_MANIFEST_PATH] },
        ],
      }),
    ],
    [
      'a path declared twice',
      JSON.stringify({
        version: 1,
        artifacts: [
          MANIFEST.artifacts[0],
          { ...MANIFEST.artifacts[1], paths: [BUNDLE] },
        ],
      }),
    ],
  ])('rejects %s', (_label, text) => {
    expect(() => parseDerivedManifest(text)).toThrow(
      /derived-artifact manifest/,
    );
  });
});

describe('classifyFiles with declared derived artifacts', () => {
  it('routes a pin plus its regenerated derived files as a dependency update', () => {
    const report = classifyFiles(
      [lockfile, changed(BUNDLE), changed(INTEGRITY), changed(PIN_FILE)],
      options([PIN_FILE]),
    );
    expect(report.dependencyUpdate).toBe(true);
    expect(report.dependencyPaths).toEqual([lockfile.path]);
    expect(report.derivedPaths).toEqual([BUNDLE, INTEGRITY, PIN_FILE]);
    expect(report.derivedChecks).toEqual([
      'Python types + tests',
      'Review-ledger package',
    ]);
  });

  it('keeps derived files on the review route without a manifest', () => {
    const report = classifyFiles([lockfile, changed(BUNDLE)]);
    expect(report.dependencyUpdate).toBe(false);
    expect(report.derivedPaths).toEqual([]);
    expect(report.derivedChecks).toEqual([]);
  });

  it('never makes a derived-only range a dependency update', () => {
    const report = classifyFiles(
      [changed(BUNDLE), changed(INTEGRITY)],
      options(),
    );
    expect(report.dependencyUpdate).toBe(false);
    expect(report.derivedPaths).toEqual([]);
  });

  it.each([
    [
      'a file under a source directory',
      changed('packages/review-ledger/src/cli.ts'),
    ],
    ['an exact source file', changed('packages/review-ledger/tsup.config.ts')],
    [
      'a rename out of a source directory',
      changed('docs/moved.md', {
        previousPath: 'packages/review-ledger/src/cli.ts',
        metadataChanged: true,
      }),
    ],
    ['the manifest', changed(DERIVED_MANIFEST_PATH)],
  ])('falls back to the review route when %s changes', (_label, file) => {
    const report = classifyFiles([lockfile, changed(BUNDLE), file], options());
    expect(report.dependencyUpdate).toBe(false);
    expect(report.derivedPaths).toEqual([]);
  });

  it('does not excuse a backslash filename aliasing a declared path', () => {
    const report = classifyFiles(
      [lockfile, changed(BUNDLE.replace(/\//g, '\\'))],
      options(),
    );
    expect(report.dependencyUpdate).toBe(false);
    expect(report.derivedPaths).toEqual([]);
  });

  it('falls back to the review route when a declared source is a dependency pin', () => {
    const sourceIsPin: ClassifyOptions = {
      derivedArtifacts: {
        manifest: {
          version: 1,
          artifacts: [
            {
              ...MANIFEST.artifacts[0]!,
              sources: [...MANIFEST.artifacts[0]!.sources, lockfile.path],
            },
          ],
        },
        verifiedPins: [],
      },
    };
    const report = classifyFiles([lockfile, changed(BUNDLE)], sourceIsPin);
    expect(report.dependencyUpdate).toBe(false);
    expect(report.derivedPaths).toEqual([]);
  });

  it('does not excuse a derived path reached by a rename or copy', () => {
    const report = classifyFiles(
      [
        lockfile,
        changed(BUNDLE, { metadataChanged: true, previousPath: 'tools/x.js' }),
      ],
      options(),
    );
    expect(report.dependencyUpdate).toBe(false);
  });

  it('does not excuse an unverified commit pin', () => {
    const report = classifyFiles(
      [lockfile, changed(BUNDLE), changed(PIN_FILE)],
      options(),
    );
    expect(report.dependencyUpdate).toBe(false);
    expect(report.derivedPaths).toEqual([]);
  });

  it('puts the range back on the chain under forceReview', () => {
    const report = classifyFiles(
      [lockfile, changed(BUNDLE)],
      options([], { forceReview: true }),
    );
    expect(report.dependencyUpdate).toBe(false);
    expect(report.dependencyReviewForced).toBe(true);
    expect(report.dependencyPaths).toEqual([lockfile.path]);
    expect(report.derivedPaths).toEqual([]);
  });

  it('keeps an undeclared file beside the derived files a mixed range', () => {
    const report = classifyFiles(
      [lockfile, changed(BUNDLE), changed('scripts/other.py')],
      options(),
    );
    expect(report.dependencyUpdate).toBe(false);
    expect(report.dependencyPaths).toEqual([lockfile.path]);
  });

  it('never sizes an edit to the manifest as a small change', () => {
    const edit = { added: 1, deleted: 1 };
    // The same one-line edit to any other app file is a small change.
    expect(classifyFiles([changed('scripts/other.py', edit)]).smallChange).toBe(
      true,
    );
    for (const file of [
      changed(DERIVED_MANIFEST_PATH, edit),
      changed('.review/other.json', {
        ...edit,
        previousPath: DERIVED_MANIFEST_PATH,
      }),
    ]) {
      const report = classifyFiles([file]);
      expect(report.skip).toBe(false);
      expect(report.smallChange).toBe(false);
    }
  });
});

describe('parseDiffPatch rename sources', () => {
  it('records the source path of a rename', () => {
    const [file] = parseDiffPatch(
      [
        'diff --git a/src/a.ts b/docs/a.md',
        'similarity index 100%',
        'rename from src/a.ts',
        'rename to docs/a.md',
      ].join('\n'),
    );
    expect(file?.path).toBe('docs/a.md');
    expect(file?.previousPath).toBe('src/a.ts');
    expect(file?.metadataChanged).toBe(true);
  });
});

describe('classifyRange with a derived-artifact manifest', () => {
  const original = process.cwd();
  let directory: string | undefined;
  afterEach(() => {
    process.chdir(original);
    if (directory) rmSync(directory, { recursive: true, force: true });
    directory = undefined;
  });

  const git = (...args: string[]) =>
    execFileSync('git', args, {
      encoding: 'utf8',
      stdio: ['pipe', 'pipe', 'pipe'],
    }).trim();
  const write = (path: string, content: string) => {
    mkdirSync(dirname(path), { recursive: true });
    writeFileSync(path, content);
  };
  const commit = (message: string) => {
    git('add', '-A');
    git('-c', 'commit.gpgsign=false', 'commit', '-q', '-m', message);
    return git('rev-parse', 'HEAD');
  };

  function repository(
    manifest: DerivedArtifactManifest | null = MANIFEST,
  ): string {
    directory = mkdtempSync(join(tmpdir(), 'derived-range-'));
    process.chdir(directory);
    git('init', '-q');
    git('config', 'user.email', 'test@example.com');
    git('config', 'user.name', 'Test');
    if (manifest)
      write(DERIVED_MANIFEST_PATH, JSON.stringify(manifest, null, 2) + '\n');
    write('packages/review-ledger/src/cli.ts', 'export const x = 1;\n');
    write(
      'packages/review-ledger/pnpm-lock.yaml',
      'lockfileVersion: 9\n  esbuild: 0.25.0\n',
    );
    write(BUNDLE, 'bundle v1\n');
    write(INTEGRITY, 'sha512-one\n');
    write(PIN_FILE, '0'.repeat(40) + '\n');
    return commit('base');
  }

  /** Commit A regenerates the bundle beside the bump; commit B pins A. */
  function bumpAndPin(): { a: string; head: string } {
    write(
      'packages/review-ledger/pnpm-lock.yaml',
      'lockfileVersion: 9\n  esbuild: 0.25.1\n',
    );
    write(BUNDLE, 'bundle v2\n');
    write(INTEGRITY, 'sha512-two\n');
    const a = commit('A: bump and vendor');
    write(PIN_FILE, a + '\n');
    return { a, head: commit('B: pin A') };
  }

  it('routes the two-commit upgrade as a dependency update', () => {
    const base = repository();
    const { head } = bumpAndPin();
    const report = classifyRange({ base, head });
    expect(report.dependencyUpdate).toBe(true);
    expect(report.derivedPaths.sort()).toEqual(
      [BUNDLE, INTEGRITY, PIN_FILE].sort(),
    );
    expect(report.derivedChecks).toEqual([
      'Python types + tests',
      'Review-ledger package',
    ]);
  });

  it.each(['text', 'binary'])(
    'preserves a trailing space on a %s file beside a bump',
    (content) => {
      const base = repository();
      const path = BUNDLE + ' ';
      write(path, content === 'binary' ? '\0' : 'text');
      const { head } = bumpAndPin();
      const report = classifyRange({ base, head });
      expect(report.dependencyUpdate).toBe(false);
      expect(report.classifications.map((file) => file.path)).toContain(path);
    },
  );

  it('does not excuse a pin naming a commit outside the range', () => {
    const base = repository();
    write(
      'packages/review-ledger/pnpm-lock.yaml',
      'lockfileVersion: 9\n  esbuild: 0.25.1\n',
    );
    write(BUNDLE, 'bundle v2\n');
    write(PIN_FILE, base + '\n');
    const head = commit('pin the base');
    expect(classifyRange({ base, head }).dependencyUpdate).toBe(false);
  });

  it('does not excuse a pin whose commit differs from the head beyond the pins', () => {
    const base = repository();
    write(
      'packages/review-ledger/pnpm-lock.yaml',
      'lockfileVersion: 9\n  esbuild: 0.25.1\n',
    );
    write(BUNDLE, 'bundle v2\n');
    write('.agents/injected.md', 'reverted before the head\n');
    const a = commit('A carries a change the range never shows');
    rmSync('.agents', { recursive: true, force: true });
    write(PIN_FILE, a + '\n');
    const head = commit('B: revert it and pin A');
    expect(classifyRange({ base, head }).dependencyUpdate).toBe(false);
  });

  it('does not excuse a pin naming a commit outside the head history', () => {
    const base = repository();
    git('checkout', '-q', '-b', 'side');
    const { a: side } = bumpAndPin();
    git('checkout', '-q', '-');
    git('checkout', '-q', side, '--', '.');
    write(PIN_FILE, side + '\n');
    const head = commit('pin a commit from another branch');
    expect(
      git('diff', '--name-only', side, head).split('\n').filter(Boolean),
    ).toEqual([PIN_FILE]);
    expect(classifyRange({ base, head }).dependencyUpdate).toBe(false);
  });

  it('does not excuse a pin when later commits follow it', () => {
    const base = repository();
    const { head: pinned } = bumpAndPin();
    expect(classifyRange({ base, head: pinned }).dependencyUpdate).toBe(true);
    write(INTEGRITY, 'sha512-three\n');
    const head = commit('re-vendor after the pin');
    expect(classifyRange({ base, head }).dependencyUpdate).toBe(false);
  });

  it('routes as today when the range changes the manifest', () => {
    const base = repository();
    bumpAndPin();
    write(
      DERIVED_MANIFEST_PATH,
      JSON.stringify(
        {
          ...MANIFEST,
          artifacts: [
            ...MANIFEST.artifacts,
            { name: 'x', paths: ['x.js'], sources: ['y/'], checks: ['c'] },
          ],
        },
        null,
        2,
      ) + '\n',
    );
    const head = commit('widen the manifest');
    const report = classifyRange({ base, head });
    expect(report.dependencyUpdate).toBe(false);
    expect(report.derivedPaths).toEqual([]);
  });

  it('routes as today when the manifest is added by the range', () => {
    const base = repository(null);
    write(DERIVED_MANIFEST_PATH, JSON.stringify(MANIFEST) + '\n');
    write(
      'packages/review-ledger/pnpm-lock.yaml',
      'lockfileVersion: 9\n  esbuild: 0.25.1\n',
    );
    write(BUNDLE, 'bundle v2\n');
    const head = commit('add manifest');
    expect(classifyRange({ base, head }).dependencyUpdate).toBe(false);
  });

  it('routes as today when a declared source changes', () => {
    const base = repository();
    write('packages/review-ledger/src/cli.ts', 'export const x = 2;\n');
    bumpAndPin();
    const head = git('rev-parse', 'HEAD');
    expect(classifyRange({ base, head }).dependencyUpdate).toBe(false);
  });

  it('keeps a hand edit of a derived file without a pin off the dependency route', () => {
    const base = repository();
    write(BUNDLE, 'hand edited\n');
    const head = commit('hand edit');
    const report = classifyRange({ base, head });
    expect(report.dependencyUpdate).toBe(false);
    expect(report.skip).toBe(false);
  });

  it('fails loudly on an invalid manifest', () => {
    const base = repository({
      version: 1,
      artifacts: [],
    } as unknown as DerivedArtifactManifest);
    bumpAndPin();
    expect(() =>
      classifyRange({ base, head: git('rev-parse', 'HEAD') }),
    ).toThrow(/derived-artifact manifest/);
  });
});

describe('the checked-in derived-artifact manifest', () => {
  // A malformed manifest merges unparsed, because the range that edits it
  // never applies it, and then fails every later classification.
  const root = fileURLToPath(new URL('../../../../', import.meta.url));

  it('parses and names only CI job names as checks', () => {
    const manifest = parseDerivedManifest(
      readFileSync(join(root, DERIVED_MANIFEST_PATH), 'utf8'),
    );
    const jobNames = new Set(
      [
        ...readFileSync(
          join(root, '.github/workflows/ci.yml'),
          'utf8',
        ).matchAll(/^ {4}name: (.+)$/gm),
      ].map((match) => match[1]!.trim()),
    );
    for (const entry of manifest.artifacts) {
      for (const check of entry.checks) expect(jobNames).toContain(check);
    }
  });
});
