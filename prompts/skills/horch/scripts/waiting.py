#!/usr/bin/env python3
"""Zero-token "waiting on you" ledger and inbox for horch workspaces.

`horch` is the only writer. It records each outstanding human action in its
workspace's `waiting.json` (beside `state.md` in the horch state directory) as
it raises an alert, and resolves it when the action is done. Any terminal can
then run `waiting.py list` to see every local workspace's waiting items without
an agent turn.

Contract:

- An item holds identifiers and enums only: a `(kind, reason)` pair from a
  closed table, a typed target (`pr`, `issue` or `workspace`), an optional
  head, run ID, occurrence token, source agent and pane, the source pane's
  herdr `state_change_seq` when it was raised, an opaque per-raise revision, a
  `reopened` flag, and for a grill sign-off the repository's hold label. No
  summary, command or URL is ever stored. Readers derive forge links from the
  repository and number, and fetch titles and tab labels live only for
  display, never storing them.
- The item ID is a digest of the identity `(repo, workspace, target_type,
  target, reason, head, run_id, occurrence)`. Raising the same item again keeps
  its `since`, updates `seen` and issues a fresh revision; `resolve` removes
  exactly one ID.
- `reconcile` checks every item against its reason's settle rule (`SETTLE`):
  a named check, `TRANSITION` (horch resolves it when the user answers in its
  tab) or `MANUAL(<code>)`. Evidence is read outside the lock within a
  30-second budget; under the lock each settled item is removed only when its
  revision is unchanged, and leaves a cleared record (identifiers, time and a
  fixed settle code). The newest 100 records stay until acknowledged and
  at least 72 hours old.
  `raise --reopen` (the user says an automatic clear was wrong) reopens the
  identity: a cleared record's original `since` returns and no check clears it
  again. A plain re-raise of a cleared identity is a fresh item. Nothing else is written, and a
  pass that settles nothing leaves the ledger untouched.
- The file header records the host, repository, workspace label, Herdr
  workspace ID and the owning orchestrator's pane, agent name and optional
  session. A write from another owner is refused until `adopt` confirms the
  recorded owner is gone.
- Every write holds `waiting.lock` for at most 10 seconds, writes a private
  temporary file, fsyncs it and replaces the ledger atomically. Reads and
  writes validate the whole file strictly: unknown keys, wrong types, invalid
  pairs, prose, commands and URLs are refused. A v1 ledger is read as v2 and
  written as v2 on the next authorized write; an unknown schema is refused.
- After a write the helper sets a display-only count on the owner's pane with
  `herdr pane report-metadata --source activeloom.horch-waiting --token
  horch_waiting=<n>` (no TTL; cleared at zero). A badge failure is reported in
  the JSON result and never fails the write.
- `list` reads every `<cache>/activeloom-herd/*/horch/*/waiting.json` and only
  reads. A ledger it cannot use is reported under `degraded_workspaces` while
  the rest still render. It checks owner liveness with `herdr agent list` and,
  with `--refresh`, runs the settle checks that need only one batched `gh`
  GraphQL read per repository and local herdr. Only a verified settlement
  hides an item; anything uncertain stays visible. Live titles and tab labels
  are untrusted display text: they never decide addressing or settlement.
- `focus` jumps to an item's pane, else its orchestrator, only after `herdr
  agent list` shows the recorded pane with the recorded agent name, workspace
  and session; otherwise it prints the forge link. The helper never prints or
  runs an approval command, never replies to a session and never dismisses an
  item.

Exit codes: 0 success (including a partial `list` and a `reconcile` that
spent its budget), 2 invalid input, invalid ledger or lock timeout, 3 refused (owner mismatch, live owner, unverifiable
owner).
"""

from __future__ import annotations

import argparse
import contextlib
import errno
import fcntl
import hashlib
import json
import os
import re
import secrets
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

SCHEMA = "horch-waiting:v2"
LEGACY_SCHEMA = "horch-waiting:v1"
LEDGER = "waiting.json"
LOCK = "waiting.lock"
BADGE_SOURCE = "activeloom.horch-waiting"
BADGE_TOKEN = "horch_waiting"
# v2 items and cleared records are larger than v1's, so a full v1 ledger still migrates.
MAX_LEDGER_BYTES = 1024 * 1024
MAX_ITEMS = 500
MAX_CLEARED = 100
CLEARED_HOLD_SECONDS = 72 * 3600
LOCK_TIMEOUT_SECONDS = 10.0
LOCK_RETRY_SECONDS = 0.05
HERDR_TIMEOUT_SECONDS = 5.0
GH_TIMEOUT_SECONDS = 20.0
GH_BATCH = 50
HELPER_TIMEOUT_SECONDS = 20.0
RECONCILE_BUDGET_SECONDS = 30.0
MAX_APPROVAL_FILE_BYTES = 64 * 1024

DECIDE, BLOCKED, ACT = "decide", "blocked", "act"
GROUP_TITLES = {DECIDE: "Decisions", BLOCKED: "Blocked", ACT: "Ready for you"}
GROUP_ORDER = (DECIDE, BLOCKED, ACT)

# reason -> (kind, allowed target types, urgency group). The pair (kind, reason) is closed.
REASONS: dict[str, tuple[str, frozenset[str], str]] = {
    "build-question": ("question", frozenset({"issue", "pr"}), DECIDE),
    "session-question": ("question", frozenset({"issue", "pr", "workspace"}), DECIDE),
    "scope-needed": ("question", frozenset({"workspace"}), DECIDE),
    "restart-approval": ("review", frozenset({"pr"}), DECIDE),
    "restart-budget-spent": ("review", frozenset({"pr"}), DECIDE),
    "scope-decision": ("review", frozenset({"pr"}), DECIDE),
    "transition-approval": ("review", frozenset({"pr"}), DECIDE),
    "waiver-pending": ("review", frozenset({"pr"}), DECIDE),
    "agy-gate": ("review", frozenset({"issue", "pr", "workspace"}), DECIDE),
    "user-pass": ("review", frozenset({"pr"}), ACT),
    "human-glance": ("review", frozenset({"pr"}), ACT),
    "merge-ready": ("merge", frozenset({"pr"}), ACT),
    "grill-signoff": ("signoff", frozenset({"issue"}), DECIDE),
    "promotion-approval": ("promotion", frozenset({"pr", "workspace"}), DECIDE),
    "manual-deploy": ("promotion", frozenset({"pr", "issue", "workspace"}), ACT),
    "artifact-approval": ("production", frozenset({"issue", "workspace"}), DECIDE),
    "ship-blocked": ("block", frozenset({"pr"}), BLOCKED),
    "chain-blocked": ("block", frozenset({"pr"}), BLOCKED),
    "chain-exhausted": ("block", frozenset({"pr"}), BLOCKED),
    "ci-failed": ("block", frozenset({"pr"}), BLOCKED),
    "merge-conflict": ("block", frozenset({"pr"}), BLOCKED),
    "post-ship-failed": ("block", frozenset({"pr"}), BLOCKED),
    "dependency-gaps": ("block", frozenset({"pr"}), BLOCKED),
    "missing-skill": ("block", frozenset({"issue", "pr", "workspace"}), BLOCKED),
    "build-failed": ("block", frozenset({"issue", "pr"}), BLOCKED),
}
KINDS = frozenset(kind for kind, _, _ in REASONS.values())
TARGET_TYPES = ("pr", "issue", "workspace")
# A merged or closed PR does not settle these: post-merge failures and deployment waits survive.
SURVIVE_CLOSE = frozenset({"post-ship-failed", "manual-deploy"})
# A closed PR or issue does not settle these either: they settle on a session or a gate, which their own check reads.
OWN_CLOSURE = frozenset({"grill-signoff", "build-question", "session-question", "missing-skill", "agy-gate"})
# hgrill's sign-off helper, installed beside horch in every harness tree.
SIGNOFF = Path(__file__).resolve().parents[2] / "hgrill" / "scripts" / "signoff.py"

# How each reason settles. Automatic settlement is for waits whose wrong clear is cheap to undo: the
# gate or session raises it again, or the cleared record shows it. `MANUAL` is only for a wait nothing
# raises again after a merge. Resolving an item never approves or performs anything.
TRANSITION = "TRANSITION"
MANUAL_CODES = frozenset({"no-resurface"})
SETTLE: dict[str, str] = {
    "build-question": "check:question",
    "session-question": "check:question",
    "missing-skill": "check:question",
    "scope-needed": TRANSITION,
    "restart-approval": "check:restart-approval",
    "restart-budget-spent": "check:new-run",
    "scope-decision": "check:scope-decision",
    "transition-approval": "check:transition",
    "waiver-pending": "check:waiver",
    "agy-gate": "check:agy-gate",
    "user-pass": "check:user-pass",
    "human-glance": "check:pr-ready",
    "merge-ready": "check:closure",
    "grill-signoff": "check:hold-label",
    "promotion-approval": "check:promotion",
    "manual-deploy": "MANUAL(no-resurface)",
    "artifact-approval": "check:artifact",
    "ship-blocked": "check:closure",
    "chain-blocked": "check:new-run",
    "chain-exhausted": "check:new-run",
    "ci-failed": "check:ci",
    "merge-conflict": "check:mergeable",
    "post-ship-failed": "MANUAL(no-resurface)",
    "dependency-gaps": "check:dependency",
    "build-failed": "check:build",
}

# reconcile outcomes and their closed reason codes.
SETTLED, OPEN, SUPERSEDED, ACTIVITY, UNVERIFIABLE, MANUAL = (
    "resolved", "open", "superseded", "activity", "unverifiable", "manual")
SETTLED_CODES = frozenset({
    "target-closed", "hold-label-removed", "pr-ready", "mergeable", "checks-passed", "source-lost",
    "working-again", "run-ended", "new-run", "restart-approved", "split-recorded", "transition-cleared",
    "waiver-approved", "agy-permitted", "dependency-clear", "pr-opened",
})
OUTCOME_CODES: dict[str, frozenset[str]] = {
    SETTLED: SETTLED_CODES,
    OPEN: frozenset({"waiting", "signoff-half-recorded"}),
    SUPERSEDED: frozenset({"head-moved"}),
    ACTIVITY: frozenset({"pane-activity"}),
    UNVERIFIABLE: frozenset({
        "gh-unavailable", "herdr-unavailable", "helper-missing", "helper-failed", "no-head", "no-run-id",
        "no-baseline", "no-source", "no-rule", "no-ci-policy", "incomplete-evidence", "budget-exceeded",
        "item-changed", "source-mismatch", "signoff-unrecognised",
    }),
    MANUAL: frozenset({"transition", "reopened"}) | MANUAL_CODES,
}

IDENTITY = ("repo", "workspace", "target_type", "target", "reason", "head", "run_id", "occurrence")
LEGACY_ITEM_FIELDS = frozenset({
    "id", "kind", "reason", "target_type", "target", "head", "run_id", "occurrence",
    "source", "pane_id", "hold_label", "since", "seen",
})
ITEM_FIELDS = LEGACY_ITEM_FIELDS | {"state_change_seq", "revision", "reopened"}
REOPEN_FIELDS = LEGACY_ITEM_FIELDS - {"seen"}
CLEARED_FIELDS = REOPEN_FIELDS | {"cleared_at", "code", "reported"}
OWNER_FIELDS = frozenset({"pane_id", "agent", "session"})
LEGACY_HEADER_FIELDS = frozenset({"schema", "host", "repo", "workspace", "workspace_id", "owner", "updated", "items"})
HEADER_FIELDS = LEGACY_HEADER_FIELDS | {"cleared"}

REPO_RE = re.compile(r"[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}")
KEY_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
HEAD_RE = re.compile(r"[0-9a-f]{40}")
TOKEN_RE = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
AGENT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
PANE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9:_-]{0,63}")
SESSION_RE = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
HOST_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,252}")
LABEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 _.:/-]{0,49}")
ID_RE = re.compile(r"[0-9a-f]{32}")
TS_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", re.ASCII)
TS_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
UNSAFE_TEXT_RE = re.compile(r"://|\s{2}|[`$;|&<>\\]")


class WaitingError(ValueError):
    """Invalid input or ledger. The message names a field or a condition, never input text."""


class Refused(Exception):
    """A write or clear the ownership rules refuse. The message is safe to print."""


def now() -> str:
    return datetime.now(timezone.utc).strftime(TS_FORMAT)


def _match(value: Any, field: str, pattern: re.Pattern[str], *, optional: bool = True) -> str | None:
    if value is None and optional:
        return None
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise WaitingError(f"invalid {field}")
    return value


def item_id(identity: dict[str, Any]) -> str:
    canonical = json.dumps({key: identity.get(key) for key in IDENTITY}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()[:32]


# --- validation -------------------------------------------------------------------


def _timestamp(value: Any, field: str) -> datetime:
    _match(value, field, TS_RE, optional=False)
    try:
        return datetime.strptime(value, TS_FORMAT).replace(tzinfo=timezone.utc)
    except ValueError:
        raise WaitingError(f"invalid {field}") from None


def _check_target(reason: Any, target_type: Any, target: Any) -> None:
    if reason not in REASONS:
        raise WaitingError("invalid reason")
    _, targets, _ = REASONS[reason]
    if target_type not in targets:
        raise WaitingError("target type not allowed for this reason")
    if target_type == "workspace":
        if target is not None:
            raise WaitingError("workspace target takes no number")
    elif isinstance(target, bool) or not isinstance(target, int) or not 0 < target < 10**9:
        raise WaitingError("invalid target")


def _legacy_revision(item: dict[str, Any]) -> str:
    """A v1 item has no revision; derive a stable one so a read outside the lock matches one under it."""
    return hashlib.sha256(f"legacy:{item['id']}:{item['seen']}".encode()).hexdigest()[:32]


def _validate_raise_fields(item: dict[str, Any], repo: str, workspace: str) -> None:
    reason = item["reason"]
    _check_target(reason, item["target_type"], item["target"])
    kind, _, _ = REASONS[reason]
    if item["kind"] != kind:
        raise WaitingError("kind does not match reason")
    _match(item["head"], "head", HEAD_RE)
    _match(item["run_id"], "run_id", TOKEN_RE)
    _match(item["occurrence"], "occurrence", TOKEN_RE)
    _match(item["source"], "source", AGENT_RE)
    _match(item["pane_id"], "pane_id", PANE_RE)
    if item["pane_id"] is not None and item["source"] is None:
        raise WaitingError("pane_id needs source")
    label = _match(item["hold_label"], "hold_label", LABEL_RE)
    if label is not None and (reason != "grill-signoff" or UNSAFE_TEXT_RE.search(label)):
        raise WaitingError("invalid hold_label")
    _timestamp(item["since"], "since")
    if item["id"] != item_id({**item, "repo": repo, "workspace": workspace}):
        raise WaitingError("id does not match identity")


def validate_item(item: Any, repo: str, workspace: str) -> dict[str, Any]:
    if not isinstance(item, dict) or set(item) != ITEM_FIELDS:
        raise WaitingError("item fields differ from the contract")
    _validate_raise_fields(item, repo, workspace)
    _timestamp(item["seen"], "seen")
    if item["seen"] < item["since"]:
        raise WaitingError("seen precedes since")
    seq = item["state_change_seq"]
    if seq is not None and (isinstance(seq, bool) or not isinstance(seq, int) or not 0 <= seq < 2**63):
        raise WaitingError("invalid state_change_seq")
    if seq is not None and item["pane_id"] is None:
        raise WaitingError("state_change_seq needs pane_id")
    _match(item["revision"], "revision", ID_RE, optional=False)
    if not isinstance(item["reopened"], bool):
        raise WaitingError("invalid reopened")
    return item


def validate_cleared(record: Any, repo: str, workspace: str) -> dict[str, Any]:
    if not isinstance(record, dict) or set(record) != CLEARED_FIELDS:
        raise WaitingError("cleared record fields differ from the contract")
    _validate_raise_fields(record, repo, workspace)
    _timestamp(record["cleared_at"], "cleared_at")
    if record["code"] not in SETTLED_CODES:
        raise WaitingError("invalid cleared code")
    if not isinstance(record["reported"], bool):
        raise WaitingError("invalid reported")
    return record


def _upgrade(ledger: dict[str, Any]) -> dict[str, Any]:
    """Read a v1 ledger as v2 in memory; the next authorized write stores v2."""
    if not isinstance(ledger, dict) or set(ledger) != LEGACY_HEADER_FIELDS:
        raise WaitingError("ledger fields differ from the contract")
    items = ledger["items"]
    if not isinstance(items, list):
        raise WaitingError("invalid items")
    upgraded = []
    for item in items:
        if not isinstance(item, dict) or set(item) != LEGACY_ITEM_FIELDS:
            raise WaitingError("item fields differ from the contract")
        if not isinstance(item["id"], str) or not isinstance(item["seen"], str):
            raise WaitingError("item fields differ from the contract")
        upgraded.append({**item, "state_change_seq": None, "revision": _legacy_revision(item), "reopened": False})
    return {**ledger, "schema": SCHEMA, "items": upgraded, "cleared": []}


def validate_ledger(ledger: Any) -> dict[str, Any]:
    if isinstance(ledger, dict) and ledger.get("schema") == LEGACY_SCHEMA:
        ledger = _upgrade(ledger)
    if not isinstance(ledger, dict) or set(ledger) != HEADER_FIELDS:
        raise WaitingError("ledger fields differ from the contract")
    if ledger["schema"] != SCHEMA:
        raise WaitingError("unknown ledger version")
    _match(ledger["host"], "host", HOST_RE, optional=False)
    repo = _match(ledger["repo"], "repo", REPO_RE, optional=False)
    workspace = _match(ledger["workspace"], "workspace", KEY_RE, optional=False)
    _match(ledger["workspace_id"], "workspace_id", PANE_RE)
    owner = ledger["owner"]
    if owner is not None:
        if not isinstance(owner, dict) or set(owner) != OWNER_FIELDS:
            raise WaitingError("owner fields differ from the contract")
        _match(owner["pane_id"], "owner pane_id", PANE_RE, optional=False)
        _match(owner["agent"], "owner agent", AGENT_RE, optional=False)
        _match(owner["session"], "owner session", SESSION_RE)
    _timestamp(ledger["updated"], "updated")
    items = ledger["items"]
    if not isinstance(items, list) or len(items) > MAX_ITEMS:
        raise WaitingError("invalid items")
    seen: set[str] = set()
    for item in items:
        validate_item(item, repo, workspace)  # type: ignore[arg-type]
        if item["id"] in seen:
            raise WaitingError("duplicate item id")
        seen.add(item["id"])
    cleared = ledger["cleared"]
    if not isinstance(cleared, list) or len(cleared) > MAX_CLEARED:
        raise WaitingError("invalid cleared")
    cleared_ids: set[str] = set()
    for record in cleared:
        validate_cleared(record, repo, workspace)  # type: ignore[arg-type]
        if record["id"] in cleared_ids or record["id"] in seen:
            raise WaitingError("duplicate cleared id")
        cleared_ids.add(record["id"])
    return ledger


def build_item(
    *, repo: str, workspace: str, kind: str, reason: str, target_type: str, target: int | None,
    head: str | None = None, run_id: str | None = None, occurrence: str | None = None,
    source: str | None = None, pane_id: str | None = None, hold_label: str | None = None,
    state_change_seq: int | None = None, at: str | None = None,
) -> dict[str, Any]:
    stamp = at or now()
    item: dict[str, Any] = {
        "kind": kind, "reason": reason, "target_type": target_type, "target": target,
        "head": head, "run_id": run_id, "occurrence": occurrence, "source": source,
        "pane_id": pane_id, "hold_label": hold_label, "since": stamp, "seen": stamp,
        "state_change_seq": state_change_seq if pane_id is not None else None,
        "revision": secrets.token_hex(16), "reopened": False,
    }
    if reason not in REASONS:
        raise WaitingError("invalid reason")
    item["id"] = item_id({**item, "repo": repo, "workspace": workspace})
    return validate_item(item, repo, workspace)


# --- storage ----------------------------------------------------------------------


def _state_dir(path: Path) -> Path:
    if not path.is_absolute():
        raise WaitingError("state directory must be absolute")
    if path.is_symlink():
        raise WaitingError("state directory is a symlink")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise WaitingError("state directory is not a directory")
    if info.st_uid != os.getuid():
        raise WaitingError("state directory is owned by another user")
    if info.st_mode & 0o022:
        raise WaitingError("state directory is writable by others")
    return path


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def read_ledger(path: Path) -> dict[str, Any] | None:
    """Return the validated ledger, None when absent, or raise WaitingError."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    except OSError as error:
        if error.errno in {errno.ELOOP, errno.EISDIR, errno.ENXIO}:
            raise WaitingError("ledger is not a regular file") from None
        if error.errno == errno.EACCES:
            raise WaitingError("ledger is unreadable") from None
        raise
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise WaitingError("ledger is not a regular file")
        if info.st_uid != os.getuid():
            raise WaitingError("ledger is owned by another user")
        data = handle.read(MAX_LEDGER_BYTES + 1)
    if len(data) > MAX_LEDGER_BYTES:
        raise WaitingError("ledger too large")
    try:
        return validate_ledger(json.loads(data.decode("utf-8")))
    except WaitingError:
        raise
    except (ValueError, RecursionError, TypeError):  # decode errors, and integers past the digit limit
        raise WaitingError("ledger is corrupt") from None


class Ledger:
    def __init__(self, state_dir: Path):
        self.dir = _state_dir(state_dir)
        self.path = self.dir / LEDGER

    @contextlib.contextmanager
    def lock(self) -> Iterator[None]:
        fd = os.open(self.dir / LOCK, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            deadline = time.monotonic() + LOCK_TIMEOUT_SECONDS
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise WaitingError("ledger lock timeout") from None
                    time.sleep(min(LOCK_RETRY_SECONDS, remaining))
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def read(self) -> dict[str, Any] | None:
        return read_ledger(self.path)

    def write(self, ledger: dict[str, Any]) -> None:
        ledger["updated"] = now()
        validate_ledger(ledger)
        fd, tmp = tempfile.mkstemp(dir=self.dir, prefix=".waiting-", suffix=".json")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(ledger, handle, sort_keys=True, indent=1)
                handle.write("\n")
                handle.flush()
                if os.fstat(handle.fileno()).st_size > MAX_LEDGER_BYTES:
                    raise WaitingError("ledger too large")
                os.fsync(handle.fileno())
            os.replace(tmp, self.path)
            _fsync_dir(self.dir)
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(tmp)

    def remove(self) -> bool:
        try:
            os.unlink(self.path)
        except FileNotFoundError:
            return False
        _fsync_dir(self.dir)
        return True


# --- herdr ------------------------------------------------------------------------


def herdr_agents() -> list[dict[str, Any]] | None:
    """Live agents from the local Herdr server, or None when Herdr cannot be read."""
    binary = shutil.which("herdr")
    if binary is None:
        return None
    try:
        done = subprocess.run([binary, "agent", "list"], capture_output=True, text=True,
                              timeout=HERDR_TIMEOUT_SECONDS, check=False)
        if done.returncode != 0:
            return None
        agents = json.loads(done.stdout)["result"]["agents"]
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        return None
    return agents if isinstance(agents, list) else None


def pane_state(agents: list[dict[str, Any]], pane_id: str, agent: str, workspace_id: str | None,
               session: str | None = None) -> str:
    """An incomplete listing cannot establish that a pane was recycled."""
    if any(not isinstance(row, dict) or not isinstance(row.get("pane_id"), str) or not row["pane_id"]
           for row in agents):
        return "unknown"
    matches = [row for row in agents if row["pane_id"] == pane_id]
    if not matches:
        return "absent"
    if len(matches) != 1:
        return "unknown"
    entry = matches[0]
    if "name" not in entry or (entry["name"] is not None and not isinstance(entry["name"], str)):
        return "unknown"
    if entry["name"] != agent:
        return "absent"
    if workspace_id is not None:
        if not isinstance(entry.get("workspace_id"), str) or not entry["workspace_id"]:
            return "unknown"
        if entry["workspace_id"] != workspace_id:
            return "absent"
    if session is not None:
        live = entry.get("agent_session")
        if not isinstance(live, dict) or not isinstance(live.get("value"), str) or not live["value"]:
            return "unknown"
        if live["value"] != session:
            return "absent"
    return "live"


def live_row(agents: list[dict[str, Any]] | None, pane_id: str | None, agent: str | None,
             workspace_id: str | None) -> tuple[str, dict[str, Any] | None]:
    """`pane_state` for an item's source pane, plus its agent row when live."""
    if agents is None or pane_id is None or agent is None:
        return "unknown", None
    state = pane_state(agents, pane_id, agent, workspace_id)
    if state != "live":
        return state, None
    return state, next(row for row in agents if row["pane_id"] == pane_id)


def observed_seq(row: dict[str, Any] | None) -> int | None:
    seq = row.get("state_change_seq") if row else None
    if isinstance(seq, bool) or not isinstance(seq, int) or not 0 <= seq < 2**63:
        return None
    return seq


def herdr_tab_labels() -> dict[str, str] | None:
    """Live tab labels by tab ID, or None when Herdr cannot be read. Display text only."""
    binary = shutil.which("herdr")
    if binary is None:
        return None
    try:
        done = subprocess.run([binary, "tab", "list"], capture_output=True, text=True,
                              timeout=HERDR_TIMEOUT_SECONDS, check=False)
        if done.returncode != 0:
            return None
        tabs = json.loads(done.stdout)["result"]["tabs"]
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        return None
    if not isinstance(tabs, list):
        return None
    return {tab["tab_id"]: tab["label"] for tab in tabs
            if isinstance(tab, dict) and isinstance(tab.get("tab_id"), str) and isinstance(tab.get("label"), str)}


def pane_exists(agents: list[dict[str, Any]], pane_id: str) -> bool:
    return any(isinstance(entry, dict) and entry.get("pane_id") == pane_id for entry in agents)


def owner_state(ledger: dict[str, Any], agents: list[dict[str, Any]] | None) -> str:
    """`live`, `absent` (verified gone or recycled), `none` (never owned) or `unknown`."""
    owner = ledger["owner"]
    if owner is None:
        return "none"
    if agents is None:
        return "unknown"
    return pane_state(agents, owner["pane_id"], owner["agent"], ledger["workspace_id"], owner["session"])


def report_badge(pane_id: str, count: int) -> str:
    """Best-effort display-only count on the orchestrator's pane. Returns `set`, `cleared`, `unavailable` or `failed`."""
    binary = shutil.which("herdr")
    if binary is None:
        return "unavailable"
    token = ["--token", f"{BADGE_TOKEN}=\u23f3{count}"] if count else ["--clear-token", BADGE_TOKEN]
    try:
        done = subprocess.run([binary, "pane", "report-metadata", pane_id, "--source", BADGE_SOURCE, *token],
                              capture_output=True, text=True, timeout=HERDR_TIMEOUT_SECONDS, check=False)
    except (OSError, subprocess.SubprocessError):
        return "failed"
    if done.returncode != 0:
        return "failed"
    return "set" if count else "cleared"


# --- writer commands --------------------------------------------------------------


def _owner(args: argparse.Namespace) -> dict[str, Any]:
    return {
        "pane_id": _match(args.owner_pane, "owner pane_id", PANE_RE, optional=False),
        "agent": _match(args.owner_agent, "owner agent", AGENT_RE, optional=False),
        "session": _match(args.owner_session, "owner session", SESSION_RE),
    }


def _empty(args: argparse.Namespace, owner: dict[str, Any]) -> dict[str, Any]:
    return {
        "schema": SCHEMA,
        "host": _match(socket.gethostname().split(".")[0] or "localhost", "host", HOST_RE, optional=False),
        "repo": _match(args.repo, "repo", REPO_RE, optional=False),
        "workspace": _match(args.workspace, "workspace", KEY_RE, optional=False),
        "workspace_id": _match(args.workspace_id, "workspace_id", PANE_RE, optional=False),
        "owner": owner,
        "updated": now(),
        "items": [],
        "cleared": [],
    }


def _check_header(ledger: dict[str, Any], args: argparse.Namespace, owner: dict[str, Any]) -> None:
    if ledger["repo"] != args.repo or ledger["workspace"] != args.workspace:
        raise Refused("ledger belongs to another repository or workspace")
    if ledger["owner"] is not None and ledger["owner"] != owner:
        raise Refused("ledger is owned by another orchestrator; run adopt")
    if ledger["workspace_id"] not in (None, args.workspace_id):
        raise Refused("ledger belongs to another herdr workspace; run adopt")


def prune_cleared(ledger: dict[str, Any], at: float | None = None) -> None:
    """Drop acknowledged records past the hold, then the oldest beyond the cap."""
    moment = time.time() if at is None else at
    kept = [record for record in ledger["cleared"]
            if not (record["reported"]
                    and moment - _timestamp(record["cleared_at"], "cleared_at").timestamp() >= CLEARED_HOLD_SECONDS)]
    kept.sort(key=lambda record: (record["cleared_at"], record["id"]))
    ledger["cleared"] = kept[-MAX_CLEARED:]


def _with_ledger(args: argparse.Namespace, change: Callable[[dict[str, Any]], dict[str, Any]]) -> dict[str, Any]:
    owner = _owner(args)
    store = Ledger(args.state_dir)
    with store.lock():
        ledger = store.read()
        if ledger is None:
            ledger = _empty(args, owner)
        else:
            _check_header(ledger, args, owner)
            ledger["owner"] = owner
        result = change(ledger)
        prune_cleared(ledger)
        store.write(ledger)
    result["count"] = len(ledger["items"])
    result["badge"] = report_badge(owner["pane_id"], len(ledger["items"]))
    return result


def cmd_raise(args: argparse.Namespace) -> dict[str, Any]:
    seq = None
    if args.pane is not None and args.source is not None:
        _match(args.pane, "pane_id", PANE_RE)
        _match(args.source, "source", AGENT_RE)
        seq = observed_seq(live_row(herdr_agents(), args.pane, args.source, args.workspace_id)[1])
    item = build_item(
        repo=args.repo, workspace=args.workspace, kind=args.kind, reason=args.reason,
        target_type=args.target_type, target=args.target, head=args.head, run_id=args.run_id,
        occurrence=args.occurrence, source=args.source, pane_id=args.pane, hold_label=args.hold_label,
        state_change_seq=seq,
    )

    def change(ledger: dict[str, Any]) -> dict[str, Any]:
        for existing in ledger["items"]:
            if existing["id"] == item["id"]:
                # The baseline stays across re-raises so an answer given before an adopt re-raise still counts.
                moved = (existing["source"], existing["pane_id"]) != (item["source"], item["pane_id"])
                baseline = item["state_change_seq"] if moved or existing["state_change_seq"] is None \
                    else existing["state_change_seq"]
                existing.update({"source": item["source"], "pane_id": item["pane_id"],
                                 "hold_label": item["hold_label"], "seen": max(existing["seen"], item["seen"]),
                                 "state_change_seq": baseline if item["pane_id"] is not None else None,
                                 "revision": item["revision"], "reopened": existing["reopened"] or args.reopen})
                return {"id": item["id"], "status": "updated"}
        if len(ledger["items"]) >= MAX_ITEMS:
            raise WaitingError("ledger is full")
        record = next((entry for entry in ledger["cleared"] if entry["id"] == item["id"]), None)
        status = "raised"
        if record is not None:
            ledger["cleared"].remove(record)
        if args.reopen:
            # The user says an automatic clear was wrong: restore its age and stop checks clearing it again.
            # A plain re-raise is the wait recurring (a rerun failed again), which stays automatic.
            if record is not None:
                item["since"] = min(record["since"], item["since"])
            item["reopened"] = True
            status = "reopened"
        ledger["items"].append(item)
        return {"id": item["id"], "status": status}

    return _with_ledger(args, change)


def _resolve_id(args: argparse.Namespace) -> str:
    if args.id is not None:
        if any(value is not None for value in (args.reason, args.target_type, args.target, args.head,
                                               args.run_id, args.occurrence)):
            raise WaitingError("give --id or identity coordinates, not both")
        return _match(args.id, "id", ID_RE, optional=False)  # type: ignore[return-value]
    if args.reason is None or args.target_type is None:
        raise WaitingError("resolve needs --id or --reason and --target-type")
    if args.reason not in REASONS:
        raise WaitingError("invalid reason")
    _, targets, _ = REASONS[args.reason]
    if args.target_type not in targets:
        raise WaitingError("target type not allowed for this reason")
    if args.target_type == "workspace":
        if args.target is not None:
            raise WaitingError("workspace target takes no number")
    elif isinstance(args.target, bool) or not isinstance(args.target, int) or not 0 < args.target < 10**9:
        raise WaitingError("invalid target")
    _match(args.head, "head", HEAD_RE)
    _match(args.run_id, "run_id", TOKEN_RE)
    _match(args.occurrence, "occurrence", TOKEN_RE)
    identity = {"repo": args.repo, "workspace": args.workspace, "target_type": args.target_type,
                "target": args.target, "reason": args.reason, "head": args.head,
                "run_id": args.run_id, "occurrence": args.occurrence}
    return item_id(identity)


def cmd_resolve(args: argparse.Namespace) -> dict[str, Any]:
    target = _resolve_id(args)

    def change(ledger: dict[str, Any]) -> dict[str, Any]:
        kept = [item for item in ledger["items"] if item["id"] != target]
        status = "resolved" if len(kept) != len(ledger["items"]) else "absent"
        ledger["items"] = kept
        return {"id": target, "status": status}

    return _with_ledger(args, change)


def cmd_ack_cleared(args: argparse.Namespace) -> dict[str, Any]:
    """Mark cleared records as named in a report; each then expires 72 hours after it was cleared."""
    wanted = [_match(value, "id", ID_RE, optional=False) for value in args.id]

    def change(ledger: dict[str, Any]) -> dict[str, Any]:
        known = {record["id"]: record for record in ledger["cleared"]}
        for identifier in wanted:
            if identifier in known:
                known[identifier]["reported"] = True
        return {"acknowledged": sorted({i for i in wanted if i in known}),
                "absent": sorted({i for i in wanted if i not in known})}

    return _with_ledger(args, change)


def cmd_badge(args: argparse.Namespace) -> dict[str, Any]:
    """Re-assert the badge from the ledger (resume, or after a badge failure)."""
    return _with_ledger(args, lambda ledger: {"status": "synced"})


def _is_caller(recorded: dict[str, Any] | None, owner: dict[str, Any], workspace_id: str) -> bool:
    """The recorded owner is this pane and agent, and herdr shows that pane live under the caller's identity.

    Only the session evidence differs (herdr may report it on one call and not the next), so this is
    the same orchestrator, not a takeover.
    """
    if recorded is None or (recorded["pane_id"], recorded["agent"]) != (owner["pane_id"], owner["agent"]):
        return False
    agents = herdr_agents()
    return agents is not None and pane_state(
        agents, owner["pane_id"], owner["agent"], workspace_id, owner["session"]) == "live"


def cmd_adopt(args: argparse.Namespace) -> dict[str, Any]:
    """Take over a workspace ledger whose recorded owner is verified gone."""
    owner = _owner(args)
    store = Ledger(args.state_dir)
    previous: dict[str, Any] | None = None
    with store.lock():
        ledger = store.read()
        if ledger is None:
            ledger = _empty(args, owner)
            status = "created"
        else:
            if ledger["repo"] != args.repo or ledger["workspace"] != args.workspace:
                raise Refused("ledger belongs to another repository or workspace")
            if ledger["workspace_id"] in (None, args.workspace_id) and (
                    ledger["owner"] == owner or _is_caller(ledger["owner"], owner, args.workspace_id)):
                status = "already-owner"
            else:
                state = owner_state(ledger, herdr_agents())
                if state == "live":
                    raise Refused("recorded orchestrator is still live")
                if state == "unknown":
                    raise Refused("cannot verify the recorded orchestrator is gone: herdr unavailable")
                previous = ledger["owner"]
                status = "adopted"
            ledger["owner"] = owner
            ledger["workspace_id"] = _match(args.workspace_id, "workspace_id", PANE_RE, optional=False)
        store.write(ledger)
    result: dict[str, Any] = {"status": status, "count": len(ledger["items"]),
                              "items": [item["id"] for item in ledger["items"]]}
    if previous is not None and previous["pane_id"] != owner["pane_id"]:
        result["previous_badge"] = report_badge(previous["pane_id"], 0)
    result["badge"] = report_badge(owner["pane_id"], len(ledger["items"]))
    return result


def _entry(identifier: str, verdict: Verdict) -> dict[str, Any]:
    outcome, code, extra = verdict
    if outcome == SETTLED:
        return {"id": identifier, "code": code, "reopened": False}
    if outcome == ACTIVITY:
        return {"id": identifier, "code": code, "revision": extra["revision"], "observed_seq": extra["observed_seq"]}
    return {"id": identifier, "code": code}


def _rotation(ids: list[str], cursor: str | None) -> list[str]:
    """Stable ID order, starting at the cursor or, without one, at a start that moves each minute.

    The stateless rotation keeps a slow item from starving the tail across polls without horch
    carrying a cursor between them.
    """
    if not ids:
        return ids
    if cursor is not None:
        start = next((index for index, identifier in enumerate(ids) if identifier >= cursor), 0)
    else:
        minute = int(time.time() // 60)
        # horch polls every five minutes. A stride of five skips IDs when the count
        # is a multiple of five, so advance one slot per poll in that case while
        # still rotating for intervening calls.
        if len(ids) % 5 == 0:
            poll, offset = divmod(minute, 5)
            start = (poll + offset) % len(ids)
        else:
            start = minute % len(ids)
    return ids[start:] + ids[:start]


def _helper_path(value: Path | None, field: str) -> Path | None:
    if value is not None and not value.is_absolute():
        raise WaitingError(f"{field} must be an absolute path")
    return value


def cmd_reconcile(args: argparse.Namespace) -> dict[str, Any]:
    """Resolve every item whose settle check passes; report the rest. Writes nothing else."""
    owner = _owner(args)
    herd_config = _helper_path(args.herd_config, "--herd-config")
    handoff = _helper_path(args.handoff, "--handoff")
    cursor = _match(args.cursor, "cursor", ID_RE)
    budget = args.budget_seconds if args.budget_seconds is not None else RECONCILE_BUDGET_SECONDS
    deadline = time.monotonic() + budget
    store = Ledger(args.state_dir)
    ledger = store.read()
    result: dict[str, Any] = {outcome: [] for outcome in (SETTLED, OPEN, SUPERSEDED, ACTIVITY, UNVERIFIABLE, MANUAL)}
    result.update({"cleared": [], "next_cursor": None})
    if ledger is None:
        result.update({"count": 0, "badge": report_badge(owner["pane_id"], 0)})
        return result
    _check_header(ledger, args, owner)

    items = {item["id"]: item for item in ledger["items"]}
    host = socket.gethostname().split(".")[0] or "localhost"
    agents = herdr_agents() if ledger["host"] == host else None
    live = None
    if any(item["target_type"] != "workspace" and not item["reopened"] and SETTLE[item["reason"]].startswith("check:")
           for item in items.values()):
        live = fetch_targets(ledger["repo"], [item for item in items.values() if not item["reopened"]], deadline)
    ev = Evidence(repo=ledger["repo"], workspace_id=ledger["workspace_id"], live=live, agents=agents,
                  herd_config=herd_config, handoff=handoff, ci_policy=args.ci_policy, deadline=deadline,
                  signoff=SIGNOFF if SIGNOFF.is_file() else None)
    verdicts: dict[str, Verdict] = {}
    for identifier in _rotation(sorted(items), cursor):
        if time.monotonic() >= deadline:
            if result["next_cursor"] is None:
                result["next_cursor"] = identifier
            verdicts[identifier] = _v(UNVERIFIABLE, "budget-exceeded")
            continue
        verdicts[identifier] = evaluate(items[identifier], ev)

    settled = {identifier: verdict for identifier, verdict in verdicts.items() if verdict[0] == SETTLED}
    if settled:
        with store.lock():
            current = store.read()
            if current is None:
                raise Refused("ledger was removed during reconcile")
            _check_header(current, args, owner)
            current["owner"] = owner
            by_id = {item["id"]: item for item in current["items"]}
            stamp = now()
            removed: set[str] = set()
            for identifier, verdict in settled.items():
                item = by_id.get(identifier)
                if item is None or item["revision"] != items[identifier]["revision"]:
                    verdicts[identifier] = _v(UNVERIFIABLE, "item-changed")
                    continue
                removed.add(identifier)
                current["cleared"] = [record for record in current["cleared"] if record["id"] != identifier]
                current["cleared"].append({
                    **{key: item[key] for key in REOPEN_FIELDS},
                    "cleared_at": stamp, "code": verdict[1], "reported": False,
                })
            if removed:
                current["items"] = [item for item in current["items"] if item["id"] not in removed]
                prune_cleared(current)
                store.write(current)
            ledger = current

    for identifier in sorted(verdicts):
        verdict = verdicts[identifier]
        result[verdict[0]].append(_entry(identifier, verdict))
    result["cleared"] = sorted(ledger["cleared"], key=lambda record: (record["cleared_at"], record["id"]))
    result["count"] = len(ledger["items"])
    result["badge"] = report_badge(owner["pane_id"], len(ledger["items"]))
    return result


# --- reader commands --------------------------------------------------------------


def cache_root(explicit: Path | None) -> Path:
    if explicit is not None:
        return explicit
    return Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "activeloom-herd"


def scan(root: Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Every workspace ledger under the cache root, and the ones that could not be used."""
    workspaces: list[dict[str, Any]] = []
    degraded: list[dict[str, Any]] = []
    def children(directory: Path) -> list[Path]:
        try:
            if directory != root and not stat.S_ISDIR(directory.lstat().st_mode):
                return []
            return sorted(directory.iterdir())
        except (FileNotFoundError, NotADirectoryError):
            return []
        except OSError as error:
            degraded.append({"path": str(directory.relative_to(root)), "reason": f"read error {error.errno}"})
            return []

    for repo_dir in children(root):
        horch = repo_dir / "horch"
        for state_dir in children(horch):
            path = state_dir / LEDGER
            where = f"{repo_dir.name}/horch/{state_dir.name}"
            try:
                if not stat.S_ISDIR(state_dir.lstat().st_mode):
                    continue
                ledger = read_ledger(path)
            except FileNotFoundError:
                continue
            except WaitingError as error:
                degraded.append({"path": where, "reason": str(error)})
                continue
            except OSError as error:
                degraded.append({"path": where, "reason": f"read error {error.errno}"})
                continue
            if ledger is not None:
                workspaces.append({"path": where, "ledger": ledger})
    return workspaces, degraded


def forge_url(repo: str, item: dict[str, Any]) -> str | None:
    if item["target_type"] == "pr":
        return f"https://github.com/{repo}/pull/{item['target']}"
    if item["target_type"] == "issue":
        return f"https://github.com/{repo}/issues/{item['target']}"
    return None


def _target_fields(kind: str, number: int, reasons: set[str]) -> str:
    """GraphQL fields for one target: only what its items' checks read, so no extra comment text is fetched."""
    if kind == "pr":
        fields = ["state title headRefOid isDraft mergeable mergeStateStatus"]
        if "ci-failed" in reasons:
            contexts = (f"... on CheckRun {{ status conclusion isRequired(pullRequestNumber: {number}) }} "
                        f"... on StatusContext {{ state isRequired(pullRequestNumber: {number}) }}")
            fields.append("commits(last: 1) { nodes { commit { oid statusCheckRollup { contexts(first: 100) { "
                          f"pageInfo {{ hasNextPage }} nodes {{ __typename {contexts} }} }} }} }} }} }}")
        if "dependency-gaps" in reasons:
            fields.append("comments(last: 100) { nodes { body createdAt lastEditedAt viewerDidAuthor } }")
        return f"p{number}: pullRequest(number: {number}) {{ {' '.join(fields)} }}"
    shared = "state title labels(first: 100) { nodes { name } pageInfo { hasNextPage } }"
    issue = shared
    if "build-failed" in reasons:
        issue += (" closedByPullRequestsReferences(first: 50, includeClosedPrs: true) "
                  "{ nodes { createdAt viewerDidAuthor isCrossRepository } pageInfo { hasNextPage } }")
    return (f"i{number}: issueOrPullRequest(number: {number}) {{ "
            f"... on Issue {{ {issue} }} ... on PullRequest {{ {shared} }} }}")


def _run_gh(args: list[str], timeout: float, *, partial: bool = False) -> str | None:
    """gh's stdout on success. With `partial`, also a failed call's stdout (a GraphQL reply carrying `errors`)."""
    binary = shutil.which("gh")
    if binary is None or timeout <= 0:
        return None
    try:
        done = subprocess.run([binary, *args], capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 or (partial and done.stdout.strip()) else None


def _missing_targets_only(errors: Any) -> bool:
    """Every GraphQL error is a NOT_FOUND on one target alias: the other targets' data stands."""
    return isinstance(errors, list) and bool(errors) and all(
        isinstance(error, dict) and error.get("type") == "NOT_FOUND" and isinstance(error.get("path"), list)
        and len(error["path"]) == 2 and error["path"][0] == "repository" for error in errors)


def _gh_query(repo: str, targets: list[tuple[str, int, set[str]]], timeout: float = GH_TIMEOUT_SECONDS) -> dict[str, Any] | None:
    owner, name = repo.split("/", 1)
    parts = [_target_fields(kind, number, reasons) for kind, number, reasons in targets]
    query = "query($owner: String!, $name: String!) { repository(owner: $owner, name: $name) { " + " ".join(parts) + " } }"
    stdout = _run_gh(["api", "graphql", "-f", f"query={query}", "-f", f"owner={owner}", "-f", f"name={name}"],
                     min(GH_TIMEOUT_SECONDS, timeout), partial=True)
    if stdout is None:
        return None
    try:
        reply = json.loads(stdout)
        repository = reply["data"]["repository"]
    except (ValueError, KeyError, TypeError):
        return None
    # A deleted, transferred or mistyped target fails only its own alias; any other error fails the batch.
    if "errors" in reply and not _missing_targets_only(reply["errors"]):
        return None
    return repository if isinstance(repository, dict) else None


def fetch_targets(repo: str, items: list[dict[str, Any]],
                  deadline: float | None = None) -> dict[tuple[str, int], dict[str, Any]] | None:
    """Live state of every PR and issue the items name, in batches; None when any batch fails."""
    needs: dict[tuple[str, int], set[str]] = {}
    for item in items:
        if item["target_type"] != "workspace":
            needs.setdefault((item["target_type"], item["target"]), set()).add(item["reason"])
    wanted = sorted(needs)
    found: dict[tuple[str, int], dict[str, Any]] = {}
    for start in range(0, len(wanted), GH_BATCH):
        batch = wanted[start:start + GH_BATCH]
        timeout = GH_TIMEOUT_SECONDS if deadline is None else deadline - time.monotonic()
        result = _gh_query(repo, [(kind, number, needs[(kind, number)]) for kind, number in batch], timeout)
        if result is None:
            return None
        for kind, number in batch:
            node = result.get(f"{'p' if kind == 'pr' else 'i'}{number}")
            if isinstance(node, dict):
                found[(kind, number)] = node
    return found


def _owns_closure(item: dict[str, Any]) -> bool:
    """Whether target closure is handled by the item's own settle check rather than `target-closed`."""
    if item["reason"] not in OWN_CLOSURE:
        return False
    # A question raised without a session has no other evidence to read, so closure still settles it.
    return not (SETTLE[item["reason"]] == "check:question" and (item["source"] is None or item["pane_id"] is None))


def classify(item: dict[str, Any], live: dict[str, Any] | None) -> str:
    """`resolved` only on a verified resolution, `open` when verified waiting, else `uncertain`."""
    if item["target_type"] == "workspace" or live is None:
        return "uncertain"
    state = live.get("state")
    if item["reason"] == "grill-signoff":
        if item["hold_label"] is None:
            return "uncertain"
        labels = live.get("labels")
        if not isinstance(labels, dict) or not isinstance(labels.get("nodes"), list):
            return "uncertain"
        names = [node.get("name") if isinstance(node, dict) else None for node in labels["nodes"]]
        if item["hold_label"] in names:
            return "open"
        page = labels.get("pageInfo")
        if not isinstance(page, dict) or page.get("hasNextPage") is not False:
            return "uncertain"
        return "resolved" if all(isinstance(name, str) and name for name in names) else "uncertain"
    if state in {"MERGED", "CLOSED"}:
        return "open" if item["reason"] in SURVIVE_CLOSE or _owns_closure(item) else "resolved"
    if state == "OPEN":
        return "open"
    return "uncertain"


# --- settle checks ----------------------------------------------------------------

Verdict = tuple[str, str, dict[str, Any]]
DEPENDENCY_MARKER_RE = re.compile(r"<!--\s*dependency-analysis:v1 head=([0-9a-f]{40}) verdict=([a-z]+)\s*-->")


def _v(outcome: str, code: str, **extra: Any) -> Verdict:
    assert code in OUTCOME_CODES[outcome], (outcome, code)
    return outcome, code, extra


class Evidence:
    """Bounded, shared reads for one reconcile pass. Every helper read is cached per pass and timed to the budget.

    `list --refresh` builds one with no helpers, no CI policy and no budget: the checks that need more
    than the batched GraphQL read and local herdr report `unverifiable` there.
    """

    def __init__(self, *, repo: str, workspace_id: str | None, live: dict[tuple[str, int], dict[str, Any]] | None,
                 agents: list[dict[str, Any]] | None, herd_config: Path | None = None, handoff: Path | None = None,
                 ci_policy: str | None = None, deadline: float | None = None, signoff: Path | None = None):
        self.repo, self.workspace_id, self.live, self.agents = repo, workspace_id, live, agents
        self.herd_config, self.handoff, self.ci_policy, self.deadline = herd_config, handoff, ci_policy, deadline
        self.signoff = signoff
        self._cache: dict[tuple[Any, ...], Any] = {}

    def remaining(self, cap: float) -> float:
        return cap if self.deadline is None else min(cap, self.deadline - time.monotonic())

    def helper(self, script: Path | None, *args: str) -> tuple[str, int | None, Any]:
        """(`ok`|`missing`|`failed`, exit code, parsed JSON stdout or None)."""
        key = (str(script), *args)
        if key in self._cache:
            return self._cache[key]  # type: ignore[no-any-return]
        timeout = self.remaining(HELPER_TIMEOUT_SECONDS)
        if script is None or self.deadline is None:
            result: tuple[str, int | None, Any] = ("missing", None, None)
        elif timeout <= 0:
            result = ("failed", None, None)
        else:
            try:
                done = subprocess.run([sys.executable, "-I", str(script), *args], capture_output=True, text=True,
                                      timeout=timeout, check=False)
                try:
                    parsed = json.loads(done.stdout) if done.stdout.strip() else None
                except ValueError:
                    parsed = None
                result = ("ok", done.returncode, parsed)
            except (OSError, subprocess.SubprocessError):
                result = ("failed", None, None)
        self._cache[key] = result
        return result

    def run_state(self, pr: int) -> tuple[str, dict[str, Any] | None]:
        """(`ok`, state) or (`helper-missing`|`helper-failed`, None)."""
        status, code, data = self.helper(self.handoff, "run-state", "--repo", self.repo, "--pr", str(pr))
        if status == "missing":
            return "helper-missing", None
        if status != "ok" or code != 0 or not isinstance(data, dict) or not isinstance(data.get("state"), str):
            return "helper-failed", None
        return "ok", data

    def runs(self, head: str) -> list[dict[str, Any]] | None:
        """Workflow runs at one commit, or None when the read failed or was truncated."""
        key = ("runs", head)
        if key not in self._cache:
            limit = 100
            stdout = _run_gh(["run", "list", "--repo", self.repo, "--commit", head, "--json", "name,status,conclusion",
                              "--limit", str(limit)], self.remaining(GH_TIMEOUT_SECONDS))
            try:
                rows = json.loads(stdout) if stdout is not None else None
            except ValueError:
                rows = None
            self._cache[key] = rows if isinstance(rows, list) and len(rows) < limit else None
        return self._cache[key]  # type: ignore[no-any-return]

    def approvals(self) -> list[tuple[str, str | None, str | None]] | None:
        """(rule ID, approved head, approved_at) of each invariant approval for the repository; None if any cannot be read."""
        key = ("approvals",)
        if key not in self._cache:
            self._cache[key] = _read_approvals(self.repo)
        return self._cache[key]  # type: ignore[no-any-return]


def approvals_dir(repo: str) -> Path:
    """Where `invariants approve` records approvals: `$XDG_CONFIG_HOME/activeloom/invariant-approvals/<owner>__<repo>`."""
    configured = os.environ.get("XDG_CONFIG_HOME")
    base = Path(configured) if configured and os.path.isabs(configured) else Path.home() / ".config"
    return base / "activeloom" / "invariant-approvals" / repo.lower().replace("/", "__")


def _read_approvals(repo: str) -> list[tuple[str, str | None, str | None]] | None:
    directory = approvals_dir(repo)
    try:
        entries = sorted(os.scandir(directory), key=lambda entry: entry.name)
    except OSError:
        return None
    found: list[tuple[str, str | None, str | None]] = []
    for entry in entries:
        if not entry.name.endswith(".json"):
            continue
        try:
            info = entry.stat(follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_APPROVAL_FILE_BYTES:
                return None
            with open(entry.path, "rb") as handle:
                record = json.loads(handle.read(MAX_APPROVAL_FILE_BYTES + 1).decode("utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(record, dict) or not isinstance(record.get("rule_id"), str):
            return None
        target = record.get("approved_for")
        head = target.get("head") if isinstance(target, dict) and isinstance(target.get("head"), str) else None
        stamp = record.get("approved_at") if isinstance(record.get("approved_at"), str) else None
        found.append((record["rule_id"], head, stamp))
    return found


def _after(stamp: Any, since: str) -> bool | None:
    """Whether a GitHub timestamp is at or after `since`; None when it is not a plain UTC timestamp."""
    if not isinstance(stamp, str) or not TS_RE.fullmatch(stamp):
        return None
    return stamp >= since


def _source_gone(item: dict[str, Any], agents: list[dict[str, Any]]) -> Verdict:
    """Only a pane ID missing from the listing loses the source: horch renames sessions it could not identify."""
    return _v(UNVERIFIABLE, "source-mismatch") if pane_exists(agents, item["pane_id"]) else _v(SETTLED, "source-lost")


def pane_rule(item: dict[str, Any], ev: Evidence) -> Verdict:
    """A question settles when its session is working again or gone; an idle session's activity needs a read."""
    if item["pane_id"] is None or item["source"] is None:
        return _v(UNVERIFIABLE, "no-source")
    if ev.agents is None:
        return _v(UNVERIFIABLE, "herdr-unavailable")
    state, row = live_row(ev.agents, item["pane_id"], item["source"], ev.workspace_id)
    if state == "absent":
        return _source_gone(item, ev.agents)
    if row is None:
        return _v(UNVERIFIABLE, "herdr-unavailable")
    if item["state_change_seq"] is None:
        return _v(UNVERIFIABLE, "no-baseline")
    seq = observed_seq(row)
    if seq is None:
        return _v(UNVERIFIABLE, "herdr-unavailable")
    if seq <= item["state_change_seq"]:
        return _v(OPEN, "waiting")
    status = row.get("agent_status")
    if status == "working":
        return _v(SETTLED, "working-again")
    if status in ("done", "idle"):
        # A background shell's exit advances the seq of a session still waiting: horch reads the pane.
        return _v(ACTIVITY, "pane-activity", revision=item["revision"], observed_seq=seq)
    return _v(OPEN, "waiting")


def _check_question(item: dict[str, Any], live: dict[str, Any] | None, ev: Evidence) -> Verdict:
    return pane_rule(item, ev)


def _check_user_pass(item: dict[str, Any], live: dict[str, Any] | None, ev: Evidence) -> Verdict:
    verdict = pane_rule(item, ev)
    if verdict[1] == "working-again":
        # The herder's own background wait wakes it while the pass is still the user's: horch reads the pane.
        verdict = _v(ACTIVITY, "pane-activity", revision=item["revision"], observed_seq=observed_seq(
            live_row(ev.agents, item["pane_id"], item["source"], ev.workspace_id)[1]))
    if verdict[0] == SETTLED or item["run_id"] is None:
        return verdict
    status, state = ev.run_state(item["target"])
    if status == "ok" and state is not None and (state.get("run_id") != item["run_id"] or state["state"] != "active"):
        return _v(SETTLED, "run-ended")
    return verdict


def _new_run(item: dict[str, Any], state: dict[str, Any], *, active: bool) -> bool:
    """A verified run other than the recorded one, with no ownership transition outstanding."""
    run = state.get("run_id")
    return (isinstance(run, str) and bool(run) and run != item["run_id"] and state.get("transition_required") is False
            and (not active or state["state"] == "active"))


def _check_restart_approval(item: dict[str, Any], live: dict[str, Any] | None, ev: Evidence) -> Verdict:
    if item["head"] is None:
        return _v(UNVERIFIABLE, "no-head")
    status, state = ev.run_state(item["target"])
    if state is None:
        return _v(UNVERIFIABLE, status)
    if item["run_id"] is not None and _new_run(item, state, active=False):
        return _v(SETTLED, "new-run")
    if state.get("transition_required") is not False:
        return _v(OPEN, "waiting")
    found, code, approval = ev.helper(ev.herd_config, "check-restart", "--repo", ev.repo, "--pr", str(item["target"]),
                                      "--head", item["head"])
    if found == "missing":
        return _v(UNVERIFIABLE, "helper-missing")
    if found != "ok" or code not in (0, 4):
        return _v(UNVERIFIABLE, "helper-failed")
    if code == 4:
        return _v(OPEN, "waiting")
    if state.get("scope_decision_required") is True and (
            not isinstance(approval, dict) or approval.get("scope_decision") != "keep"):
        # The herder assesses the scope itself unless the policy reserves `scope-decision` for the user.
        reserved = _scope_reserved(ev)
        if reserved is None:
            return _v(UNVERIFIABLE, "helper-failed")
        if reserved:
            return _v(OPEN, "waiting")
    return _v(SETTLED, "restart-approved")


def _scope_reserved(ev: Evidence) -> bool | None:
    """Whether the scope checkpoint is the user's (`hreview` step 9): a `scope-decision` stop, or an installed policy
    whose stops cannot be read. None when the policy report cannot be read."""
    found, code, report = ev.helper(ev.herd_config, "policy")
    if found != "ok" or code != 0 or not isinstance(report, dict):
        return None
    if report.get("installed") is False:
        return False
    if report.get("installed") is not True:
        return None
    if not report.get("configured"):
        return True
    stops = report.get("stops")
    return "scope-decision" in stops if isinstance(stops, list) else True


def _check_new_run(item: dict[str, Any], live: dict[str, Any] | None, ev: Evidence) -> Verdict:
    if item["run_id"] is None:
        return _v(UNVERIFIABLE, "no-run-id")
    status, state = ev.run_state(item["target"])
    if state is None:
        return _v(UNVERIFIABLE, status)
    return _v(SETTLED, "new-run") if _new_run(item, state, active=False) else _v(OPEN, "waiting")


def _check_scope_decision(item: dict[str, Any], live: dict[str, Any] | None, ev: Evidence) -> Verdict:
    """The signals horch already polls during a scope wait: a new active run, or a recorded split."""
    status, state = ev.run_state(item["target"])
    if state is not None and item["run_id"] is not None and _new_run(item, state, active=True):
        return _v(SETTLED, "new-run")
    if item["head"] is None:
        return _v(UNVERIFIABLE, "no-head") if state is None else _v(OPEN, "waiting")
    found, code, _ = ev.helper(ev.herd_config, "split-status", "--repo", ev.repo, "--pr", str(item["target"]),
                               "--head", item["head"])
    if found == "ok" and code == 0:
        return _v(SETTLED, "split-recorded")
    if state is None:
        return _v(UNVERIFIABLE, status)
    if found == "missing":
        return _v(UNVERIFIABLE, "helper-missing")
    if found != "ok" or code != 5:
        return _v(UNVERIFIABLE, "helper-failed")
    return _v(OPEN, "waiting")


def _check_transition(item: dict[str, Any], live: dict[str, Any] | None, ev: Evidence) -> Verdict:
    status, state = ev.run_state(item["target"])
    if state is None:
        return _v(UNVERIFIABLE, status)
    return _v(SETTLED, "transition-cleared") if state.get("transition_required") is False else _v(OPEN, "waiting")


def _check_waiver(item: dict[str, Any], live: dict[str, Any] | None, ev: Evidence) -> Verdict:
    """An approval for the waiting rule (raised with the rule ID as `--occurrence`) at the recorded head, made after
    the wait began. An approval for the same rule on another PR or head says nothing about this one."""
    if item["occurrence"] is None:
        return _v(UNVERIFIABLE, "no-rule")
    if item["head"] is None:
        return _v(UNVERIFIABLE, "no-head")
    approvals = ev.approvals()
    if approvals is None:
        return _v(UNVERIFIABLE, "incomplete-evidence")
    if any(rule == item["occurrence"] and head == item["head"] and _after(stamp, item["since"])
           for rule, head, stamp in approvals):
        return _v(SETTLED, "waiver-approved")
    return _v(OPEN, "waiting")


def _check_agy_gate(item: dict[str, Any], live: dict[str, Any] | None, ev: Evidence) -> Verdict:
    found, code, _ = ev.helper(ev.herd_config, "user-args", "--engine", "gemini")
    if found == "missing":
        return _v(UNVERIFIABLE, "helper-missing")
    if found != "ok":
        return _v(UNVERIFIABLE, "helper-failed")
    return _v(SETTLED, "agy-permitted") if code == 0 else _v(OPEN, "waiting")


def _check_pr_ready(item: dict[str, Any], live: dict[str, Any] | None, ev: Evidence) -> Verdict:
    draft = (live or {}).get("isDraft")
    if draft is False:
        return _v(SETTLED, "pr-ready")
    return _v(OPEN, "waiting") if draft is True else _v(UNVERIFIABLE, "incomplete-evidence")


def _check_closure(item: dict[str, Any], live: dict[str, Any] | None, ev: Evidence) -> Verdict:
    """Settled only by a merge or close, which the shared preamble handles."""
    return _v(OPEN, "waiting")


def _check_hold_label(item: dict[str, Any], live: dict[str, Any] | None, ev: Evidence) -> Verdict:
    """The hold label is off and the block's callout agrees (hgrill `signoff.py state`): a half-recorded sign-off
    still needs the user, and an unreadable one stays visible. While the hold is on the wait is open whatever the
    helper says; it is asked only whether the callout needs a repair."""
    verdict = classify(item, live)
    if verdict not in ("resolved", "open"):
        return _v(UNVERIFIABLE, "incomplete-evidence")
    held = verdict == "open"
    found, code, report = ev.helper(ev.signoff, "state", str(item["target"]), "--repo", ev.repo,
                                    "--hold-label", item["hold_label"])
    if found == "missing":
        return _v(OPEN, "waiting") if held else _v(UNVERIFIABLE, "helper-missing")
    try:
        [entry] = report["issues"] if found == "ok" and code == 0 else []
        state = entry["state"]
    except (KeyError, TypeError, ValueError):
        return _v(OPEN, "waiting") if held else _v(UNVERIFIABLE, "helper-failed")
    if held and state not in ("half-recorded", "unrecognised"):
        return _v(OPEN, "waiting")
    # A missing block reports "none" even if the hold returned since the target fetch.
    if state == "none":
        if entry.get("hold") is True:
            return _v(OPEN, "waiting")
        if entry.get("hold") is not False:
            return _v(UNVERIFIABLE, "incomplete-evidence")
    if state in ("accepted", "waiting", "none"):
        return _v(SETTLED, "hold-label-removed")
    if state == "held":
        return _v(OPEN, "waiting")
    # These two need a repair, not patience: horch relays the helper's `repair` line.
    if state == "half-recorded":
        return _v(OPEN, "signoff-half-recorded")
    return _v(UNVERIFIABLE, "signoff-unrecognised" if state == "unrecognised" else "incomplete-evidence")


def _check_promotion(item: dict[str, Any], live: dict[str, Any] | None, ev: Evidence) -> Verdict:
    # A workspace promotion settles on hpromote's completion event, which horch reads.
    return _v(MANUAL, "transition") if item["target_type"] == "workspace" else _v(OPEN, "waiting")


def _check_artifact(item: dict[str, Any], live: dict[str, Any] | None, ev: Evidence) -> Verdict:
    state, _ = live_row(ev.agents, item["pane_id"], item["source"], ev.workspace_id)
    if state == "absent" and ev.agents is not None:
        return _source_gone(item, ev.agents)
    return _v(MANUAL, "transition")


def _bucket(node: Any) -> str | None:
    """gh's check buckets: `pass`, `skipping`, `fail`, `pending`; None for an unknown shape."""
    if not isinstance(node, dict):
        return None
    if node.get("__typename") == "CheckRun":
        if node.get("status") != "COMPLETED":
            return "pending" if isinstance(node.get("status"), str) else None
        conclusion = node.get("conclusion")
        if conclusion == "SUCCESS":
            return "pass"
        if conclusion in ("SKIPPED", "NEUTRAL"):
            return "skipping"
        return "fail" if isinstance(conclusion, str) else None
    if node.get("__typename") == "StatusContext":
        return {"SUCCESS": "pass", "PENDING": "pending", "EXPECTED": "pending",
                "ERROR": "fail", "FAILURE": "fail"}.get(node.get("state"))  # type: ignore[arg-type]
    return None


def _check_ci(item: dict[str, Any], live: dict[str, Any] | None, ev: Evidence) -> Verdict:
    """horch's ship gate (SKILL.md, Shipping: required checks, all runs), applied only at the recorded head."""
    if ev.ci_policy is None:
        return _v(UNVERIFIABLE, "no-ci-policy")
    if item["head"] is None:
        return _v(UNVERIFIABLE, "no-head")
    try:
        commit = live["commits"]["nodes"][-1]["commit"]  # type: ignore[index]
        if commit["oid"] != item["head"]:
            return _v(UNVERIFIABLE, "incomplete-evidence")
        rollup = commit["statusCheckRollup"]
        contexts = {"nodes": [], "pageInfo": {"hasNextPage": False}} if rollup is None else rollup["contexts"]
        nodes, more = contexts["nodes"], contexts["pageInfo"]["hasNextPage"]
    except (KeyError, IndexError, TypeError):
        return _v(UNVERIFIABLE, "incomplete-evidence")
    if more is not False or not isinstance(nodes, list):
        return _v(UNVERIFIABLE, "incomplete-evidence")
    if any(not isinstance(node, dict) or not isinstance(node.get("isRequired"), bool) for node in nodes):
        return _v(UNVERIFIABLE, "incomplete-evidence")
    required = [node for node in nodes if node["isRequired"]]
    buckets = [_bucket(node) for node in required]
    if None in buckets:
        return _v(UNVERIFIABLE, "incomplete-evidence")
    # Branch protection counts a job skipped by its `if:` as passing only while GitHub reports the PR mergeable.
    clean = live.get("mergeStateStatus") in ("CLEAN", "HAS_HOOKS")  # type: ignore[union-attr]
    if any(bucket in ("fail", "pending") or (bucket == "skipping" and not clean) for bucket in buckets):
        return _v(OPEN, "waiting")
    if ev.ci_policy == "required":
        return _v(SETTLED, "checks-passed") if required else _v(UNVERIFIABLE, "incomplete-evidence")
    runs = ev.runs(item["head"])
    if not runs:
        return _v(UNVERIFIABLE, "incomplete-evidence")
    if any(not isinstance(run, dict) or run.get("status") != "completed" or run.get("conclusion") not in ("success", "skipped")
           for run in runs):
        return _v(OPEN, "waiting")
    return _v(SETTLED, "checks-passed")


def _check_mergeable(item: dict[str, Any], live: dict[str, Any] | None, ev: Evidence) -> Verdict:
    """Only an explicit `MERGEABLE` at the recorded head: `UNKNOWN` is GitHub still computing."""
    live = live or {}
    if live.get("mergeable") == "MERGEABLE" and (item["head"] is None or live.get("headRefOid") == item["head"]):
        return _v(SETTLED, "mergeable")
    return _v(OPEN, "waiting")


def _check_dependency(item: dict[str, Any], live: dict[str, Any] | None, ev: Evidence) -> Verdict:
    if item["head"] is None:
        return _v(UNVERIFIABLE, "no-head")
    try:
        comments = live["comments"]["nodes"]  # type: ignore[index]
    except (KeyError, TypeError):
        return _v(UNVERIFIABLE, "incomplete-evidence")
    # The workflow's evidence rule: the authenticated actor's latest analysis comment, marker on its first
    # line, never edited. Another commenter's marker, quoted or not, cannot settle or supersede it.
    latest: dict[str, Any] | None = None
    for comment in comments if isinstance(comments, list) else []:
        if not isinstance(comment, dict) or comment.get("viewerDidAuthor") is not True:
            continue
        body, stamp = comment.get("body"), comment.get("createdAt")
        if not isinstance(body, str) or not isinstance(stamp, str) or not TS_RE.fullmatch(stamp):
            continue
        if DEPENDENCY_MARKER_RE.search(body) and (latest is None or stamp >= latest["createdAt"]):
            latest = comment
    if latest is None:
        return _v(OPEN, "waiting")
    first = latest["body"].split("\n", 1)[0].strip()
    match = DEPENDENCY_MARKER_RE.fullmatch(first)
    if ("lastEditedAt" in latest and latest["lastEditedAt"] is None and match is not None
            and match.group(1) == item["head"] and match.group(2) == "clear" and latest["createdAt"] >= item["since"]):
        return _v(SETTLED, "dependency-clear")
    return _v(OPEN, "waiting")


def _check_build(item: dict[str, Any], live: dict[str, Any] | None, ev: Evidence) -> Verdict:
    """An issue build failure settles when the actor opens a PR from this repository that closes the issue."""
    if item["target_type"] == "pr":
        return _v(OPEN, "waiting")
    try:
        refs = live["closedByPullRequestsReferences"]  # type: ignore[index]
        nodes, more = refs["nodes"], refs["pageInfo"]["hasNextPage"]
    except (KeyError, TypeError):
        return _v(UNVERIFIABLE, "incomplete-evidence")
    if any(isinstance(node, dict) and node.get("viewerDidAuthor") is True and node.get("isCrossRepository") is False
           and _after(node.get("createdAt"), item["since"]) for node in nodes or []):
        return _v(SETTLED, "pr-opened")
    return _v(OPEN, "waiting") if more is False else _v(UNVERIFIABLE, "incomplete-evidence")


CHECKS: dict[str, Callable[[dict[str, Any], dict[str, Any] | None, Evidence], Verdict]] = {
    "question": _check_question, "user-pass": _check_user_pass, "restart-approval": _check_restart_approval,
    "new-run": _check_new_run, "scope-decision": _check_scope_decision, "transition": _check_transition,
    "waiver": _check_waiver, "agy-gate": _check_agy_gate, "pr-ready": _check_pr_ready, "closure": _check_closure,
    "hold-label": _check_hold_label, "promotion": _check_promotion, "artifact": _check_artifact, "ci": _check_ci,
    "mergeable": _check_mergeable, "dependency": _check_dependency, "build": _check_build,
}
CHECK_RULE_RE = re.compile(r"check:([a-z-]+)|TRANSITION|MANUAL\(([a-z-]+)\)")


def evaluate(item: dict[str, Any], ev: Evidence) -> Verdict:
    """One item's settle verdict. Only `resolved` may remove it, and only through reconcile's locked write."""
    if item["reopened"]:
        return _v(MANUAL, "reopened")
    rule = SETTLE[item["reason"]]
    if rule == TRANSITION:
        return _v(MANUAL, "transition")
    if rule.startswith("MANUAL("):
        return _v(MANUAL, rule[len("MANUAL("):-1])
    live = None
    if item["target_type"] != "workspace":
        live = None if ev.live is None else ev.live.get((item["target_type"], item["target"]))
        if live is None:
            return _v(UNVERIFIABLE, "gh-unavailable")
        if not _owns_closure(item):
            if live.get("state") in ("MERGED", "CLOSED"):
                return _v(SETTLED, "target-closed")
            if live.get("state") != "OPEN":
                return _v(UNVERIFIABLE, "incomplete-evidence")
    # Old dependency comments and rule-level approvals cannot settle a wait across a push.
    if item["reason"] in ("dependency-gaps", "waiver-pending") and item["head"] is not None:
        head = (live or {}).get("headRefOid")
        if not isinstance(head, str) or not HEAD_RE.fullmatch(head):
            return _v(UNVERIFIABLE, "incomplete-evidence")
        if head != item["head"]:
            return _v(SUPERSEDED, "head-moved")
    verdict = CHECKS[rule[len("check:"):]](item, live, ev)
    # A moved head never settles a wait: horch re-checks it and re-raises at the new head if it persists.
    if verdict[0] in (OPEN, UNVERIFIABLE) and item["target_type"] == "pr" and item["head"] is not None:
        head = (live or {}).get("headRefOid")
        if isinstance(head, str) and head != item["head"]:
            return _v(SUPERSEDED, "head-moved")
    return verdict


def _safe_title(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = "".join(ch if ch.isprintable() else " " for ch in value).strip()
    return cleaned[:100] or None


def _age(stamp: str, at: float) -> str:
    then = _timestamp(stamp, "timestamp").timestamp()
    seconds = max(0, int(at - then))
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if seconds >= size:
            return f"{seconds // size}{unit}"
    return f"{seconds}s"


def build_inbox(root: Path, refresh: bool) -> dict[str, Any]:
    workspaces, degraded = scan(root)
    agents = herdr_agents()
    host = socket.gethostname().split(".")[0] or "localhost"
    at = time.time()
    rows: list[dict[str, Any]] = []
    summaries: list[dict[str, Any]] = []
    cleared: list[dict[str, Any]] = []
    hidden = 0
    labels: dict[str, str] | None = None
    for workspace in workspaces:
        ledger = workspace["ledger"]
        repo = ledger["repo"]
        owner = owner_state(ledger, agents)
        local = ledger["host"] == host
        # Pane IDs name panes on the host that wrote the ledger; another host's herdr says nothing about them.
        local_agents = agents if local else None
        live_targets: dict[tuple[str, int], dict[str, Any]] | None = None
        refreshed = "unchecked"
        if refresh and any(item["target_type"] != "workspace" for item in ledger["items"]):
            live_targets = fetch_targets(repo, ledger["items"])
            refreshed = "unavailable" if live_targets is None else "verified"
        ev = Evidence(repo=repo, workspace_id=ledger["workspace_id"], live=live_targets, agents=local_agents)
        summaries.append({"path": workspace["path"], "repo": repo, "workspace": ledger["workspace"],
                          "host": ledger["host"], "other_host": not local,
                          "owner": owner, "updated": ledger["updated"], "count": len(ledger["items"])})
        for record in ledger["cleared"]:
            cleared.append({**record, "repo": repo, "workspace": ledger["workspace"]})
        for item in ledger["items"]:
            status = "unchecked"
            title = None
            detail = None
            if refresh:
                outcome, code, _ = evaluate(item, ev)
                if outcome == SETTLED:
                    hidden += 1
                    continue
                detail = {"outcome": outcome, "code": code}
            if refreshed == "unavailable" and item["target_type"] != "workspace":
                status = "unavailable"
            elif live_targets is not None and item["target_type"] != "workspace":
                live = live_targets.get((item["target_type"], item["target"]))
                verdict = classify(item, live)
                status = "verified" if verdict == "open" else "uncertain"
                title = _safe_title(live.get("title")) if live else None
                if live and item["head"] and item["target_type"] == "pr" and live.get("headRefOid") not in (None, item["head"]):
                    status = "head-moved"
            tab_label = None
            _, row = live_row(local_agents, item["pane_id"], item["source"], ledger["workspace_id"])
            if row is not None and isinstance(row.get("tab_id"), str):
                if labels is None:
                    labels = herdr_tab_labels() or {}
                tab_label = _safe_title(labels.get(row["tab_id"]))
            _, _, group = REASONS[item["reason"]]
            rows.append({
                "id": item["id"], "group": group, "repo": repo, "workspace": ledger["workspace"],
                "kind": item["kind"], "reason": item["reason"], "target_type": item["target_type"],
                "target": item["target"], "head": item["head"], "run_id": item["run_id"],
                "occurrence": item["occurrence"], "source": item["source"], "pane_id": item["pane_id"],
                "hold_label": item["hold_label"], "since": item["since"], "seen": item["seen"],
                "waiting": _age(item["since"], at), "observed": _age(item["seen"], at),
                "status": status, "title": title, "url": forge_url(repo, item),
                "owner": owner, "reopened": item["reopened"], "tab_label": tab_label, "reconcile": detail,
            })
    rows.sort(key=lambda row: (GROUP_ORDER.index(row["group"]), row["since"], row["repo"], row["id"]))
    cleared.sort(key=lambda record: (record["cleared_at"], record["repo"], record["id"]))
    return {"host": host, "refreshed": refresh, "items": rows, "hidden_resolved": hidden,
            "workspaces": summaries, "degraded_workspaces": degraded, "cleared": cleared,
            "herdr": "unavailable" if agents is None else "ok"}


def render(inbox: dict[str, Any]) -> str:
    lines: list[str] = []
    count = len(inbox["items"])
    mode = "checked against GitHub" if inbox["refreshed"] else "local state, unchecked (--refresh checks GitHub)"
    lines.append(f"Waiting on you: {count} item{'s' if count != 1 else ''} across "
                 f"{len(inbox['workspaces'])} workspace(s) on {inbox['host']} ({mode})")
    for bad in inbox["degraded_workspaces"]:
        lines.append(f"!! UNREADABLE LEDGER {bad['path']}: {bad['reason']} (its items are not shown)")
    if inbox["herdr"] != "ok":
        lines.append("!! herdr unavailable: orchestrator liveness and focus are unverified")
    for workspace in inbox["workspaces"]:
        if workspace["owner"] == "unknown" and inbox["herdr"] == "ok":
            lines.append(f"!! orchestrator unverified: {workspace['repo']} ({workspace['workspace']})")
        if workspace["owner"] == "absent":
            lines.append(f"!! orchestrator not running: {workspace['repo']} ({workspace['workspace']}); "
                         "coverage incomplete, items may be stale")
        if workspace["other_host"]:
            lines.append(f"!! {workspace['repo']} ({workspace['workspace']}) was written on host {workspace['host']}")
    for group in GROUP_ORDER:
        rows = [row for row in inbox["items"] if row["group"] == group]
        if not rows:
            continue
        lines.append("")
        lines.append(GROUP_TITLES[group].upper())
        for row in rows:
            target = "workspace" if row["target_type"] == "workspace" else f"#{row['target']}"
            head = f" @{row['head'][:12]}" if row["head"] else ""
            reopened = "  reopened, clears by hand" if row["reopened"] else ""
            lines.append(f"  {row['repo']} [{row['workspace']}] {target} {row['reason']}{head}"
                         f"  waiting {row['waiting']}, observed {row['observed']} ago  [{row['status']}]{reopened}")
            if row["title"]:
                lines.append(f"      {row['title']}")
            if row["source"]:
                tab = f"  tab: {row['tab_label']}" if row["tab_label"] else ""
                lines.append(f"      in {row['source']} ({row['pane_id'] or 'no pane'}){tab}")
            jump = row["url"] or ""
            lines.append(f"      {jump}{'  ' if jump else ''}focus: waiting.py focus --id {row['id']}".rstrip())
    if inbox["cleared"]:
        lines.append("")
        lines.append("CLEARED AUTOMATICALLY (tell horch \"not done\" to bring one back)")
        for record in inbox["cleared"]:
            target = "workspace" if record["target_type"] == "workspace" else f"#{record['target']}"
            lines.append(f"  {record['repo']} [{record['workspace']}] {target} {record['reason']}"
                         f"  cleared {record['cleared_at']} ({record['code']})")
    if inbox["hidden_resolved"]:
        lines.append("")
        lines.append(f"{inbox['hidden_resolved']} hidden (resolved upstream)")
    if not count and not inbox["degraded_workspaces"]:
        lines.append("Nothing is waiting on you.")
    return "\n".join(lines)


def cmd_list(args: argparse.Namespace) -> int:
    inbox = build_inbox(cache_root(args.cache_root), args.refresh)
    print(json.dumps(inbox, sort_keys=True) if args.json else render(inbox))
    return 0


def cmd_focus(args: argparse.Namespace) -> int:
    target = _match(args.id, "id", ID_RE, optional=False)
    workspaces, _ = scan(cache_root(args.cache_root))
    for workspace in workspaces:
        ledger = workspace["ledger"]
        for item in ledger["items"]:
            if item["id"] != target:
                continue
            agents = herdr_agents()
            candidates: list[tuple[str, str, str | None]] = []
            if item["pane_id"] and item["source"]:
                candidates.append((item["pane_id"], item["source"], None))
            if ledger["owner"]:
                candidates.append((ledger["owner"]["pane_id"], ledger["owner"]["agent"], ledger["owner"]["session"]))
            for pane, agent, session in candidates:
                if agents is not None and pane_state(agents, pane, agent, ledger["workspace_id"], session) == "live":
                    binary = shutil.which("herdr")
                    if binary is None:
                        break
                    try:
                        done = subprocess.run([binary, "agent", "focus", pane], capture_output=True, text=True,
                                              timeout=HERDR_TIMEOUT_SECONDS, check=False)
                    except (OSError, subprocess.SubprocessError):
                        break
                    if done.returncode == 0:
                        print(json.dumps({"status": "focused", "pane_id": pane, "agent": agent}))
                        return 0
            print(json.dumps({"status": "unverified", "url": forge_url(ledger["repo"], item)}))
            return 0
    raise WaitingError("unknown item")


def cmd_clear(args: argparse.Namespace) -> dict[str, Any]:
    """Human-only: remove a workspace ledger whose orchestrator is verified gone."""
    repo = _match(args.repo, "repo", REPO_RE, optional=False)
    workspace = _match(args.workspace, "workspace", KEY_RE, optional=False)
    owner_name, name = repo.split("/", 1)  # type: ignore[union-attr]
    state_dir = cache_root(args.cache_root) / f"{owner_name}__{name}" / "horch" / workspace  # type: ignore[operator]
    if not state_dir.exists() and not state_dir.is_symlink():
        return {"status": "absent"}
    store = Ledger(state_dir)
    with store.lock():
        ledger = store.read()
        if ledger is None:
            return {"status": "absent"}
        if ledger["repo"] != repo or ledger["workspace"] != workspace:
            raise Refused("ledger header does not match --repo and --workspace")
        agents = herdr_agents()
        state = owner_state(ledger, agents)
        if state == "live":
            raise Refused("recorded orchestrator is still live")
        if state == "unknown":
            raise Refused("cannot verify the recorded orchestrator is gone: herdr unavailable")
        store.remove()
    result: dict[str, Any] = {"status": "cleared", "removed": len(ledger["items"])}
    if ledger["owner"] and agents is not None and pane_exists(agents, ledger["owner"]["pane_id"]):
        result["badge"] = report_badge(ledger["owner"]["pane_id"], 0)
    return result


# --- CLI --------------------------------------------------------------------------


def _writer(commands: Any, name: str, help_text: str) -> argparse.ArgumentParser:
    parser: argparse.ArgumentParser = commands.add_parser(name, help=help_text)
    parser.add_argument("--state-dir", required=True, type=Path, help="absolute horch state directory (herd-config.py paths)")
    parser.add_argument("--repo", required=True)
    parser.add_argument("--workspace", required=True, help="workspace label: the state directory key")
    parser.add_argument("--workspace-id", required=True, help="herdr workspace ID")
    parser.add_argument("--owner-pane", required=True, help="this orchestrator's herdr pane ID")
    parser.add_argument("--owner-agent", required=True, help="this orchestrator's herdr agent name")
    parser.add_argument("--owner-session", help="this orchestrator's agent session ID, when herdr reports one")
    return parser


def _identity(parser: argparse.ArgumentParser, *, required: bool) -> None:
    parser.add_argument("--reason", required=required, choices=sorted(REASONS))
    parser.add_argument("--target-type", required=required, choices=TARGET_TYPES)
    parser.add_argument("--target", type=int, help="PR or issue number; omit for a workspace target")
    parser.add_argument("--head")
    parser.add_argument("--run-id")
    parser.add_argument("--occurrence", help="token telling apart two waits with the same identity")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Zero-token waiting-on-you ledger and inbox for horch.")
    commands = parser.add_subparsers(dest="command", required=True)
    raised = _writer(commands, "raise", "record or refresh one waiting item (horch only)")
    raised.add_argument("--kind", required=True, choices=sorted(KINDS))
    _identity(raised, required=True)
    raised.add_argument("--source", help="agent name of the session the item waits in")
    raised.add_argument("--pane", help="herdr pane ID of that session")
    raised.add_argument("--hold-label", help="grill-signoff only: the repository's hold label")
    raised.add_argument("--reopen", action="store_true",
                        help="the user says this wait is not done: restore its age; from then on only horch resolves it")
    resolved = _writer(commands, "resolve", "remove one waiting item (horch only)")
    resolved.add_argument("--id")
    _identity(resolved, required=False)
    reconciled = _writer(commands, "reconcile", "resolve every item whose settle check passes (horch only)")
    reconciled.add_argument("--herd-config", type=Path, help="absolute path of hreview's herd-config.py ($C)")
    reconciled.add_argument("--handoff", type=Path, help="absolute path of critique's local-review-handoff.py ($H)")
    reconciled.add_argument("--ci-policy", choices=("required", "all-runs"), help="the repository's ship.checks")
    reconciled.add_argument("--cursor", help="start at this item ID (stable ID order, wrapping)")
    reconciled.add_argument("--budget-seconds", type=float, help=argparse.SUPPRESS)
    acked = _writer(commands, "ack-cleared", "mark cleared records as reported to the user (horch only)")
    acked.add_argument("--id", required=True, action="append")
    _writer(commands, "adopt", "take over a ledger whose recorded orchestrator is gone (horch only)")
    _writer(commands, "badge", "re-assert the pane badge from the ledger (horch only)")
    listed = commands.add_parser("list", help="show every local workspace's waiting items")
    listed.add_argument("--json", action="store_true")
    listed.add_argument("--refresh", action="store_true", help="check targets with bounded gh reads")
    listed.add_argument("--cache-root", type=Path, help=argparse.SUPPRESS)
    focus = commands.add_parser("focus", help="jump to an item's verified pane, else print its link")
    focus.add_argument("--id", required=True)
    focus.add_argument("--cache-root", type=Path, help=argparse.SUPPRESS)
    clear = commands.add_parser("clear", help="human only: remove a ledger whose orchestrator is gone")
    clear.add_argument("--repo", required=True)
    clear.add_argument("--workspace", required=True)
    clear.add_argument("--cache-root", type=Path, help=argparse.SUPPRESS)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "list":
            return cmd_list(args)
        if args.command == "focus":
            return cmd_focus(args)
        handler = {"raise": cmd_raise, "resolve": cmd_resolve, "adopt": cmd_adopt, "badge": cmd_badge,
                   "reconcile": cmd_reconcile, "ack-cleared": cmd_ack_cleared, "clear": cmd_clear}[args.command]
        print(json.dumps(handler(args), sort_keys=True))
        return 0
    except Refused as error:
        print(json.dumps({"status": "refused", "reason": str(error)}))
        return 3
    except WaitingError as error:
        print(json.dumps({"status": "invalid", "reason": str(error)}))
        return 2
    except OSError as error:
        print(json.dumps({"status": "invalid", "reason": f"ledger error {error.errno}"}))
        return 2


if __name__ == "__main__":
    sys.exit(main())
