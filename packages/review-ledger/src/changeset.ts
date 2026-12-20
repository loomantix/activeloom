import {
  dependencyNeedsContent,
  isDependencyPinChange,
  isDockerfileName,
} from './dependency.js';
import {
  DERIVED_MANIFEST_PATH,
  isUnderSource,
  resolveDerivedArtifacts,
} from './derived.js';
import { runGit } from './github.js';
import { fail } from './errors.js';
import { requireSha } from './hash.js';
import type {
  ChangedFile,
  Changeset,
  ChangesetClass,
  ChangesetReport,
  ClassifyOptions,
  DerivedArtifactEntry,
  FileClassification,
} from './types.js';

/**
 * Version of the rules below, recorded on every changeset this module produces.
 *
 * A later pass that lexes comments out of `app`, or that reclassifies a path
 * pattern, changes what a stored count means. Without this field the change
 * would silently rewrite the meaning of every historical data point, and a
 * trend line drawn across the boundary would be measuring the classifier
 * rather than the work.
 */
export const CHANGESET_CLASSIFIER_VERSION = 1;

/**
 * Application churn below which the gate recommends a human glance.
 *
 * A person reads a diff this size in full, so a review chain adds cost and
 * almost no coverage. The limit is exclusive and counts non-blank `app` churn,
 * plus configuration and prompt surfaces filed under a test-named directory.
 * Other test churn is outside it: a defect in a test reaches a red CI run
 * rather than production.
 */
export const SMALL_CHANGE_LINE_LIMIT = 20;

/**
 * Prompt surfaces treated as source whatever the extension, per the protocol.
 *
 * These paths are read by a model as instructions and sync to every consumer,
 * so a defect in them ships exactly like a code defect. Callers whose prompt
 * surface lives elsewhere pass their own prefixes; the protocol's rule is about
 * the role of the file, not about these particular directory names.
 */
export const DEFAULT_PROMPT_SURFACES: readonly string[] = [
  '.claude/',
  '.codex/',
  '.agents/',
  '.gemini/',
  '.github/copilot-instructions.md',
  'AGENTS.md',
  'CLAUDE.md',
  'GEMINI.md',
] as const;

/**
 * Generated output: recorded for visibility, excluded from every ratio.
 *
 * One lockfile bump is larger than most pull requests, so counting it as work
 * craters tokens-per-line for the pass that happened to carry it.
 */
const GENERATED_BASENAMES: ReadonlySet<string> = new Set([
  'pnpm-lock.yaml',
  'package-lock.json',
  'npm-shrinkwrap.json',
  'yarn.lock',
  'bun.lockb',
  'cargo.lock',
  'poetry.lock',
  'uv.lock',
  'gemfile.lock',
  'composer.lock',
  'go.sum',
  'flake.lock',
  'podfile.lock',
  'pubspec.lock',
]);

const GENERATED_PREFIXES: readonly string[] = [
  'dist/',
  'build/',
  'vendor/',
  'node_modules/',
  'target/debug/',
  'target/release/',
];

const GENERATED_SEGMENTS: readonly string[] = ['/dist/', '/build/', '/vendor/'];

/**
 * Dependency manifests. With the lockfiles above, these make a range a
 * dependency change: a two-line version bump pulls in code its line count does
 * not measure, so it is never small.
 */
const DEPENDENCY_MANIFEST_BASENAMES: ReadonlySet<string> = new Set([
  'package.json',
  'pyproject.toml',
  'setup.py',
  'setup.cfg',
  'cargo.toml',
  'go.mod',
  'gemfile',
  'podfile',
  'pubspec.yaml',
  'pom.xml',
  'build.gradle',
  'build.gradle.kts',
  'composer.json',
]);

/** Dependency and build manifests: source even with an inert extension. */
const CONFIG_BASENAMES: ReadonlySet<string> = new Set([
  ...DEPENDENCY_MANIFEST_BASENAMES,
  'pnpm-workspace.yaml',
  'lerna.json',
  'turbo.json',
  'nx.json',
  'dockerfile',
  'docker-compose.yml',
  'docker-compose.yaml',
  'makefile',
  'justfile',
  'procfile',
  '.gitlab-ci.yml',
  '.platform-config.yml',
]);

const REQUIREMENTS_FILE = /^requirements(-[^.]+)?\.txt$/;

/**
 * Further lockfiles and manifests that only the small-change gate reads.
 *
 * Apart from `pnpm-workspace.yaml`, which is already config and is repeated
 * here because `isDependencyFile` reads this set, they stay out of the sets
 * above so no stored classification changes: adding one there would reclassify
 * paths in records already written.
 */
const SMALL_CHANGE_DEPENDENCY_BASENAMES: ReadonlySet<string> = new Set([
  'pnpm-workspace.yaml',
  'bun.lock',
  'deno.json',
  'deno.jsonc',
  'deno.lock',
  'pipfile',
  'pipfile.lock',
  '.terraform.lock.hcl',
  'mix.exs',
  'mix.lock',
  'package.swift',
  'package.resolved',
  'packages.lock.json',
  'gradle.lockfile',
  'go.work',
  'go.work.sum',
  '.gitmodules',
]);

/** A header line naming mode 160000: the entry is a submodule gitlink. */
const GITLINK_HEADER =
  /^(?:index [0-9a-f]+\.\.[0-9a-f]+|new file mode|deleted file mode|old mode|new mode) 160000$/;

const CONFIG_PREFIXES: readonly string[] = [
  '.github/workflows/',
  '.github/actions/',
  'helm/',
  'charts/',
  'k8s/',
  'kubernetes/',
  'deploy/',
  'terraform/',
  'infra/',
  'migrations/',
  'db/migrations/',
  'prisma/',
];

const CONFIG_SEGMENTS: readonly string[] = ['/migrations/', '/helm/'];

const CONFIG_EXTENSIONS: ReadonlySet<string> = new Set([
  'tf',
  'tfvars',
  'sql',
  'prisma',
  'graphql',
  'gql',
  'proto',
]);

/** Docs, inert config, and fixtures: never on their own a reason to review. */
const DOCS_BASENAMES: ReadonlySet<string> = new Set([
  'license',
  'license.md',
  'license.txt',
  'notice',
  'changelog',
  'changelog.md',
  'readme',
  'readme.md',
  'authors',
  'codeowners',
  '.gitignore',
  '.gitattributes',
  '.prettierignore',
  '.npmignore',
  '.editorconfig',
  '.env.example',
]);

const DOCS_EXTENSIONS: ReadonlySet<string> = new Set([
  'md',
  'mdx',
  'txt',
  'rst',
  'adoc',
]);

const DOCS_PREFIXES: readonly string[] = ['docs/', 'handbook/'];

const DOCS_SEGMENTS: readonly string[] = ['/docs/', '/__snapshots__/'];

/** Test paths. Path-based and reliable, so it ships ahead of the lexer. */
const TEST_SEGMENTS: readonly string[] = [
  '/__tests__/',
  '/tests/',
  '/test/',
  '/spec/',
];

const TEST_PREFIXES: readonly string[] = [
  '__tests__/',
  'tests/',
  'test/',
  'spec/',
  'e2e/',
];

const TEST_BASENAMES: ReadonlySet<string> = new Set(['conftest.py']);

/**
 * Extension to language key for `linesByLanguage`.
 *
 * Tokens per application line differ enormously between languages, so a
 * cross-repository comparison without the language mix is confounded. Only
 * mapped extensions produce a key: inventing one from an unknown extension
 * would manufacture a language that no rate of comparison could interpret.
 */
const LANGUAGE_BY_EXTENSION: Readonly<Record<string, string>> = {
  ts: 'ts',
  tsx: 'tsx',
  js: 'js',
  jsx: 'jsx',
  mjs: 'js',
  cjs: 'js',
  py: 'py',
  rs: 'rs',
  go: 'go',
  java: 'java',
  kt: 'kt',
  kts: 'kt',
  swift: 'swift',
  rb: 'rb',
  cs: 'cs',
  c: 'c',
  h: 'c',
  cpp: 'cpp',
  cc: 'cpp',
  cxx: 'cpp',
  hpp: 'cpp',
  sh: 'sh',
  bash: 'sh',
  sql: 'sql',
  tf: 'tf',
  tfvars: 'tf',
  prisma: 'prisma',
  graphql: 'graphql',
  gql: 'graphql',
  proto: 'proto',
  yml: 'yaml',
  yaml: 'yaml',
  json: 'json',
  toml: 'toml',
  md: 'md',
  mdx: 'md',
  vue: 'vue',
  svelte: 'svelte',
  dart: 'dart',
  php: 'php',
  scala: 'scala',
};

function normalizePath(path: string): string {
  return path.replace(/\\/g, '/').replace(/^\.\//, '');
}

function basename(path: string): string {
  return path.slice(path.lastIndexOf('/') + 1);
}

function extensionOf(path: string): string {
  const name = basename(path);
  const dot = name.lastIndexOf('.');
  if (dot <= 0) {
    return '';
  }
  return name.slice(dot + 1).toLowerCase();
}

function hasPrefix(path: string, prefixes: readonly string[]): boolean {
  return prefixes.some((prefix) => path.startsWith(prefix));
}

function hasSegment(path: string, segments: readonly string[]): boolean {
  return segments.some((segment) => path.includes(segment));
}

function isGenerated(path: string, name: string): boolean {
  return (
    GENERATED_BASENAMES.has(name) ||
    hasPrefix(path, GENERATED_PREFIXES) ||
    hasSegment(path, GENERATED_SEGMENTS) ||
    /\.min\.(js|css)$/.test(name) ||
    /\.bundle\.(js|mjs|cjs)$/.test(name) ||
    /\.generated\.[^.]+$/.test(name) ||
    /\.snap$/.test(name) ||
    /\.pb\.go$/.test(name) ||
    /_pb2(_grpc)?\.py$/.test(name) ||
    /\.g\.dart$/.test(name)
  );
}

function isTestName(name: string): boolean {
  return (
    TEST_BASENAMES.has(name) ||
    /\.(test|spec)\.[^.]+$/.test(name) ||
    /_test\.(go|py|rb)$/.test(name)
  );
}

function isTest(path: string, name: string): boolean {
  return (
    isTestName(name) ||
    hasPrefix(path, TEST_PREFIXES) ||
    hasSegment(path, TEST_SEGMENTS)
  );
}

function isPromptSurface(
  path: string,
  promptSurfaces: readonly string[],
): boolean {
  return promptSurfaces.some(
    (surface) =>
      path === surface ||
      (surface.endsWith('/') && path.startsWith(surface)) ||
      path.endsWith(`/${surface}`),
  );
}

function isFixture(path: string, name: string): boolean {
  return (
    /\.fixture\.[^.]+$/.test(name) ||
    path.startsWith('fixtures/') ||
    path.includes('/fixtures/')
  );
}

function isConfig(path: string, name: string, extension: string): boolean {
  return (
    CONFIG_BASENAMES.has(name) ||
    CONFIG_EXTENSIONS.has(extension) ||
    hasPrefix(path, CONFIG_PREFIXES) ||
    hasSegment(path, CONFIG_SEGMENTS) ||
    /^dockerfile(\.|$)/.test(name) ||
    /^tsconfig(\.[^.]+)?\.json$/.test(name) ||
    REQUIREMENTS_FILE.test(name)
  );
}

function isDependencyFile(path: string): boolean {
  const name = basename(normalizePath(path)).toLowerCase();
  return (
    GENERATED_BASENAMES.has(name) ||
    DEPENDENCY_MANIFEST_BASENAMES.has(name) ||
    SMALL_CHANGE_DEPENDENCY_BASENAMES.has(name) ||
    REQUIREMENTS_FILE.test(name)
  );
}

/**
 * Whether a `test`-class path is configuration or a prompt surface that the
 * test rule claimed by directory alone.
 *
 * That rule runs first and matches any test-named segment, so an environment
 * called `test` files its Terraform as test churn. The stored class stays as
 * it is. The small-change gate counts these lines, because a defect in them
 * reaches a deployment or a model rather than a red CI run. A file named as a
 * test is test code wherever it sits.
 */
function isSourceUnderTestPath(
  path: string,
  promptSurfaces: readonly string[],
): boolean {
  const name = basename(path).toLowerCase();
  if (isTestName(name)) {
    return false;
  }
  return (
    isPromptSurface(path, promptSurfaces) ||
    (!isFixture(path, name) && isConfig(path, name, extensionOf(path)))
  );
}

function isDocs(path: string, name: string, extension: string): boolean {
  return (
    DOCS_BASENAMES.has(name) ||
    DOCS_EXTENSIONS.has(extension) ||
    hasPrefix(path, DOCS_PREFIXES) ||
    hasSegment(path, DOCS_SEGMENTS)
  );
}

/**
 * Classify one path into a telemetry class and a review-gate decision.
 *
 * The two outputs are deliberately separate. `class` answers what kind of work
 * a line represents, which is what makes tokens-per-application-line mean
 * anything; `reviewSignificant` answers whether a lane must run at all. A
 * lockfile is the case that proves they cannot be one field: it must be
 * reviewed and it must stay out of the denominator.
 *
 * Rules are applied in a fixed order and the first match wins, so a path that
 * satisfies two rules classifies the same way every time. Anything unmatched
 * falls through to `app`, which is the protocol's "anything else — treat as
 * source": an unrecognised path is reviewed rather than silently skipped.
 */
export function classifyPath(
  rawPath: string,
  options?: ClassifyOptions,
): FileClassification {
  const path = normalizePath(rawPath);
  const name = basename(path).toLowerCase();
  const extension = extensionOf(path);
  const promptSurfaces = options?.promptSurfaces ?? DEFAULT_PROMPT_SURFACES;

  const language = LANGUAGE_BY_EXTENSION[extension] ?? null;
  const classify = (
    cls: ChangesetClass,
    reviewSignificant: boolean,
  ): FileClassification => ({ path, class: cls, reviewSignificant, language });

  if (isGenerated(path, name)) {
    // A lockfile is generated and review-significant at once: the dependency
    // bump must be reviewed, and its line count must stay out of the
    // denominator. Collapsing the two axes would either skip a supply-chain
    // change or destroy the metric.
    return classify('generated', GENERATED_BASENAMES.has(name));
  }
  if (isTest(path, name)) {
    return classify('test', true);
  }
  if (isPromptSurface(path, promptSurfaces)) {
    return classify('app', true);
  }
  if (isFixture(path, name)) {
    return classify('docsConfig', false);
  }
  if (isConfig(path, name, extension)) {
    return classify('app', true);
  }
  if (isDocs(path, name, extension)) {
    return classify('docsConfig', false);
  }
  return classify('app', true);
}

function emptyChangeset(): Changeset {
  return {
    classifierVersion: CHANGESET_CLASSIFIER_VERSION,
    reviewSignificantFiles: 0,
    files: { app: 0, test: 0, docsConfig: 0, generated: 0 },
    linesChanged: {
      app: 0,
      test: 0,
      comment: null,
      docsConfig: 0,
      generated: 0,
      blank: 0,
    },
    linesByLanguage: {},
  };
}

/**
 * Classify a set of changed files into the changeset a telemetry record holds.
 *
 * Churn — added plus deleted — is the measure, never net lines. Net goes to
 * zero or negative on a refactor, which is exactly the pass whose cost most
 * needs a denominator.
 *
 * `comment` stays `null` because no lexer has shipped: line-prefix heuristics
 * are wrong on block comments, `#` inside shell strings, URLs in string
 * literals, and JSX. `null` and `0` are different answers and aggregation must
 * exclude the first rather than average it in, so the field is never filled
 * with a guess.
 *
 * `smallChange` is a second gate answer beside `skip`, and the two never hold
 * together. It fails closed: a dependency file, a submodule gitlink, the
 * derived-artifact manifest, or a review-significant file with no line churn
 * (binary, mode-only, pure rename) cannot be sized by its lines and keeps the
 * range out. Comment churn counts
 * toward the limit until a lexer can exclude it, which errs toward running the
 * chain. Test churn is deliberately outside the limit, so a caller that
 * reports `smallChangeLines` reports `linesChanged.test` beside it. The
 * exception is configuration or a prompt surface under a test-named directory:
 * it keeps its `test` class and also counts toward the limit.
 *
 * `dependencyUpdate` is a third gate answer, exclusive of the other two: every
 * review-significant file is a dependency pin change, so the range gets a
 * dependency analysis instead of a review chain. A pin change is unsized for
 * `smallChange` as well, so a workflow pin bump is never a small change.
 * Recognition is a best-effort heuristic over changed lines, not a parse, so
 * `forceReview` exists to put a dependency-only range back on the review
 * route; `dependencyPaths` is kept, so the analysis still runs.
 *
 * A declared derived artifact (`options.derivedArtifacts`) may sit beside the
 * pins without breaking `dependencyUpdate`, but only when no declared source
 * changed, the manifest itself did not change, the file is not renamed, copied
 * or re-moded, and a `commitPin` path was verified against the range. Its CI
 * checks, not a reviewer, prove it, so `derivedChecks` names them. Otherwise
 * it counts like any other file.
 */
export function classifyFiles(
  files: readonly ChangedFile[],
  options?: ClassifyOptions,
): ChangesetReport {
  const changeset = emptyChangeset();
  const classifications: FileClassification[] = [];
  let unsizedFiles = 0;
  let smallChangeLines = 0;
  const dependencyPaths: string[] = [];
  let otherSignificantFiles = 0;
  const promptSurfaces = options?.promptSurfaces ?? DEFAULT_PROMPT_SURFACES;
  const derivedEntries = new Map<string, DerivedArtifactEntry>();
  for (const entry of options?.derivedArtifacts?.manifest.artifacts ?? []) {
    for (const path of entry.paths) derivedEntries.set(path, entry);
  }
  const verifiedPins = new Set(options?.derivedArtifacts?.verifiedPins ?? []);
  const derivedCandidates: Array<{
    path: string;
    entry: DerivedArtifactEntry;
  }> = [];
  for (const file of files) {
    const classification = classifyPath(file.path, options);
    const name = basename(classification.path).toLowerCase();
    const underTestOrFixture =
      classification.class === 'test' ||
      isTest(classification.path, name) ||
      isFixture(classification.path, name);
    // A submodule gitlink mounted under `vendor/` or `docs/` is still a
    // review-significant dependency pin unless it lives under a test/fixture path.
    if (file.submodule === true && !underTestOrFixture) {
      classification.reviewSignificant = true;
    }
    classifications.push(classification);
    if (classification.reviewSignificant) {
      changeset.reviewSignificantFiles += 1;
    }
    // A manifest or lockfile under a test or fixture path is a fixture, not a
    // dependency of the project, so only a review-significant non-test/non-fixture
    // file can be a pin. A Dockerfile under a test path builds the test runner's
    // image, so its `FROM` pin is still a dependency; under a fixture path it is
    // data.
    const testRunnerImage =
      isDockerfileName(name) && !isFixture(classification.path, name);
    const dependencyPin =
      classification.reviewSignificant &&
      (!underTestOrFixture || testRunnerImage) &&
      isDependencyPinChange(file);
    // Match the raw path: normalizing would let a literal backslash filename
    // alias a declared path whose real file the CI compare leaves unchanged.
    const derivedEntry =
      file.path === classification.path
        ? derivedEntries.get(file.path)
        : undefined;
    if (dependencyPin) {
      dependencyPaths.push(classification.path);
    } else if (
      derivedEntry !== undefined &&
      file.metadataChanged !== true &&
      file.submodule !== true &&
      (derivedEntry.commitPin !== true || verifiedPins.has(classification.path))
    ) {
      derivedCandidates.push({
        path: classification.path,
        entry: derivedEntry,
      });
    } else {
      // The dependency analysis reads only the pins, so any other file beside
      // one keeps the range off that route — including docs/config, which
      // covers executable files such as `docs/conf.py` and `CMakeLists.txt`.
      otherSignificantFiles += 1;
    }
    changeset.files[classification.class] += 1;

    if (
      !Number.isSafeInteger(file.added) ||
      file.added < 0 ||
      !Number.isSafeInteger(file.deleted) ||
      file.deleted < 0
    ) {
      fail(`changed file ${file.path} reports an invalid churn count`);
    }
    const churn = file.added + file.deleted;
    if (!Number.isSafeInteger(churn)) {
      fail(`changed file ${file.path} reports an invalid churn total`);
    }
    const blank = file.blank ?? 0;
    if (!Number.isSafeInteger(blank) || blank < 0 || blank > churn) {
      fail(`changed file ${file.path} reports an invalid blank count`);
    }

    // The classes partition the churn: a blank line is counted once, as blank,
    // and not again under the class of the file that carried it. When the
    // comment lexer lands it partitions the same total further, which is what
    // `classifierVersion` exists to record.
    const counted = churn - blank;
    // The derived-artifact manifest decides which files may skip review, so
    // an edit to it is never glance-sized, whatever its line count.
    const derivedManifest = [file.path, file.previousPath].some(
      (path) =>
        path !== undefined && normalizePath(path) === DERIVED_MANIFEST_PATH,
    );
    if (
      dependencyPin ||
      derivedManifest ||
      isDependencyFile(file.path) ||
      file.submodule === true ||
      (classification.reviewSignificant && churn === 0)
    ) {
      unsizedFiles += 1;
    }
    if (
      classification.class === 'app' ||
      (classification.class === 'test' &&
        isSourceUnderTestPath(classification.path, promptSurfaces))
    ) {
      smallChangeLines += counted;
    }
    changeset.linesChanged.blank += blank;
    changeset.linesChanged[classification.class] += counted;

    if (classification.class !== 'generated' && classification.language) {
      const key = classification.language;
      changeset.linesByLanguage[key] =
        (changeset.linesByLanguage[key] ?? 0) + counted;
    }
  }

  // A changed source, or a changed manifest, means the derived files are not a
  // pure rebuild of reviewed code, so each counts like any other file. A
  // rename's source path counts too: the destination alone would hide it.
  const derivedSources = [
    ...new Set(derivedCandidates.map((c) => c.entry)),
  ].flatMap((entry) => entry.sources);
  const derivedExcused =
    derivedCandidates.length > 0 &&
    !files.some((file) =>
      [file.path, file.previousPath].some(
        (path) =>
          path !== undefined &&
          (normalizePath(path) === DERIVED_MANIFEST_PATH ||
            isUnderSource(normalizePath(path), derivedSources)),
      ),
    );
  if (!derivedExcused) {
    otherSignificantFiles += derivedCandidates.length;
  }

  const skip = changeset.reviewSignificantFiles === 0;
  const dependencyOnly =
    !skip && dependencyPaths.length > 0 && otherSignificantFiles === 0;
  const forceReview = options?.forceReview === true;
  const dependencyUpdate = dependencyOnly && !forceReview;
  return {
    changeset,
    classifications,
    reviewSignificantFiles: changeset.reviewSignificantFiles,
    skip,
    smallChange:
      changeset.reviewSignificantFiles > 0 &&
      unsizedFiles === 0 &&
      smallChangeLines < SMALL_CHANGE_LINE_LIMIT,
    smallChangeLines,
    dependencyUpdate,
    dependencyReviewForced: dependencyOnly && forceReview,
    dependencyPaths,
    derivedPaths: dependencyUpdate
      ? derivedCandidates.map((candidate) => candidate.path)
      : [],
    derivedChecks: dependencyUpdate
      ? [
          ...new Set(
            derivedCandidates.flatMap((candidate) => candidate.entry.checks),
          ),
        ].sort()
      : [],
  };
}

function unquotePath(raw: string): string {
  if (!raw.startsWith('"') || !raw.endsWith('"')) {
    return raw;
  }
  // Git escapes a non-ASCII path one UTF-8 byte at a time, so the octal
  // escapes are decoded into bytes and the whole path is decoded once. Decoding
  // each escape as a character instead would turn every accented path into a
  // different string from the one the diff named.
  const inner = raw.slice(1, -1);
  const bytes: number[] = [];
  const simple: Record<string, number> = {
    a: 0x07,
    b: 0x08,
    f: 0x0c,
    v: 0x0b,
    n: 0x0a,
    t: 0x09,
    r: 0x0d,
    '"': 0x22,
    '\\': 0x5c,
  };
  for (let i = 0; i < inner.length; i++) {
    const char = inner[i]!;
    if (char !== '\\') {
      bytes.push(...Buffer.from(char, 'utf8'));
      continue;
    }
    const next = inner[i + 1];
    if (next === undefined) {
      bytes.push(0x5c);
      continue;
    }
    const octal = inner.slice(i + 1, i + 4);
    if (/^[0-7]{3}$/.test(octal)) {
      bytes.push(parseInt(octal, 8));
      i += 3;
      continue;
    }
    const mapped = simple[next];
    if (mapped === undefined) {
      bytes.push(...Buffer.from(next, 'utf8'));
    } else {
      bytes.push(mapped);
    }
    i += 1;
  }
  return Buffer.from(bytes).toString('utf8');
}

/**
 * Read the destination path from a `diff --git` header.
 *
 * The `---`/`+++` lines are authoritative and cover every textual change, but a
 * binary or mode-only change has no such lines at all. Dropping those files
 * would understate the changeset the reviewer was handed, so the header is the
 * fallback.
 */
function headerPath(rest: string): string | null {
  const quoted = /^("(?:[^"\\]|\\.)*") ("(?:[^"\\]|\\.)*")$/.exec(rest);
  if (quoted) {
    return stripSide(quoted[2]!);
  }
  const splits: number[] = [];
  let split = rest.indexOf(' b/');
  while (split !== -1) {
    splits.push(split);
    split = rest.indexOf(' b/', split + 1);
  }
  if (splits.length !== 1) {
    return null;
  }
  return stripSide(rest.slice(splits[0]! + 1));
}

function stripSide(raw: string): string | null {
  if (raw === '/dev/null') {
    return null;
  }
  const unquoted = unquotePath(raw);
  return unquoted.replace(/^[ab]\//, '');
}

function markerPath(raw: string): string | null {
  if (raw.startsWith('"')) {
    const quoted = /^("(?:[^"\\]|\\.)*")/.exec(raw);
    return quoted ? stripSide(quoted[1]!) : null;
  }
  // Only a tab separates a timestamp. Spaces can belong to the filename.
  return stripSide(raw.split('\t', 1)[0]!);
}

/**
 * Parse a unified diff into per-file churn, including blank-line churn.
 *
 * Churn is read from the patch rather than from `git diff --numstat` because
 * the two agree on added and deleted counts and only the patch carries the
 * line content. Blank churn is the one part of the class partition that needs
 * no lexer, and recording it from a guess is not an option.
 *
 * Binary files carry no lines and contribute a zero-churn entry: they are still
 * files in the changeset, and dropping them would understate the file counts.
 */
export function parseDiffPatch(patch: string): ChangedFile[] {
  const files: ChangedFile[] = [];
  let current: ChangedFile | null = null;
  let inHunk = false;
  let headerComplete = false;
  let currentFromGit = false;
  let oldLinesRemaining = 0;
  let newLinesRemaining = 0;

  const push = (): void => {
    if (current !== null) {
      if (!headerComplete) {
        fail('unified diff contains an incomplete file header');
      }
      files.push(current);
    }
  };

  const lines = patch.split(/\r?\n/);
  for (let index = 0; index < lines.length; index++) {
    const rawLine = lines[index]!;
    if (rawLine.startsWith('diff --git ')) {
      push();
      current = {
        path: headerPath(rawLine.slice('diff --git '.length)) ?? '',
        added: 0,
        deleted: 0,
        blank: 0,
      };
      inHunk = false;
      headerComplete = true;
      currentFromGit = true;
      continue;
    }
    if (
      !inHunk &&
      !currentFromGit &&
      rawLine.startsWith('--- ') &&
      lines[index + 1]?.startsWith('+++ ')
    ) {
      if (current !== null) {
        push();
      }
      const left = markerPath(rawLine.slice(4));
      const right = markerPath(lines[index + 1]!.slice(4));
      current = { path: right ?? left ?? '', added: 0, deleted: 0, blank: 0 };
      headerComplete = true;
      currentFromGit = false;
      index += 1;
      continue;
    }
    if (current === null) {
      continue;
    }
    if (
      !inHunk &&
      // A type change to or from a symlink prints as a delete and an add,
      // each carrying mode 120000; it is a mode transition too.
      /^(old mode |new mode |rename from |rename to |copy from |copy to |(?:new|deleted) file mode 120000$)/.test(
        rawLine,
      )
    ) {
      current.metadataChanged = true;
    }
    if (!inHunk) {
      const moved = /^(?:rename|copy) from (.+)$/.exec(rawLine);
      if (moved) {
        current.previousPath = unquotePath(moved[1]!);
      }
    }
    if (!inHunk && GITLINK_HEADER.test(rawLine)) {
      current.submodule = true;
      continue;
    }
    if (!inHunk && rawLine.startsWith('--- ')) {
      const left = markerPath(rawLine.slice(4));
      if (left !== null) {
        current.path = left;
      }
      continue;
    }
    if (!inHunk && rawLine.startsWith('+++ ')) {
      const right = markerPath(rawLine.slice(4));
      if (right !== null) {
        current.path = right;
      }
      headerComplete = true;
      continue;
    }
    if (rawLine.startsWith('@@')) {
      const range = /^@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@/.exec(rawLine);
      if (!range) {
        fail('unified diff contains an unreadable hunk header');
      }
      oldLinesRemaining = Number(range[1] ?? '1');
      newLinesRemaining = Number(range[2] ?? '1');
      inHunk = true;
      continue;
    }
    if (!inHunk || rawLine.startsWith('\\ No newline')) {
      continue;
    }
    const prefix = rawLine.slice(0, 1);
    if (prefix === ' ') {
      oldLinesRemaining -= 1;
      newLinesRemaining -= 1;
    } else if (prefix === '+') {
      newLinesRemaining -= 1;
    } else if (prefix === '-') {
      oldLinesRemaining -= 1;
    } else {
      continue;
    }
    if (prefix === '+') {
      current.added += 1;
    } else if (prefix === '-') {
      current.deleted += 1;
    }
    if (prefix === '+' || prefix === '-') {
      (current.changedLines ??= []).push(rawLine.slice(1));
    }
    if ((prefix === '+' || prefix === '-') && rawLine.slice(1).trim() === '') {
      current.blank = (current.blank ?? 0) + 1;
    }
    if (oldLinesRemaining < 0 || newLinesRemaining < 0) {
      fail('unified diff hunk contains more lines than its header declares');
    }
    inHunk = oldLinesRemaining > 0 || newLinesRemaining > 0;
  }
  if (inHunk) {
    fail('unified diff hunk ended before its declared line counts');
  }
  push();

  if (files.length === 0 && patch.trim() !== '') {
    fail('unified diff contains no readable file records');
  }

  const named = files.filter((file) => file.path !== '');
  if (named.length !== files.length) {
    fail('unified diff contains a file header with no readable path');
  }
  return named;
}

/**
 * Classify the pinned `base..head` review range from the local clone.
 *
 * The range is the one the ledger pinned, never the working tree: a classifier
 * that reads uncommitted state would report a changeset no reviewer saw.
 */
export function classifyRange(params: {
  base: string;
  head: string;
  options?: ClassifyOptions | undefined;
}): ChangesetReport {
  requireSha(params.base, 'base');
  requireSha(params.head, 'head');
  const patch = runGit([
    'diff',
    '--no-color',
    '--no-ext-diff',
    '--find-renames',
    // A clone configured with `diff.submodule=log` would otherwise print a
    // gitlink change with no file record, and the range would lose it.
    '--submodule=short',
    '--ignore-submodules=none',
    `${params.base}..${params.head}`,
  ]);
  const files = parseDiffPatch(patch);
  for (const file of files) {
    if (
      !dependencyNeedsContent(file.path) ||
      file.submodule ||
      file.metadataChanged
    )
      continue;
    // Added/deleted files have no pair to compare and stay on the normal route.
    try {
      file.beforeContent = runGit(['show', `${params.base}:${file.path}`]);
      file.afterContent = runGit(['show', `${params.head}:${file.path}`]);
    } catch {
      // Missing or unreadable content cannot prove a pin-only change.
    }
  }
  const derivedArtifacts = resolveDerivedArtifacts(
    params.base,
    params.head,
    files,
  );
  return classifyFiles(files, { ...params.options, derivedArtifacts });
}
