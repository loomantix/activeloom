# 0023 — Reviewer order is drawn once per PR by the run controller

- Status: accepted
- Date: 2026-12-25

## Context

A review cycle runs its engines in the order the profile lists them, so the
same engine always reviews first and any difference between engines is
confounded with position. The review profile can now mark a tier's order
`random` (`order_mode.<tier>`). Something has to turn that setting into one
order per pull request, in a way no participant can reroll and every later
reader can audit.

PR comments are the public run ledger. GitHub offers no atomic
create-if-absent on them, and the review chain has no other shared store across
machines.

## Decision

- **The run controller draws, never the profile helper or the caller.** A draw
  the caller could repeat before committing would be a reroll lever. `start-run`
  requires `--order-source profile|explicit` on every fresh sequenced start; an
  inheriting restart omits both the plan and the source. A missing source fails
  rather than defaulting, because either default is wrong for someone: one
  silently shuffles a named plan, the other skips the opt-in.
- **Participation is verified before the draw.** Under `profile` the
  controller reads the tier's order and mode itself. Each configured engine the
  run omits needs an allowlisted `--exclude <engine>:<reason>`. Omissions,
  duplicates, substitutions and reordering are refused, and nothing is added or
  dropped for balance. Cycles keep two or three distinct engines, so a material
  fix is still verified by a different engine; one remaining engine takes an
  explicit one-engine chain, recorded `mode=fixed reason=single`.
- **The draw is uniform over the legal orders** (`uniform-v1`, from
  `secrets.SystemRandom`). No current rule pins a slot in a profile cycle, so
  every permutation is legal; a future rule would narrow the set, a sole legal
  order is recorded `fixed` with reason `constrained`, and none blocks. The
  author takes no new position. Tests inject a seeded generator in-process;
  there is no seed flag or environment variable.
- **The order is bound in hashed run content.** A
  `local-review-order:v1` marker (mode, policy, reason and the exclusions) sits
  next to the sequence or plan marker. The vendored ledger's run marker and
  digest contract are unchanged. A markerless run is unrecorded, never read as
  `fixed`.
- **One commitment per PR.** Every later run (restart, replay, owner transition,
  scope keep) inherits the realized order. A same-roster reshuffle of a drawn
  order is refused. Changed participation, or an order that cannot be
  recovered, needs the existing restart authority with an explicit plan. A
  replacement PR draws afresh.
- **Coordination uses the existing ledger model.** The starting host takes a
  lock and reserves the order before drawing, under the user's state directory,
  so crashes, retries and concurrent starts on that host replay one commitment.
  The controller publishes the run and then rechecks the PR-wide lifecycle.
  A reservation whose run was never published binds like a published order:
  naming exactly that order starts it with its original marker, reordering a
  drawn roster is refused, and any other plan needs `--restart` with an explicit
  plan. That authority also replaces a reservation too damaged to read.
  Silent PRs reserve inside their local store and publish nothing.

## Limits

- **Cross-machine races fail closed, they are not prevented.** Two machines
  that start the same PR at the same moment each reserve locally and publish.
  The lifecycle check then sees a forked run chain and refuses both: the PR is
  blocked until a human reconciles it, and neither host redraws. Reconciling can
  let someone choose between the two drawn orders. That small reroll lever is
  accepted, because closing it needs an atomic cross-machine primitive that PR
  comments lack, and a coordination branch or wider token scope would break ADR
  0016's boundaries. Herd guidance already keeps one coordinating host per
  repository.
- **Silent stores are isolated.** A silent PR's reservation lives in one
  checkout's local store, so another clone of the same repository reviewing the
  same PR silently cannot see it.
- **Older controllers run the fixed order.** The profile sets no reader floor
  for `order_mode`, so a checkout older than this record ignores it and its runs
  carry no order marker.

## Consequences

Callers name their source: `hreview` passes `profile` with any exclusions, and
manual chains pass `explicit`. The review-chain runner passes `explicit` for a
plan the user named, and `profile` when its caller says the cycle is the
profile's. Metrics that read
assignment come from the marker (#761), and are never control evidence.
