import { fail } from './errors.js';
import { isAncestor, runGit } from './github.js';
import type {
  ChangedFile,
  DerivedArtifactEntry,
  DerivedArtifactManifest,
  ResolvedDerivedArtifacts,
} from './types.js';

/**
 * Where a repository declares its derived artifacts.
 *
 * A derived artifact is a checked-in file rebuilt from sources in the same
 * repository and compared with a fresh build by a named CI check, such as a
 * vendored bundle. A dependency bump that only regenerates such files carries
 * no change a reviewer could read, so `classifyFiles` lets them sit beside
 * dependency pins on the dependency route. Without this file nothing changes.
 */
export const DERIVED_MANIFEST_PATH = '.review/derived-artifacts.json';

const ENTRY_KEYS = new Set(['name', 'paths', 'sources', 'checks', 'commitPin']);
const FULL_SHA = /^[0-9a-f]{40}$/;

function isRepoPath(value: string, allowDirectory: boolean): boolean {
  if (value === '' || value.startsWith('/') || value.includes('\\')) {
    return false;
  }
  const body =
    allowDirectory && value.endsWith('/') ? value.slice(0, -1) : value;
  return (
    body !== '' &&
    body
      .split('/')
      .every((part) => part !== '' && part !== '.' && part !== '..')
  );
}

function stringList(
  value: unknown,
  label: string,
  check: (item: string) => boolean,
): string[] {
  if (
    !Array.isArray(value) ||
    value.length === 0 ||
    !value.every(
      (item): item is string => typeof item === 'string' && check(item),
    )
  ) {
    fail(
      `derived-artifact manifest: ${label} must be a non-empty list of valid strings`,
    );
  }
  if (new Set(value).size !== value.length) {
    fail(`derived-artifact manifest: ${label} lists a value twice`);
  }
  return [...value];
}

/** Whether `path` is one of `sources` or lies under a directory source. */
export function isUnderSource(
  path: string,
  sources: readonly string[],
): boolean {
  return sources.some((source) =>
    source.endsWith('/') ? path.startsWith(source) : path === source,
  );
}

/**
 * Parse and validate the manifest. An invalid manifest fails loudly: silently
 * ignoring it would hide a broken declaration behind the normal route.
 */
export function parseDerivedManifest(text: string): DerivedArtifactManifest {
  let value: unknown;
  try {
    value = JSON.parse(text);
  } catch {
    fail(
      `derived-artifact manifest ${DERIVED_MANIFEST_PATH} is not valid JSON`,
    );
  }
  const root = value as Record<string, unknown> | null;
  if (
    typeof root !== 'object' ||
    root === null ||
    Array.isArray(root) ||
    Object.keys(root).sort().join(',') !== 'artifacts,version' ||
    root.version !== 1 ||
    !Array.isArray(root.artifacts) ||
    root.artifacts.length === 0
  ) {
    fail(
      'derived-artifact manifest must be {"version": 1, "artifacts": [...]} with at least one artifact',
    );
  }
  const artifacts: DerivedArtifactEntry[] = [];
  const seen = new Set<string>();
  for (const raw of root.artifacts as unknown[]) {
    const entry = raw as Record<string, unknown> | null;
    if (
      typeof entry !== 'object' ||
      entry === null ||
      Array.isArray(entry) ||
      !Object.keys(entry).every((key) => ENTRY_KEYS.has(key)) ||
      typeof entry.name !== 'string' ||
      entry.name.trim() === '' ||
      (entry.commitPin !== undefined && typeof entry.commitPin !== 'boolean')
    ) {
      fail(
        'derived-artifact manifest: each artifact needs a name, paths, sources and checks, and an optional boolean commitPin',
      );
    }
    const name = entry.name as string;
    const paths = stringList(entry.paths, `${name} paths`, (item) =>
      isRepoPath(item, false),
    );
    const sources = stringList(entry.sources, `${name} sources`, (item) =>
      isRepoPath(item, true),
    );
    const checks = stringList(
      entry.checks,
      `${name} checks`,
      (item) => item.trim() !== '' && item === item.trim(),
    );
    for (const path of paths) {
      if (path === DERIVED_MANIFEST_PATH || isUnderSource(path, sources)) {
        fail(
          `derived-artifact manifest: ${path} cannot be both derived and a source`,
        );
      }
      if (seen.has(path)) {
        fail(`derived-artifact manifest: ${path} is declared twice`);
      }
      seen.add(path);
    }
    artifacts.push({
      name,
      paths,
      sources,
      checks,
      ...(entry.commitPin === true ? { commitPin: true } : {}),
    });
  }
  return { version: 1, artifacts };
}

function showBlob(commit: string, path: string): string | null {
  try {
    return runGit(['show', `${commit}:${path}`]);
  } catch {
    return null;
  }
}

/**
 * Resolve the manifest for `base..head`, or undefined when it does not apply.
 *
 * It applies only when present with identical bytes at both ends: an edit to
 * the manifest could otherwise declare the very file it changes as derived.
 * A `commitPin` path is verified only when its new value is a commit that
 * `head` contains and `base` does not, and nothing but commit-pin files
 * differs between that commit and `head`. The pinned commit's tree is what a
 * consumer of the pin runs, so a change made in it and reverted before `head`
 * would otherwise reach the consumer without appearing in the range.
 */
export function resolveDerivedArtifacts(
  base: string,
  head: string,
  files: readonly ChangedFile[],
): ResolvedDerivedArtifacts | undefined {
  const before = showBlob(base, DERIVED_MANIFEST_PATH);
  const after = showBlob(head, DERIVED_MANIFEST_PATH);
  if (before === null || after === null || before !== after) {
    return undefined;
  }
  const manifest = parseDerivedManifest(after);
  const changed = new Set(files.map((file) => file.path));
  const verifiedPins: string[] = [];
  const pinPaths = new Set(
    manifest.artifacts
      .filter((entry) => entry.commitPin === true)
      .flatMap((entry) => entry.paths),
  );
  for (const entry of manifest.artifacts) {
    if (entry.commitPin !== true) continue;
    for (const path of entry.paths) {
      if (!changed.has(path)) continue;
      const pin = (showBlob(head, path) ?? '').trim();
      if (!FULL_SHA.test(pin)) continue;
      try {
        if (
          isAncestor(pin, head) &&
          !isAncestor(pin, base) &&
          runGit(['diff', '--name-only', '--no-renames', '-z', pin, head])
            .split('\0')
            .every(
              (changedPath) => changedPath === '' || pinPaths.has(changedPath),
            )
        ) {
          verifiedPins.push(path);
        }
      } catch {
        // An unknown commit cannot prove the pin names this change.
      }
    }
  }
  return { manifest, verifiedPins };
}
