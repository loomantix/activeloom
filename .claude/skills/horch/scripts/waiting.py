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
  head, run ID, occurrence token, source agent and pane, and for a grill
  sign-off the repository's hold label. No summary, command or URL is ever
  stored. Readers derive forge links from the repository and number, and fetch
  titles live only with `--refresh`, never storing them.
- The item ID is a digest of the identity `(repo, workspace, target_type,
  target, reason, head, run_id, occurrence)`. Raising the same item again keeps
  its `since` and updates `seen`; `resolve` removes exactly one ID.
- The file header records the host, repository, workspace label, Herdr
  workspace ID and the owning orchestrator's pane, agent name and optional
  session. A write from another owner is refused until `adopt` confirms the
  recorded owner is gone.
- Every write holds `waiting.lock` for at most 10 seconds, writes a private
  temporary file, fsyncs it and replaces the ledger atomically. Reads and
  writes validate the whole file strictly: unknown keys, wrong types, invalid
  pairs, prose, commands and URLs are refused.
- After a write the helper sets a display-only count on the owner's pane with
  `herdr pane report-metadata --source activeloom.horch-waiting --token
  horch_waiting=<n>` (no TTL; cleared at zero). A badge failure is reported in
  the JSON result and never fails the write.
- `list` reads every `<cache>/activeloom-herd/*/horch/*/waiting.json` and only
  reads. A ledger it cannot use is reported under `degraded_workspaces` while
  the rest still render. It checks owner liveness with `herdr agent list` and,
  with `--refresh`, checks targets with bounded `gh` GraphQL reads. Only a
  verified resolution hides an item; anything uncertain stays visible.
- `focus` jumps to an item's pane, else its orchestrator, only after `herdr
  agent list` shows the recorded pane with the recorded agent name, workspace
  and session; otherwise it prints the forge link. The helper never prints or
  runs an approval command, never replies to a session and never dismisses an
  item.

Exit codes: 0 success (including a partial `list`), 2 invalid input, invalid
ledger or lock timeout, 3 refused (owner mismatch, live owner, unverifiable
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

SCHEMA = "horch-waiting:v1"
LEDGER = "waiting.json"
LOCK = "waiting.lock"
BADGE_SOURCE = "activeloom.horch-waiting"
BADGE_TOKEN = "horch_waiting"
MAX_LEDGER_BYTES = 256 * 1024
MAX_ITEMS = 500
LOCK_TIMEOUT_SECONDS = 10.0
LOCK_RETRY_SECONDS = 0.05
HERDR_TIMEOUT_SECONDS = 5.0
GH_TIMEOUT_SECONDS = 20.0
GH_BATCH = 50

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
SURVIVE_CLOSE = frozenset({"post-ship-failed", "manual-deploy", "promotion-approval"})

IDENTITY = ("repo", "workspace", "target_type", "target", "reason", "head", "run_id", "occurrence")
ITEM_FIELDS = frozenset({
    "id", "kind", "reason", "target_type", "target", "head", "run_id", "occurrence",
    "source", "pane_id", "hold_label", "since", "seen",
})
OWNER_FIELDS = frozenset({"pane_id", "agent", "session"})
HEADER_FIELDS = frozenset({"schema", "host", "repo", "workspace", "workspace_id", "owner", "updated", "items"})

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


def validate_item(item: Any, repo: str, workspace: str) -> dict[str, Any]:
    if not isinstance(item, dict) or set(item) != ITEM_FIELDS:
        raise WaitingError("item fields differ from the contract")
    reason = item["reason"]
    if reason not in REASONS:
        raise WaitingError("invalid reason")
    kind, targets, _ = REASONS[reason]
    if item["kind"] != kind:
        raise WaitingError("kind does not match reason")
    if item["target_type"] not in targets:
        raise WaitingError("target type not allowed for this reason")
    target = item["target"]
    if item["target_type"] == "workspace":
        if target is not None:
            raise WaitingError("workspace target takes no number")
    elif isinstance(target, bool) or not isinstance(target, int) or not 0 < target < 10**9:
        raise WaitingError("invalid target")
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
    for field in ("since", "seen"):
        _timestamp(item[field], field)
    if item["seen"] < item["since"]:
        raise WaitingError("seen precedes since")
    if item["id"] != item_id({**item, "repo": repo, "workspace": workspace}):
        raise WaitingError("id does not match identity")
    return item


def validate_ledger(ledger: Any) -> dict[str, Any]:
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
    return ledger


def build_item(
    *, repo: str, workspace: str, kind: str, reason: str, target_type: str, target: int | None,
    head: str | None = None, run_id: str | None = None, occurrence: str | None = None,
    source: str | None = None, pane_id: str | None = None, hold_label: str | None = None,
    at: str | None = None,
) -> dict[str, Any]:
    stamp = at or now()
    item: dict[str, Any] = {
        "kind": kind, "reason": reason, "target_type": target_type, "target": target,
        "head": head, "run_id": run_id, "occurrence": occurrence, "source": source,
        "pane_id": pane_id, "hold_label": hold_label, "since": stamp, "seen": stamp,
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
    }


def _check_header(ledger: dict[str, Any], args: argparse.Namespace, owner: dict[str, Any]) -> None:
    if ledger["repo"] != args.repo or ledger["workspace"] != args.workspace:
        raise Refused("ledger belongs to another repository or workspace")
    if ledger["owner"] is not None and ledger["owner"] != owner:
        raise Refused("ledger is owned by another orchestrator; run adopt")
    if ledger["workspace_id"] not in (None, args.workspace_id):
        raise Refused("ledger belongs to another herdr workspace; run adopt")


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
        store.write(ledger)
    result["count"] = len(ledger["items"])
    result["badge"] = report_badge(owner["pane_id"], len(ledger["items"]))
    return result


def cmd_raise(args: argparse.Namespace) -> dict[str, Any]:
    item = build_item(
        repo=args.repo, workspace=args.workspace, kind=args.kind, reason=args.reason,
        target_type=args.target_type, target=args.target, head=args.head, run_id=args.run_id,
        occurrence=args.occurrence, source=args.source, pane_id=args.pane, hold_label=args.hold_label,
    )

    def change(ledger: dict[str, Any]) -> dict[str, Any]:
        for existing in ledger["items"]:
            if existing["id"] == item["id"]:
                existing.update({"source": item["source"], "pane_id": item["pane_id"],
                                 "hold_label": item["hold_label"], "seen": max(existing["seen"], item["seen"])})
                return {"id": item["id"], "status": "updated"}
        if len(ledger["items"]) >= MAX_ITEMS:
            raise WaitingError("ledger is full")
        ledger["items"].append(item)
        return {"id": item["id"], "status": "raised"}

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


def _gh_query(repo: str, targets: list[tuple[str, int]]) -> dict[str, Any] | None:
    owner, name = repo.split("/", 1)
    parts = []
    for kind, number in targets:
        if kind == "pr":
            parts.append(f"p{number}: pullRequest(number: {number}) {{ state title headRefOid }}")
        else:
            fields = "state title labels(first: 100) { nodes { name } pageInfo { hasNextPage } }"
            parts.append(f"i{number}: issueOrPullRequest(number: {number}) {{ "
                         f"... on Issue {{ {fields} }} ... on PullRequest {{ {fields} }} }}")
    query = "query($owner: String!, $name: String!) { repository(owner: $owner, name: $name) { " + " ".join(parts) + " } }"
    binary = shutil.which("gh")
    if binary is None:
        return None
    try:
        done = subprocess.run(
            [binary, "api", "graphql", "-f", f"query={query}", "-f", f"owner={owner}", "-f", f"name={name}"],
            capture_output=True, text=True, timeout=GH_TIMEOUT_SECONDS, check=False,
        )
        if done.returncode != 0:
            return None
        repository = json.loads(done.stdout)["data"]["repository"]
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        return None
    return repository if isinstance(repository, dict) else None


def fetch_targets(repo: str, items: list[dict[str, Any]]) -> dict[tuple[str, int], dict[str, Any]] | None:
    """Live state of every PR and issue the items name, in batches; None when any batch fails."""
    wanted = sorted({(item["target_type"], item["target"]) for item in items if item["target_type"] != "workspace"})
    found: dict[tuple[str, int], dict[str, Any]] = {}
    for start in range(0, len(wanted), GH_BATCH):
        batch = wanted[start:start + GH_BATCH]
        result = _gh_query(repo, batch)
        if result is None:
            return None
        for kind, number in batch:
            node = result.get(f"{'p' if kind == 'pr' else 'i'}{number}")
            if isinstance(node, dict):
                found[(kind, number)] = node
    return found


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
        return "open" if item["reason"] in SURVIVE_CLOSE else "resolved"
    if state == "OPEN":
        return "open"
    return "uncertain"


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
    hidden = 0
    for workspace in workspaces:
        ledger = workspace["ledger"]
        repo = ledger["repo"]
        owner = owner_state(ledger, agents)
        live_targets: dict[tuple[str, int], dict[str, Any]] | None = None
        refreshed = "unchecked"
        if refresh and any(item["target_type"] != "workspace" for item in ledger["items"]):
            live_targets = fetch_targets(repo, ledger["items"])
            refreshed = "unavailable" if live_targets is None else "verified"
        summaries.append({"path": workspace["path"], "repo": repo, "workspace": ledger["workspace"],
                          "host": ledger["host"], "other_host": ledger["host"] != host,
                          "owner": owner, "updated": ledger["updated"], "count": len(ledger["items"])})
        for item in ledger["items"]:
            status = "unchecked"
            title = None
            if refreshed == "unavailable" and item["target_type"] != "workspace":
                status = "unavailable"
            elif live_targets is not None and item["target_type"] != "workspace":
                live = live_targets.get((item["target_type"], item["target"]))
                verdict = classify(item, live)
                if verdict == "resolved":
                    hidden += 1
                    continue
                status = "verified" if verdict == "open" else "uncertain"
                title = _safe_title(live.get("title")) if live else None
                if live and item["head"] and item["target_type"] == "pr" and live.get("headRefOid") not in (None, item["head"]):
                    status = "head-moved"
            _, _, group = REASONS[item["reason"]]
            rows.append({
                "id": item["id"], "group": group, "repo": repo, "workspace": ledger["workspace"],
                "kind": item["kind"], "reason": item["reason"], "target_type": item["target_type"],
                "target": item["target"], "head": item["head"], "run_id": item["run_id"],
                "occurrence": item["occurrence"], "source": item["source"], "pane_id": item["pane_id"],
                "hold_label": item["hold_label"], "since": item["since"], "seen": item["seen"],
                "waiting": _age(item["since"], at), "observed": _age(item["seen"], at),
                "status": status, "title": title, "url": forge_url(repo, item),
                "owner": owner,
            })
    rows.sort(key=lambda row: (GROUP_ORDER.index(row["group"]), row["since"], row["repo"], row["id"]))
    return {"host": host, "refreshed": refresh, "items": rows, "hidden_resolved": hidden,
            "workspaces": summaries, "degraded_workspaces": degraded,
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
            lines.append(f"  {row['repo']} [{row['workspace']}] {target} {row['reason']}{head}"
                         f"  waiting {row['waiting']}, observed {row['observed']} ago  [{row['status']}]")
            if row["title"]:
                lines.append(f"      {row['title']}")
            jump = row["url"] or ""
            lines.append(f"      {jump}{'  ' if jump else ''}focus: waiting.py focus --id {row['id']}".rstrip())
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
    resolved = _writer(commands, "resolve", "remove one waiting item (horch only)")
    resolved.add_argument("--id")
    _identity(resolved, required=False)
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
        handler = {"raise": cmd_raise, "resolve": cmd_resolve, "adopt": cmd_adopt,
                   "badge": cmd_badge, "clear": cmd_clear}[args.command]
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
