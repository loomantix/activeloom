'use strict';

/**
 * Tier 0 — `npx activeloom add <skill>`.
 *
 * Installs skills directly into user agent configuration directories.
 */

const fs = require('node:fs');
const path = require('node:path');
const ui = require('./ui');
const { HERD_SKILLS, maybeOfferHerdrSetup } = require('./herdr-setup');
const {
  HARNESSES,
  FORGE_DEFAULT_HOSTS,
  chooseHarnesses: sharedChooseHarnesses,
} = require('./detect');

/** Matches the substitution engine's placeholder grammar exactly. */
const PLACEHOLDER = /<<[A-Z][A-Z0-9_]*>>/;

/**
 * List the skills an upstream tree ships for a harness.
 *
 * @param {string} upstreamDir
 * @param {string} harnessRoot
 * @returns {string[]}
 */
function listSkills(upstreamDir, harnessRoot) {
  const skillsDir = path.join(upstreamDir, harnessRoot, 'skills');
  if (!fs.existsSync(skillsDir)) return [];
  return fs
    .readdirSync(skillsDir, { withFileTypes: true })
    .filter((e) => e.isDirectory())
    .map((e) => e.name)
    .sort();
}

/**
 * Read the required skill dependencies an upstream tree declares in
 * `scripts/skill-requires.txt` (`<skill>: <required ...> | <optional ...>`).
 * An upstream without the file declares none.
 *
 * @param {string} upstreamDir
 * @returns {Map<string, string[]>}
 */
function readRequires(upstreamDir) {
  const file = path.join(upstreamDir, 'scripts', 'skill-requires.txt');
  /** @type {Map<string, string[]>} */
  const requires = new Map();
  let text;
  try {
    text = fs.readFileSync(file, 'utf8');
  } catch (error) {
    if (error.code === 'ENOENT') return requires;
    throw error;
  }
  for (const raw of text.split('\n')) {
    const line = raw.replace(/#.*/, '').trim();
    const colon = line.indexOf(':');
    if (colon < 1) continue;
    const required = line.slice(colon + 1).split('|')[0];
    requires.set(
      line.slice(0, colon).trim(),
      required.split(/\s+/).filter(Boolean),
    );
  }
  return requires;
}

/**
 * Read the forges each forge-restricted skill runs on, from
 * `scripts/skill-forges.txt` (`<skill>: <forge ...>`). A skill not listed runs
 * on every forge; an upstream without the file restricts none. The sync
 * engine's `parse_skill_forges` reads the same file with the same rules.
 *
 * @param {string} upstreamDir
 * @returns {Map<string, string[]>}
 */
function readSkillForges(upstreamDir) {
  const file = path.join(upstreamDir, 'scripts', 'skill-forges.txt');
  /** @type {Map<string, string[]>} */
  const forges = new Map();
  let text;
  try {
    text = fs.readFileSync(file, 'utf8');
  } catch (error) {
    if (error.code === 'ENOENT') return forges;
    throw error;
  }
  const known = Object.keys(FORGE_DEFAULT_HOSTS);
  text.split('\n').forEach((raw, index) => {
    const line = raw.replace(/#.*/, '').trim();
    if (!line) return;
    const where = `${file}:${index + 1}`;
    const colon = line.indexOf(':');
    const skill = colon < 0 ? '' : line.slice(0, colon).trim();
    if (!/^[a-z0-9][a-z0-9-]*$/.test(skill)) {
      throw new Error(`${where}: expected \`<skill>: <forge ...>\``);
    }
    const names = line
      .slice(colon + 1)
      .split(/\s+/)
      .filter(Boolean);
    const unknown = names.filter((name) => !known.includes(name));
    if (names.length === 0 || unknown.length > 0) {
      throw new Error(
        `${where}: \`${skill}\` must name forges from ${known.join(', ')}` +
          (unknown.length > 0 ? ` (unknown: ${unknown.join(', ')})` : ''),
      );
    }
    if (forges.has(skill)) {
      throw new Error(`${where}: \`${skill}\` is listed more than once`);
    }
    forges.set(skill, names);
  });
  return forges;
}

/**
 * Whether a skill runs on a forge. An undetected forge (`null`) restricts
 * nothing, matching the sync engine's GitHub default.
 *
 * @param {string} name
 * @param {Map<string, string[]>} skillForges
 * @param {string | null | undefined} forge
 * @returns {boolean}
 */
function runsOnForge(name, skillForges, forge) {
  const forges = skillForges.get(name);
  return !forge || !forges || forges.includes(forge);
}

/**
 * The requested skills plus every skill they require, transitively, limited
 * to skills this harness ships. Each added skill maps to the first skill
 * found requiring it.
 *
 * @param {string[]} names
 * @param {Map<string, string[]>} requires
 * @param {string[]} available
 * @returns {{order: string[], requiredBy: Map<string, string>}}
 */
function requiredClosure(names, requires, available) {
  const order = [...new Set(names)].filter((name) => available.includes(name));
  /** @type {Map<string, string>} */
  const requiredBy = new Map();
  for (let i = 0; i < order.length; i += 1) {
    for (const dep of requires.get(order[i]) || []) {
      if (!available.includes(dep) || order.includes(dep)) continue;
      order.push(dep);
      requiredBy.set(dep, order[i]);
    }
  }
  return { order, requiredBy };
}

/**
 * Walk every file under `dir`, depth-first, ignoring symlinks.
 *
 * @param {string} dir
 * @returns {string[]} absolute file paths
 */
function walkFiles(dir) {
  /** @type {string[]} */
  const out = [];
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) out.push(...walkFiles(full));
    else if (entry.isFile()) out.push(full);
  }
  return out;
}

/**
 * Verify that a skill tree contains no unsubstituted placeholder tokens.
 *
 * @param {string} dir
 * @param {string} label
 */
function assertNoPlaceholders(dir, label) {
  for (const full of walkFiles(dir)) {
    if (PLACEHOLDER.test(fs.readFileSync(full, 'utf8'))) {
      throw new Error(
        `${label} contains an unsubstituted placeholder (${full}). ` +
          `Skills are meant to be verbatim sync targets — this one needs \`init\`, not \`add\`.`,
      );
    }
  }
}

/**
 * Pick the harnesses to install into.
 *
 * @param {ReturnType<import('./detect').detect>} facts
 * @param {string[]} requested
 * @returns {{ids: string[], reason: string}}
 */
function chooseHarnesses(facts, requested, { interactive = false } = {}) {
  return sharedChooseHarnesses(facts, requested, { allowEmpty: interactive });
}

/**
 * Ask which harnesses to install for when detection found none.
 *
 * @param {{ids: string[], reason: string}} chosen
 * @param {{ask: typeof ui.ask}} [prompts]
 * @returns {Promise<{ids: string[], reason: string}>}
 */
async function askHarnesses(chosen, prompts = ui) {
  if (chosen.ids.length > 0) return chosen;
  const known = HARNESSES.map((h) => h.id);
  const answer = await prompts.ask(
    `No harness detected. Install for which? (${known.join(' / ')}) >`,
  );
  const ids = answer.split(/[\s,]+/).filter(Boolean);
  const unknown = ids.filter((id) => !known.includes(id));
  if (unknown.length > 0) {
    throw new Error(
      `unknown harness: ${unknown.join(', ')}. Pass --harness <${known.join('|')}> to choose one.`,
    );
  }
  if (ids.length === 0) {
    throw new Error(
      `no harness chosen. Pass --harness <${known.join('|')}> to choose one.`,
    );
  }
  // Order harnesses consistently according to the manifest, as init does.
  const ordered = known.filter((id) => ids.includes(id));
  return { ids: ordered, reason: 'chosen interactively' };
}

/**
 * Copy a skill directory, preserving permissions and skipping symlinks.
 *
 * @param {string} src
 * @param {string} dest
 */
function copyTree(src, dest) {
  fs.mkdirSync(dest, { recursive: true });
  for (const entry of fs.readdirSync(src, { withFileTypes: true })) {
    const from = path.join(src, entry.name);
    const to = path.join(dest, entry.name);
    if (entry.isDirectory()) {
      copyTree(from, to);
    } else if (entry.isFile()) {
      fs.copyFileSync(from, to);
      fs.chmodSync(to, fs.statSync(from).mode & 0o777);
    }
  }
}

const SUPPORT_PATHS = Object.freeze([
  'MODEL_NOTES.md',
  'REVIEW_WORKFLOW.md',
  'SKILL_AUTHORING.md',
  'agents',
  'prompt-stack.json',
  'references',
]);

/**
 * Install harness-level files referenced by skills outside their own tree.
 * Skills reach them as `../../<file>`, so they go beside the skills directory.
 */
function installSupportFiles(upstreamDir, harness, homeDir, dryRun, force) {
  /** @type {string[]} */
  const stale = [];
  const sourceRoot = path.join(upstreamDir, harness.root);
  const destRoot = path.dirname(path.join(homeDir, harness.skills));

  const install = (src, dest) => {
    let stat;
    try {
      stat = fs.lstatSync(src);
    } catch (error) {
      if (error.code === 'ENOENT') return;
      throw error;
    }
    if (stat.isSymbolicLink()) return;
    if (stat.isDirectory()) {
      if (!dryRun) fs.mkdirSync(dest, { recursive: true });
      for (const entry of fs.readdirSync(src, { withFileTypes: true })) {
        if (entry.isSymbolicLink()) continue;
        install(path.join(src, entry.name), path.join(dest, entry.name));
      }
      return;
    }
    if (fs.existsSync(dest) && !force) {
      // Skills read these beside their directory; an old copy is a stale
      // reference that nothing else will notice.
      if (!fs.readFileSync(dest).equals(fs.readFileSync(src))) stale.push(dest);
      return;
    }
    if (dryRun) {
      ui.step(`would install support file ${dest}`);
      return;
    }
    fs.mkdirSync(path.dirname(dest), { recursive: true });
    const staging = fs.mkdtempSync(
      path.join(path.dirname(dest), '.tmp-support-'),
    );
    try {
      const replacement = path.join(staging, 'file');
      fs.copyFileSync(src, replacement);
      fs.chmodSync(replacement, stat.mode & 0o777);
      // Rename replaces a clone-installed link without writing into its target.
      fs.renameSync(replacement, dest);
    } finally {
      fs.rmSync(staging, { recursive: true, force: true });
    }
  };

  for (const relative of SUPPORT_PATHS) {
    const src = path.join(sourceRoot, relative);
    if (!fs.existsSync(src)) continue;
    install(src, path.join(destRoot, relative));
  }
  if (stale.length > 0) {
    ui.warn(
      `${harness.id || harness.root}: ${stale.length} support file(s) differ from upstream and were kept: ` +
        `${stale.join(', ')}. Skills read these; re-run with --force to replace them.`,
    );
  }
  return stale;
}

/**
 * @param {object} args
 * @param {string[]} args.skills      Skill names, or empty to list what exists.
 * @param {string} args.upstreamDir   Unpacked upstream tree.
 * @param {ReturnType<import('./detect').detect>} args.facts
 * @param {string[]} args.harnesses   From `--harness`, possibly empty.
 * @param {boolean} args.dryRun
 * @param {boolean} args.force        Replace an existing install.
 * @param {boolean} [args.noHerdrSetup]  Don't offer the herdr setup.
 * @param {() => number | null} [args.herdrSetup]  Runs the herdr offer.
 * @returns {Promise<number>} process exit code
 */
async function add({
  skills,
  upstreamDir,
  facts,
  harnesses,
  dryRun,
  force,
  noHerdrSetup,
  herdrSetup,
}) {
  if (facts.git?.forgeConfigErrors?.length) {
    for (const error of facts.git.forgeConfigErrors) {
      ui.fail(`invalid forge configuration: ${error}`);
    }
    return 1;
  }
  const interactive = Boolean(process.stdin.isTTY);
  const chosen = await askHarnesses(
    chooseHarnesses(facts, harnesses, { interactive }),
  );

  const forge = facts.git ? facts.git.forge : null;
  const skillForges = readSkillForges(upstreamDir);
  const onForge = (name) => runsOnForge(name, skillForges, forge);

  if (skills.length === 0) {
    ui.info(`Skills available for ${ui.bold(chosen.ids.join(', '))}:\n`);
    const hidden = new Set();
    for (const id of chosen.ids) {
      const harness = HARNESSES.find((h) => h.id === id);
      ui.info(`  ${ui.bold(id)}`);
      for (const name of listSkills(upstreamDir, harness.root)) {
        if (onForge(name)) ui.step(name);
        else hidden.add(name);
      }
      ui.info('');
    }
    if (hidden.size > 0) {
      ui.info(
        ui.dim(
          `Not listed, because this repository is on ${forge}: ${[...hidden].sort().join(', ')}.`,
        ),
      );
    }
    ui.info(`Install one with ${ui.bold('npx activeloom add <skill>')}.`);
    return 0;
  }

  let installed = 0;
  let skipped = 0;
  // Track skills found across any selected harness.
  const found = new Set();
  const requires = readRequires(upstreamDir);

  for (const id of chosen.ids) {
    const harness = HARNESSES.find((h) => h.id === id);
    const shipped = listSkills(upstreamDir, harness.root);
    // A skill that does not run on this repository's forge is never
    // installed, whether requested or required.
    const available = shipped.filter(onForge);
    const destRoot = path.join(facts.homeDir, harness.skills);
    if (skills.some((name) => available.includes(name))) {
      installSupportFiles(upstreamDir, harness, facts.homeDir, dryRun, force);
    }

    const { order, requiredBy } = requiredClosure(skills, requires, available);
    // The closure walks only `available`, so name each required skill the
    // forge excludes rather than dropping it without a word.
    const forgeDropped = new Map();
    for (const name of order) {
      for (const dep of requires.get(name) || []) {
        if (
          shipped.includes(dep) &&
          !available.includes(dep) &&
          !skills.includes(dep) &&
          !forgeDropped.has(dep)
        ) {
          forgeDropped.set(dep, name);
        }
      }
    }
    for (const [dep, neededBy] of forgeDropped) {
      ui.warn(
        `${id}: skipped "${dep}" (required by ${neededBy}) — it runs on ` +
          `${skillForges.get(dep).join(', ')} only, and this repository is on ${forge}.`,
      );
      skipped += 1;
    }
    const unknown = skills.filter((name) => !available.includes(name));
    for (const name of [...unknown, ...order]) {
      const neededBy = requiredBy.get(name);
      if (shipped.includes(name) && !available.includes(name)) {
        ui.warn(
          `${id}: skipped "${name}" — it runs on ${skillForges.get(name).join(', ')} only, ` +
            `and this repository is on ${forge}.`,
        );
        skipped += 1;
        continue;
      }
      if (!available.includes(name)) {
        ui.warn(
          `${id}: no skill named "${name}" (have: ${available.join(', ')})`,
        );
        skipped += 1;
        continue;
      }

      found.add(name);

      const src = path.join(upstreamDir, harness.root, 'skills', name);
      const dest = path.join(destRoot, name);
      assertNoPlaceholders(src, `${id}/${name}`);

      if (fs.existsSync(dest) && !force) {
        if (neededBy) continue; // a dependency already in place
        ui.warn(
          `${id}: ${dest} already exists — re-run with --force to replace`,
        );
        skipped += 1;
        continue;
      }

      const why = neededBy ? ` (required by ${neededBy})` : '';
      if (dryRun) {
        ui.step(`would install ${ui.bold(name)} to ${dest}${why}`);
      } else {
        fs.mkdirSync(destRoot, { recursive: true });
        const staging = fs.mkdtempSync(path.join(destRoot, `.tmp-${name}-`));
        let backup = null;
        let promoted = false;
        try {
          copyTree(src, staging);
          let destExists = false;
          try {
            fs.lstatSync(dest);
            destExists = true;
          } catch (error) {
            if (error.code !== 'ENOENT') throw error;
          }
          if (destExists) {
            backup = fs.mkdtempSync(path.join(destRoot, `.tmp-${name}-old-`));
            fs.rmdirSync(backup);
            fs.renameSync(dest, backup);
          }
          try {
            fs.renameSync(staging, dest);
            promoted = true;
          } catch (renameError) {
            if (backup) {
              try {
                fs.renameSync(backup, dest);
                backup = null;
              } catch (restoreError) {
                throw new Error(
                  `${renameError.message}; could not restore the original skill: ${restoreError.message}. Original skill preserved at ${backup}.`,
                  { cause: renameError },
                );
              }
            }
            throw renameError;
          }
          ui.step(`installed ${ui.bold(name)} to ${dest}${why}`);
        } finally {
          fs.rmSync(staging, { recursive: true, force: true });
          if (backup && promoted) {
            fs.rmSync(backup, { recursive: true, force: true });
          }
        }
      }
      installed += 1;
    }
  }

  ui.info('');
  if (dryRun) {
    ui.ok(
      `Dry run: ${installed} would install, ${skipped} skipped. Nothing written.`,
    );
    return skills.some((name) => !found.has(name)) ? 1 : 0;
  }

  ui.ok(`${installed} installed, ${skipped} skipped (${chosen.reason}).`);
  if (installed > 0) {
    ui.info('');
    ui.info('Start a new agent session and the skill is available.');
    ui.info(
      'Use `review-setup` for personal review settings and the repository auto-glance choice ' +
        '(one local non-author reviewer for small changes). Install review-setup, hreview, and auto-glance if needed; ' +
        'glance.auto is opt-in per repository, not a personal setting.',
    );
    ui.info(
      ui.dim(
        'To share these with your team instead of just this machine, run `npx activeloom init`.',
      ),
    );
  }
  // A herd skill is present now (installed or already there): offer the
  // herdr setup it is meant to run with.
  if (HERD_SKILLS.some((name) => found.has(name))) {
    maybeOfferHerdrSetup({ dryRun, noHerdrSetup, herdrSetup });
  }
  // Fail only when a requested name exists in none of the selected harnesses.
  return skills.some((name) => !found.has(name)) ? 1 : 0;
}

module.exports = {
  add,
  listSkills,
  chooseHarnesses,
  askHarnesses,
  assertNoPlaceholders,
  copyTree,
  walkFiles,
  installSupportFiles,
  readRequires,
  readSkillForges,
  runsOnForge,
  requiredClosure,
};
