'use strict';

/**
 * `review-config` hands its arguments to the review-profile helper verbatim and
 * reports the helper's exit status. The helper's own contract is covered by
 * `tests/test_review_profile.py`; this file covers the CLI door onto it.
 */

const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { spawnSync } = require('node:child_process');

const REPO_ROOT = path.resolve(__dirname, '..', '..');
const { parseArgs, validateCommandArgs } = require(
  path.join(REPO_ROOT, 'cli', 'bin', 'activeloom.js'),
);
const { reviewConfig, HELPER } = require(
  path.join(REPO_ROOT, 'cli', 'lib', 'review-config.js'),
);

test('arguments after review-config pass through untouched', () => {
  const argv = [
    '--python',
    'python3.12',
    'review-config',
    'set',
    '--repo',
    'example/project',
    'claude.effort=high',
  ];
  const opts = parseArgs(argv);
  assert.strictEqual(opts.command, 'review-config');
  assert.strictEqual(opts.python, 'python3.12');
  assert.deepStrictEqual(opts.positionals, [
    'set',
    '--repo',
    'example/project',
    'claude.effort=high',
  ]);
  assert.strictEqual(validateCommandArgs(opts, argv), null);
});

test('options that review-config cannot apply are still rejected', () => {
  const argv = ['--sync', 'review-config', 'show'];
  const opts = parseArgs(argv);
  assert.match(validateCommandArgs(opts, argv), /does not accept --sync/);
});

test('option values matching review-config do not hide global options', () => {
  for (const flag of ['--python', '--ref', '--upstream-dir']) {
    const argv = [
      flag,
      'review-config',
      '--dry-run',
      'review-config',
      'set',
      'codex.effort=low',
    ];
    const opts = parseArgs(argv);
    assert.match(validateCommandArgs(opts, argv), /does not accept --dry-run/);
  }
});

test('a rejected dry-run cannot create a review profile', () => {
  const scratch = fs.mkdtempSync(path.join(os.tmpdir(), 'activeloom-dry-run-'));
  const profile = path.join(scratch, 'profile.json');
  try {
    const result = spawnSync(
      process.execPath,
      [
        path.join(REPO_ROOT, 'cli', 'bin', 'activeloom.js'),
        '--upstream-dir',
        REPO_ROOT,
        '--ref',
        'review-config',
        '--dry-run',
        'review-config',
        'init',
        '--accept-defaults',
      ],
      {
        env: { ...process.env, ACTIVELOOM_REVIEW_PROFILE: profile },
        encoding: 'utf8',
      },
    );
    assert.strictEqual(result.status, 2);
    assert.match(result.stderr, /does not accept --dry-run/);
    assert.strictEqual(fs.existsSync(profile), false);
  } finally {
    fs.rmSync(scratch, { recursive: true, force: true });
  }
});

test('the helper receives the arguments and its exit status is returned', () => {
  const calls = [];
  const status = reviewConfig({
    upstreamDir: REPO_ROOT,
    python: 'python3',
    helperArgs: ['order', '--tier', 'deep'],
    spawn: (file, args, options) => {
      calls.push({ file, args, options });
      return { status: 3 };
    },
  });
  assert.strictEqual(status, 3);
  assert.deepStrictEqual(calls[0].args, [
    '-I',
    path.join(REPO_ROOT, HELPER),
    'order',
    '--tier',
    'deep',
  ]);
  assert.deepStrictEqual(calls[0].options, { stdio: 'inherit' });
});

test('with no arguments the helper prints its usage', () => {
  let received;
  reviewConfig({
    upstreamDir: REPO_ROOT,
    python: 'python3',
    helperArgs: [],
    spawn: (file, args) => {
      received = args;
      return { status: 0 };
    },
  });
  assert.deepStrictEqual(received.slice(2), ['--help']);
});

test('an upstream without the helper is reported, not silently skipped', () => {
  const empty = fs.mkdtempSync(path.join(os.tmpdir(), 'activeloom-upstream-'));
  try {
    assert.throws(
      () =>
        reviewConfig({ upstreamDir: empty, python: 'python3', helperArgs: [] }),
      /does not ship/,
    );
  } finally {
    fs.rmSync(empty, { recursive: true, force: true });
  }
});

test('the real helper refuses to resolve settings before setup', () => {
  const home = fs.mkdtempSync(path.join(os.tmpdir(), 'activeloom-profile-'));
  const previous = process.env.ACTIVELOOM_REVIEW_PROFILE;
  process.env.ACTIVELOOM_REVIEW_PROFILE = path.join(
    home,
    'review-profile.json',
  );
  try {
    const status = reviewConfig({
      upstreamDir: REPO_ROOT,
      python: 'python3',
      helperArgs: ['resolve', '--engine', 'claude'],
      spawn: (file, args) => {
        const env = { ...process.env };
        delete env.ACTIVELOOM_REVIEW_MODEL;
        delete env.ACTIVELOOM_REVIEW_EFFORT;
        return require('node:child_process').spawnSync(file, args, {
          encoding: 'utf8',
          env,
        });
      },
    });
    assert.strictEqual(status, 3);
  } finally {
    if (previous === undefined) delete process.env.ACTIVELOOM_REVIEW_PROFILE;
    else process.env.ACTIVELOOM_REVIEW_PROFILE = previous;
    fs.rmSync(home, { recursive: true, force: true });
  }
});

// --- agy-enable: the wrapper refuses it; the helper owns enablement --------
//
// Every case below runs in a temporary home with a temporary profile. A copy
// of the helper with the agy policy turned on stands in for the activated
// helper; nothing reads a real profile, agy setting or credential.

const { agyEnableRefusal, agyPolicyActive } = require(
  path.join(REPO_ROOT, 'cli', 'lib', 'review-config.js'),
);
const BIN = path.join(REPO_ROOT, 'cli', 'bin', 'activeloom.js');
const PLANS = ['consumer', 'api-key', 'adc', 'business-sign-in'];
const FAKE_KEY = 'fake-gemini-key-for-tests';

/** A temporary upstream whose helper copy has the agy policy on (schema 7). */
function activeUpstream(dir) {
  const source = path.join(REPO_ROOT, path.dirname(HELPER));
  const target = path.join(dir, path.dirname(HELPER));
  fs.mkdirSync(target, { recursive: true });
  let text = fs.readFileSync(path.join(source, 'review-profile.py'), 'utf8');
  for (const [off, on] of [
    ['\nAGY_POLICY_ACTIVE = False\n', '\nAGY_POLICY_ACTIVE = True\n'],
    ['\nSCHEMA_VERSION = 6\n', '\nSCHEMA_VERSION = 7\n'],
  ]) {
    assert.strictEqual(text.split(off).length, 2, off);
    text = text.replace(off, on);
  }
  fs.writeFileSync(path.join(target, 'review-profile.py'), text);
  const defaults = JSON.parse(
    fs.readFileSync(path.join(source, 'review-profile.defaults.json'), 'utf8'),
  );
  defaults.schema_version = 7;
  fs.writeFileSync(
    path.join(target, 'review-profile.defaults.json'),
    JSON.stringify(defaults),
  );
  // The CLI accepts --upstream-dir only for a directory shaped like a checkout.
  fs.mkdirSync(path.join(dir, 'scripts'));
  fs.writeFileSync(path.join(dir, 'scripts', 'sync-targets.yml'), '');
  return dir;
}

/** A scratch home, profile path and policy-on upstream, removed afterwards. */
function scratchSetup(t) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'activeloom-agy-cli-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const home = path.join(root, 'home');
  fs.mkdirSync(home);
  const profile = path.join(root, 'profile', 'review-profile.json');
  const upstream = activeUpstream(path.join(root, 'upstream'));
  // No inherited agy selector, key or profile reaches a child.
  const env = {
    PATH: process.env.PATH,
    HOME: home,
    ACTIVELOOM_REVIEW_PROFILE: profile,
    NO_COLOR: '1',
  };
  return { root, home, profile, upstream, env };
}

/** Route the scratch environment to the sign-in the plan expects, or not. */
function route(setup, plan, matching) {
  const env = { ...setup.env };
  const settings = path.join(setup.home, '.gemini', 'antigravity-cli');
  fs.rmSync(settings, { recursive: true, force: true });
  const select = matching ? plan : plan === 'adc' ? 'none' : 'adc';
  if (select === 'api-key') {
    fs.mkdirSync(settings, { recursive: true });
    fs.writeFileSync(
      path.join(settings, 'settings.json'),
      '{"modelProvider": "gemini"}',
    );
    env.GEMINI_API_KEY = FAKE_KEY;
  } else if (select === 'adc') {
    env.AGY_ADC_AUTH = 'true';
  }
  return env;
}

const PTY_DRIVER = String.raw`
import json, os, pty, select, subprocess, sys, time
answer, argv = sys.argv[1], sys.argv[3:]
master, slave = pty.openpty()
process = subprocess.Popen(argv, stdin=slave, stdout=slave, stderr=slave,
                           start_new_session=True)
os.close(slave)
output, answered, deadline = b"", False, time.monotonic() + 30
try:
    while time.monotonic() < deadline:
        if not select.select([master], [], [], 0.1)[0]:
            if process.poll() is not None:
                break
            continue
        try:
            chunk = os.read(master, 4096)
        except OSError:
            break
        if not chunk:
            break
        output += chunk
        if not answered and output.endswith(b"\n> "):
            os.write(master, answer.encode() + b"\n")
            answered = True
    status = process.wait(timeout=10)
finally:
    if process.poll() is None:
        process.kill()
        process.wait()
    os.close(master)
print(json.dumps({"status": status, "prompted": answered,
                  "output": output.decode(errors="replace")}))
`;

/** Run argv with a terminal on all three streams, typing answer at `> `. */
function inTerminal(setup, argv, env, answer = '') {
  const driver = path.join(setup.root, 'pty-driver.py');
  fs.writeFileSync(driver, PTY_DRIVER);
  const run = spawnSync('python3', ['-I', driver, answer, '--', ...argv], {
    env,
    encoding: 'utf8',
    timeout: 60_000,
  });
  assert.strictEqual(run.status, 0, run.stderr);
  return JSON.parse(run.stdout);
}

/** Run the real helper copy without a terminal. */
function helper(setup, args, env = setup.env) {
  return spawnSync(
    'python3',
    ['-I', path.join(setup.upstream, HELPER), ...args],
    { env, encoding: 'utf8' },
  );
}

const stored = (setup) =>
  fs.existsSync(setup.profile)
    ? JSON.parse(fs.readFileSync(setup.profile, 'utf8'))
    : null;

/** An interpreter that records that it started, then fails. */
function recordingPython(setup) {
  const marker = path.join(setup.root, 'helper-started');
  const fake = path.join(setup.root, 'fake-python');
  fs.writeFileSync(fake, `#!/bin/sh\ntouch '${marker}'\nexit 0\n`, {
    mode: 0o755,
  });
  return { fake, marker };
}

test('agy-enable is recognised however the helper would read it', () => {
  for (const args of [
    ['agy-enable', '--plan', 'consumer'],
    ['agy-enable'],
    ['--', 'agy-enable', '--plan', 'adc'],
    ['-h', 'agy-enable'],
    ['agy-enab', '--plan', 'api-key'],
    ['--python', 'python3', 'agy-enable', '--plan', 'adc'],
    // Every argument goes to the helper, so a flag's possible value is checked.
    ['--ref', 'agy-enable', '--plan', 'adc'],
    ['--upstream-dir', 'x', 'agy-enable'],
    ['--plan', 'consumer', 'agy-enable'],
  ]) {
    assert.match(
      agyEnableRefusal(args),
      /does not run agy-enable/,
      args.join(' '),
    );
  }
  for (const args of [
    [],
    ['show'],
    ['agy-check', '--'],
    ['agy-check', '--', '-p', 'agy-enable'],
    ['init', '--from-file', 'agy-enable'],
    ['agy-notice'],
    ['agy-'],
    ['set', 'agy.plan=consumer'],
    ['order', '--tier', 'deep'],
  ]) {
    assert.strictEqual(agyEnableRefusal(args), null, args.join(' '));
  }
});

test('the refusal names the installed helper and calls itself a convenience guard', () => {
  const message = agyEnableRefusal(['agy-enable', '--plan', 'consumer']);
  assert.ok(message.includes(`python3 ${HELPER} agy-enable --plan <plan>`));
  assert.match(message, /\.codex\/ or \.agents\//);
  assert.match(message, /\.gemini\/antigravity-cli\/\s+in your home/);
  assert.match(message, /convenience guard, not\s+a security boundary/);
  // The typed plan is not echoed back.
  assert.doesNotMatch(message, /consumer/);
});

test('reviewConfig refuses agy-enable without starting the helper', (t) => {
  const lines = [];
  t.mock.method(process.stderr, 'write', (line) => lines.push(line));
  let started = false;
  const status = reviewConfig({
    upstreamDir: REPO_ROOT,
    python: 'python3',
    helperArgs: ['agy-enable', '--plan', 'business-sign-in'],
    spawn: () => {
      started = true;
      return { status: 0 };
    },
  });
  t.mock.restoreAll();
  assert.strictEqual(status, 1);
  assert.strictEqual(started, false);
  assert.match(lines.join(''), /does not run agy-enable/);
});

test('the CLI refuses agy-enable in a terminal, after wrapper options, before the helper starts', (t) => {
  const setup = scratchSetup(t);
  const { fake, marker } = recordingPython(setup);
  for (const plan of PLANS) {
    for (const wrapperOptions of [
      ['--python', fake, '--upstream-dir', setup.upstream],
      ['--upstream-dir', setup.upstream, '--ref', 'local', '--python', fake],
    ]) {
      const result = inTerminal(
        setup,
        [
          process.execPath,
          BIN,
          ...wrapperOptions,
          'review-config',
          'agy-enable',
          '--plan',
          plan,
        ],
        route(setup, plan, true),
        `enable automated agy on ${plan}`,
      );
      assert.strictEqual(result.status, 1, result.output);
      assert.strictEqual(result.prompted, false);
      assert.match(result.output, /does not run agy-enable/);
      assert.match(result.output, /convenience guard/);
      assert.strictEqual(fs.existsSync(marker), false);
      assert.strictEqual(stored(setup), null);
    }
  }
});

test('the CLI refuses agy-enable before it fetches upstream content', (t) => {
  const setup = scratchSetup(t);
  const missing = path.join(setup.root, 'no-such-upstream');
  const result = spawnSync(
    process.execPath,
    [
      BIN,
      '--upstream-dir',
      missing,
      'review-config',
      'agy-enable',
      '--plan',
      'adc',
    ],
    { encoding: 'utf8', env: setup.env },
  );
  assert.strictEqual(result.status, 1);
  assert.match(result.stderr, /does not run agy-enable/);
  assert.doesNotMatch(result.stderr, /no-such-upstream/);
});

// An older wrapper forwarded every argument and let the helper inherit the
// terminal. This frozen copy of that pass-through shows the new helper still
// demands the typed confirmation and the route checks on that path.
const OLD_WRAPPER = String.raw`
'use strict';
const path = require('node:path');
const { spawnSync } = require('node:child_process');
const [upstreamDir, ...helperArgs] = process.argv.slice(2);
const helper = path.join(upstreamDir, '.claude', 'skills', 'review-setup',
  'scripts', 'review-profile.py');
const run = spawnSync('python3', ['-I', helper, ...helperArgs],
  { stdio: 'inherit' });
process.exitCode = typeof run.status === 'number' ? run.status : 1;
`;

function oldWrapper(setup) {
  const file = path.join(setup.root, 'old-wrapper.js');
  fs.writeFileSync(file, OLD_WRAPPER);
  return (...helperArgs) => [
    process.execPath,
    file,
    setup.upstream,
    ...helperArgs,
  ];
}

/** A first profile with no agy answer, made through the helper itself. */
function firstProfile(setup) {
  const init = helper(setup, ['init', '--accept-defaults']);
  assert.strictEqual(init.status, 0, init.stderr);
  const document = stored(setup);
  assert.strictEqual(document.agy, undefined);
  return document;
}

test('an older pass-through wrapper still needs the typed phrase for every plan', (t) => {
  const setup = scratchSetup(t);
  const forward = oldWrapper(setup);
  const before = firstProfile(setup);
  for (const plan of PLANS) {
    const wrong = plan === 'adc' ? 'api-key' : 'adc';
    const result = inTerminal(
      setup,
      forward('agy-enable', '--plan', plan),
      route(setup, plan, true),
      `enable automated agy on ${wrong}`,
    );
    assert.strictEqual(result.status, 1, result.output);
    assert.strictEqual(
      result.prompted,
      true,
      'the helper asked for the phrase',
    );
    assert.match(
      result.output,
      /the phrase did not match; nothing was changed/,
    );
    assert.deepStrictEqual(stored(setup), before);
  }
  // Consumer also needs the risk acknowledgement in the phrase.
  const partial = inTerminal(
    setup,
    forward('agy-enable', '--plan', 'consumer'),
    route(setup, 'consumer', true),
    'enable automated agy on consumer',
  );
  assert.strictEqual(partial.status, 1, partial.output);
  assert.strictEqual(partial.prompted, true, 'the helper asked for the phrase');
  assert.match(partial.output, /the phrase did not match; nothing was changed/);
  assert.deepStrictEqual(stored(setup), before);
});

test('an older pass-through wrapper still meets the route checks for every plan', (t) => {
  const setup = scratchSetup(t);
  const forward = oldWrapper(setup);
  const before = firstProfile(setup);
  for (const plan of PLANS) {
    const phrase =
      plan === 'consumer'
        ? 'enable automated agy on consumer and accept the risk'
        : `enable automated agy on ${plan}`;
    const result = inTerminal(
      setup,
      forward('agy-enable', '--plan', plan),
      route(setup, plan, false),
      phrase,
    );
    assert.notStrictEqual(result.status, 0, result.output);
    assert.strictEqual(result.prompted, false, 'blocked before the phrase');
    assert.match(result.output, /agy-enable blocked/);
    assert.ok(!result.output.includes(FAKE_KEY));
    assert.deepStrictEqual(stored(setup), before);
  }
  // api-key with the provider but an empty key is still blocked.
  const env = route(setup, 'api-key', true);
  env.GEMINI_API_KEY = ' ';
  const empty = inTerminal(
    setup,
    forward('agy-enable', '--plan', 'api-key'),
    env,
    'enable automated agy on api-key',
  );
  assert.notStrictEqual(empty.status, 0, empty.output);
  assert.strictEqual(empty.prompted, false);
  assert.deepStrictEqual(stored(setup), before);
});

test('through an older wrapper only the confirmed plan is saved, with risk_ack only for consumer', (t) => {
  const setup = scratchSetup(t);
  const forward = oldWrapper(setup);
  firstProfile(setup);
  for (const plan of PLANS) {
    const phrase =
      plan === 'consumer'
        ? 'enable automated agy on consumer and accept the risk'
        : `enable automated agy on ${plan}`;
    const result = inTerminal(
      setup,
      forward('agy-enable', '--plan', plan),
      route(setup, plan, true),
      phrase,
    );
    assert.strictEqual(result.status, 0, result.output);
    assert.strictEqual(result.prompted, true);
    const { agy } = stored(setup);
    assert.strictEqual(agy.plan, plan);
    assert.strictEqual(agy.orchestration, 'automated');
    assert.strictEqual('risk_ack' in agy, plan === 'consumer');
    assert.ok(!result.output.includes(FAKE_KEY));
  }
});

test('other review-config commands pass through and none can save automated', (t) => {
  const setup = scratchSetup(t);
  const cli = (...args) =>
    spawnSync(
      process.execPath,
      [BIN, '--upstream-dir', setup.upstream, 'review-config', ...args],
      { encoding: 'utf8', env: setup.env },
    );

  const init = cli('init', '--accept-defaults');
  assert.strictEqual(init.status, 0, init.stderr);
  assert.match(
    init.stderr,
    /the agy policy is unanswered, so agy stays blocked/,
  );
  assert.strictEqual(stored(setup).agy, undefined);

  const notice = cli('agy-notice');
  assert.strictEqual(notice.status, 0, notice.stderr);
  assert.match(notice.stdout, /agy policy notice/);

  const check = cli('agy-check', '--');
  assert.strictEqual(check.status, 3);
  assert.deepStrictEqual(JSON.parse(check.stdout), {
    decision: 'blocked',
    reason: 'unanswered',
  });

  const plan = cli('set', 'agy.plan=business-sign-in');
  assert.strictEqual(plan.status, 0, plan.stderr);
  assert.deepStrictEqual(stored(setup).agy, {
    plan: 'business-sign-in',
    orchestration: 'manual',
  });
  const before = stored(setup);

  for (const args of [
    ['set', 'agy.orchestration=automated'],
    ['set', 'agy.plan=consumer', 'agy.orchestration=automated'],
    ['set', '--repo', 'example/project', 'agy.orchestration=automated'],
  ]) {
    const result = cli(...args);
    assert.notStrictEqual(result.status, 0, args.join(' '));
    assert.deepStrictEqual(stored(setup), before, args.join(' '));
  }

  const source = path.join(setup.root, 'automated.json');
  fs.writeFileSync(
    source,
    JSON.stringify({
      ...before,
      agy: { plan: 'adc', orchestration: 'automated' },
    }),
  );
  const imported = cli('init', '--replace', '--from-file', source);
  assert.strictEqual(imported.status, 1, imported.stderr);
  assert.match(imported.stderr, /only agy-enable/);
  assert.deepStrictEqual(stored(setup), before);
});

test('a terminal does not let set save automated through the CLI', (t) => {
  const setup = scratchSetup(t);
  firstProfile(setup);
  const before = stored(setup);
  const result = inTerminal(
    setup,
    [
      process.execPath,
      BIN,
      '--upstream-dir',
      setup.upstream,
      'review-config',
      'set',
      'agy.orchestration=automated',
    ],
    route(setup, 'adc', true),
  );
  assert.strictEqual(result.status, 1, result.output);
  assert.match(result.output, /only agy-enable/);
  assert.deepStrictEqual(stored(setup), before);
});

test('agyPolicyActive skips the helper if it cannot isolate the probe', (t) => {
  t.mock.method(fs, 'mkdtempSync', () => {
    throw new Error('temporary directory unavailable');
  });
  assert.strictEqual(
    agyPolicyActive({
      upstreamDir: REPO_ROOT,
      python: 'python3',
      spawn: assert.fail,
    }),
    false,
  );
});

test('agyPolicyActive keeps its answer if it cannot remove the probe home', (t) => {
  const setup = scratchSetup(t);
  const removed = [];
  t.mock.method(fs, 'rmSync', (target) => {
    removed.push(target);
    throw new Error('directory busy');
  });
  let active;
  try {
    active = agyPolicyActive({
      upstreamDir: setup.upstream,
      python: 'python3',
    });
  } finally {
    t.mock.restoreAll();
    for (const target of removed)
      fs.rmSync(target, { recursive: true, force: true });
  }
  assert.strictEqual(active, true);
  assert.strictEqual(removed.length, 1);
});

test('agyPolicyActive asks the helper, never the real profile', (t) => {
  const setup = scratchSetup(t);
  assert.strictEqual(
    agyPolicyActive({ upstreamDir: REPO_ROOT, python: 'python3' }),
    false,
  );
  assert.strictEqual(
    agyPolicyActive({ upstreamDir: setup.upstream, python: 'python3' }),
    true,
  );
  assert.strictEqual(
    agyPolicyActive({ upstreamDir: setup.root, python: 'python3' }),
    false,
  );
  assert.strictEqual(
    agyPolicyActive({ upstreamDir: setup.upstream, python: '/bin/true' }),
    false,
  );
  let seen;
  agyPolicyActive({
    upstreamDir: setup.upstream,
    python: 'python3',
    spawn: (file, args, options) => {
      seen = { args, env: options.env };
      return { stdout: '{"decision": "policy-inactive"}\n' };
    },
  });
  assert.deepStrictEqual(seen.args.slice(2), ['agy-check', '--']);
  assert.deepStrictEqual(Object.keys(seen.env).sort(), [
    'ACTIVELOOM_REVIEW_PROFILE',
    'HOME',
    'PATH',
  ]);
  assert.notStrictEqual(seen.env.HOME, os.homedir());
  assert.ok(seen.env.ACTIVELOOM_REVIEW_PROFILE.startsWith(os.tmpdir()));
});
