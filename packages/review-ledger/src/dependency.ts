import type { ChangedFile } from './types.js';

/**
 * Recognise a changed file whose whole change is a dependency pin.
 *
 * A dependency update is routed to a dependency analysis rather than a review
 * chain, so this decides whether a review chain is skipped. It therefore fails
 * closed: a file is a pin change only when its kind is known and every changed
 * line is one this module recognises. Anything else — a script edited beside a
 * version, a new workflow step, a manifest with no line content supplied —
 * keeps the normal review route.
 */

/**
 * Lockfiles: any content change is a dependency resolution change. Only
 * formats their tools read as data belong here; `mix.lock` is evaluated as
 * Elixir, so it stays on the review route.
 */
const LOCKFILE_BASENAMES: ReadonlySet<string> = new Set([
  'pnpm-lock.yaml',
  'package-lock.json',
  'npm-shrinkwrap.json',
  'yarn.lock',
  'bun.lockb',
  'bun.lock',
  'deno.lock',
  'cargo.lock',
  'poetry.lock',
  'uv.lock',
  'pipfile.lock',
  'gemfile.lock',
  'composer.lock',
  'go.sum',
  'go.work.sum',
  'flake.lock',
  'podfile.lock',
  'pubspec.lock',
  'package.resolved',
  'packages.lock.json',
  'gradle.lockfile',
  '.terraform.lock.hcl',
]);

/** Manifests whose dependency entries are version lines. */
const MANIFEST_BASENAMES: ReadonlySet<string> = new Set([
  'package.json',
  'pnpm-workspace.yaml',
  'deno.json',
  'deno.jsonc',
  'composer.json',
  'pyproject.toml',
  'pipfile',
  'setup.cfg',
  'cargo.toml',
  'go.mod',
  'go.work',
  'gemfile',
  'podfile',
  'pubspec.yaml',
  'pom.xml',
  'build.gradle',
  'build.gradle.kts',
  'mix.exs',
]);

const REQUIREMENTS_FILE = /^requirements(-[^.]+)?\.(txt|in)$/;

/** Keys that name the package's own release, not a dependency. */
const OWN_VERSION_KEYS: ReadonlySet<string> = new Set(['version']);

/**
 * A single version token: digits and dots (or wildcards), with optional
 * pre-release or build metadata after a dot, or a PEP 440 pre/post/dev suffix.
 */
const VERSION_PATTERN =
  /(?:[*xX]|\d+(?:(?:\.(?:\d+|[*xX]))+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?|(?:a|b|rc|alpha|beta|pre|post|dev)\d*)?)/;

/**
 * A version constraint, range, or exact pin; must contain a digit.
 *
 * Each run of whitespace belongs to exactly one term: the separator is either
 * `||` or `,` with its surrounding spaces, or plain spaces, and spaces after an
 * operator need the operator. Overlapping `\\s*` terms backtrack polynomially
 * on a long failing value.
 */
const VERSION_VALUE = new RegExp(
  `^(?=[^\\d]*\\d)[\\^~<>=!*vV]*\\s*${VERSION_PATTERN.source}(?:(?:\\s*(?:\\|\\||,)\\s*|\\s+)(?:[\\^~<>=!]+\\s*)?v?${VERSION_PATTERN.source})*$`,
);

/** Longer values are not treated as versions, so they keep the review route. */
const MAX_VERSION_VALUE_LENGTH = 256;

/** Whether a manifest value is a version range, bounded before matching. */
function isVersionRange(value: string): boolean {
  return value.length <= MAX_VERSION_VALUE_LENGTH && VERSION_VALUE.test(value);
}

/** Workspace and alias protocols a manifest uses in place of a range. */
const PROTOCOL_VALUE =
  /^(?:workspace:(?:[*^~]|[\^~<>=!vV]*\d[\dA-Za-z.*+-]*)|catalog:[\w.-]*|(?:npm|jsr):@?[\w./-]+@[\^~<>=!*vV\d][\dA-Za-z.*+-]*)$/;

/**
 * `name@version`, as in a package-manager pin. The name is a package name
 * (optionally scoped), never a path: `./vendor/foo@1.0.0` is a local directory.
 */
const AT_VERSION_VALUE =
  /^(?:@[\w.-]+\/)?\w[\w.-]*@v?\d+(?:\.\d+)*(?:-[0-9A-Za-z.-]+)?(\+(?:sha\d*\.[0-9a-f]+|[0-9A-Za-z.-]+))?$/;

/**
 * Mask only the version in a manifest value, keeping what names the artifact:
 * an alias target, a workspace protocol, or a package-manager name.
 */
function maskVersionValue(value: string): string {
  const alias = /^((?:npm|jsr):@?[\w./-]+@)/.exec(value);
  if (alias) return `${alias[1]}<pin>`;
  if (value.startsWith('workspace:')) return 'workspace:<pin>';
  if (value.startsWith('catalog:')) return value;
  const named = /^(@?[\w./-]+@)v?\d/.exec(value);
  if (named) return `${named[1]}<pin>`;
  return '<pin>';
}

/** Mask a quoted or bare manifest value, keeping its quotes. */
function maskQuotedVersion(raw: string): string {
  const quoted = /^(["'])(.*)\1$/.exec(raw);
  return quoted
    ? `${quoted[1]}${maskVersionValue(quoted[2]!)}${quoted[1]}`
    : maskVersionValue(raw);
}

/** Mask an image's tag or digest, keeping its registry and repository. */
function maskImageReference(raw: string): string {
  const quoted = /^(["'])(.*)\1$/.exec(raw);
  const reference = (quoted ? quoted[2]! : raw).replace(
    /@sha256:[0-9a-f]{64}$/,
    '',
  );
  const tag = reference.lastIndexOf(':');
  const repository =
    tag > reference.lastIndexOf('/') ? reference.slice(0, tag) : reference;
  const quote = quoted?.[1] ?? '';
  return `${quote}${repository}@<pin>${quote}`;
}

/** A line that carries only structure: braces, brackets, commas. */
const STRUCTURE_ONLY = /^[[\]{}(),]*$/;

function requiresQuotedManifestValue(name: string): boolean {
  return (
    name.endsWith('.json') ||
    name.endsWith('.jsonc') ||
    name.endsWith('.toml') ||
    name === 'pipfile'
  );
}

/** Changed manifest lines, without the diff `+` or `-`. */
function isVersionValue(raw: string, requireQuoted = false): boolean {
  const trimmed = raw.trim().replace(/,$/, '').trim();
  const isQuoted =
    (trimmed.startsWith('"') && trimmed.endsWith('"')) ||
    (trimmed.startsWith("'") && trimmed.endsWith("'"));
  if (requireQuoted && !isQuoted) {
    return false;
  }
  const value = isQuoted ? trimmed.slice(1, -1).trim() : trimmed;
  if (value.length > MAX_VERSION_VALUE_LENGTH) return false;
  return (
    isVersionRange(value) ||
    PROTOCOL_VALUE.test(value) ||
    AT_VERSION_VALUE.test(value)
  );
}

/**
 * A `key: value` or `key = value` dependency entry with a version value.
 *
 * Covers JSON, YAML (including a pnpm catalog), and TOML. A TOML inline table
 * qualifies when its `version` field is a version value and it carries no git
 * or path source override.
 */
function isKeyedVersionLine(name: string, line: string): boolean {
  const match =
    /^(?:-\s+)?(?:"(@?[\w][\w@./:-]*)"|'(@?[\w][\w@./:-]*)'|(@?[\w][\w@./-]*))\s*[:=]\s*(.+)$/.exec(
      line,
    );
  if (!match) {
    return false;
  }
  const key = (match[1] ?? match[2] ?? match[3])!.toLowerCase();
  const value = match[4]!.trim().replace(/,$/, '').trim();
  if (OWN_VERSION_KEYS.has(key)) {
    return false;
  }
  // A dotted TOML key such as `foo.path` sets a source field, not a version.
  if (
    name.endsWith('.toml') &&
    /\.(git|path|branch|rev|tag|registry|package)$/.test(key)
  ) {
    return false;
  }
  if (value.startsWith('{')) {
    if (!value.endsWith('}') || /\b(git|path|branch|rev|tag)\s*=/.test(value)) {
      return false;
    }
    const inline = /\bversion\s*=\s*("[^"]*"|'[^']*')/.exec(value);
    return inline !== null && isVersionValue(inline[1]!, true);
  }
  return isVersionValue(value, requiresQuotedManifestValue(name));
}

function isRequirementPinLine(line: string): boolean {
  return /^[A-Za-z0-9][\w.\-[\],]*\s*(===|==|>=|<=|~=|!=|<|>)\s*[\w.*+!-]+(\s*,\s*(===|==|>=|<=|~=|!=|<|>)\s*[\w.*+!-]+)*(\s*;[^\\]*)?(\s*\\)?$/.test(
    line,
  );
}

function isRequirementAuxiliaryLine(line: string): boolean {
  return line.startsWith('#') || /^--hash=\S+(\s*\\)?$/.test(line);
}

function isGoModPinLine(line: string): boolean {
  return (
    /^(require\s+)?[\w.~/-]+\s+v\d[\w.+-]*(\s*\/\/\s*indirect)?$/.test(line) ||
    /^(go|toolchain)\s+(go)?\d[\w.]*$/.test(line)
  );
}

function isMavenLine(line: string): boolean {
  return /^<version>\s*v?\d[\w.+-]*\s*<\/version>$/.test(line);
}

function isGradleLine(line: string): boolean {
  return /^\w+\s*\(?\s*["'][\w.-]+:[\w.-]+:v?\d[\w.+-]*["']\s*\)?$/.test(line);
}

function isGemLine(line: string): boolean {
  return /^(gem|pod)\s+["'][\w.-]+["']\s*,\s*["'][~<>=!\s\d.]+["'](\s*,\s*["'][~<>=!\s\d.]+["'])*$/.test(
    line,
  );
}

function isMixLine(line: string): boolean {
  return /^\{:\w+,\s*"[~<>=\s\d.]+"\}\s*,?$/.test(line);
}

function isManifestPinLine(name: string, line: string): boolean {
  if (name === 'go.mod' || name === 'go.work') {
    return isGoModPinLine(line);
  }
  if (name === 'pom.xml') {
    return isMavenLine(line);
  }
  if (name === 'build.gradle' || name === 'build.gradle.kts') {
    return isGradleLine(line);
  }
  if (name === 'gemfile' || name === 'podfile') {
    return isGemLine(line);
  }
  if (name === 'mix.exs') {
    return isMixLine(line);
  }
  if (name === 'setup.cfg' || name === 'pyproject.toml' || name === 'pipfile') {
    // A PEP 508 string in a list, or a requirement in a setup.cfg block.
    const quoted = /^["']([^"']+)["']\s*,?$/.exec(line);
    if (quoted && isRequirementPinLine(quoted[1]!.trim())) {
      return true;
    }
    if (name === 'setup.cfg' && isRequirementPinLine(line)) {
      return true;
    }
  }
  return isKeyedVersionLine(name, line);
}

function isManifestAuxiliaryLine(name: string, line: string): boolean {
  if (STRUCTURE_ONLY.test(line)) {
    return true;
  }
  if (name === 'go.mod' || name === 'go.work') {
    return line.startsWith('//');
  }
  return line.startsWith('#') && !name.endsWith('.json');
}

/** An Actions `uses:` reference pinned to a tag or commit. */
function isActionPinLine(line: string): boolean {
  return /^(-\s+)?uses:\s*["']?[\w.-]+\/[\w./-]+@(?:v?\d[\dA-Za-z.+-]*|[0-9a-f]{40}|[0-9a-f]{64})["']?(\s+#.*)?$/.test(
    line,
  );
}

/** A container image reference, pinned by tag, digest, or both. */
function isImageReference(value: string): boolean {
  return /^["']?[\w.-]+(:\d+(?=\/))?(\/[\w.-]+)*(?::[\w][\w.-]*(?:@sha256:[0-9a-f]{64})?|@sha256:[0-9a-f]{64})["']?$/.test(
    value,
  );
}

function isImageLine(line: string): boolean {
  const match = /^(-\s+)?image:\s*(\S+)(\s+#.*)?$/.exec(line);
  return match !== null && isImageReference(match[2]!);
}

/** A Helm-style values entry for an image tag or digest. */
function isImageTagLine(line: string): boolean {
  return /^(tag|digest):\s*["']?(v?\d[\w.+-]*|sha256:[0-9a-f]{64})["']?(\s+#.*)?$/.test(
    line,
  );
}

/** Whether a lowercased basename names a Dockerfile. */
export function isDockerfileName(name: string): boolean {
  return /^dockerfile(\.|$)/.test(name) || /\.dockerfile$/.test(name);
}

function isDockerfileFromLine(line: string): boolean {
  const match = /^FROM\s+(--platform=\S+\s+)?(\S+)(\s+AS\s+[\w.-]+)?$/i.exec(
    line,
  );
  return match !== null && isImageReference(match[2]!);
}

function isWorkflowPath(path: string, name: string): boolean {
  return (
    path.startsWith('.github/workflows/') ||
    path.startsWith('.github/actions/') ||
    name === 'action.yml' ||
    name === 'action.yaml'
  );
}

interface LineClassifier {
  isPin: (line: string) => boolean;
  isAllowed: (line: string) => boolean;
}

function pinOnly(isPin: (line: string) => boolean): LineClassifier {
  return { isPin, isAllowed: isPin };
}

function lineKind(
  path: string,
  name: string,
): LineClassifier | 'lockfile' | null {
  if (LOCKFILE_BASENAMES.has(name)) {
    return 'lockfile';
  }
  if (MANIFEST_BASENAMES.has(name)) {
    return {
      isPin: (line) => isManifestPinLine(name, line),
      isAllowed: (line) =>
        isManifestPinLine(name, line) || isManifestAuxiliaryLine(name, line),
    };
  }
  if (REQUIREMENTS_FILE.test(name)) {
    return {
      isPin: isRequirementPinLine,
      isAllowed: (line) =>
        isRequirementPinLine(line) || isRequirementAuxiliaryLine(line),
    };
  }
  if (isDockerfileName(name)) {
    return pinOnly(isDockerfileFromLine);
  }
  if (name.endsWith('.yml') || name.endsWith('.yaml')) {
    if (isWorkflowPath(path, name)) {
      return pinOnly((line) => isActionPinLine(line) || isImageLine(line));
    }
    if (/^values[\w.-]*\.ya?ml$/.test(name)) {
      return pinOnly((line) => isImageLine(line) || isImageTagLine(line));
    }
    return pinOnly(isImageLine);
  }
  return null;
}

export function dependencyNeedsContent(path: string): boolean {
  const name = path.slice(path.lastIndexOf('/') + 1).toLowerCase();
  const kind = lineKind(path, name);
  return kind !== null && kind !== 'lockfile';
}

function jsonSkeleton(name: string, content: string): string | null {
  try {
    const value: unknown = JSON.parse(content);
    if (!value || typeof value !== 'object' || Array.isArray(value))
      return null;
    const document = value as Record<string, unknown>;
    const sections =
      name === 'package.json'
        ? [
            'dependencies',
            'devDependencies',
            'peerDependencies',
            'optionalDependencies',
            'engines',
          ]
        : name === 'composer.json'
          ? ['require', 'require-dev']
          : ['imports'];
    for (const section of sections) {
      const entries = document[section];
      if (!entries || typeof entries !== 'object' || Array.isArray(entries))
        continue;
      for (const [key, pin] of Object.entries(entries)) {
        if (
          typeof pin === 'string' &&
          isVersionValue(JSON.stringify(pin), true)
        ) {
          (entries as Record<string, unknown>)[key] = maskVersionValue(pin);
        }
      }
    }
    if (name === 'package.json') {
      const pnpm = document.pnpm;
      if (pnpm && typeof pnpm === 'object' && !Array.isArray(pnpm)) {
        const overrides = (pnpm as Record<string, unknown>).overrides;
        if (
          overrides &&
          typeof overrides === 'object' &&
          !Array.isArray(overrides)
        ) {
          for (const [key, pin] of Object.entries(overrides)) {
            // Only plain package keys and version ranges; selectors, aliases,
            // references and removals retain their literal structure.
            if (
              /^(?:@[\w.-]+\/)?[\w.-]+$/.test(key) &&
              typeof pin === 'string' &&
              isVersionRange(pin)
            ) {
              (overrides as Record<string, unknown>)[key] = '<pin>';
            }
          }
        }
      }
    }
    if (
      name === 'package.json' &&
      typeof document.packageManager === 'string' &&
      AT_VERSION_VALUE.test(document.packageManager)
    ) {
      document.packageManager = maskVersionValue(document.packageManager);
    }
    return JSON.stringify(document);
  } catch {
    return null;
  }
}

/** BuildKit's line continuation for each escape token. */
const DOCKERFILE_CONTINUATIONS: readonly RegExp[] = [
  /(^|[^\\])\\[ \t]*$/,
  /(^|[^`])`[ \t]*$/,
];

/** A heredoc word as BuildKit reads it: optional fd, `<<`, then the delimiter. */
const HEREDOC_WORD = /^\d*<<(-?)(["']?)([A-Za-z_][\w.-]*)\2$/;

/**
 * Heredocs BuildKit reads from one logical instruction, or null when this
 * scanner cannot confirm them. Quotes, escapes and `${` can regroup shell
 * words, so any of them anywhere in an instruction with a `<<` is
 * unconfirmable.
 */
function dockerfileHeredocs(
  text: string,
): { strip: boolean; word: string }[] | null {
  if (/[^\S \t]/.test(text)) return null;
  const words = text.trim().split(/[ \t]+/);
  const keyword = words[0]!.toLowerCase();
  if (keyword === 'onbuild') return null;
  if (!['run', 'copy', 'add'].includes(keyword)) return [];
  // JSON form carries no heredoc, but telling it apart needs BuildKit's parse.
  if (words[1]?.startsWith('[')) return null;
  const heredocs: { strip: boolean; word: string }[] = [];
  for (const word of words.slice(1)) {
    const match = HEREDOC_WORD.exec(word);
    if (match) heredocs.push({ strip: match[1] === '-', word: match[3]! });
    else if (/["'\\]|\$\{|<</.test(word)) return null;
  }
  return heredocs;
}

/**
 * Mask only `FROM` instructions that occupy one physical line, under one
 * escape token's continuation rule.
 *
 * Instruction and heredoc boundaries follow BuildKit. Reading a continuation
 * or heredoc BuildKit does not would move where a later heredoc body ends and
 * expose its data as instructions, so an opener this scanner cannot confirm
 * returns null instead.
 */
function dockerfileSkeletonFor(
  lines: readonly string[],
  continuation: RegExp,
): string | null {
  const output: string[] = [];
  let index = 0;
  while (index < lines.length) {
    const first = lines[index]!;
    index += 1;
    const trimmed = first.trim();
    if (!trimmed || trimmed.startsWith('#')) {
      output.push(first);
      continue;
    }
    // The logical line BuildKit parses: continuation tokens removed, comment
    // and blank continuation lines dropped, physical lines concatenated.
    const instruction = [first];
    let text = first.replace(/[\r\n]+$/, '').trimStart();
    let continued = continuation.test(text);
    text = text.replace(continuation, '$1');
    while (continued && index < lines.length) {
      const next = lines[index]!;
      instruction.push(next);
      index += 1;
      const physical = next.replace(/[\r\n]+$/, '');
      const content = physical.trim();
      if (!content || content.startsWith('#')) continue;
      continued = continuation.test(physical);
      text += physical.replace(continuation, '$1');
    }
    if (text.includes('<<')) {
      const heredocs = dockerfileHeredocs(text);
      if (heredocs === null) return null;
      for (const { strip, word } of heredocs) {
        let closed = false;
        while (index < lines.length) {
          const body = lines[index]!;
          instruction.push(body);
          index += 1;
          const candidate = body.replace(/[\r\n]+$/, '');
          if ((strip ? candidate.replace(/^\t+/, '') : candidate) === word) {
            closed = true;
            break;
          }
        }
        if (!closed) return null;
      }
      output.push(...instruction);
      continue;
    }
    if (instruction.length === 1 && isDockerfileFromLine(trimmed)) {
      output.push(
        first.replace(
          /(FROM\s+(?:--platform=\S+\s+)?)(\S+)/i,
          (_, prefix: string, reference: string) =>
            `${prefix}${maskImageReference(reference)}`,
        ),
      );
      continue;
    }
    output.push(...instruction);
  }
  return output.join('\n');
}

/**
 * Compare a Dockerfile under both escape tokens. This scanner does not read
 * the `# escape=` directive, so it requires both readings to agree; the
 * file's real one is always among them.
 */
function dockerfileSkeleton(content: string): string | null {
  // BuildKit trims with Go's `unicode.IsSpace`, which counts U+0085 but not
  // U+FEFF (outside a leading byte-order mark); JavaScript's `trim` does the
  // opposite. Either can move an instruction or heredoc boundary.
  if (content.includes('\u0085') || content.indexOf('\uFEFF', 1) !== -1)
    return null;
  const lines = content.split('\n');
  const skeletons = DOCKERFILE_CONTINUATIONS.map((continuation) =>
    dockerfileSkeletonFor(lines, continuation),
  );
  return skeletons.includes(null) ? null : JSON.stringify(skeletons);
}

const YAML_SPACE = /[ \t\r]/;
const YAML_FLOW_INDICATOR = /[,[\]{}]/;
const YAML_BLOCK_SCALAR_HEADER = String.raw`(?:[&!]\S*\s+)*[|>](?:[1-9][+-]?|[+-][1-9]?)?\s*$`;
/** A block scalar header after a key, `?`, `:`, `-` or `---` on its line. */
const YAML_INLINE_BLOCK_SCALAR = new RegExp(
  String.raw`[:?-]\s+${YAML_BLOCK_SCALAR_HEADER}`,
);
/** A block scalar header, with any node properties, alone on its line. */
const YAML_OWN_LINE_BLOCK_SCALAR = new RegExp(
  String.raw`^\s*${YAML_BLOCK_SCALAR_HEADER}`,
);
/** The leading `-`, `?` and `:` indicators of a block line. */
const YAML_LEADING_INDICATORS = /^\s*((?:[-?:](?:\s+|$))*)/;
/** Node properties (anchors and tags) with no node after them. */
const YAML_PROPERTIES_ONLY = /^[&!]\S*(?:\s+[&!]\S*)*\s*$/;
/**
 * A block mapping entry, optionally the first in a sequence item, whose key is
 * a plain word or a quoted scalar without escapes. Groups 3-5 hold the plain,
 * double-quoted and single-quoted key.
 */
const YAML_ENTRY =
  /^(\s*)(-\s+)?(?:([\w.-]+)|"([^"\\]*)"|'((?:[^']|'')*)')\s*:(?:\s|$)/;

/** The index of the quote closing the YAML quoted scalar opened at `start`. */
function yamlQuoteEnd(raw: string, start: number): number {
  const quote = raw[start]!;
  for (let i = start + 1; i < raw.length; i += 1) {
    const char = raw[i]!;
    if (quote === '"' && char === '\\') i += 1;
    else if (quote === "'" && char === "'" && raw[i + 1] === "'") i += 1;
    else if (char === quote) return i;
  }
  return -1;
}

/**
 * Check the quoted scalars on one physical YAML line, carrying the expected
 * flow collection closers across lines. A quote opens a scalar only where a node
 * begins: at the line start, after a `- `, `? ` or `: ` indicator, a node
 * property, a `---` document marker, `[`, `{` or a `,` inside a flow
 * collection. Elsewhere it is a character of a plain scalar
 * (`name: Validate the worker's inputs`). Returns where a trailing comment
 * starts (the line length without one), or `null` when the line must keep the
 * file on the review route: a quoted scalar left open, text after a closed one,
 * a mismatched flow closer, or a line break this line-based scan cannot see.
 * Updates `flowClosers` in place. Inside a flow collection a line may continue
 * the node of the line before, so `flow.nodeStart` carries the node-start
 * state across lines while a collection is open.
 */
function validYamlLine(
  raw: string,
  flowClosers: string[],
  flow: { nodeStart: boolean },
): number | null {
  // YAML breaks lines on a lone CR, and YAML 1.1 parsers also on NEL, LS and
  // PS; text after one would escape the node-start checks below.
  if (/\r(?!$)|[\u0085\u2028\u2029]/.test(raw)) return null;
  let nodeStart = flowClosers.length > 0 ? flow.nodeStart : true;
  const indicatorAt = (i: number): boolean => {
    const next = raw[i + 1];
    return (
      next === undefined ||
      YAML_SPACE.test(next) ||
      (flowClosers.length > 0 && YAML_FLOW_INDICATOR.test(next))
    );
  };
  const finishNode = (afterIndex: number): number | null => {
    let j = afterIndex;
    while (j < raw.length && YAML_SPACE.test(raw[j]!)) j += 1;
    const next = raw[j];
    if (
      next !== undefined &&
      !(next === ':' && (flowClosers.length > 0 || indicatorAt(j))) &&
      !(next === '#' && YAML_SPACE.test(raw[j - 1]!)) &&
      !(flowClosers.length > 0 && /[,\]}]/.test(next))
    )
      return null;
    // In flow style the value may follow a JSON-like key's colon directly.
    nodeStart = next === ':';
    return nodeStart ? j + 1 : j;
  };
  for (let i = 0; i < raw.length; ) {
    const char = raw[i]!;
    if (YAML_SPACE.test(char)) {
      i += 1;
      continue;
    }
    if (char === '#' && (i === 0 || YAML_SPACE.test(raw[i - 1]!))) {
      flow.nodeStart = nodeStart;
      return i;
    }
    if (nodeStart) {
      if (char === '"' || char === "'") {
        const end = yamlQuoteEnd(raw, i);
        if (end === -1) return null;
        const nextIndex = finishNode(end + 1);
        if (nextIndex === null) return null;
        i = nextIndex;
        continue;
      }
      if (i === 0 && raw.startsWith('---') && indicatorAt(2)) {
        i += 3;
        continue;
      }
      if (
        ('-?'.includes(char) && indicatorAt(i)) ||
        (char === ':' && (indicatorAt(i) || flowClosers.length > 0))
      ) {
        i += 1;
        continue;
      }
      // An anchor, tag or alias: the node, if any, starts after it.
      if ('&!*'.includes(char)) {
        // A verbatim tag's URI may hold flow indicators.
        if (raw.startsWith('!<', i)) {
          const end = raw.indexOf('>', i + 2);
          if (end === -1) return null;
          i = end + 1;
          continue;
        }
        while (
          i < raw.length &&
          !YAML_SPACE.test(raw[i]!) &&
          !(
            flowClosers.length > 0 &&
            (YAML_FLOW_INDICATOR.test(raw[i]!) || raw[i] === ':')
          )
        )
          i += 1;
        continue;
      }
    }
    if ((char === '[' || char === '{') && (nodeStart || flowClosers.length)) {
      flowClosers.push(char === '[' ? ']' : '}');
      nodeStart = true;
    } else if ((char === ']' || char === '}') && flowClosers.length) {
      if (flowClosers.pop() !== char) return null;
      const nextIndex = finishNode(i + 1);
      if (nextIndex === null) return null;
      i = nextIndex;
      continue;
    } else if (char === ',' && flowClosers.length) {
      nodeStart = true;
    } else if (char === ':' && indicatorAt(i)) {
      nodeStart = true;
    } else {
      nodeStart = false;
    }
    i += 1;
  }
  flow.nodeStart = nodeStart;
  return raw.length;
}

/** Preserve every byte except a recognized pin in a dependency context. */
function contentSkeleton(
  path: string,
  name: string,
  content: string,
): string | null {
  if (name.endsWith('.json')) return jsonSkeleton(name, content);
  // JSONC needs a structural parser before it can safely bypass review.
  if (name.endsWith('.jsonc')) return null;
  // Executable manifests need a language parser to distinguish dependency calls
  // from arbitrary methods and string bodies.
  if (
    name.startsWith('build.gradle') ||
    ['gemfile', 'podfile', 'mix.exs'].includes(name)
  )
    return null;
  if (isDockerfileName(name)) return dockerfileSkeleton(content);
  if ((name.endsWith('.toml') || name === 'pipfile') && /'''|"""/.test(content))
    return null;
  let section = '';
  let yamlSection = '';
  // Maven versions are pins only inside an artifact declaration; the
  // project's own and its parent's `<version>` are not.
  let mavenArtifact = false;
  const yaml = /\.ya?ml$/.test(name);
  // YAML breaks lines on a lone CR, and YAML 1.1 parsers also on NEL, LS and
  // PS; reject them up front so comment-only and block-scalar lines cannot
  // hide a line break before `validYamlLine` runs.
  if (yaml && /\r(?!\n)|[\u0085\u2028\u2029]/.test(content)) return null;
  // YAML separates tokens only with a space or a tab, but the scan's `\s` and
  // `trimStart()` also treat other Unicode whitespace as separation; a key,
  // anchor or indent holding one would be misread, so it keeps the review route.
  if (
    yaml &&
    /[\v\f\u00a0\u1680\u2000-\u200a\u202f\u205f\u3000\ufeff]/.test(
      content.replace(/^\uFEFF/, ''),
    )
  )
    return null;
  let scalarIndent: number | undefined;
  // The column of the node that owns a value starting on a later line: the
  // key, or the last `-` / `?` / `:` indicator of a line without one.
  let ownerColumn = -1;
  let unsupportedQuotes = false;
  const flowClosers: string[] = [];
  const flowState = { nodeStart: true };
  const yamlParents: { key: string; indent: number }[] = [];
  const skeleton = content
    .split('\n')
    .map((raw, lineIndex) => {
      const line = raw.trim();
      let yamlPath: string[] = [];
      if (yaml) {
        const yamlLine = lineIndex === 0 ? raw.replace(/^\uFEFF/, '') : raw;
        const indent = yamlLine.length - yamlLine.trimStart().length;
        if (scalarIndent !== undefined) {
          if (!line || indent > scalarIndent) return raw;
          scalarIndent = undefined;
        }
        // Blank and comment-only lines carry no structure; they must not pop
        // the parent path of the entries that follow them.
        if (!line || line.startsWith('#')) return raw;
        // Reject a line whose quoted scalar does not close, that has text
        // after a closed one, or whose flow closer does not match. Balanced
        // single-line strings remain supported; block scalar bodies stay
        // literal. An apostrophe in a plain scalar or a trailing comment opens
        // nothing. Only a leading BOM is skipped.
        const inFlow = flowClosers.length > 0;
        const codeEnd = validYamlLine(yamlLine, flowClosers, flowState);
        if (codeEnd === null) {
          unsupportedQuotes = true;
          return raw;
        }
        // Flow content is not block structure: its indentation names no
        // parent, so nothing on a line that starts inside a flow collection is
        // masked.
        if (inFlow) return raw;
        // A block scalar header outside the comment (`# see: |` is not one),
        // and never inside a flow collection, where `|` and `>` are plain.
        // Its body is every following line indented past the node that owns
        // the scalar, and nothing else: body lines skip the quote and flow
        // checks, so ending the body at a shallower column would hide a
        // quoted scalar or flow collection that opens on a structural line.
        const code = yamlLine.slice(0, codeEnd);
        const indicators = YAML_LEADING_INDICATORS.exec(code)?.[1] ?? '';
        const node = code.trimStart().slice(indicators.length);
        const nodeColumn =
          node &&
          !YAML_OWN_LINE_BLOCK_SCALAR.test(node) &&
          !YAML_PROPERTIES_ONLY.test(node)
            ? indent + indicators.length
            : indent + indicators.trimEnd().length - 1;
        if (flowClosers.length === 0) {
          if (YAML_INLINE_BLOCK_SCALAR.test(code)) {
            // A `--- |` document scalar's body may start at column 0.
            scalarIndent = code.startsWith('---') ? -1 : nodeColumn;
            return raw;
          }
          // A header on its own line belongs to the node that owns a value on
          // the lines above (`run:` then `  |`), past any lines holding only
          // that node's properties; its body may sit at the header's column.
          // A header at or left of its owner would widen the body over the
          // owner's siblings, so it keeps the review route.
          if (YAML_OWN_LINE_BLOCK_SCALAR.test(code)) {
            if (indent <= ownerColumn) unsupportedQuotes = true;
            scalarIndent = ownerColumn;
            return raw;
          }
        }
        if (indicators || !YAML_PROPERTIES_ONLY.test(node))
          ownerColumn = nodeColumn;
        const entry = YAML_ENTRY.exec(yamlLine);
        const entryIndent =
          indent + (/^\s*((?:-(?:\s+|$))*)/.exec(yamlLine)?.[1]?.length ?? 0);
        while (
          yamlParents.length &&
          yamlParents[yamlParents.length - 1]!.indent >= entryIndent
        )
          yamlParents.pop();
        if (entry) {
          const key = entry[3] ?? entry[4] ?? entry[5]!.replace(/''/g, "'");
          yamlPath = [...yamlParents.map((parent) => parent.key), key];
          yamlParents.push({ key, indent: entryIndent });
        } else {
          // A key this scan cannot read (an escaped quoted key, an explicit
          // `? key` / `: value` pair, a key with spaces) or a bare node still
          // owns the lines nested under it: give them no dependency path.
          yamlParents.push({ key: '\0', indent: entryIndent });
        }
      }
      if (MANIFEST_BASENAMES.has(name)) {
        if (name === 'pom.xml') {
          if (/^<(dependency|plugin|extension)>$/.test(line))
            mavenArtifact = true;
          else if (/^<\/(dependency|plugin|extension)>$/.test(line))
            mavenArtifact = false;
          if (!mavenArtifact) return raw;
        }
        if (
          name.endsWith('.toml') ||
          name === 'pipfile' ||
          name === 'setup.cfg'
        ) {
          const header = /^\[([^\]]+)\]$/.exec(line);
          if (line.startsWith('[')) section = header?.[1] ?? '';
          const dependencySection =
            name === 'cargo.toml'
              ? /^(?:(?:target\..+\.)?(?:dependencies|dev-dependencies|build-dependencies))$/.test(
                  section,
                )
              : name === 'pipfile'
                ? /^(packages|dev-packages)$/.test(section)
                : /^tool\.poetry\.(?:group\.[^.]+\.)?(?:dependencies|dev-dependencies)$/.test(
                    section,
                  );
          if (!dependencySection) return raw;
        }
        if (name.endsWith('.yaml')) {
          const header = /^(\w+):\s*$/.exec(raw);
          if (header) yamlSection = header[1]!;
          else if (/^\S/.test(raw) && line && !line.startsWith('#'))
            yamlSection = '';
          if (
            !(
              name === 'pnpm-workspace.yaml'
                ? /^(catalog|catalogs)$/
                : /^(dependencies|dev_dependencies|dependency_overrides)$/
            ).test(yamlSection)
          )
            return raw;
        }
        if (!isManifestPinLine(name, line)) return raw;
        if (line.includes('{')) {
          return raw.replace(
            /(\bversion\s*=\s*)("[^"]*"|'[^']*')/,
            '$1"<pin>"',
          );
        }
        if (name === 'go.mod' || name === 'go.work')
          return raw.replace(/(^|\s)(?:go)?v?\d[\w.+-]*(?=\s|$)/, '$1<pin>');
        if (name === 'pom.xml')
          return raw.replace(/(<version>).*?(<\/version>)/, '$1<pin>$2');
        return raw.replace(
          /([:=]\s*)(.+?)(,?\s*)$/,
          (_, prefix: string, value: string, suffix: string) =>
            `${prefix}${maskQuotedVersion(value)}${suffix}`,
        );
      }
      if (REQUIREMENTS_FILE.test(name)) {
        if (isRequirementPinLine(line))
          return raw.replace(/(===|==|>=|<=|~=|!=|<|>)\s*[\w.*+!-]+/g, '<pin>');
        if (/^--hash=/.test(line))
          return raw.replace(/--hash=\S+/, '--hash=<pin>');
        return raw;
      }
      // A quoted key cannot supply path separators, and an unreadable key
      // must never satisfy a job or service name wildcard.
      if (yamlPath.some((key) => key.includes('/') || key.includes('\0')))
        return raw;
      const workflow = isWorkflowPath(path, name);
      const keys = yamlPath.join('/');
      if (
        workflow &&
        /^(?:jobs\/[^/]+\/steps|runs\/steps)\/uses$/.test(keys) &&
        isActionPinLine(line)
      ) {
        // Only a version-shaped comment (`# v4.1.1`) is masked; any other
        // comment text must match exactly.
        return raw
          .replace(/(@)([^\s"']+)/, '$1<pin>')
          .replace(/\s+#\s*v?\d[\w.+-]*\s*$/, ' #<comment>');
      }
      const imageContext = workflow
        ? /^(?:jobs\/[^/]+\/(?:container|services\/[^/]+)\/image|runs\/image)$/.test(
            keys,
          )
        : /^(?:docker-)?compose(?:[.-][\w.-]+)?\.ya?ml$/.test(name) &&
          /^services\/[^/]+\/image$/.test(keys);
      if (imageContext && isImageLine(line))
        return raw.replace(
          /(image:\s*)(\S+)/,
          (_, prefix: string, reference: string) =>
            `${prefix}${maskImageReference(reference)}`,
        );
      return raw;
    })
    .join('\n');
  // A flow collection left open hides where the following nodes start.
  return unsupportedQuotes || flowClosers.length > 0 ? null : skeleton;
}

/**
 * Whether one changed file is a dependency pin change and nothing else.
 *
 * `changedLines` holds the added and deleted lines without their diff prefix;
 * blank lines are ignored. A lockfile qualifies on its name, and a submodule
 * gitlink on its mode. Every other kind also needs complete pinned before/after
 * content so version-shaped script/config values cannot qualify by themselves.
 */
export function isDependencyPinChange(file: ChangedFile): boolean {
  if (file.metadataChanged) return false;
  if (file.submodule === true) {
    return true;
  }
  const path = file.path.replace(/\\/g, '/').replace(/^\.\//, '');
  const name = path.slice(path.lastIndexOf('/') + 1).toLowerCase();
  const kind = lineKind(path, name);
  if (kind === null) {
    return false;
  }
  if (kind === 'lockfile') {
    return true;
  }
  if (file.beforeContent === undefined || file.afterContent === undefined)
    return false;
  const lines = (file.changedLines ?? [])
    .map((line) => line.trim())
    .filter((line) => line !== '');
  if (lines.length === 0) {
    return false;
  }
  if (!lines.every(kind.isAllowed) || !lines.some(kind.isPin)) return false;
  const before = contentSkeleton(path, name, file.beforeContent);
  const after = contentSkeleton(path, name, file.afterContent);
  return (
    before !== null &&
    before === after &&
    file.beforeContent !== file.afterContent
  );
}
