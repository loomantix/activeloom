#!/usr/bin/env python3
"""State helper for the afk skill: plans, run journals and local lessons.

Two private stores, both outside every repository:

- `${XDG_CONFIG_HOME:-~/.config}/activeloom/afk/lessons.json`: what earlier runs
  taught this user. Closed schema; only this helper writes it.
- `${XDG_STATE_HOME:-~/.local/state}/activeloom/afk/runs/<run-id>/`: one plan
  (`handoff.json`) and one append-only `journal.jsonl` per run.

The helper checks records. It refuses a stale, missing or out-of-scope approval,
but it cannot stop an agent that acts without asking it first.

Approvals live only in one run's handoff. Closing the run deletes the owner's
quoted words and ends every approval. No lesson, setting or earlier run can
grant one.

Every command prints JSON on stdout. Exit codes: 0 ok, 2 invalid input, 3
refused (stderr: `refused [<reason>]: ...`), 4 a store cannot be trusted
(stderr: `unusable [<file>]: ...`; the file is left as it was).
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import itertools
import json
import os
import re
import secrets
import shutil
import socket
import statistics
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, NoReturn
from urllib.parse import urlsplit

SCHEMA = 1
ENGINES = ("claude", "codex", "gemini")
PROCESS_NAMES = ("claude", "codex", "agy", "gemini")
MAX_TEXT = 200
MAX_QUOTE = 500
MAX_RULES = 12
MAX_ACTIVE = 40
MAX_LOADED_BYTES = 8 * 1024
RETIRE_AFTER = 10
LOCK_SECONDS = 10.0
HERDR_TIMEOUT_SECONDS = 5.0
HERDR_SOURCE = "activeloom.afk"
HERDR_STATE_TOKEN = "afk_state"
HERDR_REMAINING_TOKEN = "afk_remaining"
TAB_RUNNING_PREFIX = "\U0001f319 "
TAB_DONE_PREFIX = "\u2b50 "
TAB_PREFIXES = (TAB_RUNNING_PREFIX, TAB_DONE_PREFIX)
ACTIVE_RUN_INDICATOR = {"tab": "active-run", "pane": "active-run"}  # left alone: a run still holds this tab

# Outside actions a plan may approve. Merging to production, promoting,
# deploying, publishing and releasing are absent on purpose: afk never does them.
# `ship-integration` is gated in `cmd_plan` and `cmd_act` to a non-production integration branch.
ACTIONS = (
    "push-branch", "open-draft-pr", "update-pr", "review-pr", "ship-integration",
    "comment", "label", "create-issue", "close-issue", "run-workflow", "notify-owner",
)
CAUSES = (
    "owner-decision", "approval-missing", "credential-expired", "permission-denied",
    "quota", "machine-resources", "machine-sleep", "tool-missing", "tool-failure",
    "test-flaky", "test-slow", "ci-red", "merge-conflict", "scope-changed",
    "review-blocked", "review-exhausted", "ship-blocked",
    "external-service", "agent-error", "other",
)
OPERATIONS = (
    "plan", "read", "edit", "build", "test", "commit", "push", "pull-request",
    "review", "ship", "ci", "issue", "contact", "other",
)
SKIPS = ("no-shipped-probe", "not-knowable-beforehand", "no-matching-setting", "not-run-behaviour")
DISMISSALS = ("one-off", "owner-choice", "already-covered")
# Strongest first. A remedy that fails is replaced by a stronger one.
TYPES = ("probe", "question", "setting", "rule", "recovery")
PROSE = ("question", "rule", "recovery")
STATUSES = ("active", "pending", "owner-action")
# A remedy marked for the owner still applies: dropping it could loosen a limit.
IN_FORCE = ("active", "owner-action")
SELECTORS = ("machine", "repo", "engine")

# name -> (default, lowest, highest, which direction is tighter)
SETTINGS: dict[str, tuple[int, int, int, str]] = {
    "max_active_runs": (2, 1, 16, "lower"),
    "max_load_percent": (100, 10, 400, "lower"),
    "max_parallel_jobs": (2, 1, 64, "lower"),
    "max_retries": (2, 0, 10, "lower"),
    "min_free_disk_gb": (10, 1, 10000, "higher"),
}
# name -> argument -> type. Every probe is read-only and shipped here.
PROBES: dict[str, dict[str, type]] = {
    "command-present": {"command": str},
    "variable-set": {"variable": str},
    "variable-unset": {"variable": str},
    "disk-free": {"gb": int},
    "github-quota": {"remaining": int},
    "docker-responds": {},
    "signing-works": {},
}
CLOSE_REASONS = ("work_done", "owner_stop", "end_time")

ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
REF_RE = re.compile(r"^(issue|pr):[1-9][0-9]{0,9}$")
HEAD_RE = re.compile(r"^[0-9a-f]{40}$")
LOGIN_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})(?:\[bot\])?$")
GITHUB_SLUG_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")
GITHUB_HOSTS = ("github.com", "ssh.github.com", "www.github.com")
SIGNING_PROGRAM_KEYS = ("gpg.program", "gpg.openpgp.program", "gpg.ssh.program", "gpg.x509.program")
WORD_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$")
VARIABLE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
RUN_RE = re.compile(r"^[0-9]{8}-[0-9]{4}-[0-9a-f]{6}$")
LESSON_RE = re.compile(r"^L[0-9]{4,}$")
SECRET_RE = re.compile(
    r"gh[pousr]_\w{16,}|github_pat_\w{16,}|AKIA[0-9A-Z]{12,}|xox[abprs]-\w{8,}|sk-[\w-]{16,}|-----BEGIN|eyJ[\w-]{16,}\."
)
SHELLISH_RE = re.compile(r"`|\$\(|\$\{|&&|\|\||[|;<>]|://")


class Invalid(Exception):
    """The input is malformed."""


class Refused(Exception):
    def __init__(self, reason: str, message: str) -> None:
        super().__init__(f"refused [{reason}]: {message}")


class Unusable(Exception):
    def __init__(self, path: Path, message: str) -> None:
        super().__init__(f"unusable [{path}]: {message}")


# --- paths, files and locks ---------------------------------------------------


def base_dir(variable: str, fallback: str) -> Path:
    raw = os.environ.get(variable, "")
    root = Path(raw) if raw.startswith("/") else Path.home() / fallback
    return root / "activeloom" / "afk"


def config_dir() -> Path:
    return base_dir("XDG_CONFIG_HOME", ".config")


def state_dir() -> Path:
    return base_dir("XDG_STATE_HOME", ".local/state")


def private_dir(path: Path) -> Path:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


@contextlib.contextmanager
def locked(directory: Path) -> Iterator[None]:
    fd = os.open(private_dir(directory) / "lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        deadline = time.monotonic() + LOCK_SECONDS
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() > deadline:
                    raise Refused("locked", f"another process holds {directory / 'lock'}") from None
                time.sleep(0.05)
        yield
    finally:
        os.close(fd)


def write_private(path: Path, value: Any) -> None:
    private_dir(path.parent)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(value, handle, indent=2, ensure_ascii=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise
    sync_dir(path.parent)


def sync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def read_input(source: str) -> Any:
    try:
        raw = sys.stdin.read() if source == "-" else Path(source).read_text(encoding="utf-8")
        return json.loads(raw)
    except (OSError, ValueError, RecursionError) as error:
        raise Invalid(f"cannot read JSON from {source}: {type(error).__name__}") from None


# --- validation ---------------------------------------------------------------


def exact_keys(value: Any, required: set[str], optional: set[str], where: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise Invalid(f"{where} must be an object")
    missing, unknown = required - value.keys(), value.keys() - required - optional
    if missing or unknown:
        raise Invalid(f"{where}: missing {sorted(missing)}, unknown {sorted(unknown)}")
    return value


def plain_text(value: Any, where: str, limit: int = MAX_TEXT) -> str:
    if not isinstance(value, str) or not value.strip():
        raise Invalid(f"{where} must be non-empty text")
    if len(value) > limit:
        raise Invalid(f"{where} is {len(value)} characters; the limit is {limit}")
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise Invalid(f"{where} must be a single line")
    if SECRET_RE.search(value):
        raise Invalid(f"{where} looks like it holds a credential")
    return value


def lesson_text(value: Any, where: str) -> str:
    text = plain_text(value, where)
    found = SHELLISH_RE.search(text)
    if found:
        raise Invalid(f"{where} may not hold a command or a link; reword it without {found[0]!r}")
    return text


def one_of(value: Any, allowed: tuple[str, ...], where: str) -> str:
    if not isinstance(value, str) or value not in allowed:
        raise Invalid(f"{where} must be one of: {', '.join(allowed)}")
    return value


def matches(value: Any, pattern: re.Pattern[str], where: str) -> str:
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise Invalid(f"{where} is not valid")
    return value


def whole(value: Any, low: int, high: int, where: str) -> int:
    if type(value) is not int or not low <= value <= high:
        raise Invalid(f"{where} must be a whole number from {low} to {high}")
    return value


def text_list(value: Any, where: str) -> list[Any]:
    if not isinstance(value, list):
        raise Invalid(f"{where} must be a list")
    return value


# --- time ---------------------------------------------------------------------


def now() -> datetime:
    return datetime.now(timezone.utc)


def stamp(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds")


def parse_time(value: Any, where: str) -> datetime:
    try:
        moment = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        raise Invalid(f"{where} must be an ISO time with an offset") from None
    if moment.utcoffset() is None:
        raise Invalid(f"{where} must carry a time-zone offset")
    return moment


def resolve_end(text: str, at: datetime | None = None) -> datetime:
    """Turn a duration (`3h`, `1h30m`, `2d`) or a local clock time into a moment."""
    start = at or now()
    word = text.strip().lower().replace(" ", "")
    duration = re.fullmatch(r"(?:(\d{1,3})d)?(?:(\d{1,4})h)?(?:(\d{1,5})m)?", word)
    if word and duration:
        days, hours, minutes = (int(part or 0) for part in duration.groups())
        end = start + timedelta(days=days, hours=hours, minutes=minutes)
    else:
        clock = re.fullmatch(r"(\d{1,2})(?::(\d{2}))?(am|pm)?", word)
        if clock and (clock[2] or clock[3]):
            hour, minute = int(clock[1]), int(clock[2] or 0)
            if clock[3]:
                if not 1 <= hour <= 12:
                    raise Invalid(f"{text!r} is not a clock time")
                hour = hour % 12 + (12 if clock[3] == "pm" else 0)
            if hour > 23 or minute > 59:
                raise Invalid(f"{text!r} is not a clock time")
            local = start.astimezone().replace(tzinfo=None, second=0, microsecond=0)
            target = local.replace(hour=hour, minute=minute)
            if target <= local:
                target += timedelta(days=1)
            end = target.astimezone()  # the offset in force at that moment
        else:
            try:
                end = datetime.fromisoformat(text.strip())
            except ValueError:
                raise Invalid(f"{text!r} is not a duration, a clock time or an ISO time") from None
            end = end.astimezone()
    if end <= start:
        raise Invalid("the end time must be in the future")
    return end.astimezone().replace(microsecond=0)


def notice(end: datetime | None) -> str:
    if end is None:
        return "End time: none"
    local = end.astimezone()
    return (
        f"This run will stop at {local:%H:%M %Z} on {local:%b} {local.day}, including work you approved by name. "
        "After that it only checks and saves work in progress and writes the report. "
        "For an open-ended run, leave out the end time."
    )


# --- where this session is ----------------------------------------------------


def run_command(
    *argv: str, timeout: float = 20, cwd: str | None = None, stderr_on_error: bool = False
) -> tuple[int, str]:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"}
    try:
        done = subprocess.run(
            argv, capture_output=True, text=True, timeout=timeout, cwd=cwd, env=env, stdin=subprocess.DEVNULL
        )
    except (OSError, subprocess.TimeoutExpired):
        return 99, ""
    output = done.stderr if stderr_on_error and done.returncode else done.stdout
    return done.returncode, output.strip()


def canonical_remote(url: str) -> str | None:
    """`host/owner/name` for a remote URL, never carrying embedded credentials."""
    text = url.strip()
    if not text or text.startswith(("/", ".")):
        return None
    if "://" in text:
        try:
            parsed = urlsplit(text)
            host = parsed.hostname
        except ValueError:
            return None
        path = parsed.path.strip("/")
    else:
        head, sep, tail = text.partition(":")
        if not sep or "/" in head:
            return None
        host = head.rpartition("@")[2]
        path = tail.split("?", 1)[0].split("#", 1)[0].strip("/")
    if not host or not path:
        return None
    if path.endswith(".git"):
        path = path[:-4]
    path = path.strip("/")
    return f"{host}/{path}".lower() if path else None


def checkout() -> dict[str, str]:
    """The repository identity shared by a clone and all of its linked worktrees."""
    code, common = run_command("git", "rev-parse", "--path-format=absolute", "--git-common-dir")
    if code:
        raise Invalid("run this from inside a git repository")
    path = os.path.realpath(common)
    code, url = run_command("git", "config", "--get", "remote.origin.url")
    if code not in (0, 1):
        raise Unusable(Path(path), "could not read remote.origin.url from git config")
    repo = canonical_remote(url) if code == 0 and url else None
    return {"checkout": path, "repo": repo or "local:" + hashlib.sha256(path.encode()).hexdigest()[:12]}


def machine() -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "-", socket.gethostname().split(".")[0])[:64] or "unknown"


def context(engine: str) -> dict[str, str]:
    return {"machine": machine(), "repo": checkout()["repo"], "engine": engine}


def process_facts(pid: int) -> tuple[int, str, str] | None:
    """(parent, start time, command name) of a live process."""
    code, out = run_command("ps", "-o", "ppid=,lstart=,comm=", "-p", str(pid), timeout=5)
    parts = out.split(None, 6)
    if code or len(parts) != 7 or not parts[0].isdigit():
        return None
    return int(parts[0]), " ".join(parts[1:6]), os.path.basename(parts[6])


def pid_space() -> str:
    try:
        return os.readlink("/proc/self/ns/pid")
    except OSError:
        return ""


def this_session() -> dict[str, Any]:
    """The agent process this command runs under, so a later command can tell whether it is gone."""
    pid = os.getppid()
    for _ in range(12):
        facts = process_facts(pid)
        if facts is None:
            break
        if facts[2] in PROCESS_NAMES:
            return {"machine": machine(), "space": pid_space(), "pid": pid, "since": facts[1]}
        if facts[0] <= 1:
            break
        pid = facts[0]
    return {"machine": machine(), "space": pid_space(), "pid": None, "since": None}


def session_state(session: dict[str, Any]) -> str:
    """`gone` only when that is certain; anything uncertain is `unknown`."""
    if session.get("machine") != machine() or session.get("space") != pid_space() or not session.get("pid"):
        return "unknown"
    if process_facts(os.getpid()) is None:
        return "unknown"  # ps does not work here, so an absent process proves nothing
    facts = process_facts(session["pid"])
    return "live" if facts and facts[1] == session["since"] else "gone"


# --- herdr display indicators (best-effort) -----------------------------------


def herdr_binary() -> str | None:
    binary = shutil.which("herdr")
    if binary:
        return binary
    candidate = os.environ.get("HERDR_BIN_PATH", "")
    return candidate if candidate and os.access(candidate, os.X_OK) else None


def _herdr_run(binary: str, *argv: str) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            [binary, *argv],
            capture_output=True,
            text=True,
            timeout=HERDR_TIMEOUT_SECONDS,
            stdin=subprocess.DEVNULL,
            check=False,
        )
    except (OSError, subprocess.SubprocessError, ValueError):  # ValueError: undecodable output or a NUL
        return None


def strip_tab_prefix(label: str) -> str:
    """Remove any leading afk status prefix so repeated starts never double-prefix."""
    while True:
        for prefix in TAB_PREFIXES:
            if label.startswith(prefix):
                label = label[len(prefix) :]
                break
            if label == prefix.rstrip():
                return ""
        else:
            return label


def has_tab_prefix(label: str) -> bool:
    return any(label.startswith(prefix) or label == prefix.rstrip() for prefix in TAB_PREFIXES)


def format_tab_label(prefix: str, label: str) -> str:
    return f"{prefix}{label}" if label else prefix.rstrip()


def herdr_tab_get(binary: str, tab_id: str) -> str | None:
    done = _herdr_run(binary, "tab", "get", tab_id)
    if done is None or done.returncode != 0:
        return None
    try:
        label = json.loads(done.stdout)["result"]["tab"]["label"]
        if not isinstance(label, str):
            return None
        label.encode("utf-8")  # JSON can decode lone surrogates that the session journal cannot store.
    except (ValueError, KeyError, TypeError, RecursionError):
        return None
    return label


def herdr_tab_rename(binary: str, tab_id: str, label: str) -> bool:
    argv = ["tab", "rename", "--", tab_id, label] if label.startswith("-") else ["tab", "rename", tab_id, label]
    done = _herdr_run(binary, *argv)
    return done is not None and done.returncode == 0


def herdr_report_pane(binary: str, pane_id: str, *tokens: str) -> bool:
    done = _herdr_run(binary, "pane", "report-metadata", pane_id, "--source", HERDR_SOURCE, *tokens)
    return done is not None and done.returncode == 0


def herdr_tab_id() -> str:
    """The controlling tab's ID, or "" outside herdr."""
    return os.environ.get("HERDR_TAB_ID", "") if os.environ.get("HERDR_ENV") == "1" else ""


def _herdr_env() -> tuple[str | None, str, str]:
    if os.environ.get("HERDR_ENV") != "1":
        return None, "", ""
    return herdr_binary(), herdr_tab_id(), os.environ.get("HERDR_PANE_ID", "")


def capture_tab_label() -> tuple[str, str] | None:
    """Read and strip the controlling tab's label when inside herdr, else None."""
    binary, tab_id, _ = _herdr_env()
    if not binary or not tab_id:
        return None
    current = herdr_tab_get(binary, tab_id)
    return (tab_id, strip_tab_prefix(current)) if current is not None else None


def saved_tab_label(run: Run, tab_id: str) -> str | None:
    for event in reversed(run.all("session")):
        meta = event.get("herdr")
        if isinstance(meta, dict) and meta.get("tab_id") == tab_id and isinstance(meta.get("tab_label"), str):
            return meta["tab_label"]
    return None


def latest_saved_tab_label(runs: list[Run], checkout_path: str, tab_id: str) -> str | None:
    runs = [item for item in runs if item.events[0]["checkout"] == checkout_path]
    runs.sort(key=lambda item: (parse_time(item.events[0]["at"], "event time"), item.id), reverse=True)
    for run in runs:
        label = saved_tab_label(run, tab_id)
        if label is not None:
            return label
    return None


def tab_has_active_run(runs: list[Run], tab_id: str) -> bool:
    """Whether an open run was last started in this tab by a session not known to be gone."""
    for run in runs:
        session = None if run.closed else run.last("session")
        meta = session.get("herdr") if session else None
        if session and isinstance(meta, dict) and meta.get("tab_id") == tab_id:
            if session_state(session["session"]) != "gone":
                return True
    return False


def remaining_items(run: Run) -> int:
    return sum(1 for item in run.items().values() if item["state"] in ("not-started", "started"))


def herdr_set_running(original_label: str | None, remaining: int) -> dict[str, str]:
    binary, tab_id, pane_id = _herdr_env()
    if not binary:
        return {"tab": "unavailable", "pane": "unavailable"}
    if not tab_id:
        tab_status = "unavailable"
    elif original_label is None:
        tab_status = "failed"
    else:
        target = format_tab_label(TAB_RUNNING_PREFIX, strip_tab_prefix(original_label))
        tab_status = "set" if herdr_tab_rename(binary, tab_id, target) else "failed"
    if not pane_id:
        pane_status = "unavailable"
    else:
        ok = herdr_report_pane(
            binary, pane_id,
            "--token", f"{HERDR_STATE_TOKEN}=running",
            "--token", f"{HERDR_REMAINING_TOKEN}={remaining}",
        )
        pane_status = "set" if ok else "failed"
    return {"tab": tab_status, "pane": pane_status}


def herdr_update_remaining(remaining: int) -> dict[str, str]:
    binary, _, pane_id = _herdr_env()
    if not binary or not pane_id:
        return {"pane": "unavailable"}
    ok = herdr_report_pane(
        binary, pane_id,
        "--token", f"{HERDR_STATE_TOKEN}=running",
        "--token", f"{HERDR_REMAINING_TOKEN}={remaining}",
    )
    return {"pane": "set" if ok else "failed"}


def herdr_set_done(original_label: str | None, *, tab_still_active: bool) -> dict[str, str]:
    binary, tab_id, pane_id = _herdr_env()
    if not binary:
        return {"tab": "unavailable", "pane": "unavailable"}
    if tab_still_active:
        tab_status = "active-run"
    elif not tab_id:
        tab_status = "unavailable"
    else:
        # The owner or a skill may have renamed the tab mid-run, so the live label wins.
        current = herdr_tab_get(binary, tab_id)
        label = strip_tab_prefix(current) if current is not None else None
        if not label and original_label is not None:
            label = original_label
        if label is None:
            tab_status = "failed"
        else:
            target = format_tab_label(TAB_DONE_PREFIX, strip_tab_prefix(label))
            tab_status = "set" if herdr_tab_rename(binary, tab_id, target) else "failed"
    if not pane_id:
        pane_status = "unavailable"
    else:
        ok = herdr_report_pane(
            binary, pane_id,
            "--token", f"{HERDR_STATE_TOKEN}=done",
            "--clear-token", HERDR_REMAINING_TOKEN,
        )
        pane_status = "set" if ok else "failed"
    return {"tab": tab_status, "pane": pane_status}


def herdr_clear_indicator(saved_label: str | None = None) -> dict[str, str]:
    binary, tab_id, pane_id = _herdr_env()
    if not binary:
        return {"tab": "unavailable", "pane": "unavailable"}
    if not tab_id:
        tab_status = "unavailable"
    else:
        current = herdr_tab_get(binary, tab_id)
        if current is None:
            tab_status = "failed"
        elif not has_tab_prefix(current):
            tab_status = "unchanged"
        else:
            restored = strip_tab_prefix(current) or (saved_label or "")
            if not restored:
                tab_status = "unchanged"
            else:
                tab_status = "restored" if herdr_tab_rename(binary, tab_id, restored) else "failed"
    if not pane_id:
        pane_status = "unavailable"
    else:
        ok = herdr_report_pane(
            binary, pane_id,
            "--clear-token", HERDR_STATE_TOKEN,
            "--clear-token", HERDR_REMAINING_TOKEN,
        )
        pane_status = "cleared" if ok else "failed"
    return {"tab": tab_status, "pane": pane_status}


# --- lessons ------------------------------------------------------------------


def lessons_path() -> Path:
    return config_dir() / "lessons.json"


def check_body(kind: str, body: Any) -> dict[str, Any]:
    if kind == "probe":
        exact_keys(body, {"probe", "args"}, set(), "body")
        name = one_of(body["probe"], tuple(PROBES), "body.probe")
        args = exact_keys(body["args"], set(PROBES[name]), set(), "body.args")
        for key, kind_of in PROBES[name].items():
            if kind_of is int:
                whole(args[key], 1, 1_000_000, f"body.args.{key}")
            else:
                matches(args[key], VARIABLE_RE if key == "variable" else WORD_RE, f"body.args.{key}")
    elif kind == "setting":
        exact_keys(body, {"setting", "value"}, set(), "body")
        name = one_of(body["setting"], tuple(SETTINGS), "body.setting")
        whole(body["value"], SETTINGS[name][1], SETTINGS[name][2], "body.value")
    else:
        exact_keys(body, {"text"}, set(), "body")
        lesson_text(body["text"], "body.text")
    return dict(body)


def check_selectors(value: Any) -> dict[str, str]:
    exact_keys(value, set(), set(SELECTORS), "selectors")
    for key, item in value.items():
        if key == "engine":
            one_of(item, ENGINES, "selectors.engine")
        else:
            plain_text(item, f"selectors.{key}")
    return dict(value)


LESSON_KEYS = {
    "id", "revision", "type", "status", "cause", "operation", "selectors", "body", "safety",
    "events", "repeats", "held", "failed", "idle", "replaces",
}


def check_lesson(value: Any) -> dict[str, Any]:
    exact_keys(value, LESSON_KEYS, set(), "lesson")
    matches(value["id"], LESSON_RE, "lesson.id")
    one_of(value["type"], TYPES, "lesson.type")
    one_of(value["status"], STATUSES, "lesson.status")
    one_of(value["cause"], CAUSES, "lesson.cause")
    one_of(value["operation"], OPERATIONS, "lesson.operation")
    check_selectors(value["selectors"])
    check_body(value["type"], value["body"])
    for key in ("revision", "repeats", "held", "failed", "idle"):
        whole(value[key], 0, 10**9, f"lesson.{key}")
    if type(value["safety"]) is not bool:
        raise Invalid("lesson.safety must be true or false")
    for event in text_list(value["events"], "lesson.events"):
        plain_text(event, "lesson.events")
    if value["replaces"] is not None:
        matches(value["replaces"], LESSON_RE, "lesson.replaces")
    return dict(value)


def check_store(value: Any) -> dict[str, Any]:
    exact_keys(value, {"schema_version", "next_id", "lessons", "retired"}, set(), "lessons.json")
    if value["schema_version"] != SCHEMA:
        raise Invalid(f"schema_version {value['schema_version']!r} is not supported by this helper")
    whole(value["next_id"], 1, 10**9, "next_id")
    seen = set()
    for key in ("lessons", "retired"):
        for lesson in text_list(value[key], key):
            check_lesson(lesson)
            if lesson["id"] in seen or int(lesson["id"][1:]) >= value["next_id"]:
                raise Invalid(f"lesson id {lesson['id']} is out of sequence")
            seen.add(lesson["id"])
    return dict(value)


def load_store(path: Path | None = None) -> dict[str, Any]:
    """An absent store is empty. An unreadable, altered or newer one is never guessed at."""
    path = path or lessons_path()
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        if path == lessons_path() and path.with_suffix(".json.bak").exists():
            raise Unusable(path, "missing, but a backup exists") from None
        return {"schema_version": SCHEMA, "next_id": 1, "lessons": [], "retired": []}
    except (OSError, UnicodeDecodeError) as error:
        raise Unusable(path, type(error).__name__) from None
    try:
        return check_store(json.loads(raw))
    except (Invalid, ValueError, RecursionError) as error:
        raise Unusable(path, str(error) or type(error).__name__) from None


def save_store(store: dict[str, Any]) -> None:
    check_store(store)
    path = lessons_path()
    if path.exists():
        write_private(path.with_suffix(".json.bak"), load_store())
    write_private(path, store)


def applies(lesson: dict[str, Any], where: dict[str, str]) -> bool:
    return all(where.get(key) == value for key, value in lesson["selectors"].items())


def specificity(lesson: dict[str, Any]) -> tuple[int, int, int]:
    chosen = lesson["selectors"]
    place = (2 if "repo" in chosen else 0) + (1 if "machine" in chosen else 0)
    return place, int("engine" in chosen), int(lesson["id"][1:])


def tighter_or_equal(name: str, value: int, than: int) -> bool:
    return value <= than if SETTINGS[name][3] == "lower" else value >= than


def effective_settings(store: dict[str, Any], where: dict[str, str]) -> dict[str, dict[str, Any]]:
    """The tightest matching value wins; the shipped default applies only when none matches."""
    out: dict[str, dict[str, Any]] = {name: {"value": spec[0], "from": "default"} for name, spec in SETTINGS.items()}
    for lesson in store["lessons"]:
        if lesson["type"] != "setting" or lesson["status"] not in IN_FORCE or not applies(lesson, where):
            continue
        name, value = lesson["body"]["setting"], lesson["body"]["value"]
        if out[name]["from"] == "default" or tighter_or_equal(name, value, out[name]["value"]):
            out[name] = {"value": value, "from": lesson["id"]}
    return out


def loaded_lessons(store: dict[str, Any], where: dict[str, str]) -> list[dict[str, Any]]:
    """What a run is shown. Most specific first; nothing is dropped to fit a cap."""
    chosen = [item for item in store["lessons"] if item["status"] in IN_FORCE and applies(item, where)]
    chosen.sort(key=specificity, reverse=True)
    return [{"id": item["id"], "type": item["type"], "cause": item["cause"], **item["body"]} for item in chosen]


def over_budget(store: dict[str, Any], where: dict[str, str]) -> list[str]:
    loaded = loaded_lessons(store, where)
    rules = sum(item["type"] == "rule" for item in loaded)
    size = len(json.dumps(loaded, ensure_ascii=False).encode())
    found = []
    if len(loaded) > MAX_ACTIVE:
        found.append(f"{len(loaded)} active lessons (limit {MAX_ACTIVE})")
    if rules > MAX_RULES:
        found.append(f"{rules} run rules (limit {MAX_RULES})")
    if size > MAX_LOADED_BYTES:
        found.append(f"{size} bytes loaded (limit {MAX_LOADED_BYTES})")
    return found


def find_lesson(store: dict[str, Any], lesson_id: str) -> dict[str, Any]:
    for lesson in store["lessons"]:
        if lesson["id"] == lesson_id:
            found: dict[str, Any] = lesson
            return found
    raise Invalid(f"no current lesson {lesson_id}")


def needs_owner(
    store: dict[str, Any], kind: str, body: dict[str, Any], selectors: dict[str, str], old: dict[str, Any] | None
) -> str | None:
    """Why this lesson waits for the owner, or None when it can apply at once."""
    if old and (old["safety"] or old["type"] == "setting"):
        return "it would remove a limit"
    if old and not set(selectors.items()).issubset(old["selectors"].items()):
        return "narrower than the lesson it replaces"
    if kind in PROSE:
        return "free text"
    if kind == "setting":
        current = effective_settings(store, selectors)[body["setting"]]["value"]
        if not tighter_or_equal(body["setting"], body["value"], current):
            return f"looser than the current {current}"
    return None


# --- plans and journals -------------------------------------------------------


def run_dir(run_id: str) -> Path:
    return state_dir() / "runs" / matches(run_id, RUN_RE, "run id")


def check_plan(value: Any) -> dict[str, Any]:
    exact_keys(
        value,
        {"schema_version", "end_time", "contact", "items", "approvals", "exclusions"},
        {"trusted_authors"},
        "plan",
    )
    if value["schema_version"] != SCHEMA:
        raise Invalid("plan.schema_version is not supported by this helper")
    if value["end_time"] is not None:
        parse_time(value["end_time"], "plan.end_time")
    if value["contact"] is not None:
        exact_keys(value["contact"], {"notifier", "tested"}, set(), "plan.contact")
        matches(value["contact"]["notifier"], ID_RE, "plan.contact.notifier")
        if value["contact"]["tested"] is not True:
            raise Invalid("plan.contact needs a test message the owner confirmed; otherwise use null")
    if "trusted_authors" in value:
        for login in text_list(value["trusted_authors"], "plan.trusted_authors"):
            matches(login, LOGIN_RE, "plan.trusted_authors")
    ids: list[str] = []
    for item in text_list(value["items"], "plan.items"):
        exact_keys(item, {"id", "summary"}, {"ref", "scope", "decisions"}, "plan item")
        ids.append(matches(item["id"], ID_RE, "item id"))
        plain_text(item["summary"], "item summary")
        if "ref" in item:
            matches(item["ref"], REF_RE, "item ref")
        if "scope" in item:
            plain_text(item["scope"], "item scope")
        for decision in text_list(item.get("decisions", []), "item decisions"):
            plain_text(decision, "item decision", MAX_QUOTE)
    if not ids or len(set(ids)) != len(ids):
        raise Invalid("plan.items needs at least one item, each with its own id")
    for approval in text_list(value["approvals"], "plan.approvals"):
        exact_keys(approval, {"quote", "items", "actions"}, set(), "approval")
        plain_text(approval["quote"], "approval quote", MAX_QUOTE)
        if not text_list(approval["actions"], "approval actions"):
            raise Invalid("an approval names at least one action")
        for action in approval["actions"]:
            one_of(action, ACTIONS, "approval action")
        if approval["items"] != "all":
            for item_id in text_list(approval["items"], "approval items") or [None]:
                if item_id not in ids:
                    raise Invalid(f"an approval names an item that is not in the plan: {item_id!r}")
    for line in text_list(value["exclusions"], "plan.exclusions"):
        plain_text(line, "exclusion", MAX_QUOTE)
    return dict(value)


def check_closed_plan(value: Any) -> dict[str, Any]:
    exact_keys(value, {"schema_version", "closed", "items"}, set(), "closed handoff")
    if type(value["schema_version"]) is not int or value["schema_version"] != SCHEMA:
        raise Invalid("handoff.schema_version is not supported by this helper")
    if value["closed"] is not True:
        raise Invalid("closed handoff must have closed=true")
    ids: list[str] = []
    for item in text_list(value["items"], "handoff.items"):
        exact_keys(item, {"id", "summary"}, {"ref"}, "handoff item")
        ids.append(matches(item["id"], ID_RE, "item id"))
        plain_text(item["summary"], "item summary")
        if "ref" in item:
            matches(item["ref"], REF_RE, "item ref")
    if not ids or len(set(ids)) != len(ids):
        raise Invalid("handoff.items needs at least one item, each with its own id")
    return dict(value)


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


class Run:
    """One run's plan and journal. Construct and change it only while holding the state lock."""

    def __init__(self, run_id: str) -> None:
        self.id = run_id
        self.dir = run_dir(run_id)
        self.path = self.dir / "journal.jsonl"
        if not self.dir.is_dir():
            raise Invalid(f"no run {run_id}")
        self.events: list[dict[str, Any]] = []
        self.torn: bytes = b""
        self.repaired: bool = False
        self._read_journal()
        first = self.events[0] if self.events else {}
        if first.get("event") != "planned":
            raise Unusable(self.path, "the journal does not start with its plan")
        if not (
            {"plan", "end_time", "checkout", "repo"} <= first.keys()
            and isinstance(first["plan"], str)
            and isinstance(first["checkout"], str)
            and isinstance(first["repo"], str)
        ):
            raise Unusable(self.path, "the planned event is damaged")
        if first["end_time"] is not None:
            try:
                parse_time(first["end_time"], "end time")
            except Invalid as error:
                raise Unusable(self.path, str(error)) from None
        self.plan: dict[str, Any] = {}
        try:
            self.plan = json.loads((self.dir / "handoff.json").read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError) as error:
            raise Unusable(self.dir / "handoff.json", type(error).__name__) from None
        # A kill after the closed event can leave the original plan awaiting redaction.
        if not self.closed or (isinstance(self.plan, dict) and "approvals" in self.plan):
            if digest(self.plan) != first["plan"]:
                raise Unusable(self.dir / "handoff.json", "changed after the owner confirmed it")
            try:
                check_plan(self.plan)
            except Invalid as error:
                raise Unusable(self.dir / "handoff.json", str(error)) from None
            if self.closed:
                self.redact_plan()
        else:
            try:
                check_closed_plan(self.plan)
            except Invalid as error:
                raise Unusable(self.dir / "handoff.json", str(error)) from None

    def redact_plan(self) -> None:
        self.plan = {"schema_version": SCHEMA, "closed": True, "items": [
            {key: item[key] for key in ("id", "summary", "ref") if key in item} for item in self.plan["items"]
        ]}
        write_private(self.dir / "handoff.json", self.plan)

    def _read_journal(self) -> None:
        try:
            raw = self.path.read_bytes()
        except OSError as error:
            raise Unusable(self.path, type(error).__name__) from None
        whole_part, newline, tail = raw.rpartition(b"\n")
        self.torn = tail  # a write that a crash cut short; never a complete event
        for number, line in enumerate((whole_part + newline).splitlines(), 1):
            try:
                event = json.loads(line)
                if not isinstance(event, dict) or type(event["n"]) is not int or event["n"] != number:
                    raise ValueError
                if not isinstance(event.get("event"), str):
                    raise ValueError
                parse_time(event["at"], "event time")
            except (ValueError, KeyError, Invalid, RecursionError):
                raise Unusable(self.path, f"line {number} is damaged") from None
            self.events.append(event)

    def append(self, event: str, **facts: Any) -> dict[str, Any]:
        if self.torn:
            qfd = os.open(self.dir / "journal.quarantine", os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600)
            with os.fdopen(qfd, "ab") as handle:
                handle.write(self.torn + b"\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.truncate(self.path, self.path.stat().st_size - len(self.torn))
            self.torn = b""
            self.repaired = True
        entry = {"n": len(self.events) + 1, "at": stamp(now()), "event": event, **facts}
        fd = os.open(self.path, os.O_WRONLY | os.O_APPEND)
        with os.fdopen(fd, "ab") as handle:
            handle.write((json.dumps(entry, ensure_ascii=False) + "\n").encode())
            handle.flush()
            os.fsync(handle.fileno())
        self.events.append(entry)
        return entry

    def all(self, name: str) -> list[dict[str, Any]]:
        return [event for event in self.events if event["event"] == name]

    def last(self, name: str) -> dict[str, Any] | None:
        found = self.all(name)
        return found[-1] if found else None

    @property
    def closed(self) -> bool:
        return self.last("closed") is not None

    @property
    def started(self) -> bool:
        return self.last("session") is not None

    @property
    def end(self) -> datetime | None:
        changed = self.last("end-time")
        value = changed["end_time"] if changed else self.events[0]["end_time"]
        return parse_time(value, "end time") if value else None

    @property
    def expired(self) -> bool:
        end = self.end
        return end is not None and now() >= end

    @property
    def phase(self) -> str:
        if self.closed:
            return "closed"
        if not self.started:
            return "planned"
        return "wrap-up" if self.expired else "work"

    def items(self) -> dict[str, dict[str, Any]]:
        out = {
            item["id"]: {"id": item["id"], "summary": item["summary"], "ref": item.get("ref"), "state": "not-started"}
            for item in self.plan["items"]
        }
        # The outcome itself parks the item, even if the session dies immediately after writing it.
        actions = {event["n"]: event["item"] for event in self.all("action")}
        for event in self.events:
            if event["event"] == "action-done" and event["outcome"] == "unclear":
                out[actions[event["action"]]].update(state="parked", needs="check whether the last outside action happened")
            if event["event"] != "item":
                continue
            item = out[event["item"]]
            item.update(state=event["state"], **{k: event[k] for k in ("ref", "needs") if event.get(k)})
            if event["state"] != "parked":
                item.pop("needs", None)
        return out

    def open_actions(self) -> list[dict[str, Any]]:
        done = {event["action"] for event in self.all("action-done")}
        return [event for event in self.all("action") if event["n"] not in done]

    def blockers(self, unhandled: bool = False) -> list[dict[str, Any]]:
        handled = {event["blocker"] for event in self.all("handled")}
        return [event for event in self.all("blocker") if not unhandled or event["n"] not in handled]

    def minutes(self) -> dict[str, float]:
        """Elapsed time since the first start, and the part a session was recording."""
        starts = [event["n"] for event in self.all("session")]
        if not starts:
            return {"elapsed": 0.0, "active": 0.0}
        closed = self.last("closed")
        upto = closed["n"] if closed else len(self.events)
        times = {event["n"]: parse_time(event["at"], "event time") for event in self.events}
        active = 0.0
        for index, first in enumerate(starts):
            stop = starts[index + 1] - 1 if index + 1 < len(starts) else upto
            active += (times[stop] - times[first]).total_seconds() / 60
        return {
            "elapsed": round((times[upto] - times[starts[0]]).total_seconds() / 60, 1),
            "active": round(active, 1),
        }


def every_run() -> tuple[list[Run], list[str]]:
    runs: list[Run] = []
    broken: list[str] = []
    root = state_dir() / "runs"
    for path in sorted(root.iterdir()) if root.is_dir() else []:
        if not RUN_RE.fullmatch(path.name):
            continue
        try:
            runs.append(Run(path.name))
        except (Unusable, Invalid):
            broken.append(path.name)
    return runs, broken


def require_run_checkout(run: Run, here: dict[str, str], *, check_repo: bool) -> None:
    planned = run.events[0]
    if here["checkout"] != planned["checkout"]:
        raise Refused("other-checkout", "this run belongs to a different checkout")
    if check_repo and here["repo"] != planned["repo"]:
        raise Refused("other-checkout", "origin has changed since planning; restore it before checking references")


def owned_run(run_id: str, *, check_repo: bool = False) -> Run:
    """An open, started run, addressed from the repository its plan was made in."""
    run = Run(run_id)
    if run.closed:
        raise Refused("closed", "the run is closed and every approval in it has ended")
    if not run.started:
        raise Refused("not-started", "only the owner's typed run command starts a plan")
    require_run_checkout(run, checkout(), check_repo=check_repo)
    return run


def pace(runs: list[Run], repo: str) -> dict[str, Any]:
    """Median minutes per finished item in this repository. Unknown until something has finished."""
    taken = []
    for run in runs:
        if run.events[0]["repo"] != repo:
            continue
        began: dict[str, datetime] = {}
        for event in run.all("item"):
            at = parse_time(event["at"], "event time")
            if event["state"] == "started":
                began[event["item"]] = at
            elif event["state"] == "finished" and event["item"] in began:
                taken.append((at - began[event["item"]]).total_seconds() / 60)
    return {"finished_items": len(taken), "median_minutes": round(statistics.median(taken), 1) if taken else None}


# --- probes -------------------------------------------------------------------


def probe_sleep() -> tuple[str, str]:
    if sys.platform == "darwin":
        code, out = run_command("pmset", "-g")
        found = re.search(r"^\s*sleep\s+(\d+)", out, re.M)
        if code or not found:
            return "ask", "could not read the sleep setting"
        return ("pass", "never sleeps on this power source") if found[1] == "0" else ("warn", f"sleeps after {found[1]} idle minutes")
    if "microsoft" in os.uname().release.lower():
        shell = shutil.which("powershell.exe") or "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"
        code, out = run_command(shell, "-NoProfile", "-Command", "powercfg /query SCHEME_CURRENT SUB_SLEEP STANDBYIDLE")
        indexes = re.findall(r"0x([0-9a-fA-F]{8})\s*$", out, re.M)
        if code or len(indexes) < 2:
            return "ask", "could not read the Windows sleep setting"
        plugged = int(indexes[-2], 16)  # the last two values are plugged in, then on battery
        return ("pass", "Windows never sleeps while plugged in") if plugged == 0 else ("warn", f"Windows sleeps after {plugged // 60} idle minutes while plugged in")
    code, out = run_command("gsettings", "get", "org.gnome.settings-daemon.plugins.power", "sleep-inactive-ac-type")
    if code or not out:
        return "ask", "could not read a sleep setting"
    return ("pass", "never sleeps while plugged in") if "nothing" in out else ("warn", "sleeps when idle while plugged in")


def probe_worktree() -> tuple[str, str]:
    code, out = run_command("git", "status", "--porcelain", "--untracked-files=no")
    if code:
        return "fail", "git status failed"
    return ("warn", "tracked files have uncommitted changes") if out else ("pass", "no uncommitted changes to tracked files")


def probe_github() -> tuple[str, str]:
    if not shutil.which("gh"):
        return "warn", "the GitHub CLI is not installed; GitHub work cannot run"
    code, _ = run_command("gh", "auth", "status")
    return ("pass", "signed in") if code == 0 else ("warn", "the GitHub CLI is not signed in; GitHub work cannot run")


def probe_load(limit: int) -> tuple[str, str]:
    percent = round(os.getloadavg()[0] / (os.cpu_count() or 1) * 100)
    return ("pass" if percent <= limit else "warn"), f"load is {percent}% of the processors (limit {limit}%)"


def probe_disk(gb: int) -> tuple[str, str]:
    free = shutil.disk_usage(os.getcwd()).free // 2**30
    return ("pass" if free >= gb else "warn"), f"{free} GB free (needs {gb})"


def probe_command(command: str) -> tuple[str, str]:
    return ("pass", f"{command} is installed") if shutil.which(command) else ("fail", f"{command} is not installed")


def probe_variable(variable: str, wanted: bool) -> tuple[str, str]:
    present = bool(os.environ.get(variable))
    return ("pass" if present == wanted else "fail"), f"{variable} is {'set' if present else 'not set'}"


def probe_quota(remaining: int) -> tuple[str, str]:
    # The rate_limit endpoint can disagree with real calls, so read a real call's header.
    code, out = run_command("gh", "api", "-i", "user")
    found = re.search(r"(?im)^x-ratelimit-remaining:\s*(\d+)", out)
    if code or not found:
        return "fail", "could not read the GitHub quota"
    return ("pass" if int(found[1]) >= remaining else "warn"), f"{found[1]} GitHub calls left (needs {remaining})"


def probe_docker() -> tuple[str, str]:
    code, _ = run_command("docker", "info", "--format", "ok")
    return ("pass", "Docker responds") if code == 0 else ("fail", "Docker does not respond")


def probe_signing() -> tuple[str, str]:
    """Signs a commit in a throwaway repository with this repository's signing settings."""
    keys = ("commit.gpgsign", "gpg.format", "user.signingkey", *SIGNING_PROGRAM_KEYS, "user.name", "user.email")
    found: dict[str, str] = {}
    repo_local: list[str] = []
    for key in keys:
        scoped = ("--show-scope",) if key in SIGNING_PROGRAM_KEYS else ()
        code, value = run_command("git", "config", *scoped, "--get", key)
        if code not in (0, 1):
            return "fail", f"could not read git config {key}"
        if scoped:
            scope, _, value = value.partition("\t")
            if scope in ("local", "worktree"):
                repo_local.append(key)
        found[key] = value if code == 0 else ""
    if found["commit.gpgsign"].lower() not in ("true", "yes", "on", "1"):
        return "pass", "commits are not signed here"
    if repo_local:
        # Real commits would run this program, so report it rather than run it or probe another one.
        return "fail", f"this repository's own git config sets {', '.join(repo_local)}; remove it or set it globally"
    with tempfile.TemporaryDirectory() as scratch:
        run_command("git", "init", "-q", scratch)
        name = found.pop("user.name") or "afk"
        email = found.pop("user.email") or "afk@invalid"
        settings = [part for key, value in found.items() if value for part in ("-c", f"{key}={value}")]
        code, _ = run_command(
            "git", *settings, "-c", f"user.name={name}", "-c", f"user.email={email}", "-c", "core.hooksPath=/dev/null",
            "commit", "-S", "-q", "--allow-empty", "-m", "probe", cwd=scratch,
        )
    return ("pass", "signs without a prompt") if code == 0 else ("fail", "signing failed or waited for a prompt")


LEARNED_PROBES: dict[str, Callable[[dict[str, Any]], tuple[str, str]]] = {
    "command-present": lambda args: probe_command(args["command"]),
    "variable-set": lambda args: probe_variable(args["variable"], True),
    "variable-unset": lambda args: probe_variable(args["variable"], False),
    "disk-free": lambda args: probe_disk(args["gb"]),
    "github-quota": lambda args: probe_quota(args["remaining"]),
    "docker-responds": lambda args: probe_docker(),
    "signing-works": lambda args: probe_signing(),
}


# --- commands: before leaving -------------------------------------------------


def sibling_runs(runs: list[Run], but: str = "") -> list[dict[str, Any]]:
    out = []
    for run in runs:
        session = run.last("session")
        if run.closed or session is None or run.id == but:
            continue
        out.append({
            "run": run.id,
            "repo": run.events[0]["repo"],
            "checkout": run.events[0]["checkout"],
            "session": session_state(session["session"]),
        })
    return out


def probe_ship_integration() -> tuple[str, str]:
    try:
        info = check_ship_integration()
    except Refused as error:
        return "warn", str(error)
    return "pass", f"can ship to {info['integration_branch']}"


def cmd_preflight(args: argparse.Namespace) -> dict[str, Any]:
    where = context(args.engine)
    here = checkout()
    with locked(state_dir()), locked(config_dir()):
        store = load_store()
        settings = effective_settings(store, where)
        runs, broken = every_run()
        siblings = sibling_runs(runs)
        loaded = loaded_lessons(store, where)
        budget = over_budget(store, where)
        waiting = [item for item in store["lessons"] if item["status"] == "pending" and applies(item, where)]
        actions = [item for item in store["lessons"] if item["status"] == "owner-action" and applies(item, where)]
        retire = [
            item["id"] for item in store["lessons"]
            if item["status"] == "active" and item["idle"] >= RETIRE_AFTER and not item["safety"]
        ]
    checks = {
        "worktree": probe_worktree,
        "github": probe_github,
        "signing": probe_signing,
        "sleep": probe_sleep,
        "ship_integration": probe_ship_integration,
        "load": lambda: probe_load(settings["max_load_percent"]["value"]),
        "disk": lambda: probe_disk(settings["min_free_disk_gb"]["value"]),
    }
    learned = [lesson for lesson in loaded if lesson["type"] == "probe"]
    with ThreadPoolExecutor(8) as pool:
        shipped = {name: pool.submit(check) for name, check in checks.items()}
        added = [(lesson, pool.submit(LEARNED_PROBES[lesson["probe"]], lesson["args"])) for lesson in learned]
    results = [{"check": name, "result": got.result()[0], "detail": got.result()[1]} for name, got in shipped.items()]
    results += [
        {"check": lesson["probe"], "result": got.result()[0], "detail": got.result()[1], "lesson": lesson["id"]}
        for lesson, got in added
    ]
    active = [item for item in siblings if item["session"] != "gone"]
    return {
        "context": where,
        "checks": results,
        "settings": settings,
        "lessons": loaded,
        "over_budget": budget,
        "waiting_for_owner": waiting,
        "owner_actions": actions,
        "offer_to_retire": retire,
        "active_runs": active,
        "active_run_limit": settings["max_active_runs"]["value"],
        "open_run_here": next((item["run"] for item in siblings if item["checkout"] == here["checkout"]), None),
        "learn_first": [run.id for run in runs if run.closed and not run.last("learned")],
        "damaged_runs": broken,
        "pace": pace(runs, where["repo"]),
    }


def cmd_end_time(args: argparse.Namespace) -> dict[str, Any]:
    end = resolve_end(args.when) if args.when else None
    return {"end_time": end.isoformat() if end else None, "notice": notice(end)}


def ssh_target(url: str) -> str | None:
    """`[user@]host` as an SSH remote spells it, where the host may be an alias from the owner's SSH config."""
    if "://" in url:
        scheme, _, rest = url.partition("://")
        if scheme.lower() not in ("ssh", "git+ssh", "ssh+git"):
            return None
        return re.sub(r":[0-9]*$", "", rest.split("/", 1)[0]) or None
    return url.partition(":")[0] or None


def ssh_settings(target: str) -> tuple[int, str]:
    """What SSH would use to reach this host, asked through the same SSH command git runs."""
    command = os.environ.get("GIT_SSH_COMMAND")
    if command is None:
        code, setting = run_command("git", "config", "--show-scope", "--get", "core.sshCommand")
        scope, _, command = setting.partition("\t")
        if code != 1 and (code or scope not in ("system", "global", "command") or not command):
            raise Refused("trust-check-failed", "cannot safely resolve the SSH alias with this core.sshCommand")
    if command:  # git hands this to a shell too
        return run_command("sh", "-c", f'{command} "$@"', command, "-G", "--", target)
    return run_command(os.environ.get("GIT_SSH") or "ssh", "-G", "--", target)


def github_repo_slug(repo: str) -> str | None:
    """`owner/name` on github.com, or None on another forge. Refuses when it cannot tell which."""
    unknown = Refused("trust-check-failed", "cannot identify the repository behind origin, so its issues and PRs cannot be checked")
    host, _, slug = repo.partition("/")
    if host not in GITHUB_HOSTS:
        if run_command("git", "remote") == (0, ""):
            return None  # no remotes, so no GitHub repository stands behind this checkout
        # The recorded name keeps URL shorthands and SSH aliases; this resolves both.
        code, url = run_command("git", "remote", "get-url", "origin")
        effective = canonical_remote(url) if code == 0 else None
        if not effective:
            raise unknown
        host, _, slug = effective.partition("/")
        target = ssh_target(url)
        if host not in GITHUB_HOSTS and target:
            code, out = ssh_settings(target)
            name = re.search(r"^hostname (\S+)$", out, re.MULTILINE)
            if code or not name:
                raise unknown
            host = name.group(1).lower()
        if host not in GITHUB_HOSTS:
            return None
    if not GITHUB_SLUG_RE.fullmatch(slug):
        raise unknown
    return slug


def gh_failure(code: int, error: str) -> str:
    """A short fixed cause for a failed `gh` call, never its own text."""
    if code == 99:
        return "gh is missing or did not answer in time"
    if "rate limit" in error.lower():
        return "GitHub rate limit"
    if code == 4 or "get started with GitHub CLI" in error or "set the GH_TOKEN environment variable" in error:
        return "gh is not signed in"
    status = re.search(r"\bHTTP ([0-9]{3})\b", error)
    return f"HTTP {status.group(1)}" if status else "gh failed"


def gh_api_json(endpoint: str, failure: str, *, paginate: bool = False) -> Any:
    argv = ["gh", "api", "--hostname", "github.com"]
    if paginate:
        argv.extend(["--paginate", "--slurp"])
    argv.append(endpoint)
    code, out = run_command(*argv, timeout=30, stderr_on_error=True)
    if code != 0:
        raise Refused("trust-check-failed", f"{failure}: {gh_failure(code, out)}")
    try:
        return json.loads(out)
    except (ValueError, RecursionError):
        raise Refused("trust-check-failed", f"{failure}: unexpected reply") from None


def named_gh_repo() -> str:
    """GH_REPO with the host `gh` gives it, or an empty string."""
    named = os.environ.get("GH_REPO", "")
    return f"{os.environ.get('GH_HOST') or 'github.com'}/{named}" if named.count("/") == 1 else named


def require_gh_reads(names: set[str]) -> None:
    """Refuse when a plain `gh` command here would read another repository than the one being checked."""
    code, url = run_command("gh", "repo", "view", "--json", "url", "--jq", ".url", timeout=30, stderr_on_error=True)
    # `gh repo view` ignores GH_REPO, while `gh issue` and `gh pr` obey it.
    reads = [name for name in (named_gh_repo(), url if code == 0 else None) if name]
    if not reads and "known GitHub host" in url:
        raise Refused("other-repository", "gh does not recognize origin; the owner can set GH_REPO to its owner/name")
    if not reads and "GH_HOST environment variable" in url:
        raise Refused("other-repository", "GH_HOST points gh at another host than origin; the owner can unset GH_HOST")
    if not reads:
        raise Refused("trust-check-failed", f"cannot tell which repository gh reads here: {gh_failure(code, url)}")
    for name in reads:
        if re.sub(r"^(https://)?(www\.)?github\.com/", "", name.lower()).removesuffix(".git") not in names:
            raise Refused(
                "other-repository",
                "gh reads a different repository here than origin; the owner can fix it with `gh repo set-default` or by unsetting GH_REPO and GH_HOST",
            )


def require_no_github_reads() -> None:
    """Origin is not on GitHub. Refuse when a plain `gh` command here would read github.com all the same."""
    if shutil.which("gh") is None:
        return
    code, url = run_command("gh", "repo", "view", "--json", "url", "--jq", ".url", timeout=30, stderr_on_error=True)
    if any(re.search(r"(^|[/@.])github\.com[/:]", name.lower()) for name in (named_gh_repo(), url if code == 0 else "")):
        raise Refused(
            "other-repository",
            "gh reads a github.com repository here but origin is not on GitHub; the owner can point origin at it or unset GH_REPO",
        )
    nothing_to_read = (
        "no git remotes found",
        "known GitHub host",
        "GH_HOST environment variable",
        "get started with GitHub CLI",
        "set the GH_TOKEN environment variable",
    )
    if not url or (code and not any(text in url for text in nothing_to_read)):
        raise Refused("trust-check-failed", f"cannot tell which repository gh reads here: {gh_failure(code, url)}")


def _flatten_pages(data: Any) -> list[dict[str, Any]] | None:
    """The entries of a `--paginate --slurp` response, which is always a list of pages."""
    if not isinstance(data, list) or not all(isinstance(page, list) for page in data):
        return None
    items = [entry for page in data for entry in page]
    return items if all(isinstance(entry, dict) for entry in items) else None


def _github_login(entry: dict[str, Any]) -> str | None:
    user = entry.get("user")
    if not isinstance(user, dict):
        return None
    login = user.get("login")
    return login.lower() if isinstance(login, str) and login.strip() else None


def github_trust(repo: str, trusted_authors: list[str] | None = None) -> tuple[str, set[str]] | None:
    """The public github.com repository to check and the logins it may hear from, or None when no check applies."""
    slug = github_repo_slug(repo)
    if not slug:
        require_no_github_reads()
        return None
    failure = f"cannot verify repository visibility for {slug}"
    repo_info = gh_api_json(f"repos/{slug}", failure)
    if not isinstance(repo_info, dict) or type(repo_info.get("private")) is not bool:
        raise Refused("trust-check-failed", failure)
    # A renamed repository still answers to its old name.
    require_gh_reads({slug, str(repo_info.get("full_name")).lower()})
    if repo_info["private"]:
        return None
    failure = "cannot identify authenticated GitHub actor"
    actor_info = gh_api_json("user", failure)
    actor = actor_info.get("login") if isinstance(actor_info, dict) else None
    if not isinstance(actor, str) or not actor.strip():
        raise Refused("trust-check-failed", failure)
    return slug, {actor.lower(), *(login.lower() for login in (trusted_authors or []))}


def check_ref_trust(slug: str, ref: str, trusted: set[str]) -> None:
    kind, number = ref.split(":", 1)
    failure = f"cannot verify author of {ref}"
    issue = gh_api_json(f"repos/{slug}/issues/{number}", failure)
    if not isinstance(issue, dict):
        raise Refused("trust-check-failed", failure)
    authors = [_github_login(issue)]
    endpoints = [f"repos/{slug}/issues/{number}/comments"]
    # GitHub's issues endpoint also serves pull requests.
    if kind == "pr" or "pull_request" in issue:
        endpoints.extend([f"repos/{slug}/pulls/{number}/comments", f"repos/{slug}/pulls/{number}/reviews"])
    for endpoint in endpoints:
        failure = f"cannot verify comments on {ref}"
        entries = _flatten_pages(gh_api_json(f"{endpoint}?per_page=100", failure, paginate=True))
        if entries is None:
            raise Refused("trust-check-failed", failure)
        authors.extend(_github_login(entry) for entry in entries)
    untrusted = {login or "<unknown>" for login in authors if login not in trusted}
    if untrusted:
        raise Refused(
            "untrusted-author",
            f"{ref} on public repo {slug} has content from untrusted account(s): {', '.join(sorted(untrusted))}",
        )


def check_github_trust(repo: str, refs: list[str], trusted_authors: list[str] | None = None) -> None:
    """On public GitHub repos, refuse any issue/PR authored or commented on by an untrusted account."""
    public = github_trust(repo, trusted_authors) if refs else None
    if public:
        for ref in dict.fromkeys(refs):
            check_ref_trust(public[0], ref, public[1])


def cmd_trust(args: argparse.Namespace) -> dict[str, Any]:
    """Which references are safe to read, decided without showing any of their text."""
    for ref in args.refs:
        matches(ref, REF_RE, "ref")
    trusted_authors = list(args.trusted)
    for login in trusted_authors:
        matches(login, LOGIN_RE, "--trusted")
    here = checkout()
    if args.run:
        with locked(state_dir()):
            run = Run(args.run)
            require_run_checkout(run, here, check_repo=True)
            trusted_authors.extend(run.plan.get("trusted_authors") or [])
    public = github_trust(here["repo"], trusted_authors)
    readable: list[str] = []
    refused: dict[str, str] = {}
    for ref in dict.fromkeys(args.refs):
        try:
            if public:
                check_ref_trust(public[0], ref, public[1])
            readable.append(ref)
        except Refused as error:
            refused[ref] = str(error)
    if args.run:
        require_run_checkout(run, checkout(), check_repo=True)
    return {"readable": readable, "refused": refused}


def item_refs(run: Run, item_id: str, extra_ref: str | None = None) -> list[str]:
    refs: list[str] = []
    planned = next((item for item in run.plan["items"] if item["id"] == item_id), None)
    if planned and planned.get("ref"):
        refs.append(planned["ref"])
    # A draft PR may first be known when its opening action completes.
    actions = {event["n"] for event in run.all("action") if event["item"] == item_id}
    for event in run.events:
        belongs = (
            event["event"] in ("item", "action") and event["item"] == item_id
        ) or (event["event"] == "action-done" and event["action"] in actions)
        if belongs and event.get("ref"):
            refs.append(event["ref"])
    if extra_ref:
        refs.append(extra_ref)
    return list(dict.fromkeys(refs))


def require_checked_refs(run: Run, args: argparse.Namespace, checked: list[str]) -> None:
    if item_refs(run, args.item, args.ref) != checked:
        raise Refused("trust-check-failed", "item references changed during the trust check")


def cmd_plan(args: argparse.Namespace) -> dict[str, Any]:
    plan = check_plan(read_input(args.file))
    end = parse_time(plan["end_time"], "plan.end_time") if plan["end_time"] else None
    if end and end <= now():
        raise Refused("end-time-passed", "the plan's end time has already passed")
    if any("ship-integration" in approval["actions"] for approval in plan["approvals"]):
        check_ship_integration()
    here = checkout()
    plan_refs = [item["ref"] for item in plan["items"] if item.get("ref")]
    if plan_refs:
        check_github_trust(here["repo"], plan_refs, plan.get("trusted_authors"))
    run_id = f"{datetime.now():%Y%m%d-%H%M}-{secrets.token_hex(3)}"
    saved_label: str | None = None
    active = False
    with locked(state_dir()):
        tab_id = herdr_tab_id()
        if tab_id:
            runs = every_run()[0]
            saved_label = latest_saved_tab_label(runs, here["checkout"], tab_id)
            active = tab_has_active_run(runs, tab_id)
        target = private_dir(state_dir() / "runs") / run_id
        target.mkdir(mode=0o700)
        write_private(target / "handoff.json", plan)
        first = {"n": 1, "at": stamp(now()), "event": "planned", "plan": digest(plan), "end_time": plan["end_time"], **here}
        fd = os.open(target / "journal.jsonl", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(first) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        sync_dir(target)
    indicator = dict(ACTIVE_RUN_INDICATOR) if active else herdr_clear_indicator(saved_label)
    return {"run": run_id, "notice": notice(end), "handoff": str(target / "handoff.json"), "herdr": indicator}


# --- commands: the run --------------------------------------------------------


def cmd_start(args: argparse.Namespace) -> dict[str, Any]:
    where, here = context(args.engine), checkout()
    captured = capture_tab_label()
    with locked(state_dir()), locked(config_dir()):
        store = load_store()
        excess = over_budget(store, where)
        if excess:
            raise Refused("lessons-over-budget", "; ".join(excess) + ". Merge or retire some first")
        run = Run(args.run)
        if run.closed:
            raise Refused("closed", "a closed run is never reopened; make a new plan")
        if run.events[0]["checkout"] != here["checkout"]:
            raise Refused("other-checkout", "this plan was made in a different checkout")
        previous = run.last("session")
        mine = this_session()
        if previous and (previous["session"] != mine or mine["pid"] is None):
            state = session_state(previous["session"])
            if state == "live":
                raise Refused("live-session", "another session is still working on this run")
            if state == "unknown" and not args.owner_says_gone:
                raise Refused("session-unknown", "cannot tell whether the earlier session ended; ask the owner")
        siblings = sibling_runs(every_run()[0], but=run.id)
        clash = [item["run"] for item in siblings if item["checkout"] == here["checkout"]]
        if clash:
            raise Refused("open-run", f"run {clash[0]} is still open in this checkout")
        limit = effective_settings(store, where)["max_active_runs"]["value"]
        busy = [item["run"] for item in siblings if item["session"] != "gone"]
        if len(busy) >= limit:
            raise Refused("too-many-runs", f"{len(busy)} other runs count as active on this machine (limit {limit})")
        loaded = loaded_lessons(store, where)
        resumed = run.started
        tab_id = herdr_tab_id()
        original_label = captured[1] if captured is not None and captured[0] == tab_id else None
        if not original_label and tab_id:
            saved = saved_tab_label(run, tab_id)
            original_label = saved if saved is not None else original_label
        extra: dict[str, Any] = {}
        if tab_id:
            extra["herdr"] = {"tab_id": tab_id, "tab_label": original_label}
        run.append("session", session=mine, engine=args.engine, lessons=[item["id"] for item in loaded], **extra)
        remaining = remaining_items(run)
        result = {**overview(run), "resumed": resumed, "lessons": loaded, "settings": effective_settings(store, where)}
    result["herdr"] = herdr_set_running(original_label, remaining)
    return result


def overview(run: Run) -> dict[str, Any]:
    end = run.end
    items = run.items()
    closed = run.closed
    if not closed:
        for planned in run.plan["items"]:
            items[planned["id"]].update({key: planned[key] for key in ("scope", "decisions") if key in planned})
    return {
        "run": run.id,
        "phase": run.phase,
        "notice": notice(end),
        "minutes_left": max(0, round((end - now()).total_seconds() / 60)) if end else None,
        "minutes_since_planned": round((now() - parse_time(run.events[0]["at"], "event time")).total_seconds() / 60),
        "items": list(items.values()),
        "contact": None if closed else run.plan["contact"],
        "approvals": [] if closed else run.plan["approvals"],
        "exclusions": [] if closed else run.plan["exclusions"],
        "unfinished_actions": run.open_actions(),
        "journal_repaired": run.repaired,
    }


def cmd_status(args: argparse.Namespace) -> dict[str, Any]:
    with locked(state_dir()):
        run = Run(args.run)
        return {**overview(run), "pace": pace(every_run()[0], run.events[0]["repo"])}


def cmd_item(args: argparse.Namespace) -> dict[str, Any]:
    if args.ref:
        matches(args.ref, REF_RE, "--ref")
    if args.needs:
        plain_text(args.needs, "--needs")
    if args.state == "started":
        with locked(state_dir()):
            run = owned_run(args.run, check_repo=True)
            items = run.items()
            if args.item not in items:
                raise Refused("not-in-plan", f"{args.item} is not in this plan; changed scope needs a new plan")
            if items[args.item]["state"] == "finished":
                raise Refused("item-finished", f"{args.item} is already finished")
            if run.expired:
                raise Refused("end-time-passed", "the end time has passed; nothing new starts")
            repo = run.events[0]["repo"]
            refs = item_refs(run, args.item, args.ref)
            trusted_authors = run.plan.get("trusted_authors")
        if refs:
            check_github_trust(repo, refs, trusted_authors)
    with locked(state_dir()):
        run = owned_run(args.run, check_repo=args.state == "started")
        items = run.items()
        if args.item not in items:
            raise Refused("not-in-plan", f"{args.item} is not in this plan; changed scope needs a new plan")
        before = items[args.item]["state"]
        if before == "finished":
            raise Refused("item-finished", f"{args.item} is already finished")
        if args.state == "started":
            if run.expired:
                raise Refused("end-time-passed", "the end time has passed; nothing new starts")
            require_checked_refs(run, args, refs)
        elif args.state == "finished" and before != "started":
            raise Refused("item-not-started", f"{args.item} is {before}")
        if args.state == "parked" and not args.needs:
            raise Invalid("a parked item needs --needs: the one answer or event that would free it")
        if args.state != "started" and any(action["item"] == args.item for action in run.open_actions()):
            raise Refused("unfinished-action", f"record how {args.item}'s last outside action ended first")
        facts = {key: value for key, value in (("ref", args.ref), ("needs", args.needs)) if value}
        run.append("item", item=args.item, state=args.state, **facts)
        remaining = remaining_items(run)
        phase = run.phase
    return {"item": args.item, "state": args.state, "phase": phase, "herdr": herdr_update_remaining(remaining)}


def default_branch() -> str | None:
    """A local origin/HEAD can outlive a change of default branch."""
    code, refs = run_command("git", "ls-remote", "--symref", "origin", "HEAD")
    match = re.search(r"^ref: refs/heads/(\S+)\s+HEAD$", refs, re.MULTILINE)
    return match.group(1) if code == 0 and match else None


def origin_has_branch(branch: str) -> bool | None:
    """Whether `refs/heads/<branch>` exists on origin, or None when origin cannot be queried."""
    code, refs = run_command("git", "ls-remote", "--heads", "origin", f"refs/heads/{branch}")
    if code != 0:
        return None
    return bool(re.search(rf"^[0-9a-f]{{40,}}\s+refs/heads/{re.escape(branch)}$", refs, re.MULTILINE))


def ship_staging_skill() -> Path | None:
    """The installed `ship-staging` instructions, this skill root's own copy first."""
    roots = [Path(__file__).resolve().parents[2]]
    code, toplevel = run_command("git", "rev-parse", "--show-toplevel")
    if code == 0 and toplevel:
        roots.extend(Path(toplevel) / root / "skills" for root in (".claude", ".codex", ".agents"))
    roots.extend(Path.home() / root / "skills" for root in (".claude", ".codex", ".agents", ".gemini/antigravity-cli"))
    return next((path for root in roots if (path := root / "ship-staging" / "SKILL.md").is_file()), None)


def check_ship_integration() -> dict[str, str]:
    """Verify every precondition for `ship-integration`; return where and how to ship, or refuse."""
    default = default_branch()
    if not default:
        raise Refused("ship-check-failed", "cannot read origin's default branch; retry, then leave the PR unmerged")
    # Use the same fetched, validated effective settings as hreview. Only
    # the effective ship section has an enabled flag.
    reader = Path(__file__).resolve().parents[2] / "hreview" / "scripts" / "herd-config.py"
    if not reader.is_file():
        raise Refused("ship-not-configured", "hreview is not installed beside afk; leave the PR unmerged")
    code, raw = run_command(
        sys.executable, "-IB", str(reader), "repo", "--default-branch", default, timeout=60, stderr_on_error=True
    )
    detail = f"`{reader} repo --default-branch {default}` shows why"
    if code == 1:  # the reader's exit for settings it read and rejected
        # The reader rejects both explicit and defaulted collisions before emitting JSON.
        collision = "promotion.production_branch: must differ from integration_branch"
        if any(line.endswith(": " + collision) for line in raw.splitlines()):
            raise Refused("ship-production-forbidden", "integration_branch is the production branch; leave the PR unmerged")
        raise Refused("ship-not-configured", f"origin's herd configuration is invalid; {detail}")
    try:
        config = json.loads(raw)["config"] if code == 0 else None
    except (ValueError, KeyError, TypeError, RecursionError):
        config = None
    if not isinstance(config, dict):
        raise Refused("ship-check-failed", f"cannot read herd configuration from origin; retry; {detail}")
    integration = config.get("integration_branch")
    promotion = config.get("promotion")
    production = promotion.get("production_branch") if isinstance(promotion, dict) else None
    if not isinstance(production, str) or not production:
        production = None
    if integration in {"main", "master"} or (production is not None and integration == production):
        raise Refused(
            "ship-production-forbidden",
            f"integration_branch {integration!r} is a production branch; leave the PR unmerged",
        )
    if integration == default:
        if integration != "staging":
            raise Refused(
                "ship-production-forbidden",
                f"integration_branch {integration!r} is not distinct from the default branch; leave the PR unmerged",
            )
        if production is None:
            has_main = origin_has_branch("main")
            if has_main is None:
                raise Refused(
                    "ship-check-failed",
                    "cannot check whether origin/main exists; retry, then leave the PR unmerged",
                )
            if not has_main:
                raise Refused(
                    "ship-production-forbidden",
                    "integration_branch 'staging' is the default branch with no distinct production branch or origin/main; leave the PR unmerged",
                )
    if integration != "staging":
        raise Refused(
            "ship-branch-unsupported", f"ship-staging merges only into 'staging', not {integration!r}; leave the PR unmerged"
        )
    ship = config.get("ship")
    if not isinstance(ship, dict) or ship.get("enabled") is not True:
        raise Refused("ship-disabled", "shipping is disabled; leave the PR unmerged")
    skill = ship_staging_skill()
    if not skill:
        raise Refused("ship-skill-missing", "ship-staging skill is not installed; leave the PR unmerged")
    return {"integration_branch": integration, "ship_staging": str(skill)}


def reviewed_pr(run: Run, item: str) -> dict[str, str]:
    """The PR and head of the item's last review, unless a push or PR update came after it."""
    latest = next((
        event for event in reversed(run.all("action"))
        if event["item"] == item and event["action"] in ("review-pr", "push-branch", "open-draft-pr", "update-pr")
    ), None)
    done = next((event for event in run.all("action-done") if latest and event["action"] == latest["n"]), None)
    if not latest or latest["action"] != "review-pr" or not done or done["outcome"] != "done":
        raise Refused("review-required", "complete review-pr for this item before shipping")
    return {"ref": done["ref"], "head": done["head"]}


def allowed_run(args: argparse.Namespace) -> Run:
    """The run, once its records allow this action. Call it while holding the state lock."""
    run = owned_run(args.run, check_repo=args.action != "notify-owner" or bool(args.ref))
    if run.expired:
        raise Refused("end-time-passed", "the end time has passed; no outside action may start")
    items = run.items()
    if args.item not in items:
        raise Refused("not-in-plan", f"{args.item} is not in this plan")
    # A review can take hours, so it holds back only its own item.
    waiting = [event for event in run.open_actions() if event["item"] == args.item or event["action"] != "review-pr"]
    if waiting:
        raise Refused("unfinished-action", f"record how action {waiting[0]['n']} ended first")
    if args.action == "notify-owner":
        if not run.plan["contact"]:
            raise Refused("no-contact", "the owner is gone completely; park the item instead")
    elif items[args.item]["state"] != "started":
        raise Refused("item-not-started", f"{args.item} is {items[args.item]['state']}")
    if not any(
        args.action in approval["actions"] and (approval["items"] == "all" or args.item in approval["items"])
        for approval in run.plan["approvals"]
    ):
        raise Refused("not-approved", f"the owner did not approve {args.action} for {args.item}; park it")
    if args.action == "ship-integration":
        reviewed = reviewed_pr(run, args.item)
        if args.ref and args.ref != reviewed["ref"]:
            raise Refused("review-required", f"the last review of {args.item} covered {reviewed['ref']}, another PR")
    return run


def cmd_act(args: argparse.Namespace) -> dict[str, Any]:
    if args.ref:
        matches(args.ref, REF_RE, "--ref")
    if args.action == "review-pr" and not (args.ref or "").startswith("pr:"):
        raise Invalid("review-pr needs --ref pr:<n>")
    extra: dict[str, str] = {}
    with locked(state_dir()):
        run = allowed_run(args)
        # An outsider's comment on the item must not stop the owner from hearing about it.
        inherits = args.action != "notify-owner"
        refs = item_refs(run, args.item, args.ref) if inherits else [args.ref] if args.ref else []
    if refs:
        check_github_trust(run.events[0]["repo"], refs, run.plan.get("trusted_authors"))
    if args.action == "ship-integration":
        # Every run on this machine shares the lock, so never hold it across the network.
        extra = check_ship_integration()
    with locked(state_dir()):
        run = allowed_run(args)
        if inherits:
            require_checked_refs(run, args, refs)
        facts = {"ref": args.ref} if args.ref else {}
        if extra:
            facts = reviewed_pr(run, args.item)
            extra.update(facts)
        entry = run.append("action", item=args.item, action=args.action, **facts)
        return {"allowed": True, "action": entry["n"], **extra}


def cmd_done(args: argparse.Namespace) -> dict[str, Any]:
    if args.ref:
        matches(args.ref, REF_RE, "--ref")
    if args.head:
        matches(args.head, HEAD_RE, "--head")
    with locked(state_dir()):
        run = owned_run(args.run)
        waiting = {action["n"]: action for action in run.open_actions()}
        if args.action not in waiting:
            raise Refused("no-such-action", f"action {args.action} is not waiting for a result")
        item = waiting[args.action]["item"]
        facts = {key: value for key, value in (("ref", args.ref), ("head", args.head)) if value}
        action = waiting[args.action]
        if action["action"] == "review-pr" and args.outcome == "done":
            if not args.head or not (args.ref or "").startswith("pr:"):
                raise Invalid("a completed review needs --ref pr:<n> and --head <the reviewed commit>")
            if action.get("ref") != args.ref:
                raise Invalid(f"review action {args.action} started for {action.get('ref')}")
        run.append("action-done", action=args.action, outcome=args.outcome, **facts)
        remaining = remaining_items(run)
        result: dict[str, Any] = {
            "action": args.action, "outcome": args.outcome, "item": item, "state": run.items()[item]["state"]
        }
    if args.outcome == "unclear":  # it parked the item
        result["herdr"] = herdr_update_remaining(remaining)
    return result


def cmd_blocker(args: argparse.Namespace) -> dict[str, Any]:
    whole(args.minutes_lost, 0, 100_000, "--minutes-lost")
    with locked(state_dir()):
        run = owned_run(args.run)
        if args.item is not None and args.item not in run.items():
            raise Refused("not-in-plan", f"{args.item} is not in this plan")
        entry = run.append(
            "blocker", item=args.item, cause=args.cause, operation=args.operation,
            minutes_lost=args.minutes_lost, recovered=args.recovered,
        )
        return {"blocker": entry["n"]}


def cmd_change_end(args: argparse.Namespace) -> dict[str, Any]:
    end = None if args.when == "none" else resolve_end(args.when)
    with locked(state_dir()):
        run = owned_run(args.run)
        if run.expired:
            raise Refused("end-time-passed", "the end time has passed; the run can only wrap up and close")
        run.append("end-time", end_time=end.isoformat() if end else None)
        return {"run": run.id, "notice": notice(end)}


def cmd_close(args: argparse.Namespace) -> dict[str, Any]:
    with locked(state_dir()):
        run = owned_run(args.run)
        if run.open_actions():
            raise Refused("unfinished-action", f"record how action {run.open_actions()[0]['n']} ended first")
        states = {item["id"]: item["state"] for item in run.items().values()}
        left = [item for item, state in states.items() if state in ("not-started", "started")]
        if args.reason == "work_done" and left:
            raise Refused("work-left", f"not finished or parked: {', '.join(left)}")
        if args.reason == "end_time" and not run.expired:
            raise Refused("end-time-not-reached", "the end time has not passed")
        tab_id = herdr_tab_id()
        # Runs in different checkouts can share a tab while each pane reports its own status.
        active = bool(tab_id) and tab_has_active_run([other for other in every_run()[0] if other.id != run.id], tab_id)
        original_label = saved_tab_label(run, tab_id) if tab_id else None
        run.append("closed", reason=args.reason)
        run.redact_plan()
        run_id = run.id
    indicator = herdr_set_done(original_label, tab_still_active=active)
    return {"run": run_id, "closed": args.reason, "not_reached": left, "herdr": indicator}


def latest_run() -> Run:
    here = checkout()["checkout"]
    here_runs = [item for item in every_run()[0] if item.events[0]["checkout"] == here]
    if not here_runs:
        raise Invalid("no runs for this checkout")
    return max(here_runs, key=lambda item: (parse_time(item.events[0]["at"], "event time"), item.id))


def cmd_report(args: argparse.Namespace) -> dict[str, Any]:
    with locked(state_dir()):
        run = latest_run() if args.run is None else Run(args.run)
        items = run.items().values()
        blockers = run.blockers()
        first = run.last("session") and run.all("session")[0]
        until = None
        if first and blockers:
            gap = parse_time(blockers[0]["at"], "event time") - parse_time(first["at"], "event time")
            until = round(gap.total_seconds() / 60, 1)
        closed = run.last("closed")
        start = parse_time(first["at"], "event time") if first else None
        tab_id = herdr_tab_id()
        original_label: str | None = None
        active = False
        if args.clear_indicator and tab_id:
            original_label = saved_tab_label(run, tab_id)
            active = tab_has_active_run(every_run()[0], tab_id)
        result = {
            "run": run.id,
            "phase": run.phase,
            "close_reason": closed["reason"] if closed else None,
            "finished": [item for item in items if item["state"] == "finished"],
            "parked": [item for item in items if item["state"] == "parked"],
            "in_progress": [item for item in items if item["state"] == "started"],
            "not_reached": [item for item in items if item["state"] == "not-started"],
            "actions": [
                {**{k: a[k] for k in ("item", "action", "ref", "head") if k in a}, "outcome": d["outcome"], **({"ref": d["ref"]} if "ref" in d else {})}
                for a in run.all("action") for d in run.all("action-done") if d["action"] == a["n"]
            ],
            "unfinished_actions": run.open_actions(),
            "blockers": blockers,
            "minutes": run.minutes(),
            "minutes_planned": round((run.end - start).total_seconds() / 60) if run.end and start else None,
            "minutes_until_first_blocker": until,
            "sessions": len(run.all("session")),
            "learned": run.last("learned") is not None,
        }
    if args.clear_indicator:
        result["herdr"] = dict(ACTIVE_RUN_INDICATOR) if active else herdr_clear_indicator(original_label)
    return result


# --- commands: learning -------------------------------------------------------


def learnable(run_id: str | None) -> Run:
    run = latest_run() if run_id is None else Run(run_id)
    if not run.started:
        raise Refused("not-started", "this plan never ran")
    if run.last("learned"):
        raise Refused("already-learned", "this run's blockers are already counted")
    return run


def run_context(run: Run) -> dict[str, str]:
    session = run.last("session")
    assert session is not None
    return {"machine": session["session"]["machine"], "repo": run.events[0]["repo"], "engine": session["engine"]}


def loaded_during(run: Run) -> set[str]:
    return {lesson for session in run.all("session") for lesson in session["lessons"]}


def cmd_learn(args: argparse.Namespace) -> dict[str, Any]:
    with locked(state_dir()), locked(config_dir()):
        run = learnable(args.run)
        where, store = run_context(run), load_store()
        todo = []
        for event in run.blockers(unhandled=True):
            todo.append({**event, "candidates": [
                {key: lesson[key] for key in ("id", "type", "status", "body", "selectors", "repeats", "failed")}
                for lesson in store["lessons"]
                if lesson["cause"] == event["cause"] and lesson["operation"] == event["operation"] and applies(lesson, where)
            ]})
        judged = {event["lesson"] for event in run.all("outcome")}
        return {
            "run": run.id,
            "context": where,
            "blockers": todo,
            "lessons_to_judge": sorted(loaded_during(run) - judged),
            "types_strongest_first": TYPES,
            "probes": {name: {key: kind.__name__ for key, kind in spec.items()} for name, spec in PROBES.items()},
            "settings": {name: {"default": spec[0], "tighter": spec[3]} for name, spec in SETTINGS.items()},
        }


def pending_blocker(run: Run, number: int) -> dict[str, Any]:
    for event in run.blockers(unhandled=True):
        if event["n"] == number:
            return event
    raise Refused("no-such-blocker", f"blocker {number} is missing or already handled")


def count_blocker(run: Run, lesson: dict[str, Any], event: dict[str, Any]) -> bool:
    """Count one event on one lesson, once, even when a crash replays the command."""
    key = f"{run.id}/{event['n']}"
    if key in lesson["events"]:
        return False
    lesson["events"].append(key)
    lesson["repeats"] += 1
    lesson["revision"] += 1
    # A remedy still waiting for the owner, or not shown to this run, has not failed.
    if lesson["status"] in IN_FORCE and lesson["id"] in loaded_during(run):
        lesson["failed"] += 1
    return True


def cmd_match(args: argparse.Namespace) -> dict[str, Any]:
    with locked(state_dir()), locked(config_dir()):
        run, store = learnable(args.run), load_store()
        event, lesson = pending_blocker(run, args.blocker), find_lesson(store, args.lesson)
        if (lesson["cause"], lesson["operation"]) != (event["cause"], event["operation"]) or not applies(lesson, run_context(run)):
            raise Refused("no-match", "the lesson covers a different cause, operation or place; propose a new one")
        failed = lesson["failed"]
        if count_blocker(run, lesson, event):
            save_store(store)
        run.append("handled", blocker=args.blocker, how="matched", lesson=lesson["id"])
        stronger = list(TYPES[: TYPES.index(lesson["type"])])
        has_failed = lesson["failed"] > failed or (lesson["failed"] > 0 and lesson["status"] in IN_FORCE)
        step = "none"
        if has_failed:
            step = "propose a stronger remedy that replaces it" if stronger else "mark it as an owner action"
        return {"lesson": lesson["id"], "repeats": lesson["repeats"], "failed": lesson["failed"], "next": step, "stronger_types": stronger}


def cmd_dismiss(args: argparse.Namespace) -> dict[str, Any]:
    with locked(state_dir()):
        run = learnable(args.run)
        pending_blocker(run, args.blocker)
        run.append("handled", blocker=args.blocker, how=args.reason)
        return {"blocker": args.blocker, "handled": args.reason}


def cmd_propose(args: argparse.Namespace) -> dict[str, Any]:
    """File:
    {"type", "body", "selectors", "blockers": [n, ...], "safety"?, "replaces"?, "skipped"?: {type: reason}}
    """
    value = exact_keys(read_input(args.file), {"type", "body", "selectors", "blockers"}, {"safety", "replaces", "skipped"}, "proposal")
    kind = one_of(value["type"], TYPES, "type")
    body, selectors = check_body(kind, value["body"]), check_selectors(value["selectors"])
    safety = value.get("safety", False)
    if type(safety) is not bool:
        raise Invalid("safety must be true or false")
    skipped = value.get("skipped", {})
    exact_keys(skipped, set(), set(TYPES), "skipped")
    for reason in skipped.values():
        one_of(reason, SKIPS, "skipped reason")
    passed_over = [name for name in TYPES[: TYPES.index(kind)] if name not in skipped]
    if passed_over:
        raise Refused("stronger-type", f"say why a stronger type cannot apply: {', '.join(passed_over)}")
    with locked(state_dir()), locked(config_dir()):
        run, store = learnable(args.run), load_store()
        where = run_context(run)
        if any(where[key] != item for key, item in selectors.items()):
            raise Refused("wrong-place", "a lesson may only name this run's machine, repository or engine")
        numbers = text_list(value["blockers"], "blockers")
        handled = {event["blocker"]: event.get("lesson") for event in run.all("handled")}
        found = [event for event in run.blockers() if event["n"] in numbers]
        if not found or len(found) != len(numbers):
            raise Invalid("blockers must list blocker numbers from this run")
        if len({(event["cause"], event["operation"]) for event in found}) != 1:
            raise Invalid("one lesson covers one cause and one operation")
        keys = [f"{run.id}/{event['n']}" for event in found]
        replaces = value.get("replaces")
        made = next(
            (
                item for item in store["lessons"]
                if (item["type"], item["body"], item["events"], item["replaces"]) == (kind, body, keys, replaces)
            ),
            None,
        )
        if made is None:
            old = find_lesson(store, replaces) if replaces else None
            if old:
                if TYPES.index(kind) >= TYPES.index(old["type"]):
                    raise Refused("not-stronger", f"{kind} is not stronger than {old['type']}")
                if (old["cause"], old["operation"]) != (found[0]["cause"], found[0]["operation"]) or not applies(old, where):
                    raise Refused("no-match", "the replaced lesson covers a different cause, operation or place")
                if not old["failed"]:
                    raise Refused("not-failed", f"{old['id']} has not failed while it was active")
            for event in found:
                if event["n"] in handled and not (old and handled[event["n"]] == old["id"]):
                    raise Refused("no-such-blocker", f"blocker {event['n']} is already handled")
            why = needs_owner(store, kind, body, selectors, old)
            made = {
                "id": f"L{store['next_id']:04d}", "revision": 1, "type": kind, "status": "pending" if why else "active",
                "cause": found[0]["cause"], "operation": found[0]["operation"], "selectors": selectors, "body": body,
                "safety": safety, "events": keys, "repeats": 0, "held": 0, "failed": 0, "idle": 0,
                "replaces": old["id"] if old else None,
            }
            store["next_id"] += 1
            store["lessons"].append(made)
            if made["status"] == "active":
                retire_replaced(store, made)
            save_store(store)
        for event in found:
            if event["n"] not in handled:
                run.append("handled", blocker=event["n"], how="proposed", lesson=made["id"])
        return {"lesson": made["id"], "status": made["status"], "over_budget": over_budget(store, where)}


def retire_replaced(store: dict[str, Any], lesson: dict[str, Any]) -> None:
    """An accepted remedy retires the one it replaces, which works until then."""
    old = next((item for item in store["lessons"] if item["id"] == lesson["replaces"]), None)
    if old:
        store["lessons"].remove(old)
        store["retired"].append(old)


def cmd_outcome(args: argparse.Namespace) -> dict[str, Any]:
    with locked(state_dir()), locked(config_dir()):
        run, store = learnable(args.run), load_store()
        open_ids = loaded_during(run) - {event["lesson"] for event in run.all("outcome")}
        current = {item["id"]: item for item in store["lessons"]}
        hits = {name for name, item in current.items() if any(key.startswith(f"{run.id}/") for key in item["events"])}
        named = list(dict.fromkeys(args.lessons))
        for name in named:
            if name not in open_ids:
                raise Refused("not-loaded", f"{name} was not shown to this run, or is already judged")
            if args.arose == "no" and name in hits:
                raise Refused("arose", f"{name} was matched to a blocker in this run")
        # Journal first: a crash before the store is saved loses counts rather than adding them twice.
        for name in named:
            run.append("outcome", lesson=name, arose=args.arose == "yes")
        for name in named:
            if name in current:
                lesson = current[name]
                lesson["idle"] = 0 if args.arose == "yes" else lesson["idle"] + 1
                lesson["held"] += int(args.arose == "yes" and name not in hits)
                lesson["revision"] += 1
        if current.keys() & set(named):
            save_store(store)
        return {"judged": [{"lesson": name, "held": current[name]["held"] if name in current else None} for name in named]}


def cmd_learned(args: argparse.Namespace) -> dict[str, Any]:
    with locked(state_dir()):
        run = learnable(args.run)
        if not run.closed:
            raise Refused("still-open", "close the run first")
        left = [event["n"] for event in run.blockers(unhandled=True)]
        unjudged = sorted(loaded_during(run) - {event["lesson"] for event in run.all("outcome")})
        if left or unjudged:
            raise Refused("unfinished-learning", f"blockers {left} and lessons {unjudged} are still open")
        run.append("learned")
        return {"run": run.id, "learned": True}


def cmd_lessons(args: argparse.Namespace) -> dict[str, Any]:
    if args.verb == "list":
        if args.ids:
            raise Invalid("`lessons list` does not take lesson ids")
        with locked(config_dir()):
            store = load_store()
        return {"file": str(lessons_path()), "lessons": store["lessons"], "retired": len(store["retired"])}
    if args.verb == "import":
        if len(args.ids) != 1:
            raise Invalid("name one file to import")
        return import_lessons(read_input(args.ids[0]), args.owner_accepted)
    if args.verb != "exhausted" and not args.owner_accepted:
        raise Refused("owner-only", f"`lessons {args.verb}` needs the owner's own yes, then --owner-accepted")
    with locked(config_dir()):
        if args.verb in ("reset", "restore"):
            if args.ids:
                raise Invalid(f"`lessons {args.verb}` does not take lesson ids")
            return replace_store(args.verb)
        store = load_store()
        if not args.ids:
            raise Invalid("name at least one lesson")
        for lesson_id in args.ids:
            lesson = find_lesson(store, lesson_id)
            if args.verb == "accept":
                if lesson["status"] != "pending":
                    raise Refused("not-pending", f"{lesson_id} is {lesson['status']}")
                accept(store, lesson)
            elif args.verb == "exhausted":
                if not lesson["failed"]:
                    raise Refused("not-failed", f"{lesson_id} has not failed while it was active")
                lesson["status"] = "owner-action"
                lesson["revision"] += 1
            else:  # reject or retire
                store["lessons"].remove(lesson)
                store["retired"].append(lesson)
        if args.verb == "accept":
            refuse_excess(store, args.ids)
        save_store(store)
        return {"changed": args.ids, "verb": args.verb}


def refuse_excess(store: dict[str, Any], lesson_ids: list[str]) -> None:
    """Refuse a change that would leave any known place where these lessons apply over a cap."""
    wanted = set(lesson_ids)
    changed = [lesson for lesson in store["lessons"] if lesson["id"] in wanted]
    known = {"machine": {machine()}, "repo": {checkout()["repo"]}, "engine": set(ENGINES)}
    for lesson in store["lessons"]:
        for key, value in lesson["selectors"].items():
            known[key].add(value)
    for values in itertools.product(*(sorted(known[key]) for key in SELECTORS)):
        where = dict(zip(SELECTORS, values))
        excess = over_budget(store, where) if any(applies(lesson, where) for lesson in changed) else []
        if excess:
            raise Refused("lessons-over-budget", f"{excess[0]} for {', '.join(values)}. Merge or retire some first")


def import_lessons(value: Any, owner_accepted: bool) -> dict[str, Any]:
    """Add lessons the owner already has, all or none. Without the owner's yes, only check them."""
    exact_keys(value, {"schema_version", "lessons"}, set(), "import")
    if type(value["schema_version"]) is not int or value["schema_version"] != SCHEMA:
        raise Invalid(f"schema_version must be {SCHEMA}")
    entries = []
    for index, item in enumerate(text_list(value["lessons"], "lessons"), 1):
        try:
            exact_keys(item, {"type", "cause", "operation", "selectors", "body"}, {"safety"}, "lesson")
            entry = {
                "type": one_of(item["type"], TYPES, "type"), "cause": one_of(item["cause"], CAUSES, "cause"),
                "operation": one_of(item["operation"], OPERATIONS, "operation"),
                "selectors": check_selectors(item["selectors"]), "body": check_body(item["type"], item["body"]),
                "safety": item.get("safety", False),
            }
            if type(entry["safety"]) is not bool:
                raise Invalid("safety must be true or false")
            if any(same_place(entry, other) for other in entries):
                raise Invalid("repeats an earlier lesson, or sets the same limit in the same place")
        except Invalid as error:
            raise Invalid(f"lesson {index} in the file: {error}") from None
        entries.append(entry)
    if not entries:
        raise Invalid("lessons must hold at least one lesson")
    with locked(config_dir()):
        store = load_store()
        added, present = [], []
        for entry in entries:
            lesson = next((old for old in store["lessons"] if all(old[key] == entry[key] for key in entry)), None)
            if lesson and lesson["status"] in IN_FORCE:
                present.append(lesson["id"])
                continue
            if lesson is None:
                lesson = {
                    "id": f"L{store['next_id']:04d}", "revision": 0, "status": "pending", **entry,
                    "events": [], "repeats": 0, "held": 0, "failed": 0, "idle": 0, "replaces": None,
                }
                store["next_id"] += 1
                store["lessons"].append(lesson)
            accept(store, lesson)
            added.append(lesson)
        refuse_excess(store, [lesson["id"] for lesson in added])
        if not owner_accepted:
            return {"imported": [], "needs_owner_yes": [
                {key: lesson[key] for key in ("type", "cause", "operation", "selectors", "body", "safety")} for lesson in added
            ], "already_here": present}
        if added:
            save_store(store)
        return {"imported": [lesson["id"] for lesson in added], "already_here": present}


def same_place(one: dict[str, Any], other: dict[str, Any]) -> bool:
    if one["type"] != other["type"] or one["selectors"] != other["selectors"]:
        return False
    if one["type"] == "setting":
        return bool(one["body"]["setting"] == other["body"]["setting"])
    return all(one[key] == other[key] for key in ("body", "cause", "operation"))


def accept(store: dict[str, Any], lesson: dict[str, Any]) -> None:
    if lesson["type"] == "setting":
        # The owner chose this value for this place, so it replaces the ones it overrides there.
        for other in [
            item for item in store["lessons"]
            if item is not lesson and item["type"] == "setting" and item["status"] in IN_FORCE
            and item["body"]["setting"] == lesson["body"]["setting"] and item["selectors"] == lesson["selectors"]
        ]:
            store["lessons"].remove(other)
            store["retired"].append(other)
    lesson["status"] = "active"
    lesson["revision"] += 1
    retire_replaced(store, lesson)


def replace_store(verb: str) -> dict[str, Any]:
    path, backup = lessons_path(), lessons_path().with_suffix(".json.bak")
    if verb == "restore":
        if not backup.exists():
            raise Refused("no-backup", "there is no backup to restore")
        store = load_store(backup)
    else:
        store = {"schema_version": SCHEMA, "next_id": 1, "lessons": [], "retired": []}
    kept = None
    for old in (path, backup) if verb == "reset" else (path,):
        if old.exists():
            aside = old.with_name(f"{old.name}.{datetime.now():%Y%m%d-%H%M%S}-{secrets.token_hex(2)}.unused")
            os.replace(old, aside)
            kept = kept or str(aside)
    write_private(path, store)
    return {"verb": verb, "lessons": len(store["lessons"]), "previous_file": kept}


# --- command line -------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)

    def add(name: str, action: Callable[[argparse.Namespace], dict[str, Any]], text: str, run: bool = True) -> argparse.ArgumentParser:
        sub = commands.add_parser(name, help=text)
        sub.set_defaults(action_function=action)
        if run:
            sub.add_argument("run")
        return sub

    sub = add("preflight", cmd_preflight, "read-only checks, lessons and other runs", run=False)
    sub.add_argument("--engine", choices=ENGINES, required=True)
    sub = add("end-time", cmd_end_time, "turn a duration or clock time into an end time and its notice", run=False)
    sub.add_argument("when", nargs="?")
    sub = add("trust", cmd_trust, "which issues and PRs are safe to read, checked by author alone", run=False)
    sub.add_argument("refs", nargs="+", help="issue:<n> or pr:<n>")
    sub.add_argument("--run", help="also trust the accounts this run's plan names")
    sub.add_argument("--trusted", action="append", default=[], metavar="LOGIN", help="an account the owner approved")
    sub = add("plan", cmd_plan, "store a confirmed plan and give it a run id", run=False)
    sub.add_argument("file")
    sub = add("start", cmd_start, "start or resume a run the owner typed the command for")
    sub.add_argument("--engine", choices=ENGINES, required=True)
    sub.add_argument("--owner-says-gone", action="store_true", help="the owner confirmed the earlier session ended")
    add("status", cmd_status, "phase, time left, items and unfinished outside actions")
    sub = add("item", cmd_item, "record that an item started, finished or was parked")
    sub.add_argument("item")
    sub.add_argument("state", choices=("started", "finished", "parked"))
    sub.add_argument("--ref")
    sub.add_argument("--needs", help="for a parked item: the one thing that would free it")
    sub = add("act", cmd_act, "ask before one outside action; exit 0 means go ahead")
    sub.add_argument("item")
    sub.add_argument("action", choices=ACTIONS)
    sub.add_argument("--ref")
    sub = add("done", cmd_done, "record how an outside action ended")
    sub.add_argument("action", type=int)
    sub.add_argument("outcome", choices=("done", "failed", "unclear"))
    sub.add_argument("--ref")
    sub.add_argument("--head", help="the full commit a completed review covered")
    sub = add("blocker", cmd_blocker, "record what stopped the work, before moving on")
    sub.add_argument("cause", choices=CAUSES)
    sub.add_argument("operation", choices=OPERATIONS)
    sub.add_argument("--item")
    sub.add_argument("--minutes-lost", type=int, default=0)
    sub.add_argument("--recovered", action="store_true")
    sub = add("change-end", cmd_change_end, "the owner set, moved or removed the end time")
    sub.add_argument("when", help="a duration, a clock time, or none")
    sub = add("close", cmd_close, "end the run and every approval in it")
    sub.add_argument("reason", choices=CLOSE_REASONS)
    sub = add("report", cmd_report, "the facts for the report", run=False)
    sub.add_argument("run", nargs="?")
    sub.add_argument("--clear-indicator", action="store_true", help="restore any herdr tab label and clear pane metadata")
    sub = add("learn", cmd_learn, "blockers to turn into lessons, and lessons to judge", run=False)
    sub.add_argument("run", nargs="?")
    sub = add("match", cmd_match, "count a blocker against an existing lesson")
    sub.add_argument("blocker", type=int)
    sub.add_argument("lesson")
    sub = add("propose", cmd_propose, "add a lesson; free text and looser settings wait for the owner")
    sub.add_argument("file")
    sub = add("dismiss", cmd_dismiss, "a blocker that teaches nothing new")
    sub.add_argument("blocker", type=int)
    sub.add_argument("reason", choices=DISMISSALS)
    sub = add("outcome", cmd_outcome, "say whether the situations of loaded lessons came up")
    sub.add_argument("lessons", nargs="+")
    sub.add_argument("--arose", choices=("yes", "no"), required=True)
    add("learned", cmd_learned, "mark a closed run as fully learned from")
    sub = add("lessons", cmd_lessons, "list, or change on the owner's word", run=False)
    sub.add_argument("verb", choices=("list", "accept", "reject", "retire", "exhausted", "import", "restore", "reset"))
    sub.add_argument("ids", nargs="*", help="lesson ids, or the file for import")
    sub.add_argument("--owner-accepted", action="store_true")
    return parser


def fail(code: int, message: str) -> NoReturn:
    print(message, file=sys.stderr)
    raise SystemExit(code)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        result = args.action_function(args)
    except Invalid as error:
        fail(2, f"invalid: {error}")
    except Refused as error:
        fail(3, str(error))
    except Unusable as error:
        fail(4, str(error))
    except OSError as error:
        fail(4, f"unusable [{error.filename or 'store'}]: {type(error).__name__}; is this folder writable from here?")
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
