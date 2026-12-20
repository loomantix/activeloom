'use strict';

/**
 * Offers the recommended herdr setup (pin-horch plugin plus the
 * `$horch_waiting` sidebar badge) by running the upstream helper. The helper
 * owns the question and every write; it asks on a terminal and skips with a
 * one-line hint when herdr is missing or stdin or stdout is not a terminal.
 */

const fs = require('node:fs');
const path = require('node:path');
const { spawnSync } = require('node:child_process');
const ui = require('./ui');

const HELPER = path.join('herdr', 'recommended-setup.py');
const DOCS =
  'https://github.com/loomantix/activeloom/blob/main/docs/herd-orchestration.md#recommended-herdr-setup';

/** The herd skills; installing any of them prompts the herdr offer. */
const HERD_SKILLS = Object.freeze([
  'hreview',
  'auto-glance',
  'hgrill',
  'horch',
  'hloop',
  'hpromote',
  'hred-team',
]);

/**
 * @param {object} args
 * @param {string} args.upstreamDir  The tree the install came from.
 * @param {string} args.ref          Its ref, or `local` for --upstream-dir.
 * @param {string} args.python
 * @param {string} [args.repo]       GitHub `owner/name` the plugin installs from.
 * @param {typeof spawnSync} [args.spawn]
 * @returns {number | null} The helper's exit status, or null when not run.
 */
function offerHerdrSetup({
  upstreamDir,
  ref,
  python,
  repo,
  spawn = spawnSync,
}) {
  const helper = path.join(upstreamDir, HELPER);
  if (!fs.existsSync(helper)) return null; // a ref older than the helper
  const helperArgs = ['-I', helper, '--quiet-when-done'];
  // A local checkout is linked in place; a downloaded tree is temporary, so
  // the plugin installs from GitHub at the same ref instead.
  if (ref !== 'local') helperArgs.push('--ref', ref);
  if (repo) helperArgs.push('--repo', repo);
  ui.info('');
  const run = spawn(python, helperArgs, { stdio: 'inherit' });
  if (run.error) {
    ui.warn(`herdr setup not offered: \`${python}\` could not be run.`);
    return null;
  }
  return typeof run.status === 'number' ? run.status : 1;
}

/**
 * Run the offer unless this invocation rules it out. Writing nothing is the
 * default for a dry run; `--yes` answers other questions, never this one.
 *
 * @param {object} args
 * @param {boolean} [args.dryRun]
 * @param {boolean} [args.noHerdrSetup]
 * @param {boolean} [args.assumeYes]
 * @param {(() => number | null) | undefined} args.herdrSetup
 */
function maybeOfferHerdrSetup({ dryRun, noHerdrSetup, assumeYes, herdrSetup }) {
  if (dryRun || typeof herdrSetup !== 'function') return null;
  if (noHerdrSetup || assumeYes) {
    const why = noHerdrSetup ? '--no-herdr-setup' : '--yes';
    ui.info(
      ui.dim(`herdr setup not offered (${why}); recommended setup: ${DOCS}`),
    );
    return null;
  }
  return herdrSetup();
}

module.exports = {
  offerHerdrSetup,
  maybeOfferHerdrSetup,
  HELPER,
  HERD_SKILLS,
  DOCS,
};
