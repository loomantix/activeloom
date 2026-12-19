/**
 * Whole-operation forge seam (ADR 0022).
 *
 * Each operation is one forge action the review ledger performs, expressed in
 * the record shapes the ledger already verifies. The GitHub adapter is the
 * existing `github.ts` code; another forge's adapter translates its own API
 * into the same shapes, so marker, fingerprint and ownership checks stay
 * shared. Only the operations `/critique` Lean uses are extracted.
 */
import type {
  GitHubReviewCommentNode,
  GitHubReviewThreadNode,
} from '../types.js';

/** Forges the ledger can address. */
export type ForgeKind = 'github' | 'gitlab';

/** How the ledger decided which forge a repository lives on. */
export type ForgeSource = 'override' | 'config' | 'remote' | 'default';

/** The resolved forge for the current repository. */
export interface ForgeSettings {
  kind: ForgeKind;
  /** Web/API host, with an optional port. */
  host: string;
  source: ForgeSource;
}

/** Head and base of a pull or merge request. */
export interface ChangeView {
  headSha: string;
  /** Tip of the target branch the change is compared against. */
  baseSha: string;
}

/** Status of the pipeline (or check rollup) at the change's head. */
export interface HeadPipeline {
  /** Commit the pipeline ran on, or null when the change has none. */
  sha: string | null;
  /** Forge-neutral status. */
  status: 'success' | 'failed' | 'pending' | 'canceled' | 'skipped' | 'none';
  /** Forge-native status, for diagnostics. */
  rawStatus: string | null;
  jobs: Array<{ name: string; status: string }>;
}

/** Location of a new inline finding. */
export interface InlineCommentRequest {
  body: string;
  commitId: string;
  path?: string | undefined;
  line?: number | undefined;
  side?: string | undefined;
  fileLevel?: boolean | undefined;
}

/**
 * A conversation comment in the ledger's row shape: `id`, `body`,
 * `user.login`, `created_at`, `updated_at`, and `lastEditedAt` (null when the
 * body was never edited). Rows from forges whose comments can be internal or
 * system-generated never include those.
 */
export type NoteRow = Record<string, unknown>;

/** The operations `/critique` Lean performs on a change. */
export interface ForgeOperations {
  readonly kind: ForgeKind;
  authenticatedUser(): string;
  viewChange(repo: string, change: number): ChangeView;
  /** Changed paths mapped to their unified-diff hunk text, or null. */
  listChangeFiles(repo: string, change: number): Record<string, string | null>;
  listNotes(repo: string, change: number): NoteRow[];
  getNote(repo: string, change: number, noteId: number): NoteRow;
  postNote(repo: string, change: number, body: string): NoteRow;
  deleteNote(repo: string, change: number, noteId: number): void;
  listInlineComments(repo: string, change: number): GitHubReviewCommentNode[];
  getInlineComment(
    repo: string,
    change: number,
    commentId: number,
  ): GitHubReviewCommentNode;
  postInlineComment(
    repo: string,
    change: number,
    request: InlineCommentRequest,
  ): GitHubReviewCommentNode;
  replyToInlineComment(
    repo: string,
    change: number,
    commentId: number,
    body: string,
  ): GitHubReviewCommentNode;
  deleteInlineComment(repo: string, change: number, commentId: number): void;
  /**
   * Every review thread as the raw page list a `--threads-file` snapshot
   * holds, so a sealed snapshot is forge-neutral.
   */
  reviewThreadPages(repo: string, change: number): unknown[];
  setThreadResolved(
    repo: string,
    change: number,
    threadId: string,
    resolved: boolean,
  ): void;
  /** Thread state read for verification; throws when it cannot be proven. */
  readThread(
    repo: string,
    change: number,
    threadId: string,
  ): GitHubReviewThreadNode;
  headPipeline(repo: string, change: number): HeadPipeline;
}
