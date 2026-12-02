'use strict';

/**
 * Runs the upstream review-profile helper to manage user review profiles.
 */

const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { spawnSync } = require('node:child_process');

const HELPER = path.join(
  '.claude',
  'skills',
  'review-setup',
  'scripts',
  'review-profile.py',
);

const AGY_ENABLE = 'agy-enable';

/**
 * The wrapper never forwards `agy-enable`. Only the user turns on agy
 * automation, by running the helper their skills installed in their own
 * terminal, and the helper owns every check (terminal, typed phrase, route).
 * This is a convenience guard, not a security boundary: a terminal does not
 * show who typed, and an older wrapper still forwards the command.
 *
 * Every argument here goes to the helper, so check each token that could be
 * its command word: leading flags, and any token right after a flag in case
 * that flag takes a value. The first other token is the command; later
 * operands belong to it and may contain arbitrary text.
 *
 * @param {string[]} helperArgs
 * @returns {string | null} The refusal, or null to pass the arguments through.
 */
function agyEnableRefusal(helperArgs) {
  for (const [index, arg] of helperArgs.entries()) {
    if (arg.length > 'agy-'.length && AGY_ENABLE.startsWith(arg)) {
      return AGY_ENABLE_REFUSAL;
    }
    if (!arg.startsWith('-') && !helperArgs[index - 1]?.startsWith('-')) break;
  }
  return null;
}

const AGY_ENABLE_REFUSAL = [
  'review-config does not run agy-enable. Only you can turn on agy automation,',
  'in your own terminal, with the review-profile.py helper your skills installed.',
  'From the directory that holds them (your repository or your home), run:',
  `    python3 ${HELPER} ${AGY_ENABLE} --plan <plan>`,
  'or the same path under .codex/ or .agents/, or under .gemini/antigravity-cli/',
  'in your home for a personal Gemini install. The helper shows the notice and',
  'asks you to type the confirmation. This refusal is a convenience guard, not',
  'a security boundary.',
].join('\n');

/**
 * Run the review-profile helper with the user's arguments.
 *
 * @param {object} args
 * @param {string} args.upstreamDir
 * @param {string} args.python
 * @param {string[]} args.helperArgs  Passed through verbatim; agy-enable is refused.
 * @param {typeof spawnSync} [args.spawn]
 * @returns {number} The helper's exit status, or 1 for a refused agy-enable.
 */
function reviewConfig({ upstreamDir, python, helperArgs, spawn = spawnSync }) {
  const refusal = agyEnableRefusal(helperArgs);
  if (refusal) {
    process.stderr.write(`${refusal}\n`);
    return 1;
  }
  const helper = path.join(upstreamDir, HELPER);
  if (!fs.existsSync(helper)) {
    throw new Error(
      `the upstream content does not ship ${HELPER}; install from a newer --ref`,
    );
  }
  const run = spawn(
    python,
    ['-I', helper, ...(helperArgs.length > 0 ? helperArgs : ['--help'])],
    { stdio: 'inherit' },
  );
  if (run.error) {
    throw new Error(`\`${python}\` could not be run: ${run.error.message}`);
  }
  return typeof run.status === 'number' ? run.status : 1;
}

/**
 * Whether the upstream helper has the agy policy turned on.
 *
 * Asks the helper's read-only launch gate about a profile that does not exist,
 * in an empty home, so no real profile or agy setting is read. A helper with
 * the policy off answers `policy-inactive`; a helper without the gate, or one
 * that cannot run, gives no decision. Both count as off.
 *
 * @param {object} args
 * @param {string} args.upstreamDir
 * @param {string} args.python
 * @param {typeof spawnSync} [args.spawn]
 * @returns {boolean}
 */
function agyPolicyActive({ upstreamDir, python, spawn = spawnSync }) {
  const helper = path.join(upstreamDir, HELPER);
  if (!fs.existsSync(helper)) return false;
  let scratch;
  try {
    scratch = fs.mkdtempSync(path.join(os.tmpdir(), 'activeloom-agy-'));
  } catch {
    return false;
  }
  try {
    const run = spawn(python, ['-I', helper, 'agy-check', '--'], {
      encoding: 'utf8',
      stdio: ['ignore', 'pipe', 'pipe'],
      env: {
        PATH: process.env.PATH ?? '',
        HOME: scratch,
        ACTIVELOOM_REVIEW_PROFILE: path.join(scratch, 'review-profile.json'),
      },
      timeout: 30_000,
    });
    if (run.error || typeof run.stdout !== 'string') return false;
    let decision;
    try {
      decision = JSON.parse(run.stdout.trim().split('\n').pop()).decision;
    } catch {
      return false;
    }
    return typeof decision === 'string' && decision !== 'policy-inactive';
  } finally {
    // The probe is informational: a leftover directory must not fail init.
    try {
      fs.rmSync(scratch, { recursive: true, force: true });
    } catch {
      // Leave it for the system's temporary-file cleanup.
    }
  }
}

module.exports = { reviewConfig, agyEnableRefusal, agyPolicyActive, HELPER };
