#!/usr/bin/env node
/**
 * Executable entry point for the `review-ledger` CLI.
 *
 * The runnable side effect lives here rather than in `cli.ts` so that importing
 * the library never starts a CLI run. Guarding by inspecting `process.argv[1]`
 * cannot do that safely: the package's own installed path contains the CLI's
 * name, so any such check fires on plain imports too.
 */
import { runCli } from './cli.js';
import { writeRequestLog } from './gh-cache.js';

// Opt-in measurement: one line of request counts per command.
process.on('exit', () => writeRequestLog(process.argv[2] ?? ''));

function report(error: unknown): void {
  // console.error + exitCode rather than stderr.write + process.exit: when
  // stderr is a pipe, process.exit can terminate before the write drains and
  // the run fails with no diagnostic at all.
  const err = error as { message?: string; name?: string; cause?: unknown };
  const kind = err.name === 'LedgerError' ? '' : 'unexpected error: ';
  const cause =
    err.cause === undefined
      ? ''
      : `\n  caused by: ${(err.cause as { message?: string })?.message ?? String(err.cause)}`;
  console.error(
    `review-ledger: ${kind}${err.message ?? String(error)}${cause}`,
  );
  process.exitCode = 1;
}

function settle(exitCode: number): void {
  if (exitCode !== 0) {
    process.exitCode = exitCode;
  }
}

try {
  const result = runCli();
  // Only `invariants` runs asynchronously: it waits on rule commands.
  if (typeof result === 'number') settle(result);
  else result.then(settle, report);
} catch (error: unknown) {
  report(error);
}
