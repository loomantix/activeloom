import { readdirSync, readFileSync } from 'node:fs';
import ts from 'typescript';
import { describe, expect, it } from 'vitest';

/**
 * The one audited exception: invariant execution may start processes, but
 * only `git` and an argv (a rule's, or the classifier checker CLI's that
 * invariants-classifier.ts builds), never through a shell, and only through
 * the named functions below. It opens no network route of its own; OS-level
 * containment of a rule command is deferred (see invariants-exec.ts).
 */
const INVARIANT_EXEC = 'invariants-exec.ts';
const INVARIANT_CHILD_PROCESS = new Set(['execFileSync', 'spawn']);
const INVARIANT_SPAWN_COMMANDS = new Set(["'git'", 'argv[0]!']);

function invariantExecViolations(
  parsed: ts.SourceFile,
  node: ts.Node,
): string[] {
  const violations: string[] = [];
  if (
    ts.isImportDeclaration(node) &&
    ts.isStringLiteral(node.moduleSpecifier) &&
    node.moduleSpecifier.text === 'node:child_process'
  ) {
    const bindings = node.importClause?.namedBindings;
    if (
      node.importClause?.name !== undefined ||
      bindings === undefined ||
      !ts.isNamedImports(bindings)
    )
      violations.push('child_process must be imported by name');
    else
      for (const element of bindings.elements) {
        const imported = (element.propertyName ?? element.name).text;
        if (
          !INVARIANT_CHILD_PROCESS.has(imported) ||
          element.propertyName !== undefined
        )
          violations.push(`child_process.${imported}`);
      }
  }
  if (
    ts.isCallExpression(node) &&
    node.expression.getText(parsed) === 'spawn'
  ) {
    const command = node.arguments[0]?.getText(parsed) ?? '';
    if (!INVARIANT_SPAWN_COMMANDS.has(command))
      violations.push(`spawn ${command}`);
    const options = node.arguments[2];
    const shellOff =
      options !== undefined &&
      ts.isObjectLiteralExpression(options) &&
      options.properties.some(
        (p) =>
          ts.isPropertyAssignment(p) &&
          p.name.getText(parsed) === 'shell' &&
          p.initializer.kind === ts.SyntaxKind.FalseKeyword,
      );
    if (!shellOff) violations.push('spawn without an explicit shell: false');
  }
  return violations;
}

/** Architectural tripwire, not a sandbox for untrusted package code or gh. */
function networkViolations(name: string, source: string): string[] {
  const parsed = ts.createSourceFile(
    name,
    source,
    ts.ScriptTarget.Latest,
    true,
  );
  const violations: string[] = [];
  function visit(node: ts.Node): void {
    if (
      ts.isImportDeclaration(node) &&
      ts.isStringLiteral(node.moduleSpecifier)
    ) {
      const spec = node.moduleSpecifier.text;
      if (
        !spec.startsWith('./') &&
        !spec.startsWith('node:') &&
        spec !== '@babel/parser'
      )
        violations.push(spec);
      if (/^(?:node:)?(?:https?|net|tls|dgram|dns|http2)$/.test(spec))
        violations.push(spec);
      if (
        spec === 'node:child_process' &&
        !['github.ts', 'ledger.ts', INVARIANT_EXEC].includes(name)
      )
        violations.push(spec);
    }
    if (name === INVARIANT_EXEC)
      violations.push(...invariantExecViolations(parsed, node));
    if (
      (ts.isCallExpression(node) || ts.isNewExpression(node)) &&
      /^(?:fetch|WebSocket|XMLHttpRequest|require|import)$/.test(
        node.expression.getText(parsed),
      )
    ) {
      violations.push(node.expression.getText(parsed));
    }
    if (
      ts.isCallExpression(node) &&
      node.expression.getText(parsed) === 'execFileSync'
    ) {
      const command = node.arguments[0]?.getText(parsed);
      if (
        command !== "'git'" &&
        !(
          name === 'github.ts' &&
          command === 'command' &&
          source.includes("const command = 'gh';")
        )
      )
        violations.push(`subprocess ${command}`);
    }
    ts.forEachChild(node, visit);
  }
  visit(parsed);
  return violations;
}

describe('GitHub-only network architecture', () => {
  it('keeps network access behind the gh runner; remaining subprocesses are local git', () => {
    const root = new URL('../', import.meta.url);
    for (const name of readdirSync(root).filter((file) =>
      file.endsWith('.ts'),
    )) {
      expect(
        networkViolations(name, readFileSync(new URL(name, root), 'utf8')),
        name,
      ).toEqual([]);
    }
  });

  it.each([
    "import https from 'node:https';",
    "import client from 'external-ingestion';",
    "fetch('https://example.invalid');",
    "import { execFileSync } from 'node:child_process'; execFileSync('curl', []);",
  ])('rejects a new network route: %s', (source) => {
    expect(networkViolations('telemetry.ts', source).length).toBeGreaterThan(0);
  });

  it.each([
    "import { spawn } from 'node:child_process'; spawn('git', [], {});",
    "import { exec } from 'node:child_process'; exec('ls');",
    "import * as cp from 'node:child_process';",
    "import { spawn as run } from 'node:child_process';",
    "import { spawn } from 'node:child_process'; spawn('sh', ['-c', 'x'], { shell: false });",
    "import { spawn } from 'node:child_process'; spawn(argv[0]!, [], { shell: true });",
    "import { execFileSync } from 'node:child_process'; execFileSync('curl', []);",
    "import https from 'node:https';",
    "fetch('https://example.invalid');",
  ])('holds the invariant carve-out to its audited shape: %s', (source) => {
    expect(networkViolations(INVARIANT_EXEC, source).length).toBeGreaterThan(0);
  });

  it('accepts the audited invariant execution shape', () => {
    expect(
      networkViolations(
        INVARIANT_EXEC,
        "import { execFileSync, spawn } from 'node:child_process'; spawn('git', [], { shell: false }); spawn(argv[0]!, [], { shell: false }); execFileSync('git', []);",
      ),
    ).toEqual([]);
  });

  it.each(['invariants.ts', 'invariants-classifier.ts'])(
    'keeps the carve-out to invariant execution alone: %s',
    (name) => {
      expect(
        networkViolations(
          name,
          "import { spawn } from 'node:child_process'; spawn(argv[0]!, [], { shell: false });",
        ),
      ).toContain('node:child_process');
    },
  );
});
