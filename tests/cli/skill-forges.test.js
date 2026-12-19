'use strict';

/**
 * GitHub-only skills (scripts/skill-forges.txt, ADR 0022): `add` and `init`
 * skip them for a repository on GitLab and install them otherwise.
 */

const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { execFileSync, spawnSync } = require('node:child_process');

const REPO_ROOT = path.resolve(__dirname, '..', '..');
const addLib = require(path.join(REPO_ROOT, 'cli', 'lib', 'add.js'));
const initLib = require(path.join(REPO_ROOT, 'cli', 'lib', 'init.js'));

const GITHUB_ONLY = [
  'actions-usage-audit',
  'copilot-review',
  'pr-stats',
  'reviewit',
];

function tmp(prefix) {
  return fs.mkdtempSync(path.join(os.tmpdir(), prefix));
}

function facts({ repoDir = '/tmp/consumer', homeDir, forge = null } = {}) {
  return {
    repoDir,
    homeDir,
    harnesses: ['claude', 'codex', 'gemini'].map((id) => ({
      id,
      root: { claude: '.claude', codex: '.codex', gemini: '.agents' }[id],
      inRepo: false,
      onMachine: false,
      cliInstalled: false,
    })),
    packageManager: null,
    ecosystems: [],
    scripts: { test: null, lint: null, format: null },
    git: {
      inRepo: true,
      remote: null,
      slug: null,
      projectPath: forge === 'gitlab' ? 'example/dogfood' : null,
      defaultBranch: null,
      ghAuthenticated: false,
      forge,
      forgeHost: forge === 'gitlab' ? 'gitlab.example.com' : null,
      forgeSource: forge ? 'config' : null,
      forgeConfigErrors: [],
    },
    hasWorkflows: false,
    hasConfig: false,
  };
}

/** An upstream tree shipping one GitHub-only skill and two portable ones. */
function upstreamTree() {
  const upstream = tmp('activeloom-up-');
  for (const name of ['gh-only', 'portable', 'needs-gh']) {
    const dir = path.join(upstream, '.claude', 'skills', name);
    fs.mkdirSync(dir, { recursive: true });
    fs.writeFileSync(path.join(dir, 'SKILL.md'), `# ${name}\n`);
  }
  fs.mkdirSync(path.join(upstream, 'scripts'));
  fs.writeFileSync(
    path.join(upstream, 'scripts', 'skill-forges.txt'),
    '# comment\ngh-only: github\n',
  );
  fs.writeFileSync(
    path.join(upstream, 'scripts', 'skill-requires.txt'),
    'needs-gh: gh-only\n',
  );
  return upstream;
}

async function captured(t, fn) {
  const out = [];
  t.mock.method(console, 'log', (line) => out.push(String(line)));
  t.mock.method(console, 'error', (line) => out.push(String(line)));
  try {
    return { status: await fn(), output: out.join('\n') };
  } finally {
    t.mock.restoreAll();
  }
}

test('this repository declares the GitHub-only skills', () => {
  const declared = addLib.readSkillForges(REPO_ROOT);
  assert.deepStrictEqual([...declared.keys()].sort(), GITHUB_ONLY);
  for (const forges of declared.values()) {
    assert.deepStrictEqual(forges, ['github']);
  }
});

test('readSkillForges tolerates a missing file and refuses a malformed one', () => {
  const upstream = tmp('activeloom-up-');
  try {
    assert.deepStrictEqual(addLib.readSkillForges(upstream), new Map());
    fs.mkdirSync(path.join(upstream, 'scripts'));
    const file = path.join(upstream, 'scripts', 'skill-forges.txt');
    for (const [text, pattern] of [
      ['reviewit\n', /expected `<skill>: <forge \.\.\.>`/],
      ['reviewit:\n', /must name forges/],
      ['reviewit: bitbucket\n', /unknown: bitbucket/],
      ['reviewit: github\nreviewit: gitlab\n', /listed more than once/],
    ]) {
      fs.writeFileSync(file, text);
      assert.throws(() => addLib.readSkillForges(upstream), pattern);
    }
  } finally {
    fs.rmSync(upstream, { recursive: true, force: true });
  }
});

test('runsOnForge restricts only a listed skill on another detected forge', () => {
  const forges = new Map([['gh-only', ['github']]]);
  assert.strictEqual(addLib.runsOnForge('gh-only', forges, 'gitlab'), false);
  assert.strictEqual(addLib.runsOnForge('gh-only', forges, 'github'), true);
  assert.strictEqual(addLib.runsOnForge('gh-only', forges, null), true);
  assert.strictEqual(addLib.runsOnForge('portable', forges, 'gitlab'), true);
});

test('add skips a requested GitHub-only skill on GitLab and fails', async (t) => {
  const upstream = upstreamTree();
  const home = tmp('activeloom-home-');
  try {
    const { status, output } = await captured(t, () =>
      addLib.add({
        skills: ['gh-only', 'portable'],
        upstreamDir: upstream,
        facts: facts({ homeDir: home, forge: 'gitlab' }),
        harnesses: ['claude'],
        dryRun: false,
        force: false,
      }),
    );
    assert.strictEqual(status, 1);
    assert.match(
      output,
      /skipped "gh-only" — it runs on github only, and this repository is on gitlab/,
    );
    assert.ok(
      fs.existsSync(path.join(home, '.claude/skills/portable/SKILL.md')),
    );
    assert.ok(!fs.existsSync(path.join(home, '.claude/skills/gh-only')));
  } finally {
    fs.rmSync(upstream, { recursive: true, force: true });
    fs.rmSync(home, { recursive: true, force: true });
  }
});

test('add does not pull a GitHub-only skill in as a dependency on GitLab', async (t) => {
  const upstream = upstreamTree();
  const home = tmp('activeloom-home-');
  try {
    const { status, output } = await captured(t, () =>
      addLib.add({
        skills: ['needs-gh'],
        upstreamDir: upstream,
        facts: facts({ homeDir: home, forge: 'gitlab' }),
        harnesses: ['claude'],
        dryRun: false,
        force: false,
      }),
    );
    assert.strictEqual(status, 0);
    assert.match(output, /skipped "gh-only" \(required by needs-gh\)/);
    assert.ok(
      fs.existsSync(path.join(home, '.claude/skills/needs-gh/SKILL.md')),
    );
    assert.ok(!fs.existsSync(path.join(home, '.claude/skills/gh-only')));
  } finally {
    fs.rmSync(upstream, { recursive: true, force: true });
    fs.rmSync(home, { recursive: true, force: true });
  }
});

test('add warns once when a GitHub-only skill is both requested and required on GitLab', async (t) => {
  const upstream = upstreamTree();
  const home = tmp('activeloom-home-');
  try {
    const { status, output } = await captured(t, () =>
      addLib.add({
        skills: ['needs-gh', 'gh-only'],
        upstreamDir: upstream,
        facts: facts({ homeDir: home, forge: 'gitlab' }),
        harnesses: ['claude'],
        dryRun: false,
        force: false,
      }),
    );
    assert.strictEqual(status, 1);
    const matches = output.match(/skipped "gh-only"/g) || [];
    assert.strictEqual(matches.length, 1, output);
    assert.doesNotMatch(output, /required by needs-gh/);
  } finally {
    fs.rmSync(upstream, { recursive: true, force: true });
    fs.rmSync(home, { recursive: true, force: true });
  }
});

for (const forge of ['github', null]) {
  test(`add installs GitHub-only skills when the forge is ${forge}`, async (t) => {
    const upstream = upstreamTree();
    const home = tmp('activeloom-home-');
    try {
      const { status } = await captured(t, () =>
        addLib.add({
          skills: ['needs-gh'],
          upstreamDir: upstream,
          facts: facts({ homeDir: home, forge }),
          harnesses: ['claude'],
          dryRun: false,
          force: false,
        }),
      );
      assert.strictEqual(status, 0);
      assert.ok(
        fs.existsSync(path.join(home, '.claude/skills/gh-only/SKILL.md')),
      );
    } finally {
      fs.rmSync(upstream, { recursive: true, force: true });
      fs.rmSync(home, { recursive: true, force: true });
    }
  });
}

test('add lists only the skills that run on the repository forge', async (t) => {
  const upstream = upstreamTree();
  try {
    const { status, output } = await captured(t, () =>
      addLib.add({
        skills: [],
        upstreamDir: upstream,
        facts: facts({ homeDir: '/tmp/home', forge: 'gitlab' }),
        harnesses: ['claude'],
        dryRun: true,
        force: false,
      }),
    );
    assert.strictEqual(status, 0);
    assert.doesNotMatch(output, /^\s*[•·-]?\s*gh-only$/m);
    assert.match(output, /portable/);
    assert.match(
      output,
      /Not listed, because this repository is on gitlab: gh-only\./,
    );
  } finally {
    fs.rmSync(upstream, { recursive: true, force: true });
  }
});

test('add CLI honors configured GitLab without an origin', (t) => {
  const repo = tmp('activeloom-consumer-');
  t.after(() => fs.rmSync(repo, { recursive: true, force: true }));
  execFileSync('git', ['init', '-q', repo]);
  const config = path.join(repo, '.activeloom-config.yml');
  const run = (...extra) =>
    spawnSync(
      process.execPath,
      [
        path.join(REPO_ROOT, 'cli/bin/activeloom.js'),
        'add',
        'copilot-review',
        '--upstream-dir',
        REPO_ROOT,
        '--harness',
        'claude',
        '--dry-run',
        ...extra,
      ],
      { cwd: repo, encoding: 'utf8', env: { ...process.env, HOME: repo } },
    );
  const plain = run('--python', path.join(repo, 'missing-python'));
  assert.strictEqual(plain.status, 0, plain.stderr);
  assert.match(plain.stdout, /would install copilot-review/);
  fs.writeFileSync(config, 'forge: gitlab\n');
  const gitlab = run();
  assert.strictEqual(gitlab.status, 1);
  assert.match(gitlab.stdout + gitlab.stderr, /repository is on gitlab/);
  fs.writeFileSync(config, 'forge: invalid\n');
  const invalid = run();
  assert.strictEqual(invalid.status, 1);
  assert.match(invalid.stderr, /invalid forge configuration/);
});

/** A consumer git checkout and an upstream that syncs one GitHub-only skill. */
function initFixture() {
  const upstream = tmp('activeloom-up-');
  fs.mkdirSync(path.join(upstream, 'scripts'));
  fs.copyFileSync(
    path.join(REPO_ROOT, 'scripts', 'sync-engine.py'),
    path.join(upstream, 'scripts', 'sync-engine.py'),
  );
  fs.writeFileSync(
    path.join(upstream, 'scripts', 'skill-forges.txt'),
    'gh-only: github\n',
  );
  const targets = [];
  for (const name of ['gh-only', 'portable']) {
    const rel = `.claude/skills/${name}/SKILL.md`;
    fs.mkdirSync(path.dirname(path.join(upstream, rel)), { recursive: true });
    fs.writeFileSync(path.join(upstream, rel), `# ${name}\n`);
    targets.push(
      `      - source: ${rel}\n        destination: ${rel}\n        substitutions: []\n`,
    );
  }
  for (const rel of [
    '.github/workflows/dco.yml',
    '.github/workflows/review-glance-label.yml',
  ]) {
    fs.mkdirSync(path.dirname(path.join(upstream, rel)), { recursive: true });
    fs.writeFileSync(path.join(upstream, rel), 'name: x\n');
  }
  fs.writeFileSync(
    path.join(upstream, 'scripts', 'sync-targets.yml'),
    'harnesses:\n  claude:\n    root: .claude\n    targets:\n' +
      targets.join('') +
      'shared:\n  targets:\n' +
      '    - source: .github/workflows/dco.yml\n      destination: .github/workflows/dco.yml\n      substitutions: []\n' +
      '    - source: .github/workflows/review-glance-label.yml\n      destination: .github/workflows/review-glance-label.yml\n      substitutions: []\n',
  );
  const repo = tmp('activeloom-consumer-');
  return { upstream, repo };
}

for (const [forge, installed] of [
  ['gitlab', false],
  ['github', true],
  [null, true],
]) {
  test(`init ${installed ? 'installs' : 'skips'} GitHub-only skills when the forge is ${forge}`, async (t) => {
    const { upstream, repo } = initFixture();
    try {
      const { status, output } = await captured(t, () =>
        initLib.init({
          upstreamDir: upstream,
          ref: 'local',
          facts: facts({ repoDir: repo, homeDir: '/tmp/home', forge }),
          harnesses: ['claude'],
          sync: false,
          app: false,
          dryRun: false,
          assumeYes: true,
          force: false,
          python: 'python3',
          baseBranch: undefined,
          upstreamRepo: 'example/upstream',
          agyPolicyProbe: () => false,
        }),
      );
      assert.strictEqual(status, 0, output);
      const config = fs.readFileSync(
        path.join(repo, '.activeloom-config.yml'),
        'utf8',
      );
      assert.strictEqual(/^forge: gitlab$/m.test(config), forge === 'gitlab');
      assert.ok(
        fs.existsSync(path.join(repo, '.claude/skills/portable/SKILL.md')),
      );
      assert.strictEqual(
        fs.existsSync(path.join(repo, '.claude/skills/gh-only/SKILL.md')),
        installed,
      );
    } finally {
      fs.rmSync(upstream, { recursive: true, force: true });
      fs.rmSync(repo, { recursive: true, force: true });
    }
  });
}
