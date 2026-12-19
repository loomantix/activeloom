'use strict';

/**
 * Forge configuration and remote detection (ADR 0022): cli/lib/detect.js
 * against the contract shared with scripts/sync-engine.py.
 */

const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { execFileSync } = require('node:child_process');

const REPO_ROOT = path.resolve(__dirname, '..', '..');
const detectLib = require(path.join(REPO_ROOT, 'cli', 'lib', 'detect.js'));
const initLib = require(path.join(REPO_ROOT, 'cli', 'lib', 'init.js'));
const CASES = JSON.parse(
  fs.readFileSync(
    path.join(REPO_ROOT, 'tests', 'fixtures', 'forge-config-cases.json'),
    'utf8',
  ),
);

test('forge constants match the shared contract', () => {
  assert.deepStrictEqual(
    { ...detectLib.FORGE_DEFAULT_HOSTS },
    CASES.default_hosts,
  );
  const caps = Object.fromEntries(
    Object.entries(detectLib.FORGE_CAPABILITIES).map(([forge, list]) => [
      forge,
      [...list].sort(),
    ]),
  );
  assert.deepStrictEqual(caps, CASES.capabilities);
});

for (const c of CASES.config_cases) {
  test(`forge config contract: ${c.name}`, () => {
    const errors = detectLib.validateForgeConfig(c.config);
    assert.strictEqual(errors.length, c.errors.length, errors.join('\n'));
    errors.forEach((message, i) =>
      assert.ok(message.includes(c.errors[i]), message),
    );
  });
}

for (const c of CASES.remote_cases) {
  test(`remote detection contract: ${c.name}`, () => {
    const got = detectLib.detectForge(c.remote, c.config);
    assert.deepStrictEqual(
      {
        forge: got.forge,
        host: got.host,
        projectPath: got.projectPath,
        source: got.source,
      },
      c.expect,
    );
  });
}

const tempDirs = [];
test.after(() => {
  for (const dir of tempDirs) fs.rmSync(dir, { recursive: true, force: true });
});

function tempRepo(remote, config) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'activeloom-forge-'));
  tempDirs.push(dir);
  execFileSync('git', ['init', '-q'], { cwd: dir });
  if (remote)
    execFileSync('git', ['remote', 'add', 'origin', remote], { cwd: dir });
  if (config !== undefined) {
    fs.writeFileSync(path.join(dir, '.activeloom-config.yml'), config);
  }
  return dir;
}

test('readForgeConfig reads scalars, quoted hosts and both list forms', () => {
  const flow = tempRepo(
    null,
    'harnesses: [claude]\nforge: gitlab   # self-managed\nforge_host: \'git.example.com:8443\'\nforge_capabilities: [scoped_labels, "required_approvals"]\n',
  );
  assert.deepStrictEqual(detectLib.readForgeConfig(flow), {
    values: {
      forge: 'gitlab',
      forge_host: 'git.example.com:8443',
      forge_capabilities: ['scoped_labels', 'required_approvals'],
    },
    errors: [],
  });

  const block = tempRepo(
    null,
    'forge: gitlab\nforge_capabilities:\n  - scoped_labels\n  - pull_mirroring\nskip_targets: []\n',
  );
  assert.deepStrictEqual(detectLib.readForgeConfig(block).values, {
    forge: 'gitlab',
    forge_capabilities: ['scoped_labels', 'pull_mirroring'],
  });

  const nested = tempRepo(null, 'harnesses:\n  claude:\n    forge: gitlab\n');
  assert.deepStrictEqual(detectLib.readForgeConfig(nested), {
    values: {},
    errors: [],
  });

  const nullCaps = tempRepo(null, 'forge: gitlab\nforge_capabilities:\n');
  assert.deepStrictEqual(detectLib.readForgeConfig(nullCaps).errors.length, 1);
});

test('capability lists allow comments, blank lines and unindented items', () => {
  const dir = tempRepo(
    null,
    'forge_capabilities: # paid\n- scoped_labels\n\n# another\n- pull_mirroring\nforge: gitlab\n',
  );
  assert.deepStrictEqual(detectLib.readForgeConfig(dir), {
    values: {
      forge: 'gitlab',
      forge_capabilities: ['scoped_labels', 'pull_mirroring'],
    },
    errors: [],
  });
});

test('readForgeConfig reads quoted and spaced keys and a BOM, as YAML does', () => {
  const dir = tempRepo(
    null,
    '\uFEFFforge : gitlab\n"forge_host": git.example.com\n\'forge_capabilities\' : [scoped_labels]\n',
  );
  assert.deepStrictEqual(detectLib.readForgeConfig(dir), {
    values: {
      forge: 'gitlab',
      forge_host: 'git.example.com',
      forge_capabilities: ['scoped_labels'],
    },
    errors: [],
  });
});

test('detectGit respects flow and indented root mappings over origin', () => {
  for (const config of [
    '{"harnesses":["claude"],"forge":"gitlab"}',
    '  harnesses: [claude]\n  forge: gitlab\n',
  ]) {
    const git = detectLib.detectGit(
      tempRepo('git@github.com:example/widget.git', config),
    );
    assert.strictEqual(git.forge, 'gitlab');
    assert.strictEqual(git.slug, null);
    assert.deepStrictEqual(git.forgeConfigErrors, []);
  }
});

test('a boolean host is invalid and cannot restore the remote slug', () => {
  const git = detectLib.detectGit(
    tempRepo(
      'git@github.com:example/widget.git',
      'forge: github\nforge_host: false\n',
    ),
  );
  assert.strictEqual(git.forge, null);
  assert.strictEqual(git.slug, null);
  assert.match(git.forgeConfigErrors[0], /forge_host/);
});

test('an unavailable interpreter cannot restore the remote slug', () => {
  const dir = tempRepo('git@github.com:example/widget.git', 'forge: gitlab\n');
  const git = detectLib.detectGit(dir, path.join(dir, 'missing-python'));
  assert.strictEqual(git.forge, null);
  assert.strictEqual(git.slug, null);
  assert.match(git.forgeConfigErrors[0], /PyYAML/);
});

test('an empty or comment-only config reads as no forge fields', () => {
  for (const text of ['', '# only a comment\n']) {
    assert.deepStrictEqual(
      detectLib.readForgeConfig(tempRepo(null, text)),
      { values: {}, errors: [] },
      JSON.stringify(text),
    );
  }
});

test('a quoted value followed by junk fails YAML parsing', () => {
  const comment = tempRepo(null, "forge: 'gitlab'   # hosted\n");
  assert.deepStrictEqual(detectLib.readForgeConfig(comment).values, {
    forge: 'gitlab',
  });
  for (const text of ["forge: 'gitlab' junk\n", 'forge: "gitlab"x\n']) {
    const { errors } = detectLib.readForgeConfig(tempRepo(null, text));
    assert.strictEqual(errors.length, 1, text);
    assert.match(errors[0], /invalid YAML/);
  }
});

test('an unreadable config is reported, not treated as absent', () => {
  const dir = tempRepo(null);
  fs.mkdirSync(path.join(dir, '.activeloom-config.yml'));
  const { values, errors } = detectLib.readForgeConfig(dir);
  assert.deepStrictEqual(values, {});
  assert.strictEqual(errors.length, 1);
  assert.match(errors[0], /^cannot read \.activeloom-config\.yml: EISDIR$/);
});

test('a comment cannot hide an invalid capability from detection', () => {
  const git = detectLib.detectGit(
    tempRepo(
      'git@gitlab.com:example/widget.git',
      'forge: gitlab\nforge_capabilities:\n  - scoped_labels\n  # another\n  - merge_trains\n',
    ),
  );
  assert.strictEqual(git.forge, null);
  assert.match(git.forgeConfigErrors[0], /has no merge_trains/);
});

test('detectGit reports forge facts for SSH, HTTPS and custom-host remotes', () => {
  const ssh = detectLib.detectGit(
    tempRepo('git@gitlab.com:example/dogfood.git'),
  );
  assert.strictEqual(ssh.forge, 'gitlab');
  assert.strictEqual(ssh.forgeHost, 'gitlab.com');
  assert.strictEqual(ssh.projectPath, 'example/dogfood');
  assert.strictEqual(ssh.forgeSource, 'remote');
  assert.strictEqual(ssh.slug, null);

  const https = detectLib.detectGit(
    tempRepo('https://github.com/example/widget.git'),
  );
  assert.strictEqual(https.forge, 'github');
  assert.strictEqual(https.slug, 'example/widget');

  const unknown = detectLib.detectGit(
    tempRepo('git@git.example.com:example/dogfood.git'),
  );
  assert.strictEqual(unknown.forge, null);

  const custom = detectLib.detectGit(
    tempRepo(
      'ssh://git@git.example.com:2222/example/team/dogfood.git',
      'harnesses: [claude]\nforge: gitlab\nforge_host: git.example.com\n',
    ),
  );
  assert.strictEqual(custom.forge, 'gitlab');
  assert.strictEqual(custom.forgeHost, 'git.example.com');
  assert.strictEqual(custom.projectPath, 'example/team/dogfood');
  assert.strictEqual(custom.forgeSource, 'config');
  assert.deepStrictEqual(custom.forgeConfigErrors, []);
});

test('detectGit fails closed on an invalid forge config', () => {
  const git = detectLib.detectGit(
    tempRepo(
      'git@gitlab.com:example/dogfood.git',
      'forge: gitlab\nforge_capabilities: [merge_trains]\n',
    ),
  );
  assert.strictEqual(git.forge, null);
  assert.strictEqual(git.forgeConfigErrors.length, 1);
  assert.match(git.forgeConfigErrors[0], /has no merge_trains/);
});

test('renderForgeBlock writes nothing for GitHub and the free tier for GitLab', () => {
  assert.strictEqual(
    initLib.renderForgeBlock({ forge: 'github', forgeHost: 'github.com' }),
    '',
  );
  assert.strictEqual(
    initLib.renderForgeBlock({ forge: null, forgeHost: null }),
    '',
  );
  const gitlab = initLib.renderForgeBlock({
    forge: 'gitlab',
    forgeHost: 'gitlab.com',
  });
  assert.match(gitlab, /^forge: gitlab$/m);
  assert.match(gitlab, /^forge_capabilities: \[\]$/m);
  assert.doesNotMatch(gitlab, /forge_host/);
  const custom = initLib.renderForgeBlock({
    forge: 'gitlab',
    forgeHost: 'git.example.com',
  });
  assert.match(custom, /^forge_host: 'git\.example\.com'$/m);
});

test('renderConfig names a GitLab project from its path and records the forge', () => {
  const body = initLib.renderConfig({
    harnesses: ['claude'],
    facts: {
      repoDir: '/tmp/checkout',
      ecosystems: [],
      packageManager: null,
      scripts: { test: null, lint: null, format: null },
      git: {
        slug: null,
        forge: 'gitlab',
        forgeHost: 'gitlab.com',
        projectPath: 'example/team/dogfood',
      },
    },
  });
  assert.match(body, /PROJECT_NAME: 'dogfood'/);
  assert.match(
    body,
    /^harnesses: \[claude\]\n\n# The forge hosting this repo/m,
  );
  assert.match(body, /^forge: gitlab$/m);
});

test('detectGit fails closed on slug when forge config overrides or errors', () => {
  const overridden = detectLib.detectGit(
    tempRepo(
      'git@github.com:example/widget.git',
      'forge: gitlab\nforge_host: git.example.com\n',
    ),
  );
  assert.strictEqual(overridden.forge, 'gitlab');
  assert.strictEqual(overridden.slug, null);

  const invalid = detectLib.detectGit(
    tempRepo(
      'git@github.com:example/widget.git',
      'forge: gitlab\nforge_capabilities: [merge_trains]\n',
    ),
  );
  assert.strictEqual(invalid.forge, null);
  assert.strictEqual(invalid.slug, null);
  assert.strictEqual(invalid.forgeConfigErrors.length, 1);
});

test('parseRemoteUrl rejects host-spoofing and query/fragment paths', () => {
  for (const remote of [
    'https://attacker.example?@gitlab.com/group/project.git',
    'https://attacker.example#@github.com/owner/repo.git',
    'https://attacker.example\\@github.com/owner/repo.git',
    'https://gitlab.com/group/project.git?private_token=secret',
    'https://gitlab.com/group/project.git#fragment',
    'git@gitlab.com:group/project.git?token=secret',
  ]) {
    assert.strictEqual(detectLib.parseRemoteUrl(remote), null, remote);
  }
});

test('readForgeConfig fails closed on indented block lines and accepts trailing comma', () => {
  const trailing = tempRepo(
    null,
    'forge: gitlab\nforge_capabilities: [scoped_labels,]\n',
  );
  assert.deepStrictEqual(detectLib.readForgeConfig(trailing), {
    values: { forge: 'gitlab', forge_capabilities: ['scoped_labels'] },
    errors: [],
  });

  const continuation = tempRepo(
    null,
    'forge: gitlab\nforge_capabilities:\n  - scoped_labels\n    unexpected\n',
  );
  const contRes = detectLib.readForgeConfig(continuation);
  assert.strictEqual(contRes.errors.length, 1);
  assert.match(contRes.errors[0], /has no scoped_labels unexpected/);

  const mapping = tempRepo(
    null,
    'forge: gitlab\nforge_capabilities:\n  scoped_labels: true\n',
  );
  const mapRes = detectLib.readForgeConfig(mapping);
  assert.strictEqual(mapRes.errors.length, 1);
  assert.match(mapRes.errors[0], /must be a list of strings/);
});

test('detectForge and renderForgeBlock fail closed on unknown or prototype forge keys', () => {
  const empty = {
    forge: null,
    host: null,
    projectPath: null,
    source: null,
    remoteMatches: false,
  };
  assert.deepStrictEqual(
    detectLib.detectForge('git@gitlab.com:a/b.git', { forge: 'bitbucket' }),
    empty,
  );
  assert.deepStrictEqual(
    detectLib.detectForge('git@gitlab.com:a/b.git', { forge: 'toString' }),
    empty,
  );
  assert.deepStrictEqual(
    detectLib.detectForge('git@gitlab.com:a/b.git', null),
    {
      forge: 'gitlab',
      host: 'gitlab.com',
      projectPath: 'a/b',
      source: 'remote',
      remoteMatches: true,
    },
  );
  assert.strictEqual(initLib.renderForgeBlock(null), '');
  assert.strictEqual(initLib.renderForgeBlock({ forge: 'toString' }), '');
  assert.strictEqual(initLib.renderForgeBlock({ forge: 'bitbucket' }), '');
});
