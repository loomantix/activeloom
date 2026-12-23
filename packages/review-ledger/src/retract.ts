import {
  DISPOSITION_V3_RE,
  FINDING_V3_RE,
  SEVERITY_V3_RE,
  TELEMETRY_MARKER_PREFIX,
} from './constants.js';
import { fail, LedgerError } from './errors.js';
import {
  assertActor,
  assertLiveActor,
  deleteReviewComment,
  getAllIssueComments,
  getAllReviewComments,
  verifyComment,
} from './github.js';
import { sha256Text } from './hash.js';
import { matchMarkerLine } from './protocol.js';
import { matchRevalidation, REVALIDATION_HASH_ERROR } from './revalidation.js';

export interface RetractRecordParams {
  repo: string;
  pr: number;
  commentId: number;
  actor?: string | undefined;
}

export interface RetractRecordResult {
  comment_id: number;
  marker: string;
  retracted: true;
}

const HASHED_RECORDS: ReadonlyArray<readonly [string, RegExp]> = [
  ['<!-- local-review:v3', FINDING_V3_RE],
  ['<!-- local-review-disposition:v3', DISPOSITION_V3_RE],
  ['<!-- local-review-severity:v3', SEVERITY_V3_RE],
];

/**
 * Name the hashed record a body carries when its content hash fails, or null.
 *
 * Only a well-formed marker line whose digest disagrees with the stored content
 * qualifies. A record that verifies, or one that is malformed in some other
 * way, is not something this recovery path may remove.
 */
export function failedHashMarker(body: string): string | null {
  for (const [marker, pattern] of HASHED_RECORDS) {
    if (!body.startsWith(`${marker} `)) continue;
    let matched: ReturnType<typeof matchMarkerLine>;
    try {
      matched = matchMarkerLine(body, pattern, marker);
    } catch {
      return null;
    }
    if (matched === null) return null;
    return sha256Text(matched.content) === matched.match.groups!['content_sha']
      ? null
      : marker;
  }
  if (body.startsWith('<!-- local-review-revalidation:')) {
    try {
      matchRevalidation(body);
    } catch (error) {
      if (
        error instanceof LedgerError &&
        error.message === REVALIDATION_HASH_ERROR
      )
        return '<!-- local-review-revalidation:v1';
    }
  }
  return null;
}

function isLedgerRecord(body: unknown): boolean {
  return (
    typeof body === 'string' &&
    body
      .split('\n')
      .some(
        (line) =>
          line.startsWith('<!-- local-review') &&
          !line.startsWith(TELEMETRY_MARKER_PREFIX),
      )
  );
}

function createdAt(row: Record<string, unknown>, label: string): number {
  const value = Date.parse(String(row['created_at'] ?? ''));
  if (!Number.isFinite(value)) fail(`${label} has no creation time`);
  return value;
}

/**
 * Whether the comment's body was edited after it was created.
 *
 * GitHub rewriting a body as it stores it leaves no edit behind; an owner
 * editing a stored record does. A row that cannot show which happened fails
 * closed. `lastEditedAt`, when the row carries it, is the edit time itself;
 * otherwise `updated_at` must equal `created_at`.
 */
function editedAfterCreation(
  row: Record<string, unknown>,
  label: string,
): boolean {
  if ('lastEditedAt' in row) {
    const edited = row['lastEditedAt'];
    if (edited === null) return false;
    if (typeof edited === 'string' && edited !== '') return true;
    fail(`${label} has unreadable edit metadata`);
  }
  const created = createdAt(row, label);
  const updated = Date.parse(String(row['updated_at'] ?? ''));
  if (!Number.isFinite(updated)) fail(`${label} has no update time`);
  return updated !== created;
}

/**
 * Delete an actor-owned review comment whose ledger record fails its content
 * hash, so that the rest of the ledger can be read again.
 *
 * Only a comment GitHub altered as it stored it qualifies. One edited after it
 * was posted is refused: its original text must be restored, because deleting
 * it would remove review evidence the edit merely damaged.
 *
 * The record must be the most recent ledger record on the pull request: no
 * other review or conversation comment carrying a local-review marker, by any
 * author, may have been created after it. A later record may have been decided
 * against the one being removed, and deleting it would leave that decision
 * standing without its evidence.
 */
export function retractRecord(
  params: RetractRecordParams,
): RetractRecordResult {
  if (!Number.isSafeInteger(params.commentId) || params.commentId < 1) {
    fail('comment-id must be a positive integer');
  }
  const actor = assertLiveActor(assertActor(params.actor));
  const reviewRows = getAllReviewComments(params.repo, params.pr) as Array<
    Record<string, unknown>
  >;
  const issueRows = getAllIssueComments(params.repo, params.pr);
  assertLiveActor(actor);

  const target = reviewRows.find((row) => row['id'] === params.commentId);
  if (target === undefined) {
    fail(
      `review comment ${params.commentId} is not on ${params.repo}#${params.pr}`,
    );
  }
  const author = (target['user'] ?? target['author']) as
    | { login?: string }
    | undefined;
  if (author?.login !== actor) {
    fail(
      `review comment ${params.commentId} is not owned by the authenticated actor`,
    );
  }
  const body = String(target['body'] ?? '');
  const marker = failedHashMarker(body);
  if (marker === null) {
    fail(
      `review comment ${params.commentId} is not a ledger record with a failed content hash; only such a record can be retracted`,
    );
  }

  if (editedAfterCreation(target, `review comment ${params.commentId}`)) {
    fail(
      `review comment ${params.commentId} was edited after it was posted; restore its original text instead of retracting it`,
    );
  }

  const targetTime = createdAt(target, `review comment ${params.commentId}`);
  const later = [
    ...reviewRows
      .filter((row) => row !== target && isLedgerRecord(row['body']))
      .filter((row) => {
        const time = createdAt(row, `review comment ${String(row['id'])}`);
        return (
          time > targetTime ||
          (time === targetTime && Number(row['id']) > params.commentId)
        );
      }),
    // Issue and review comment ids are separate sequences, so a tie on time
    // cannot be ordered and fails closed.
    ...issueRows
      .filter((row) => isLedgerRecord(row['body']))
      .filter(
        (row) =>
          createdAt(row, `PR comment ${String(row['id'])}`) >= targetTime,
      ),
  ];
  if (later.length > 0) {
    fail(
      `review comment ${params.commentId} is not the most recent ledger record; ${later.length} later record(s) exist, so it cannot be retracted safely`,
    );
  }

  verifyComment(params.repo, params.commentId, body, actor, params.pr);
  deleteReviewComment(params.repo, params.pr, params.commentId);
  assertLiveActor(actor);
  return { comment_id: params.commentId, marker, retracted: true };
}
