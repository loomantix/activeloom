'use strict';

/**
 * Deterministic environment detection via file tests, PATH lookups, and git/gh queries.
 *
 * Fields return verified facts or null without heuristic inference.
 */

const fs = require('node:fs');
const path = require('node:path');
const { execFileSync } = require('node:child_process');

/**
 * Harnesses supported by the CLI, in manifest declaration order. Mirrors the
 * `harnesses:` block of scripts/sync-targets.yml: `home` and `skills` are
 * relative to the user's home directory, and `skills` is the user-level
 * skills directory each harness documents.
 */
const HARNESSES = Object.freeze([
  Object.freeze({
    id: 'claude',
    root: '.claude',
    home: '.claude',
    skills: '.claude/skills',
    cli: 'claude',
  }),
  Object.freeze({
    id: 'codex',
    root: '.codex',
    home: '.codex',
    skills: '.agents/skills',
    legacySkills: '.codex/skills',
    cli: 'codex',
  }),
  Object.freeze({
    id: 'gemini',
    root: '.agents',
    home: '.gemini/antigravity-cli',
    skills: '.gemini/antigravity-cli/skills',
    cli: 'agy',
  }),
]);

/**
 * Forge configuration (ADR 0022). Mirrors `FORGE_DEFAULT_HOSTS`,
 * `FORGE_CAPABILITIES` and `forge_config_errors` in scripts/sync-engine.py,
 * which stays the authoritative validator; both are held to
 * tests/fixtures/forge-config-cases.json.
 */
const FORGE_DEFAULT_HOSTS = Object.freeze({
  github: 'github.com',
  gitlab: 'gitlab.com',
});

/** Paid-tier capabilities a consumer may opt into, per forge. */
const FORGE_CAPABILITIES = Object.freeze({
  github: Object.freeze([]),
  gitlab: Object.freeze([
    'code_owner_approval',
    'external_status_checks',
    'project_access_tokens',
    'pull_mirroring',
    'required_approvals',
    'scoped_labels',
  ]),
});

const FORGE_HOST_RE =
  /^(?=.{1,253}(?::|$))[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*(?::[0-9]{1,5})?$/;

const FORGE_KEYS = Object.freeze(['forge', 'forge_host', 'forge_capabilities']);

/**
 * Validate the forge keys of a parsed config. Same rules as the sync engine's
 * `forge_config_errors`, with the same messages up to how an offending value
 * is quoted (JSON here, a Python repr there).
 *
 * @param {Record<string, unknown>} config
 * @returns {string[]} one message per problem; empty when absent or valid
 */
function validateForgeConfig(config) {
  const errors = [];
  const has = (key) => Object.prototype.hasOwnProperty.call(config, key);
  const known = Object.keys(FORGE_DEFAULT_HOSTS).sort();
  let forge = null;
  if (has('forge')) {
    if (
      typeof config.forge === 'string' &&
      Object.prototype.hasOwnProperty.call(FORGE_DEFAULT_HOSTS, config.forge)
    ) {
      forge = config.forge;
    } else {
      errors.push(
        `\`forge\` must be one of ${known.join(', ')}, got ${JSON.stringify(config.forge)}`,
      );
    }
  } else {
    const dependants = has('forge_host') ? ['forge_host'] : [];
    // Python truthiness, as the sync engine tests it: empty strings, lists
    // and mappings, zero and false are not a capability list to bind.
    const caps = config.forge_capabilities;
    const truthy =
      caps !== undefined &&
      caps !== null &&
      caps !== false &&
      caps !== 0 &&
      caps !== '' &&
      !(Array.isArray(caps) && caps.length === 0) &&
      !(
        typeof caps === 'object' &&
        !Array.isArray(caps) &&
        Object.keys(caps).length === 0
      );
    if (truthy) {
      dependants.push('forge_capabilities');
    }
    if (dependants.length > 0) {
      errors.push(
        `\`${dependants.join('` and `')}\` ${dependants.length === 1 ? 'needs' : 'need'} ` +
          `an explicit \`forge:\` (one of: ${known.join(', ')})`,
      );
    }
  }

  if (has('forge_host')) {
    const host = config.forge_host;
    let valid = typeof host === 'string' && FORGE_HOST_RE.test(host);
    if (valid && host.includes(':')) {
      const port = Number(host.slice(host.lastIndexOf(':') + 1));
      valid = port >= 1 && port <= 65535;
    }
    if (!valid) {
      errors.push(
        '`forge_host` must be a lowercase host name with an optional port, ' +
          `such as \`gitlab.example.com\`, got ${JSON.stringify(host)}`,
      );
    }
  }

  if (has('forge_capabilities')) {
    const raw = config.forge_capabilities;
    if (raw === null || raw === undefined) {
      errors.push(
        '`forge_capabilities:` is present but null. Use `[]` for the free tier, or remove the key',
      );
    } else if (
      !Array.isArray(raw) ||
      !raw.every((item) => typeof item === 'string')
    ) {
      errors.push('`forge_capabilities` must be a list of strings');
    } else {
      const duplicates = [
        ...new Set(raw.filter((item, i) => raw.indexOf(item) !== i)),
      ].sort();
      if (duplicates.length > 0) {
        errors.push(
          `\`forge_capabilities\` lists ${duplicates.join(', ')} more than once`,
        );
      }
      if (forge !== null) {
        const allowed = FORGE_CAPABILITIES[forge];
        const unknown = [
          ...new Set(raw.filter((item) => !allowed.includes(item))),
        ].sort();
        if (unknown.length > 0) {
          errors.push(
            `\`forge_capabilities\` has no ${unknown.join(', ')} for \`forge: ${forge}\` ` +
              `(known: ${[...allowed].sort().join(', ') || 'none'})`,
          );
        }
      }
    }
  }
  return errors;
}

/**
 * Parse one plain YAML scalar as the sync engine's safe loader would for the
 * shapes the forge keys take: null, a bare or quoted string, or a flow list.
 *
 * @param {string} text  the value after `key:`, comment not yet removed
 * @returns {unknown}
 */
function parseYamlScalar(text) {
  let value = text.trim();
  if (value.startsWith("'") || value.startsWith('"')) {
    // Only a comment may follow the closing quote. Anything else (an escape,
    // trailing text) stays raw so validation rejects it.
    const end = value.indexOf(value[0], 1);
    return end > 0 && /^(?:\s+#.*)?$/.test(value.slice(end + 1))
      ? value.slice(1, end)
      : value;
  }
  value = value.replace(/\s+#.*$/, '').trim();
  if (value === '' || value === '~' || value === 'null') return null;
  if (value.startsWith('[') && value.endsWith(']')) {
    const inner = value.slice(1, -1).trim();
    if (inner === '') return [];
    const trimmed = /[^,\s]\s*,$/.test(inner)
      ? inner.slice(0, -1).trimEnd()
      : inner;
    return trimmed.split(',').map((item) => parseYamlScalar(item));
  }
  return value;
}

/**
 * Read the forge keys from `.activeloom-config.yml` without a YAML library.
 *
 * Only top-level `forge`, `forge_host` and `forge_capabilities` are read, in
 * the shapes the reference documents (scalars, a flow list, or a block list).
 * Anything else stays as the raw string so validation rejects it. The sync
 * engine re-validates the whole file with a real YAML parser.
 *
 * @param {string} repoDir
 * @returns {{values: Record<string, unknown>, errors: string[]}}
 */
function readForgeConfig(repoDir) {
  let text;
  try {
    text = fs.readFileSync(
      path.join(repoDir, '.activeloom-config.yml'),
      'utf8',
    );
  } catch (err) {
    if (err && err.code === 'ENOENT') return { values: {}, errors: [] };
    // An existing config that cannot be read is not an absent one.
    return {
      values: {},
      errors: [
        `cannot read .activeloom-config.yml: ${err && err.code ? err.code : String(err)}`,
      ],
    };
  }
  const lines = text.replace(/^\uFEFF/, '').split(/\r?\n/);
  /** @type {Record<string, unknown>} */
  const values = {};
  for (let i = 0; i < lines.length; i += 1) {
    // A key may be quoted and may have spaces before its colon.
    const m =
      /^(["']?)(forge|forge_host|forge_capabilities)\1[ \t]*:(?:\s(.*))?$/.exec(
        lines[i],
      );
    if (!m) continue;
    const key = m[2];
    const raw = (m[3] ?? '').trim();
    const empty = raw === '' || raw.startsWith('#');
    let value = empty ? null : parseYamlScalar(raw);
    if (key === 'forge_capabilities' && empty) {
      const items = [];
      let invalidBlock = false;
      while (i + 1 < lines.length) {
        const rawNext = lines[i + 1];
        const next = rawNext.trim();
        if (next && !next.startsWith('#')) {
          // YAML also allows sequence dashes aligned with the parent key.
          if (/^-(?:\s|$)/.test(next)) {
            if (!invalidBlock) items.push(parseYamlScalar(next.slice(1)));
          } else if (/^[ \t]/.test(rawNext)) {
            // Indented non-sequence content (e.g. a continuation or mapping)
            // cannot be a valid capability list; fail closed instead of
            // validating a truncated prefix.
            invalidBlock = true;
          } else {
            break;
          }
        }
        i += 1;
      }
      if (invalidBlock) {
        value = 'invalid-block';
      } else if (items.length > 0) {
        value = items;
      }
    }
    values[key] = value;
  }
  return { values, errors: validateForgeConfig(values) };
}

/**
 * Split a git remote URL into host and repository path.
 *
 * Accepts `ssh://`, `git+ssh://`, `git://`, `http(s)://` URLs and the
 * scp-like `user@host:path` form. The port in an SSH URL is the SSH port,
 * not the web port, so forge matching compares host names only.
 *
 * @param {string | null | undefined} remote
 * @returns {{host: string, path: string} | null}
 */
function parseRemoteUrl(remote) {
  if (typeof remote !== 'string') return null;
  const text = remote.trim();
  let host;
  let rest;
  const url =
    /^(?:ssh|git\+ssh|ssh\+git|git|https?):\/\/(?:[^@/?#\\\s]*@)?([^/:@?#\\\s]+)(?::\d+)?\/(.+)$/i.exec(
      text,
    );
  if (url) {
    [, host, rest] = url;
  } else {
    // scp-like syntax needs the `user@` part, so a local `dir:file` path
    // is never read as a remote.
    const scp = /^[^@/:\s?#\\]+@([^/:@\s?#\\]+):(.+)$/.exec(text);
    if (!scp) return null;
    [, host, rest] = scp;
  }
  if (/[?#]/.test(rest)) return null;
  const repoPath = rest
    .replace(/^\/+/, '')
    .replace(/\/+$/, '')
    .replace(/\.git$/, '');
  const segments = repoPath.split('/');
  if (
    segments.length < 2 ||
    segments.some((s) => s === '' || s === '.' || s === '..' || /\s/.test(s))
  ) {
    return null;
  }
  return { host: host.toLowerCase(), path: repoPath };
}

/** @param {string} host @returns {string} */
function hostName(host) {
  return host.replace(/:\d+$/, '');
}

/**
 * Decide the forge for a repository from its config and origin remote.
 *
 * An explicit `forge:` wins; `forge_host` (or the forge's default host) then
 * says which remote host is that forge. Without `forge:`, only the default
 * hosts are recognised: any other host is reported as unknown rather than
 * guessed from its name.
 *
 * @param {string | null} remote
 * @param {{forge?: unknown, forge_host?: unknown}} [config] validated values
 * @returns {{forge: string | null, host: string | null, projectPath: string | null,
 *   source: 'config' | 'remote' | null, remoteMatches: boolean}}
 */
function detectForge(remote, config = {}) {
  const parsed = parseRemoteUrl(remote);
  const cfg = config && typeof config === 'object' ? config : {};
  const hasForge =
    Object.prototype.hasOwnProperty.call(cfg, 'forge') &&
    cfg.forge !== undefined &&
    cfg.forge !== null;
  if (hasForge) {
    if (
      typeof cfg.forge !== 'string' ||
      !Object.prototype.hasOwnProperty.call(FORGE_DEFAULT_HOSTS, cfg.forge)
    ) {
      return {
        forge: null,
        host: null,
        projectPath: null,
        source: null,
        remoteMatches: false,
      };
    }
    const configured = cfg.forge;
    const host =
      typeof cfg.forge_host === 'string'
        ? cfg.forge_host
        : FORGE_DEFAULT_HOSTS[configured];
    const remoteMatches =
      parsed !== null && hostName(parsed.host) === hostName(host);
    return {
      forge: configured,
      host,
      projectPath: remoteMatches
        ? projectPathFor(configured, parsed.path)
        : null,
      source: 'config',
      remoteMatches,
    };
  }
  if (!parsed) {
    return {
      forge: null,
      host: null,
      projectPath: null,
      source: null,
      remoteMatches: false,
    };
  }
  for (const [forge, host] of Object.entries(FORGE_DEFAULT_HOSTS)) {
    if (parsed.host === host) {
      return {
        forge,
        host,
        projectPath: projectPathFor(forge, parsed.path),
        source: 'remote',
        remoteMatches: true,
      };
    }
  }
  return {
    forge: null,
    host: parsed.host,
    projectPath: null,
    source: null,
    remoteMatches: false,
  };
}

/**
 * GitHub repositories are exactly `owner/repo`; GitLab projects may sit in
 * nested groups (`group/subgroup/project`).
 *
 * @param {string} forge
 * @param {string} repoPath
 * @returns {string | null}
 */
function projectPathFor(forge, repoPath) {
  if (forge === 'github' && repoPath.split('/').length !== 2) return null;
  return repoPath;
}

/**
 * Run a command and return trimmed stdout, or null on error or empty output.
 *
 * @param {string} file
 * @param {readonly string[]} args
 * @param {string} [cwd]
 * @returns {string | null}
 */
function tryExec(file, args, cwd) {
  try {
    const out = execFileSync(file, args, {
      cwd,
      encoding: 'utf8',
      stdio: ['ignore', 'pipe', 'ignore'],
      timeout: 10_000,
    });
    const trimmed = out.trim();
    return trimmed === '' ? null : trimmed;
  } catch {
    return null;
  }
}

/**
 * Check whether an executable exists on PATH.
 *
 * @param {string} name
 * @returns {boolean}
 */
function onPath(name) {
  if (process.platform === 'win32') return tryExec('where', [name]) !== null;
  return tryExec('sh', ['-c', `command -v ${name}`]) !== null;
}

/** @param {string} p @returns {boolean} */
function isDir(p) {
  try {
    return fs.statSync(p).isDirectory();
  } catch {
    return false;
  }
}

/** @param {string} p @returns {boolean} */
function isFile(p) {
  try {
    return fs.statSync(p).isFile();
  } catch {
    return false;
  }
}

/**
 * Detect harness signals present in the repository and on the local machine.
 *
 * @param {string} repoDir
 * @param {string} homeDir
 */
function detectHarnesses(repoDir, homeDir) {
  return HARNESSES.map((h) => ({
    id: h.id,
    root: h.root,
    /** This repo already has the harness's prompt root checked in. */
    inRepo: isDir(path.join(repoDir, h.root)),
    /** This machine has the harness's config directory. */
    onMachine: isDir(path.join(homeDir, h.home)),
    /** This machine has the harness's CLI on PATH. */
    cliInstalled: onPath(h.cli),
  }));
}

/**
 * Detect package manager from present lockfiles.
 *
 * @param {string} repoDir
 * @returns {string | null}
 */
function detectPackageManager(repoDir) {
  /** @type {ReadonlyArray<[string, string]>} */
  const lockfiles = [
    ['pnpm-lock.yaml', 'pnpm'],
    ['bun.lockb', 'bun'],
    ['yarn.lock', 'yarn'],
    ['package-lock.json', 'npm'],
  ];
  for (const [file, manager] of lockfiles) {
    if (isFile(path.join(repoDir, file))) return manager;
  }
  return null;
}

/**
 * The language ecosystems present, by their canonical marker file.
 *
 * @param {string} repoDir
 * @returns {string[]}
 */
function detectEcosystems(repoDir) {
  /** @type {ReadonlyArray<[string, string]>} */
  const markers = [
    ['package.json', 'node'],
    ['pyproject.toml', 'python'],
    ['requirements.txt', 'python'],
    ['go.mod', 'go'],
    ['Cargo.toml', 'rust'],
    ['Gemfile', 'ruby'],
    ['pubspec.yaml', 'dart'],
  ];
  const found = new Set();
  for (const [file, ecosystem] of markers) {
    if (isFile(path.join(repoDir, file))) found.add(ecosystem);
  }
  return [...found];
}

/**
 * Detect test, lint, and format script entry points from package.json.
 *
 * @param {string} repoDir
 * @returns {{test: string | null, lint: string | null, format: string | null}}
 */
function detectScripts(repoDir) {
  const empty = { test: null, lint: null, format: null };
  const pkgPath = path.join(repoDir, 'package.json');
  if (!isFile(pkgPath)) return empty;
  try {
    const pkg = JSON.parse(fs.readFileSync(pkgPath, 'utf8'));
    const scripts =
      pkg && typeof pkg.scripts === 'object' && pkg.scripts !== null
        ? pkg.scripts
        : {};
    const pick = (...names) => {
      for (const name of names) {
        if (typeof scripts[name] === 'string') return name;
      }
      return null;
    };
    return {
      test: pick('test', 'tests', 'test:unit'),
      lint: pick('lint', 'lint:check', 'eslint'),
      format: pick('format', 'format:check', 'prettier'),
    };
  } catch {
    // Ignore malformed package.json.
    return empty;
  }
}

/**
 * Detect git and forge repository facts from origin remote, config and HEAD.
 *
 * @param {string} repoDir
 */
function detectGit(repoDir) {
  const inRepo =
    tryExec('git', ['rev-parse', '--is-inside-work-tree'], repoDir) === 'true';
  if (!inRepo) {
    return {
      inRepo: false,
      remote: null,
      slug: null,
      forge: null,
      forgeHost: null,
      projectPath: null,
      forgeSource: null,
      forgeConfigErrors: [],
      defaultBranch: null,
      ghAuthenticated: false,
    };
  }

  const remote = tryExec('git', ['remote', 'get-url', 'origin'], repoDir);
  // `slug` stays the github.com `owner/repo`: tiers 2 and 3 install GitHub
  // Actions workflows and key off it. Derive it from the resolved forge so an
  // explicit non-GitHub config or an invalid forge config fails closed.
  const forgeConfig = readForgeConfig(repoDir);
  const forge =
    forgeConfig.errors.length > 0
      ? {
          forge: null,
          host: null,
          projectPath: null,
          source: null,
          remoteMatches: false,
        }
      : detectForge(remote, forgeConfig.values);
  const slug =
    forge.forge === 'github' && forge.host === FORGE_DEFAULT_HOSTS.github
      ? forge.projectPath
      : null;

  // Use remote HEAD rather than local branch for repository default.
  const originHead = tryExec(
    'git',
    ['symbolic-ref', '--quiet', 'refs/remotes/origin/HEAD'],
    repoDir,
  );
  const defaultBranch = originHead
    ? originHead.replace(/^refs\/remotes\/origin\//, '')
    : null;

  return {
    inRepo: true,
    remote,
    slug,
    forge: forge.forge,
    forgeHost: forge.host,
    projectPath: forge.projectPath,
    forgeSource: forge.source,
    forgeConfigErrors: forgeConfig.errors,
    defaultBranch,
    ghAuthenticated: tryExec('gh', ['auth', 'status']) !== null,
  };
}

/**
 * Collect environment facts without interactive prompts or heuristics.
 *
 * @param {object} [options]
 * @param {string} [options.repoDir] Directory to inspect. Defaults to cwd.
 * @param {string} [options.homeDir] Home directory. Injectable for tests.
 */
function detect(options = {}) {
  const requestedDir = path.resolve(options.repoDir ?? process.cwd());
  const topLevel = tryExec(
    'git',
    ['rev-parse', '--show-toplevel'],
    requestedDir,
  );
  const repoDir = topLevel ? path.resolve(topLevel) : requestedDir;
  const homeDir = options.homeDir ?? require('node:os').homedir();

  return {
    repoDir,
    homeDir,
    harnesses: detectHarnesses(repoDir, homeDir),
    packageManager: detectPackageManager(repoDir),
    ecosystems: detectEcosystems(repoDir),
    scripts: detectScripts(repoDir),
    git: detectGit(repoDir),
    hasWorkflows: isDir(path.join(repoDir, '.github', 'workflows')),
    hasConfig: isFile(path.join(repoDir, '.activeloom-config.yml')),
  };
}

/**
 * Pick the harnesses a command should act on.
 *
 * @param {{harnesses: ReturnType<typeof detectHarnesses>}} facts
 * @param {readonly string[]} requested  ids passed with `--harness`
 * @param {object} options
 * @param {boolean} [options.preferRepo]  repo evidence outranks machine evidence
 * @param {boolean} [options.allowEmpty]  return no ids instead of throwing when
 *   there is no evidence, so an interactive caller can ask
 * @returns {{ids: string[], reason: string}}
 */
function chooseHarnesses(
  facts,
  requested,
  { preferRepo = false, allowEmpty = false } = {},
) {
  if (requested.length > 0) {
    const known = new Set(HARNESSES.map((h) => h.id));
    const unknown = requested.filter((id) => !known.has(id));
    if (unknown.length > 0) {
      throw new Error(
        `unknown harness ${unknown.join(', ')}. Known: ${[...known].join(', ')}.`,
      );
    }
    return { ids: [...new Set(requested)], reason: 'requested with --harness' };
  }

  if (preferRepo) {
    const inRepo = facts.harnesses.filter((h) => h.inRepo).map((h) => h.id);
    if (inRepo.length > 0)
      return { ids: inRepo, reason: 'already checked into this repo' };
  }

  const onMachine = facts.harnesses
    .filter((h) => h.onMachine || h.cliInstalled)
    .map((h) => h.id);
  if (onMachine.length > 0)
    return { ids: onMachine, reason: 'detected on this machine' };

  if (allowEmpty) return { ids: [], reason: 'no harness detected' };

  const known = HARNESSES.map((h) => h.id);
  const checked = preferRepo
    ? 'checked the repository and this machine (home directories and CLIs on PATH)'
    : 'checked this machine (home directories and CLIs on PATH)';
  throw new Error(
    `no harness detected: ${checked} and found none. ` +
      `Pass --harness <${known.join('|')}> to choose one.`,
  );
}

module.exports = {
  detect,
  detectHarnesses,
  chooseHarnesses,
  detectPackageManager,
  detectEcosystems,
  detectScripts,
  detectGit,
  detectForge,
  parseRemoteUrl,
  readForgeConfig,
  validateForgeConfig,
  onPath,
  HARNESSES,
  FORGE_DEFAULT_HOSTS,
  FORGE_CAPABILITIES,
};
