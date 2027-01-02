#!/usr/bin/env python3
"""Keep each workspace's horch orchestrator at the top of Herdr's Agents list.

Herdr runs this script at startup, on the events the manifest lists, and for
the ``sync`` and ``toggle-pane`` actions. Each run reads a snapshot from the
local Herdr socket, decides which panes are pinned, writes the ``horch_pin``
token (``0001``, ``0002``, ... by workspace order) only where it changed, and
sets the Agents sort to ``token:horch_pin`` ascending, then ``attention`` and
``state_change_seq`` descending.

A pane is pinned by, in order:

1. a manual override saved by ``--toggle`` (``pin`` or ``unpin``);
2. otherwise, never if its session name looks like a worker;
3. otherwise, if its session name has a ``horch``/``orchestrator`` segment or
   its tab label starts with ``horch``, ignoring a leading ``afk`` mark.

Python 3 standard library only; the local socket only.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import socket
import sys
import tempfile
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import Any

PLUGIN_ID = "activeloom.pin-horch"
SOURCE = f"plugin:{PLUGIN_ID}"
TOKEN = "horch_pin"
STATE_FILE = "overrides.json"
LOCK_FILE = "sync.lock"
STATE_VERSION = 1
PIN, UNPIN = "pin", "unpin"
SORT: list[dict[str, Any]] = [
    {"field": {"token": TOKEN}, "order": "asc"},
    {"field": "attention", "order": "desc"},
    {"field": "state_change_seq", "order": "desc"},
]
RPC_TIMEOUT_SECS = 5.0

# `afk` marks its tab with a moon (running) or a star (done); keep in step with TAB_PREFIXES in afk.py.
HORCH_TAB_RE = re.compile(r"^(?:[\U0001f319\u2b50]\s)*horch(?:$|[\s_-])", re.IGNORECASE)
HORCH_SESSION_RE = re.compile(r"(?:^|[\s_-])(?:horch|orchestrator)(?:$|[\s_-])", re.IGNORECASE)
WORKER_SESSION_RE = re.compile(r"(?:^|[\s_-])(?:pr|i|g|up|mt)\d+(?:[\s_-]|$)", re.IGNORECASE)
TRAILING_NUMBER_RE = re.compile(r"-\d+$")
NUMBERED_HORCH_RE = re.compile(r"(?:^|-)(?:horch|orchestrator)-\d+$", re.IGNORECASE)

Rpc = Callable[[str, dict[str, Any]], dict[str, Any]]


class PinError(Exception):
    """A failure to report to the user; the message is safe to print."""


class StateError(PinError):
    """The override file exists but cannot be used; it is left untouched."""


class RpcError(PinError):
    """The Herdr socket refused or failed a request."""


# --- recognition -----------------------------------------------------------


def is_worker_session(name: str) -> bool:
    if WORKER_SESSION_RE.search(name):
        return True
    return bool(TRAILING_NUMBER_RE.search(name)) and not NUMBERED_HORCH_RE.search(name)


def auto_pinned(session_name: str, tab_label: str) -> bool:
    """Automatic recognition, before any manual override."""
    if session_name and is_worker_session(session_name):
        return False
    if session_name and HORCH_SESSION_RE.search(session_name):
        return True
    return bool(tab_label and HORCH_TAB_RE.search(tab_label))


def effective_pinned(override: str | None, auto: bool) -> bool:
    if override == PIN:
        return True
    if override == UNPIN:
        return False
    return auto


def toggled_overrides(overrides: Mapping[str, str], pane_id: str, auto: bool) -> dict[str, str]:
    """Flip the pane's effective state; store an override only where it differs from auto."""
    desired = not effective_pinned(overrides.get(pane_id), auto)
    result = dict(overrides)
    if desired == auto:
        result.pop(pane_id, None)
    else:
        result[pane_id] = PIN if desired else UNPIN
    return result


# --- snapshot -> token updates ---------------------------------------------


def _pane_context(snapshot: Mapping[str, Any]) -> tuple[dict[str, int], dict[str, str], dict[str, str]]:
    workspace_order = {
        str(ws["workspace_id"]): index
        for index, ws in enumerate(snapshot.get("workspaces") or [], start=1)
        if ws.get("workspace_id")
    }
    tab_labels = {
        str(tab["tab_id"]): str(tab.get("label") or "")
        for tab in snapshot.get("tabs") or []
        if tab.get("tab_id")
    }
    session_names = {
        str(agent["pane_id"]): str(agent.get("name") or "")
        for agent in snapshot.get("agents") or []
        if agent.get("pane_id")
    }
    return workspace_order, tab_labels, session_names


def pane_ids(snapshot: Mapping[str, Any]) -> set[str]:
    return {str(p["pane_id"]) for p in snapshot.get("panes") or [] if p.get("pane_id")}


def _pane_auto_pinned(pane: Mapping[str, Any], tab_labels: Mapping[str, str], session_names: Mapping[str, str]) -> bool:
    """Automatic recognition for one snapshot pane; toggle and sync share it."""
    return auto_pinned(
        session_names.get(str(pane.get("pane_id") or ""), ""),
        tab_labels.get(str(pane.get("tab_id") or ""), ""),
    )


def auto_pinned_pane(snapshot: Mapping[str, Any], pane_id: str) -> bool:
    _, tab_labels, session_names = _pane_context(snapshot)
    for pane in snapshot.get("panes") or []:
        if pane.get("pane_id") == pane_id:
            return _pane_auto_pinned(pane, tab_labels, session_names)
    raise PinError(f"pane {pane_id} is missing or closed")


def desired_tokens(snapshot: Mapping[str, Any], overrides: Mapping[str, str]) -> dict[str, str | None]:
    workspace_order, tab_labels, session_names = _pane_context(snapshot)
    desired: dict[str, str | None] = {}
    for pane in snapshot.get("panes") or []:
        pane_id = str(pane.get("pane_id") or "")
        if not pane_id:
            continue
        if effective_pinned(overrides.get(pane_id), _pane_auto_pinned(pane, tab_labels, session_names)):
            desired[pane_id] = f"{workspace_order.get(str(pane.get('workspace_id') or ''), 9999):04d}"
        else:
            desired[pane_id] = None
    return desired


def token_updates(snapshot: Mapping[str, Any], overrides: Mapping[str, str]) -> list[tuple[str, str | None]]:
    """Only the panes whose ``horch_pin`` differs; ``None`` clears a stale token."""
    current = {
        str(p["pane_id"]): (p.get("tokens") or {}).get(TOKEN)
        for p in snapshot.get("panes") or []
        if p.get("pane_id")
    }
    return [(pane_id, value) for pane_id, value in desired_tokens(snapshot, overrides).items() if current.get(pane_id) != value]


# --- state -----------------------------------------------------------------


def load_overrides(path: Path) -> dict[str, str]:
    """A missing file is a fresh install; anything unreadable raises and is left in place."""
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except UnicodeDecodeError as exc:
        raise StateError(f"{path} is not valid UTF-8; it was left unchanged") from exc
    except OSError as exc:
        raise StateError(f"cannot read {path}: {exc.strerror or exc}") from exc
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise StateError(f"{path} is not valid JSON; it was left unchanged") from exc
    overrides = data.get("overrides") if isinstance(data, dict) and data.get("version") == STATE_VERSION else None
    if not isinstance(overrides, dict) or not all(
        isinstance(k, str) and v in (PIN, UNPIN) for k, v in overrides.items()
    ):
        raise StateError(f"{path} has an unexpected shape; it was left unchanged")
    return dict(overrides)


def save_overrides(path: Path, overrides: Mapping[str, str]) -> None:
    """Atomically replace the override file."""
    payload = json.dumps({"version": STATE_VERSION, "overrides": dict(sorted(overrides.items()))}, indent=2) + "\n"
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


@contextlib.contextmanager
def state_lock(state_dir: Path) -> Iterator[None]:
    """Serialize every run on this machine from snapshot read to the last write."""
    with open(state_dir / LOCK_FILE, "a", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


# --- socket ----------------------------------------------------------------


def socket_rpc(sock_path: str) -> Rpc:
    counter = iter(range(1, 1 << 62))

    def call(method: str, params: dict[str, Any]) -> dict[str, Any]:
        request = json.dumps({"id": f"pin-horch-{next(counter)}", "method": method, "params": params}) + "\n"
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.settimeout(RPC_TIMEOUT_SECS)
                sock.connect(sock_path)
                sock.sendall(request.encode("utf-8"))
                with sock.makefile("r", encoding="utf-8") as reader:
                    line = reader.readline()
        except UnicodeDecodeError as exc:
            raise RpcError(f"{method}: invalid UTF-8 from the Herdr socket") from exc
        except OSError as exc:
            raise RpcError(f"{method}: cannot reach the Herdr socket ({exc.strerror or exc})") from exc
        if not line:
            raise RpcError(f"{method}: empty response from the Herdr socket")
        try:
            response = json.loads(line)
        except ValueError as exc:
            raise RpcError(f"{method}: malformed response from the Herdr socket") from exc
        if not isinstance(response, dict) or response.get("error") is not None:
            error = response.get("error") if isinstance(response, dict) else None
            message = error.get("message") if isinstance(error, dict) else error
            raise RpcError(f"{method}: {message or 'request failed'}")
        result = response.get("result")
        return result if isinstance(result, dict) else {}

    return call


def read_snapshot(rpc: Rpc) -> dict[str, Any]:
    snapshot = rpc("session.snapshot", {}).get("snapshot")
    if not isinstance(snapshot, dict):
        raise RpcError("session.snapshot: response has no snapshot")
    return snapshot


def apply(rpc: Rpc, snapshot: Mapping[str, Any], overrides: Mapping[str, str]) -> int:
    updates = token_updates(snapshot, overrides)
    for pane_id, value in updates:
        rpc("pane.report_metadata", {"pane_id": pane_id, "source": SOURCE, "tokens": {TOKEN: value}})
    rpc("agent.view.set", {"source": SOURCE, "sort": SORT})
    return len(updates)


# --- entry point -----------------------------------------------------------


def invocation_pane(env: Mapping[str, str]) -> str | None:
    """The pane the action was invoked on, captured before waiting for the lock."""
    try:
        context = json.loads(env.get("HERDR_PLUGIN_CONTEXT_JSON") or "{}")
    except ValueError:
        context = {}
    pane = context.get("focused_pane_id") if isinstance(context, dict) else None
    return str(pane) if pane else (env.get("HERDR_PANE_ID") or None)


def run(argv: list[str], env: Mapping[str, str], rpc: Rpc | None = None) -> int:
    toggle = "--toggle" in argv
    target = invocation_pane(env) if toggle else None
    state_root = env.get("HERDR_PLUGIN_STATE_DIR")
    if not state_root:
        raise PinError("HERDR_PLUGIN_STATE_DIR is not set; run this through Herdr's plugin runtime")
    state_dir = Path(state_root)
    state_dir.mkdir(parents=True, exist_ok=True)
    state_path = state_dir / STATE_FILE
    if rpc is None:
        sock_path = env.get("HERDR_SOCKET_PATH")
        if not sock_path:
            raise PinError("HERDR_SOCKET_PATH is not set; run this through Herdr's plugin runtime")
        rpc = socket_rpc(sock_path)
    if toggle and not target:
        raise PinError("Toggle pin: no invocation pane; saved overrides unchanged")

    with state_lock(state_dir):
        overrides = load_overrides(state_path)
        snapshot = read_snapshot(rpc)
        status = 0
        if toggle:
            assert target is not None
            if target not in pane_ids(snapshot):
                print(f"Toggle pin: pane {target} is missing or closed; saved overrides unchanged", file=sys.stderr)
                status = 1
            else:
                overrides = toggled_overrides(overrides, target, auto_pinned_pane(snapshot, target))
                save_overrides(state_path, overrides)
                try:
                    apply(rpc, snapshot, overrides)
                except RpcError as exc:
                    raise RpcError(f"{exc}. The pin choice was saved; run the 'Sync pinned horch sessions' action to apply it") from exc
                return 0
        apply(rpc, snapshot, overrides)
        return status


def main(argv: list[str]) -> int:
    try:
        return run(argv, os.environ)
    except PinError as exc:
        print(f"pin-horch: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
