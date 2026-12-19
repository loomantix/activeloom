/**
 * Resolve which forge the repository under review lives on (ADR 0022).
 *
 * An explicit `forge:` in the repository's `.activeloom-config.yml` wins, with
 * `forge_host` naming a custom or self-managed host. Without it the `origin`
 * remote decides, and only the default GitLab host selects GitLab: every other
 * remote keeps the ledger's GitHub behaviour, because `gh` resolves its own
 * GitHub Enterprise hosts and a host name never identifies a forge by itself.
 *
 * The ledger has no YAML parser, so it reads only root-level `forge:` and
 * `forge_host:` written as plain or quoted scalars. Any other spelling of those
 * keys fails closed instead of being read differently from the sync engine.
 */
import { execFileSync } from 'node:child_process';
import { readFileSync } from 'node:fs';
import path from 'node:path';
import { fail } from '../errors.js';
import type { ForgeKind, ForgeSettings } from './types.js';

/** Default hosts. No other ledger code may name a forge host. */
export const FORGE_DEFAULT_HOSTS: Readonly<Record<ForgeKind, string>> =
  Object.freeze({ github: 'github.com', gitlab: 'gitlab.com' });

/** Same host rule as `FORGE_HOST_RE` in `scripts/sync-engine.py`. */
const FORGE_HOST_RE =
  /^(?=.{1,253}(?::|$))[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*(?::[0-9]{1,5})?$/;

const GITHUB_LOGIN = /^[A-Za-z0-9][A-Za-z0-9-]{0,38}(?:\[bot\])?$/;
const GITLAB_USERNAME = /^[A-Za-z0-9_.][A-Za-z0-9_.-]{0,254}$/;
const GITHUB_REPO = /^[A-Za-z0-9._-]+\/[A-Za-z0-9._-]+$/;
const GITLAB_PATH_SEGMENT = /^[A-Za-z0-9_.][A-Za-z0-9_.-]*$/;

const CONFIG_FILE = '.activeloom-config.yml';
const FORGE_KEYS = ['forge', 'forge_host'] as const;
type ForgeKey = (typeof FORGE_KEYS)[number];

let override: ForgeSettings | null = null;
let cached: ForgeSettings | null = null;

/** Pin the forge for this process. Test seam; `null` restores resolution. */
export function setForgeSettings(
  settings: Omit<ForgeSettings, 'source'> | null,
): void {
  override = settings ? { ...settings, source: 'override' } : null;
  cached = null;
}

/** The forge the ledger addresses, resolved once per process. */
export function forgeSettings(): ForgeSettings {
  if (override) return override;
  cached ??= resolveForgeSettings(repositoryRoot(), originRemote());
  return cached;
}

/** True when the repository under review is on GitLab. */
export function onGitLab(): boolean {
  return forgeSettings().kind === 'gitlab';
}

/** Account-name pattern for the active forge's comment authors. */
export function loginPattern(): RegExp {
  return onGitLab() ? GITLAB_USERNAME : GITHUB_LOGIN;
}

/** True when `repo` is a valid repository or project path for the active forge. */
export function isRepoPath(repo: string): boolean {
  if (!onGitLab()) return GITHUB_REPO.test(repo);
  const segments = repo.split('/');
  return (
    segments.length >= 2 &&
    segments.every(
      (s) => GITLAB_PATH_SEGMENT.test(s) && s !== '.' && s !== '..',
    )
  );
}

/** Validate a `forge_host` value. */
export function isForgeHost(value: unknown): value is string {
  if (typeof value !== 'string' || !FORGE_HOST_RE.test(value)) return false;
  if (!value.includes(':')) return true;
  const port = Number(value.slice(value.lastIndexOf(':') + 1));
  return port >= 1 && port <= 65535;
}

/**
 * Decide the forge from a repository root and its origin remote URL.
 * Exported for the contract tests.
 */
export function resolveForgeSettings(
  root: string | null,
  remote: string | null,
): ForgeSettings {
  const config = root === null ? {} : readForgeKeys(root);
  if (config.forge !== undefined) {
    const kind = config.forge;
    if (kind !== 'github' && kind !== 'gitlab') {
      fail(`${CONFIG_FILE}: \`forge\` must be one of github, gitlab`);
    }
    const host = config.forge_host ?? FORGE_DEFAULT_HOSTS[kind];
    if (!isForgeHost(host)) {
      fail(
        `${CONFIG_FILE}: \`forge_host\` must be a lowercase host name with an optional port`,
      );
    }
    return { kind, host, source: 'config' };
  }
  if (config.forge_host !== undefined) {
    fail(`${CONFIG_FILE}: \`forge_host\` needs an explicit \`forge:\``);
  }
  if (remoteHost(remote) === FORGE_DEFAULT_HOSTS.gitlab) {
    return {
      kind: 'gitlab',
      host: FORGE_DEFAULT_HOSTS.gitlab,
      source: 'remote',
    };
  }
  return {
    kind: 'github',
    host: FORGE_DEFAULT_HOSTS.github,
    source: 'default',
  };
}

/**
 * Host name of a git remote URL, lowercased and without a port, using the
 * installer's accepted forms (`cli/lib/detect.js` `parseRemoteUrl`).
 */
export function remoteHost(remote: string | null | undefined): string | null {
  if (typeof remote !== 'string') return null;
  const text = remote.trim();
  const url =
    /^(?:ssh|git\+ssh|ssh\+git|git|https?):\/\/(?:[^@/?#\\\s]*@)?([^/:@?#\\\s]+)(?::\d+)?\/(.+)$/i.exec(
      text,
    );
  const scp = url ? null : /^[^@/:\s?#\\]+@([^/:@\s?#\\]+):(.+)$/.exec(text);
  const match = url ?? scp;
  if (!match || /[?#]/.test(match[2]!)) return null;
  return match[1]!.toLowerCase();
}

/**
 * Read root-level `forge` and `forge_host` from the repository config.
 * Exported for the contract tests.
 */
export function readForgeKeys(root: string): Partial<Record<ForgeKey, string>> {
  let text: string;
  try {
    text = readFileSync(path.join(root, CONFIG_FILE), 'utf8');
  } catch (error) {
    if ((error as { code?: string }).code === 'ENOENT') return {};
    fail(`cannot read ${CONFIG_FILE}`);
  }
  return parseForgeKeys(text);
}

/** Parse root-level forge keys from config text. Exported for tests. */
export function parseForgeKeys(
  text: string,
): Partial<Record<ForgeKey, string>> {
  const unsupported = (): never =>
    fail(
      `${CONFIG_FILE}: write \`forge:\` and \`forge_host:\` as root-level plain or quoted scalars`,
    );
  const body = text.replace(/^\uFEFF/, '');
  const lines = body.split(/\r?\n/);
  const firstContent = lines.find(
    (line) =>
      line.trim() !== '' &&
      !line.trimStart().startsWith('#') &&
      !/^---\s*(?:#.*)?$/.test(line),
  );
  // YAML permits a uniformly indented root mapping. Only remove that
  // prefix so nested keys cannot be mistaken for forge settings.
  const indent = firstContent?.match(/^ */)?.[0] ?? '';
  // A flow-style or tagged root mapping, a directive, or a second document can
  // carry the keys in a form this reader does not follow.
  if (
    firstContent !== undefined &&
    /^\s*(?:[{[!&*%]|---\s*\S)/.test(firstContent)
  ) {
    if (/forge/.test(body)) unsupported();
  }
  const values: Partial<Record<ForgeKey, string>> = {};
  let documents = 0;
  for (const raw of lines) {
    if (/^(?:---|\.\.\.)\s*(?:#.*)?$/.test(raw)) {
      documents += 1;
      if (documents > 1 && /forge/.test(body)) unsupported();
      continue;
    }
    const line = raw.startsWith(indent) ? raw.slice(indent.length) : raw;
    // Merge keys and complex keys can introduce root keys indirectly.
    if (/^(?:<<|\?)/.test(line) && /forge/.test(body)) unsupported();
    const key = /^(["']?)(forge|forge_host)\1\s*:(.*)$/.exec(line);
    if (!key) {
      if (/^["']?forge(?:_host)?["']?\s*:/.test(line)) unsupported();
      continue;
    }
    const name = key[2] as ForgeKey;
    if (Object.hasOwn(values, name)) unsupported();
    const scalar =
      /^\s+(?:"([A-Za-z0-9.:-]+)"|'([A-Za-z0-9.:-]+)'|([A-Za-z0-9.:-]+))\s*(?:#.*)?$/.exec(
        key[3]!,
      );
    if (!scalar) unsupported();
    values[name] = scalar![1] ?? scalar![2] ?? scalar![3]!;
  }
  return values;
}

function repositoryRoot(): string | null {
  try {
    return execFileSync('git', ['rev-parse', '--show-toplevel'], {
      encoding: 'utf8',
      stdio: ['ignore', 'pipe', 'ignore'],
    }).trim();
  } catch {
    return null;
  }
}

function originRemote(): string | null {
  try {
    return execFileSync('git', ['remote', 'get-url', 'origin'], {
      encoding: 'utf8',
      stdio: ['ignore', 'pipe', 'ignore'],
    }).trim();
  } catch {
    return null;
  }
}
