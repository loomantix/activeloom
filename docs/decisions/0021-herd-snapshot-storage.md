# 0021 — Herd review inputs are shared, content-addressed snapshots off tmpfs

- Status: accepted
- Date: 2026-12-16

## Context

Every `hreview` chain reads two trees outside the candidate: the policy at the
target branch tip and the tooling at the trusted controller commit.
`reviewer-entry.py` requires each to be its own git top level at the pinned
commit with an empty `git status --porcelain --ignored`, and the policy tree to
share the candidate's object store. Herders made both as fresh checkouts in
per-PR scratch under `/tmp/activeloom-herd`, sometimes again after a restart,
and nothing removed them. One review held about 1,950 files; on a host whose
`/tmp` is an inode-bounded tmpfs, the accumulation exhausts inodes.

## Decision

- **Dedupe key: (object store, commit SHA).** A snapshot is a detached worktree
  at `<root>/snapshots/<store-id>/<sha>/`, `store-id` being a hash of the
  source's real `git-common-dir`. Worktrees, not `git archive` or sparse
  exports, because the entry checks need Git metadata; a worktree also shares
  the repository's objects, so it costs only the working files. Policy and
  tooling at one commit, every round and restart, and every consumer reading
  the same controller commit share one snapshot.
- **Read-only and locked.** Write bits are removed and the worktree is
  `git worktree lock`ed so `git worktree prune` and `remove` leave it alone.
  A snapshot failing the entry checks is rebuilt only when nobody leases it;
  otherwise the run blocks.
- **Leases.** `snapshot` records a lease naming the run's scratch directory
  beside the snapshot, and the snapshot in that directory's `snapshots.json`. A
  lease is live while its scratch directory exists; an unreadable lease counts
  as live.
- **Concurrency.** One `flock` per object store serializes materialization,
  lease changes and collection, so a snapshot cannot be collected between
  creation and lease. `gc` takes it non-blocking and skips a busy store.
- **Lifecycle and GC safety.** `release` removes a run's scratch directory once
  GitHub reports its PR merged or closed (other keys: no change for 24 hours),
  and never while the run lock is held; the directory goes before its leases.
  `gc` applies the same rule to every scratch directory, then removes snapshots
  with no live lease and unused for `storage.snapshot_ttl_days` (default 7),
  measured from a stamp refreshed on each lease and release. Run state and locks
  stay under the user cache and restart approvals stay under user config, apart
  from scratch, and are never collected: they are the durable audit state.
- **Default root off tmpfs.** `storage.root` in `herd.json`, default
  `$XDG_CACHE_HOME/activeloom-herd` (else `~/.cache/activeloom-herd`), limited
  to the shell-safe characters `reviewer-entry.py` accepts.
- **Migration.** `migrate-legacy` applies the release rules to the old
  `$TMPDIR/activeloom-herd/<owner>__<name>/<skill>/<key>/` directories, removes
  the inactive ones and prunes the worktrees they registered. A run still active
  there keeps its saved paths and directory until it ends.

## Why it stands

Review semantics do not change: the entry checks, exact-head pins, run state
and ledger are untouched, and the trees a pass reads are byte-identical to the
checkouts they replace. What changes is that a review's scratch grows with its
own notes, not with the repository, and every byte has an owner that can say
when it is safe to remove.
