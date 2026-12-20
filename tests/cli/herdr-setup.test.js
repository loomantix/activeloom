'use strict';

/**
 * The CLI door onto herdr/recommended-setup.py: when the offer runs, what it
 * is passed, and when `add` / `init` leave it out. The helper's own contract
 * is covered by tests/test_herdr_recommended_setup.py.
 */

const test = require('node:test');
const assert = require('node:assert');
const path = require('node:path');

const REPO_ROOT = path.resolve(__dirname, '..', '..');
const { parseArgs, validateCommandArgs } = require(
  path.join(REPO_ROOT, 'cli', 'bin', 'activeloom.js'),
);
const { offerHerdrSetup, maybeOfferHerdrSetup, HELPER } = require(
  path.join(REPO_ROOT, 'cli', 'lib', 'herdr-setup.js'),
);

function quietly(t) {
  const out = [];
  t.mock.method(console, 'log', (line) => out.push(String(line)));
  t.mock.method(console, 'error', (line) => out.push(String(line)));
  return out;
}

test('--no-herdr-setup parses for add and init only', () => {
  assert.strictEqual(
    parseArgs(['init', '--no-herdr-setup']).noHerdrSetup,
    true,
  );
  for (const argv of [
    ['init', '--no-herdr-setup'],
    ['add', 'horch', '--no-herdr-setup'],
  ]) {
    assert.strictEqual(validateCommandArgs(parseArgs(argv), argv), null);
  }
  const detect = ['detect', '--no-herdr-setup'];
  assert.match(
    validateCommandArgs(parseArgs(detect), detect),
    /does not accept/,
  );
});

test('a downloaded tree installs the plugin from GitHub at the same ref', (t) => {
  quietly(t);
  let call;
  const status = offerHerdrSetup({
    upstreamDir: REPO_ROOT,
    ref: 'sync-v9',
    python: 'python3',
    repo: 'loomantix/activeloom',
    spawn: (cmd, args, opts) => {
      call = { cmd, args, opts };
      return { status: 0 };
    },
  });
  assert.strictEqual(status, 0);
  assert.strictEqual(call.cmd, 'python3');
  assert.deepStrictEqual(call.args, [
    '-I',
    path.join(REPO_ROOT, HELPER),
    '--quiet-when-done',
    '--ref',
    'sync-v9',
    '--repo',
    'loomantix/activeloom',
  ]);
  // The helper asks on the user's own terminal.
  assert.strictEqual(call.opts.stdio, 'inherit');
});

test('a local checkout links the plugin in place (no --ref)', (t) => {
  quietly(t);
  let args;
  offerHerdrSetup({
    upstreamDir: REPO_ROOT,
    ref: 'local',
    python: 'python3',
    spawn: (_cmd, a) => {
      args = a;
      return { status: 0 };
    },
  });
  assert.ok(!args.includes('--ref'));
});

test('a tree without the helper skips silently', (t) => {
  const out = quietly(t);
  const status = offerHerdrSetup({
    upstreamDir: path.join(REPO_ROOT, 'cli'),
    ref: 'old',
    python: 'python3',
    spawn: () => assert.fail('must not run'),
  });
  assert.strictEqual(status, null);
  assert.deepStrictEqual(out, []);
});

test('spawn error warns and returns null; signal termination returns 1', (t) => {
  const out = quietly(t);
  const errored = offerHerdrSetup({
    upstreamDir: REPO_ROOT,
    ref: 'local',
    python: 'python3',
    spawn: () => ({ error: new Error('spawn python3 ENOENT'), status: null }),
  });
  assert.strictEqual(errored, null);
  assert.match(
    out.join('\n'),
    /herdr setup not offered: `python3` could not be run/,
  );

  const signaled = offerHerdrSetup({
    upstreamDir: REPO_ROOT,
    ref: 'local',
    python: 'python3',
    spawn: () => ({ status: null, signal: 'SIGTERM' }),
  });
  assert.strictEqual(signaled, 1);
});

test('dry run, --yes and --no-herdr-setup never run the offer', (t) => {
  const out = quietly(t);
  const never = () => assert.fail('must not run');
  assert.strictEqual(
    maybeOfferHerdrSetup({ dryRun: true, herdrSetup: never }),
    null,
  );
  assert.strictEqual(
    maybeOfferHerdrSetup({ assumeYes: true, herdrSetup: never }),
    null,
  );
  assert.strictEqual(
    maybeOfferHerdrSetup({ noHerdrSetup: true, herdrSetup: never }),
    null,
  );
  // One hint line for each declining flag; nothing for a dry run.
  assert.strictEqual(out.length, 2);
  assert.match(out[0], /--yes/);
  assert.match(out[1], /--no-herdr-setup/);
  let ran = 0;
  maybeOfferHerdrSetup({ herdrSetup: () => (ran += 1) });
  assert.strictEqual(ran, 1);
});
