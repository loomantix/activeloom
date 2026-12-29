#!/usr/bin/env python3
"""Drive a bounded PR review plan. Workers return results; this process advances it.

POSIX, same-user automation, not a sandbox against a malicious reviewer. The
control snapshot is independent of worker commits; resumption checks its hashes.
"""

from __future__ import annotations

import argparse
import ctypes
from contextlib import ExitStack
from datetime import datetime, timezone
import fcntl
import hashlib
import io
import json
import math
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import tarfile
import time
import uuid
from pathlib import Path
from types import ModuleType
from typing import Any

VALIDATION_CONTRACT = ".activeloom-review.json"
VALIDATION_BASE_ENVIRONMENT = (
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "SHELL",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TZ",
)
VALIDATION_ENVIRONMENT_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
VALIDATION_GATE_NAME = re.compile(r"[A-Za-z0-9_.-]+\Z")
SENSITIVE_ENVIRONMENT_NAME = re.compile(
    r"(?:^|_)(?:AUTH|CREDENTIALS?|KEY|PASSWORD|PASS|SECRETS?|TOKENS?)(?:_|$)",
    re.IGNORECASE,
)
RESERVED_VALIDATION_ENVIRONMENT = re.compile(
    r"(?:ACTIVELOOM|AGENT_LOOP|GITHUB|GIT|SSH)_", re.IGNORECASE
)

LAUNCHERS = {
    "codex": "run-codex-review.py",
    "claude": "run-claude-review.sh",
    "gemini": "run-agy-review.sh",
}
CONTROL_FILES = [
    "review-chain-runner.py",
    "local-review-handoff.py",
    "review-ledger.js",
    "package.json",
    "review-ledger.version",
    "review-ledger.integrity",
    "review-launch-state.py",
    "review-profile.py",
    "review-profile.defaults.json",
    "review-settings.py",
    "telemetry-pass-key.js",
    # The Agy launcher's trusted relay-surface commit pin.
    "agy-surface.sha",
    *LAUNCHERS.values(),
]
# The ledger resolves its metrics destination from this file beside the bundle
# it runs from, so a repository that renders one must have it pinned here too.
OPTIONAL_CONTROL_FILES = ["review-telemetry.json"]
TELEMETRY_MARKER = "<!-- local-review-telemetry:v1 -->"
# Launched workers run without session persistence, so no usage log exists for
# them. The boundary snapshot names this never-created log, which makes every
# delta read from it report unavailable usage instead of measuring whichever
# other session discovery would find.
EPHEMERAL_SESSION_LOG = "ephemeral-session.jsonl"
FINDING_MARKER = re.compile(
    r"<!-- local-review:v3 engine=(?P<engine>codex|claude|gemini|antigravity) "
    r"round=(?P<round>[1-9][0-9]*) head=[0-9a-f]{40} "
    r"fingerprint=(?P<fingerprint>[A-Za-z0-9._:/-]+) "
    r"occurrence=(?P<occurrence>[1-9][0-9]*) "
    r"severity=(?P<severity>blocking|major|minor|nit) lens=[A-Za-z0-9._:/-]+ "
    r"content-sha256=[0-9a-f]{64} -->\Z"
)
DISPOSITION_MARKER = re.compile(
    r"<!-- local-review-disposition:v3 engine=(?P<engine>codex|claude|gemini|antigravity) "
    r"round=(?P<round>[1-9][0-9]*) head=[0-9a-f]{40} "
    r"fingerprint=(?P<fingerprint>[A-Za-z0-9._:/-]+) "
    r"occurrence=(?P<occurrence>[1-9][0-9]*) "
    r"outcome=(?P<outcome>fixed|dismissed|deferred) content-sha256=[0-9a-f]{64} -->\Z"
)
REFACTOR_MARKER = re.compile(
    r"^<!-- local-review-refactor:v1 engine=(?P<engine>[a-z]+) ", re.M
)
OUTCOME_BUCKETS = {
    "fixed": "validFixed",
    "deferred": "validDeferred",
    "dismissed": "invalidDismissed",
}
# Only this inspected v1 pair supports legacy reconciliation. Git diagnostics
# also need the controller's terminal log to distinguish exit 128 from review
# stderr followed by an interrupted or failed invocation.
LEGACY_PREFLIGHT_HASHES = {
    "review-chain-runner.py": "708b421366df3d04e59dabccbf1e6a9e8358b8f5b7c281f72e39b1d834d370cf",
    "run-agy-review.sh": "114657daa10c196915d351c7ebc4e8df767bf4fa92b3edbe0a577b095667cd5a",
}


class Blocked(RuntimeError):
    pass


class ProcessFailure(Blocked):
    def __init__(self, message: str, exit_status: int):
        super().__init__(message)
        self.exit_status = exit_status


class StartupStalled(Blocked):
    """The worker never emitted its first event within the startup bound."""


class CleanupBlocked(Blocked):
    def __init__(
        self, message: str, group: int, exit_status: int | None, completed: bool
    ):
        super().__init__(message)
        self.group = group
        self.exit_status = exit_status
        self.completed = completed


def capacity_rejected(log: Path) -> bool:
    """Read terminal Codex JSON events, never command output or plain diagnostics."""
    if log.is_symlink() or not log.is_file():
        return False
    rejected = False
    with log.open(errors="replace") as stream:
        for line in stream:
            try:
                event = json.loads(line)
            except (ValueError, UnicodeError):
                continue
            if not isinstance(event, dict):
                continue
            kind = event.get("type")
            if kind in ("error", "turn.failed"):
                error = event.get("error") if kind == "turn.failed" else event
                rejected = isinstance(error, dict) and error.get("message") == (
                    "Selected model is at capacity. Please try a different model."
                )
            else:
                rejected = False
    return rejected


def claude_provider_500(log: Path) -> bool:
    """Recognize Claude's sole provider diagnostic, never reviewer output."""
    if log.is_symlink() or not log.is_file():
        return False
    if log.stat().st_size > 4096:
        return False
    lines = log.read_text(errors="replace").splitlines()
    # bash emits one setlocale warning per LC_* variable it cannot honour.
    while lines and lines[0].startswith("bash: warning: setlocale:"):
        lines = lines[1:]
    return len(lines) == 1 and lines[0].startswith(
        "API Error: 500 Internal server error."
    )


# Codex emits thread.started within about a second of launch; a worker still
# silent after this bound stalled before contacting the model.
CODEX_STARTUP_SECONDS = 180
WAIT_POLL_SECONDS = 5.0


def json_event_seen(log: Path, kind: str) -> bool:
    """Whether the log holds a JSON event line of this type, ignoring plain text."""
    if log.is_symlink() or not log.is_file():
        return False
    with log.open(errors="replace") as stream:
        for line in stream:
            try:
                event = json.loads(line)
            except (ValueError, UnicodeError):
                continue
            if isinstance(event, dict) and event.get("type") == kind:
                return True
    return False


def codex_startup_stalled(log: Path) -> bool:
    """A Codex worker log that never reached thread.started."""
    return log.is_file() and not log.is_symlink() and not json_event_seen(
        log, "thread.started"
    )


AGY_IDLE = re.compile(
    r"root agent idle; waiting up to \d+s for [1-9]\d* background task\(s\)\s*$"
)
AGY_TERMINATE = re.compile(r"terminating [1-9]\d* background task\(s\) on exit\s*$")
AGY_SUBAGENT_WAIT = re.compile(
    r"^I will wait for .*\bsubagents?\b.*\bfinish\b.*\.\s*$"
)


def agy_idle_exit(log: Path) -> bool:
    """Recognize Agy ending its print turn and discarding its own background tasks."""
    if log.is_symlink() or not log.is_file():
        return False
    idle = False
    subagent_waits = 0
    with log.open(errors="replace") as stream:
        for line in stream:
            if AGY_IDLE.search(line):
                idle = True
            elif idle and AGY_TERMINATE.search(line):
                return True
            if AGY_SUBAGENT_WAIT.search(line):
                subagent_waits += 1
    # Some Agy builds omit their runtime idle diagnostics and expose only the
    # root agent repeatedly yielding while delegated reviewers remain pending.
    # Missing result, clean evidence, exit 0 and execution-phase admission are
    # verified separately before this classification can authorize one retry.
    return subagent_waits >= 2


def agy_incomplete_exit(log: Path) -> bool:
    """An Agy worker returned normally but left no canonical result."""
    return log.is_file() and not log.is_symlink()


AGY_NOOP_REFACTOR = re.compile(
    r"^<!-- local-review-refactor:v1 engine=gemini "
    r"head=(?P<head>[0-9a-f]{40}) outcome=no-op -->$"
)


def allowed_agy_incomplete_comments(
    before: Any, current: Any, actor: str, head: str
) -> bool:
    """Allow only the idempotent Gemini cleanup marker from the incomplete pass."""
    if (
        not isinstance(before, list)
        or not isinstance(current, list)
        or current[: len(before)] != before
        or len(current) != len(before) + 1
    ):
        return False
    row = current[-1]
    if not isinstance(row, dict) or row.get("author") != actor:
        return False
    body = row.get("body")
    lines = body.strip().splitlines() if isinstance(body, str) else []
    if not lines:
        return False
    match = AGY_NOOP_REFACTOR.fullmatch(lines[0].strip())
    return bool(match and match.group("head") == head)


def digest(path: Path) -> str:
    if path.is_symlink() or not path.is_file():
        raise Blocked(f"expected a regular file: {path.name}")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def control_names(source: Path) -> list[str]:
    """Every required control file, and each optional one the source holds."""
    return CONTROL_FILES + [
        name for name in OPTIONAL_CONTROL_FILES if os.path.lexists(source / name)
    ]


def save(path: Path, value: Any, *, staging: Path | None = None) -> None:
    if staging is not None:
        if staging.is_symlink():
            raise Blocked("receipt staging cannot be a symlink")
        staging.mkdir(mode=0o700, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".checkpoint-", dir=staging or path.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(value, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def read(path: Path) -> Any:
    digest(path)
    return json.loads(path.read_text())


# The controller's own refusals that name the option to pass. Its GitHub and
# ledger failures quote external text, so they stay redacted.
_CONTROLLER_REASON = re.compile(
    r"local-review-handoff: (?!GitHub operation|ledger helper)"
    r"[^\n]*--(?:scope-decision|scope-decided-by|order-source|restart)\b[^\n]*"
)


def command(argv: list[str]) -> str:
    result = subprocess.run(argv, capture_output=True, text=True, timeout=120)
    if result.returncode:
        # Raw external errors can contain repository content or credentials.
        reason = _CONTROLLER_REASON.fullmatch(result.stderr.strip())
        raise Blocked(
            f"{Path(argv[0]).name} operation failed (exit {result.returncode})"
            + (f": {reason[0]}" if reason else "")
        )
    return result.stdout.strip()


def json_digest(value: Any) -> str:
    payload = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(payload).hexdigest()


def validation_receipt_identity(value: object) -> object:
    """Gate mapping order can change when a checkpoint is serialized."""
    if isinstance(value, dict):
        gates = value.get("gates")
        if isinstance(gates, list) and all(isinstance(gate, str) for gate in gates):
            return {**value, "gates": sorted(gates)}
    return value


def darwin_process_environment(pid: int) -> dict[bytes, bytes]:
    """Read KERN_PROCARGS2 without exposing arguments or environment in diagnostics."""
    libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
    sysctl = libc.sysctl
    sysctl.argtypes = [ctypes.POINTER(ctypes.c_int), ctypes.c_uint, ctypes.c_void_p,
                      ctypes.POINTER(ctypes.c_size_t), ctypes.c_void_p, ctypes.c_size_t]
    sysctl.restype = ctypes.c_int
    mib = (ctypes.c_int * 3)(1, 49, pid)  # CTL_KERN, KERN_PROCARGS2
    size = ctypes.c_size_t()
    if sysctl(mib, 3, None, ctypes.byref(size), None, 0) != 0 or size.value < 5:
        raise OSError("process arguments unavailable")
    data = ctypes.create_string_buffer(size.value)
    if sysctl(mib, 3, data, ctypes.byref(size), None, 0) != 0:
        raise OSError("process arguments unavailable")
    return darwin_parse_environment(data.raw[:size.value])


def darwin_parse_environment(data: bytes) -> dict[bytes, bytes]:
    argc = int.from_bytes(data[:4], sys.byteorder, signed=True)
    if len(data) < 5 or argc < 1:
        raise OSError("process arguments incomplete")
    try:
        offset = data.index(b"\0", 4) + 1
        while offset < len(data) and data[offset] == 0:
            offset += 1
        for _ in range(argc):
            offset = data.index(b"\0", offset) + 1
    except ValueError:
        raise OSError("process arguments incomplete") from None
    fields = data[offset:].split(b"\0")
    # Darwin appends an apple vector after envp's empty terminator; it is not
    # evidence that the environment was readable.
    fields = fields[:fields.index(b"")] if b"" in fields else []
    env = dict(field.split(b"=", 1) for field in fields if b"=" in field)
    # SIP can silently omit a restricted process's environment. Empty output
    # cannot establish that it has no review identity.
    if not env:
        raise OSError("process environment unavailable")
    return env


def darwin_process_cwd(pid: int) -> Path:
    result = subprocess.run(
        ["/usr/sbin/lsof", "-a", "-p", str(pid), "-d", "cwd", "-F", "pn0"],
        capture_output=True, timeout=10,
    )
    if result.returncode:
        raise OSError("process working directory unavailable")
    fields = [field.lstrip(b"\n") for field in result.stdout.split(b"\0")]
    paths = [os.fsdecode(field[1:]) for field in fields if field.startswith(b"n")]
    if fields[0] != f"p{pid}".encode() or len(paths) != 1 or not paths[0].startswith("/"):
        raise OSError("process working directory incomplete")
    return Path(paths[0]).resolve()


def darwin_process_executable(pid: int) -> Path:
    libproc = ctypes.CDLL("/usr/lib/libproc.dylib")
    probe = libproc.proc_pidpath
    probe.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
    probe.restype = ctypes.c_int
    path = ctypes.create_string_buffer(4096)
    if probe(pid, path, ctypes.sizeof(path)) <= 0:
        raise OSError("process executable unavailable")
    return Path(os.fsdecode(path.value)).resolve()


def darwin_protected_executable(pid: int) -> Path | None:
    """Return a kernel-verified protected Apple platform binary's path, else None."""
    executable = darwin_process_executable(pid)
    libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
    status = libc.csops
    status.argtypes = [ctypes.c_int, ctypes.c_uint, ctypes.c_void_p, ctypes.c_size_t]
    status.restype = ctypes.c_int
    flags = ctypes.c_uint32()
    if status(pid, 0, ctypes.byref(flags), ctypes.sizeof(flags)) != 0:
        raise OSError("process code signature unavailable")
    # CS_VALID | CS_RESTRICT | CS_NO_UNTRUSTED_HELPERS | CS_PLATFORM_BINARY.
    required = 0x06000801
    if flags.value & required != required or flags.value & 0x10000000:  # CS_DEBUGGED
        return None
    return executable


def darwin_protected_service(pid: int) -> bool:
    """Identify SIP-protected Apple services, never user-installed reviewers."""
    executable = darwin_protected_executable(pid)
    cryptex_root = Path("/System/Volumes/Preboot/Cryptexes/OS")
    if executable is not None and executable.is_relative_to(cryptex_root):
        # proc_pidpath resolves sealed OS framework links into their Cryptex mount.
        executable = Path("/") / executable.relative_to(cryptex_root)
    return executable is not None and (
        executable.is_relative_to("/usr/libexec") or (
            executable.is_relative_to("/System/Library")
            and ("XPCServices" in executable.parts or executable.is_relative_to("/System/Library/CoreServices"))
        ) or (
            # App extensions such as widgets live in sealed system app bundles.
            executable.is_relative_to("/System/Applications")
            and any(part.endswith(".appex") for part in executable.parts)
        ) or executable.match(
            "/System/Library/ExtensionKit/Extensions/*.appex/Contents/MacOS/*"
        )
    )


def darwin_session_helper(pid: int) -> bool:
    """Identify a protected Apple session helper; shells also hide their environment."""
    return darwin_protected_executable(pid) == Path("/usr/bin/caffeinate")


def darwin_process_started_at(pid: int) -> float:
    """Read the kernel process creation time, which survives exec."""
    result = subprocess.run(
        ["/bin/ps", "-p", str(pid), "-o", "lstart="],
        capture_output=True, text=True, timeout=10,
        env={**os.environ, "LC_ALL": "C", "TZ": "UTC"},
    )
    if result.returncode:
        raise OSError("process creation time unavailable")
    try:
        created = datetime.strptime(result.stdout.strip(), "%a %b %d %H:%M:%S %Y")
    except ValueError:
        raise OSError("process creation time incomplete") from None
    return created.replace(tzinfo=timezone.utc).timestamp()


def linux_stat_fields(entry: Path) -> list[bytes]:
    record = (entry / "stat").read_bytes()
    # The parenthesized command name may contain arbitrary bytes, including ") ".
    fields = record[record.rindex(b")") + 2:].split()
    if len(fields) < 20:
        raise OSError("incomplete process stat")
    return fields


def linux_process_stat(entry: Path) -> tuple[str, int, float]:
    """Return state, session and creation time from /proc, which a
    non-dumpable process still exposes. Creation time survives exec."""
    fields = linux_stat_fields(entry)
    boot = re.search(r"^btime\s+(\d+)$", Path("/proc/stat").read_text(), re.M)
    if boot is None:
        raise OSError("process creation time unavailable")
    ticks = os.sysconf("SC_CLK_TCK")
    return fields[0].decode("ascii"), int(fields[3]), int(boot.group(1)) + int(fields[19]) / ticks


def linux_process_exited(entry: Path) -> bool | None:
    """None means the leader exited but may still have surviving threads."""
    fields = linux_stat_fields(entry)
    if fields[0] not in (b"Z", b"X"):
        return False
    # num_threads and state belong to the same process record. A dead leader's
    # environment and cwd cannot establish the identity of surviving threads.
    return True if int(fields[17]) == 1 else None


def unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Build a JSON object while rejecting ambiguous duplicate keys."""
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise Blocked(f"duplicate validation contract key: {key}")
        value[key] = item
    return value


def strict_keys(value: dict[str, Any], allowed: set[str], label: str) -> None:
    unknown = set(value) - allowed
    if unknown:
        raise Blocked(f"unknown {label} field: {sorted(unknown)[0]}")


def validation_environment_values(value: Any, gate: str) -> dict[str, str]:
    if not isinstance(value, dict):
        raise Blocked(f"validation gate {gate} environment must be an object")
    result: dict[str, str] = {}
    for name, item in value.items():
        if (
            not isinstance(name, str)
            or not VALIDATION_ENVIRONMENT_NAME.fullmatch(name)
            or name in VALIDATION_BASE_ENVIRONMENT
            or SENSITIVE_ENVIRONMENT_NAME.search(name)
            or RESERVED_VALIDATION_ENVIRONMENT.match(name)
        ):
            raise Blocked(f"validation gate {gate} has forbidden environment name")
        if not isinstance(item, str) or "\0" in item or "\n" in item or "\r" in item:
            raise Blocked(f"validation gate {gate} environment values must be one line")
        result[name] = item
    return result


def validation_path(value: Any, gate: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or value.startswith(("/", "!"))
        or "\\" in value
        or "\0" in value
        or "\n" in value
        or "\r" in value
        or ".." in Path(value).parts
    ):
        raise Blocked(f"validation gate {gate} has an unsafe path pattern")
    return value


def validation_path_matches(path: str, pattern: str) -> bool:
    """Match repository paths with slash-aware ``*`` and recursive ``**``."""
    expression = ""
    index = 0
    while index < len(pattern):
        character = pattern[index]
        if character == "*":
            if index + 1 < len(pattern) and pattern[index + 1] == "*":
                index += 2
                if index < len(pattern) and pattern[index] == "/":
                    expression += "(?:.*/)?"
                    index += 1
                else:
                    expression += ".*"
                continue
            expression += "[^/]*"
        elif character == "?":
            expression += "[^/]"
        else:
            expression += re.escape(character)
        index += 1
    return re.fullmatch(expression, path) is not None


def parse_validation_contract(raw: bytes) -> dict[str, Any]:
    if len(raw) > 256 * 1024:
        raise Blocked("validation contract exceeds 256 KiB")
    try:
        document = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_json_object)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise Blocked("validation contract must be valid UTF-8 JSON") from error
    if not isinstance(document, dict):
        raise Blocked("validation contract must be a JSON object")
    strict_keys(document, {"schema_version", "fallback_gate", "gates"}, "contract")
    if type(document.get("schema_version")) is not int or document["schema_version"] != 1:
        raise Blocked("validation contract schema_version must be 1")
    fallback = document.get("fallback_gate")
    gates = document.get("gates")
    if not isinstance(fallback, str) or not VALIDATION_GATE_NAME.fullmatch(fallback):
        raise Blocked("validation contract fallback_gate is invalid")
    if not isinstance(gates, dict) or not gates:
        raise Blocked("validation contract gates must be a nonempty object")
    parsed: dict[str, Any] = {}
    for name, gate in gates.items():
        if not isinstance(name, str) or not VALIDATION_GATE_NAME.fullmatch(name):
            raise Blocked("validation contract gate name is invalid")
        if not isinstance(gate, dict):
            raise Blocked(f"validation gate {name} must be an object")
        strict_keys(
            gate, {"paths", "always", "commands", "environment"}, f"gate {name}"
        )
        paths = gate.get("paths", [])
        always = gate.get("always", False)
        commands = gate.get("commands")
        if not isinstance(paths, list) or any(
            not isinstance(path, str) for path in paths
        ):
            raise Blocked(f"validation gate {name} paths must be a list")
        if type(always) is not bool:
            raise Blocked(f"validation gate {name} always must be boolean")
        if name != fallback and (bool(paths) == always):
            raise Blocked(
                f"validation gate {name} must declare paths or always true, not both"
            )
        if name == fallback and (paths or always):
            raise Blocked("the fallback validation gate must not declare paths or always")
        if not isinstance(commands, list) or not commands:
            raise Blocked(f"validation gate {name} commands must be nonempty")
        parsed_commands: list[list[str]] = []
        for item in commands:
            if (
                not isinstance(item, dict)
                or set(item) != {"argv"}
                or not isinstance(item["argv"], list)
                or not item["argv"]
                or any(
                    not isinstance(argument, str)
                    or not argument
                    or "\0" in argument
                    or "\n" in argument
                    or "\r" in argument
                    for argument in item["argv"]
                )
            ):
                raise Blocked(
                    f"validation gate {name} commands require nonempty argv arrays"
                )
            parsed_commands.append(item["argv"])
        parsed[name] = {
            "paths": [validation_path(path, name) for path in paths],
            "always": always,
            "commands": parsed_commands,
            "environment": validation_environment_values(
                gate.get("environment", {}), name
            ),
        }
    if fallback not in parsed:
        raise Blocked("validation contract fallback_gate does not exist")
    return {
        "schema_version": 1,
        "fallback_gate": fallback,
        "gates": parsed,
    }


def validate_contract_command() -> int:
    root = Path(command(["git", "rev-parse", "--show-toplevel"])).resolve()
    if Path.cwd().resolve() != root:
        raise Blocked("validate the contract from the repository worktree root")
    path = Path(VALIDATION_CONTRACT)
    checksum = digest(path)
    contract = parse_validation_contract(path.read_bytes())
    print(
        json.dumps(
            {
                "status": "valid",
                "path": VALIDATION_CONTRACT,
                "schema_version": contract["schema_version"],
                "gates": list(contract["gates"]),
                "sha256": checksum,
            }
        )
    )
    return 0


# The installed profile helper beside this runner. agy-check reads the saved
# profile on every call, so neither a run's pinned settings nor its checkpoint
# can carry permission forward.
AGY_PROFILE_HELPER = Path(__file__).resolve().parent / "review-profile.py"
TERMINAL_STATUSES = ("converged", "plan-complete", "exhausted")


def launcher_environment() -> dict[str, str]:
    """The inherited environment every launcher starts from."""
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("AGENT_LOOP_", "ACTIVELOOM_"))
    }
    for key in ("CLAUDE_REVIEW_CLI", "AGY_REVIEW_CLI", "CODEX_REVIEW_CLI"):
        env.pop(key, None)
    return env


def plan_engines(plan: str) -> list[str]:
    return list(
        dict.fromkeys(
            "gemini" if e.strip() == "antigravity" else e.strip()
            for e in plan.split(",")
        )
    )


def agy_gate(env: dict[str, str], *, active_run: bool) -> None:
    """Refuse before agy starts unless the saved agy policy allows it now.

    A missing helper or a failed check blocks. Nothing here writes run state.
    """
    helper = AGY_PROFILE_HELPER
    if not helper.is_file() or helper.is_symlink():
        reason, detail = None, f"agy launch blocked: the review profile helper is missing: {helper}"
    else:
        try:
            # A bare agy-check is a launch with no arguments, which is what
            # the launcher adds to the profile's settings.
            result = subprocess.run(
                [sys.executable, "-I", str(helper), "agy-check"],
                env=env, capture_output=True, text=True, timeout=60, check=False,
            )
        except (OSError, subprocess.SubprocessError):
            result = None
        if result is not None and result.returncode == 0:
            return
        reason = None
        if result is not None:
            try:
                reason = json.loads(result.stdout).get("reason")
            except (ValueError, AttributeError):
                reason = None
        detail = (
            result.stderr.strip().removeprefix("review profile: ")
            if result is not None and result.stderr.strip()
            else "agy launch blocked: the agy policy check could not run"
        )
    if reason == "manual" and active_run:
        next_step = (
            "This run keeps its roster and state, and no Gemini pass started. To "
            "continue it, run hreview on this PR: under the manual policy it hands "
            "the same pinned Gemini pass to you to run yourself. Future runs can "
            "use hreview or an order without Gemini."
        )
    elif reason == "manual":
        next_step = (
            "Nothing was started. Use hreview, which hands Gemini passes to you "
            "under the manual policy, or an order without Gemini."
        )
    elif active_run:
        next_step = (
            "This run keeps its roster and state, and no Gemini pass started. Its "
            "Gemini pass waits for the agy policy: complete setup, then resume "
            "with the same command."
        )
    else:
        next_step = (
            "Nothing was started. Complete the agy setup first, or use an order "
            "without Gemini."
        )
    raise Blocked(f"{detail}\n{next_step}")


def managed(
    argv: list[str],
    log: Path,
    env: dict[str, str],
    timeout: float = 3600,
    startup_event: str | None = None,
    startup_seconds: float = CODEX_STARTUP_SECONDS,
) -> None:
    """Keep the PID through cancellation, forward TERM, then kill the group.

    With ``startup_event``, a worker whose log has no such JSON event after
    ``startup_seconds`` is stopped as stalled instead of waiting out the timeout.
    """

    def interrupted(signum: int, frame: Any) -> None:
        raise Blocked(f"interrupted by signal {signum}")

    handlers = {
        s: signal.signal(s, interrupted) for s in (signal.SIGTERM, signal.SIGHUP)
    }
    try:
        with log.open("ab") as output:
            os.chmod(log, 0o600)
            # Never inherit the runner's stdin: CLIs such as `codex exec`
            # read a non-TTY stdin to EOF before starting, so an open pipe
            # from the caller hangs the worker indefinitely.
            child = subprocess.Popen(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=output,
                env=env,
                start_new_session=True,
            )
            pending: BaseException | None = None

            def signal_group(sig: int) -> None:
                try:
                    os.killpg(child.pid, sig)
                except ProcessLookupError:
                    pass
                except PermissionError as error:
                    # A denied signal is not evidence of surviving descendants.
                    # Only ESRCH from a fresh, non-signalling probe proves the
                    # group is gone; EPERM on that probe still fails closed.
                    try:
                        os.killpg(child.pid, 0)
                    except ProcessLookupError:
                        return
                    except PermissionError:
                        pass
                    exit_state = (
                        f"exited {child.returncode}"
                        if child.returncode is not None
                        else "exit not confirmed"
                    )
                    # This raise replaces any in-flight failure, so carry its
                    # cause. TimeoutExpired's text includes argv; keep it out.
                    if isinstance(pending, subprocess.TimeoutExpired):
                        cause = f"; worker timed out after {pending.timeout:g}s"
                    elif isinstance(pending, Blocked):
                        cause = f"; worker failure: {pending}"
                    elif pending is not None:
                        cause = f"; worker failure: {type(pending).__name__}"
                    else:
                        cause = ""
                    raise CleanupBlocked(
                        f"{Path(argv[0]).name} {exit_state}; process-group cleanup "
                        f"denied for {child.pid}; reconcile surviving processes "
                        f"before resuming{cause}",
                        child.pid,
                        child.returncode,
                        pending is None and child.returncode == 0,
                    ) from error

            try:
                started = time.monotonic()
                watch = startup_event
                while True:
                    elapsed = time.monotonic() - started
                    if elapsed >= timeout:
                        raise subprocess.TimeoutExpired(argv, timeout)
                    wait = min(WAIT_POLL_SECONDS, timeout - elapsed)
                    if watch:
                        wait = min(wait, max(startup_seconds - elapsed, 0.01))
                    try:
                        code = child.wait(timeout=wait)
                        break
                    except subprocess.TimeoutExpired:
                        pass
                    if watch and time.monotonic() - started >= startup_seconds:
                        if not json_event_seen(log, watch):
                            raise StartupStalled(
                                f"{Path(argv[0]).name} emitted no {watch} event "
                                f"within {startup_seconds:g}s; stopped as stalled"
                            )
                        watch = None
                if code:
                    raise ProcessFailure(
                        f"{Path(argv[0]).name} exited {code}; inspect {log}", code
                    )
            except BaseException as failure:
                pending = failure
                raise
            finally:
                # Also clean up descendants left behind after the leader exits.
                signal_group(signal.SIGTERM)
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
                signal_group(signal.SIGKILL)
                child.wait()
                if pending is not None:
                    # Record success only after every owned cleanup step returns.
                    setattr(pending, "cleanup_completed", True)
    finally:
        for sig, handler in handlers.items():
            signal.signal(sig, handler)


class Runner:
    def __init__(self, args: argparse.Namespace, directory: Path):
        self.args, self.directory = args, directory
        self.checkpoint = directory / "state.json"
        self.control = directory / "control"
        self.state: dict[str, Any] = (
            read(self.checkpoint) if self.checkpoint.exists() else {}
        )
        self.control = directory / self.state.get("control_directory", "control")
        self.installation_repaired = False
        self._settings: ModuleType | None = None
        # Gates this process ran to a pass, by head. Deliberately not
        # checkpointed: a restart or resume has no earlier gate to cite.
        self.passed_gates: dict[str, dict[str, str]] = {}

    def persist(self) -> None:
        save(self.checkpoint, self.state)

    def recovery_ledger(self, head: str) -> dict[str, Any]:
        """Use the original authenticated parser, including after a lost abort reply."""
        self.verify_control()
        source = self.control / "local-review-handoff.py"
        controller = ModuleType("recovery_handoff")
        controller.__file__ = str(source)
        try:
            return self.read_recovery_ledger(controller, source, head)
        except Blocked:
            raise
        except (RuntimeError, KeyError, AttributeError, StopIteration) as error:
            detail = str(error) if isinstance(error, RuntimeError) else type(error).__name__
            if detail.startswith("GitHub operation failed"):
                # Raw external errors can contain repository content or credentials.
                detail = "GitHub operation failed"
            raise Blocked(f"pinned controller could not read the ledger: {detail}") from None

    def read_recovery_ledger(
        self, controller: ModuleType, source: Path, head: str
    ) -> dict[str, Any]:
        lifecycle = self.helper("ledger", "lifecycle-state", "--repo", self.args.repo,
                                "--pr", str(self.args.pr))
        if lifecycle.get("state") not in ("active", "ended") or (lifecycle.get("run") or {}).get("id") != self.state["run_id"]:
            raise Blocked("PR-wide lifecycle no longer authorizes this pinned run; do not replace its controls or budget")
        # Loading a diagnostic must not create __pycache__ in preserved evidence.
        exec(compile(source.read_bytes(), str(source), "exec"), controller.__dict__)
        rows = controller._issue_comments(self.args.repo, self.args.pr)
        runs = controller._run_records(rows)
        if not runs or runs[-1]["run_id"] != self.state["run_id"]:
            raise Blocked("authenticated active run differs; reconcile the ledger")
        run = runs[-1]
        config = self.state["config"]
        if (
            run["base"] != self.state["base"]
            or run["start_head"] != self.state["start_head"]
            or run["tier"] != config["tier"]
            or run["sequence"] != [
                "gemini" if e.strip() == "antigravity" else e.strip()
                for e in self.plan().split(",")
            ]
            or run["plan_mode"] != config["mode"]
        ):
            raise Blocked("checkpoint and authenticated run identity disagree")
        return {
            **controller._sequence_decision(rows, run, head),
            "end": controller._run_end(rows, run["run_id"]),
            "started_at": next(row["created_at"] for row in rows if row["id"] == run["comment_id"]),
        }

    def recovery_workers(self) -> list[int]:
        """Read-only probe; uncertainty is never evidence of a stopped worker."""
        if sys.platform == "darwin":
            return self.darwin_recovery_workers()
        if not sys.platform.startswith("linux"):
            raise Blocked("recovery process evidence is unsupported on this platform")
        proc = Path("/proc")
        if not (proc / "self/environ").is_file():
            raise Blocked("recovery requires readable Linux /proc process evidence")
        ancestors = {os.getpid()}
        parent = os.getppid()
        while parent > 0 and parent not in ancestors:
            ancestors.add(parent)
            try:
                status = (proc / str(parent) / "status").read_text()
                parent = int(re.search(r"^PPid:\s+(\d+)$", status, re.M).group(1))  # type: ignore[union-attr]
            except (OSError, AttributeError, ValueError) as error:
                raise Blocked("cannot identify recovery process ancestors") from error
        found = []
        unreadable = []
        started_at = getattr(self, "recovery_run_started_at", None)
        for entry in proc.iterdir():
            if not entry.name.isdigit() or int(entry.name) in ancestors:
                continue
            try:
                if entry.stat().st_uid != os.getuid():
                    continue
                try:
                    exited = linux_process_exited(entry)
                except (OSError, ValueError):
                    pass  # Unknown state is not exit; the checks below decide.
                else:
                    if exited is True:
                        continue
                    if exited is None:
                        raise PermissionError("exited leader cannot identify its threads")
                fields = (entry / "environ").read_bytes().split(b"\0")
                env = dict(field.split(b"=", 1) for field in fields if b"=" in field)
                result = os.fsdecode(env.get(b"AGENT_LOOP_REVIEW_RESULT_FILE", b""))
                cwd = (entry / "cwd").resolve()
                if (
                    env.get(b"ACTIVELOOM_RUN_ID") == self.state["run_id"].encode()
                    or result.startswith(str(self.directory) + os.sep)
                    or cwd.is_relative_to(self.state["config"]["worktree"])
                ):
                    found.append(int(entry.name))
            except (FileNotFoundError, ProcessLookupError):
                continue  # Process exited during the probe.
            except PermissionError:
                # A non-dumpable process, such as a key agent, hides both fields.
                # Workers start after the run, each in a new session, and a
                # process cannot join an older session, so a hidden process
                # that predates the run, or whose session leader does, is not
                # a worker. An older ancestor proves nothing here: an orphaned
                # worker can be adopted by a long-lived subreaper.
                if started_at is not None:
                    try:
                        _, session, created = linux_process_stat(entry)
                        if created + 60 < started_at:
                            continue
                        if session != int(entry.name) and (
                            linux_process_stat(proc / str(session))[2] + 60 < started_at
                        ):
                            continue
                    except FileNotFoundError:
                        if not entry.is_dir():
                            continue  # Process exited during the probe.
                    except (OSError, ValueError):
                        pass
                try:
                    name = (entry / "comm").read_text(errors="replace").strip()
                except OSError:
                    name = "unknown"
                unreadable.append(f"{entry.name} ({name})")
        if unreadable:
            raise Blocked(
                "process evidence is unreadable for PID "
                + ", ".join(sorted(unreadable))
                + "; a hidden process is excluded only when it or its session"
                " leader predates the run; stop each listed process, or the"
                " session that started it, then rerun --diagnose"
            )
        return sorted(found)

    def darwin_recovery_workers(self) -> list[int]:
        try:
            rows = command(["/bin/ps", "-axo", "pid=,ppid=,uid=,stat="])
            processes = {}
            for row in rows.splitlines():
                fields = row.split()
                pid, parent, uid = map(int, fields[:3])
                processes[pid] = (parent, uid, fields[3])
            ancestors = {os.getpid()}
            parent = os.getppid()
            while parent > 0 and parent not in ancestors:
                ancestors.add(parent)
                parent = processes[parent][0]
        except (OSError, ValueError, KeyError, IndexError, subprocess.TimeoutExpired):
            raise Blocked("cannot identify recovery process owners and ancestors") from None
        found = []
        unreadable = []
        started_at = getattr(self, "recovery_run_started_at", None)
        for pid, (parent, uid, status) in processes.items():
            if uid != os.getuid() or pid in ancestors or status.startswith("Z"):
                continue
            reason = "working directory unreadable"
            try:
                cwd = darwin_process_cwd(pid)
                if cwd.is_relative_to(self.state["config"]["worktree"]):
                    found.append(pid)
                    continue
                reason = "environment hidden"
                try:
                    env = darwin_process_environment(pid)
                except OSError:
                    # Workers start in new sessions and cannot join an older
                    # desktop session. Check the leader rather than this PID:
                    # desktop services can spawn new helpers after review starts.
                    # The minute margin accommodates small clock skew.
                    if started_at is not None:
                        if darwin_process_started_at(pid) + 60 < started_at:
                            continue
                        session = os.getsid(pid)
                        if session != pid and darwin_process_started_at(session) + 60 < started_at:
                            continue
                        # Diagnosis holds the runner lock, so the runner has
                        # exited and its workers were reparented to launchd.
                        # Every ancestor of a worker's descendant below launchd
                        # therefore started after the run; a live older
                        # ancestor proves another session's lineage.
                        ancestor, walked = parent, {pid}
                        while ancestor > 1 and ancestor not in walked and ancestor in processes:
                            if darwin_process_started_at(ancestor) + 60 < started_at:
                                break
                            walked.add(ancestor)
                            ancestor = processes[ancestor][0]
                        else:
                            ancestor = 0
                        if ancestor > 1:
                            continue
                    # SIP hides Apple service environments. Only launchd-owned,
                    # kernel-verified protected services outside the worktree are
                    # exempt; shells, interpreters and reviewer binaries are not.
                    if parent == 1 and darwin_protected_service(pid):
                        continue
                    # A session helper such as Claude Code's caffeinate is a
                    # child of this probe's own ancestry. Workers are children of
                    # their runner, or launchd once orphaned, so they never are.
                    if parent != 1 and parent in ancestors and darwin_session_helper(pid):
                        continue
                    raise
                result = os.fsdecode(env.get(b"AGENT_LOOP_REVIEW_RESULT_FILE", b""))
                if (
                    env.get(b"ACTIVELOOM_RUN_ID") == self.state["run_id"].encode()
                    or result.startswith(str(self.directory) + os.sep)
                    or cwd.is_relative_to(self.state["config"]["worktree"])
                ):
                    found.append(pid)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    continue
                except PermissionError:
                    pass
                try:
                    name = darwin_process_executable(pid).name
                except OSError:
                    name = "unknown"
                unreadable.append((pid, f"{pid} ({name}: {reason})"))
        if unreadable:
            raise Blocked(
                "process evidence is unreadable for PID "
                + ", ".join(label for _, label in sorted(unreadable))
                + "; a hidden process is excluded only when it, its session leader"
                " or a live ancestor predates the run, or it is a verified Apple"
                " service; stop each listed process, or the app or session that"
                " started it, then rerun --diagnose"
            )
        return sorted(found)

    def recovery_files(self) -> dict[str, str]:
        files = {}
        for path in sorted(self.directory.rglob("*")):
            relative = str(path.relative_to(self.directory))
            if path.is_symlink():
                raise Blocked("recovery evidence contains a symlink; preserve and reconcile it")
            if (
                path.is_file()
                and relative not in ("runner.lock", "abort.json")
                and not relative.startswith(".abort-staging/")
            ):
                files[relative] = digest(path)
        return files

    def diagnose_recovery(self) -> dict[str, Any]:
        if self.state.get("version") != 2 or not re.fullmatch(
            r"[0-9a-f]{64}", self.state.get("run_id") or ""
        ):
            raise Blocked("recovery requires a version 2 checkpoint with a recorded run identity")
        if Path.cwd().resolve() != Path(self.state["config"]["worktree"]).resolve():
            raise Blocked("run recovery from the original review worktree root")
        if not self.state.get("control_hashes"):
            raise Blocked("checkpoint has no pinned control provenance")
        self.verify_control()
        head = self.boundary()
        ledger = self.recovery_ledger(head)
        if sys.platform == "darwin" or sys.platform.startswith("linux"):
            try:
                started = datetime.fromisoformat(ledger["started_at"].replace("Z", "+00:00"))
                if started.tzinfo is None:
                    raise ValueError("run timestamp has no timezone")
                self.recovery_run_started_at = started.timestamp()
            except (KeyError, TypeError, ValueError, AttributeError):
                raise Blocked("authenticated run creation time is unavailable") from None
        blockers = []
        workers = self.recovery_workers()
        if workers:
            blockers.append("worker may still be running; reconcile listed processes before abort")
        attempts = self.state.get("attempts", [])
        pending = self.state.get("pending")
        if pending and pending.get("phase") != "prepared" and not any(
            a.get("attempt_id") == pending.get("attempt_id") for a in attempts
        ):
            blockers.append("pending worker identity is missing; mutation outcome is uncertain")
        for attempt in attempts:
            if (
                type(attempt.get("exit_status")) is not int
                and attempt.get("cleanup_completed") is not True
            ):
                blockers.append("worker exit is unknown; mutation outcome is uncertain")
            group = attempt.get("process_group")
            if group is not None:
                if type(group) is not int or group <= 0:
                    blockers.append("invalid worker process group")
                else:
                    try:
                        os.killpg(group, 0)
                    except ProcessLookupError:
                        pass
                    except PermissionError:
                        blockers.append("worker group probe denied; reconcile before abort")
                    else:
                        blockers.append("worker process group still exists; reconcile before abort")
            elif attempt.get("failure_reason") == "cleanup_denied":
                blockers.append("worker cleanup is unproven; reconcile before abort")
        if self.state.get("finishing"):
            blockers.append("terminal mutation is pending; finish its reconciliation first")
        if ledger.get("end") and ledger["end"]["outcome"] != "aborted":
            blockers.append("run already ended with a different outcome")
        with tempfile.TemporaryDirectory(prefix="review-recovery-") as temp:
            folder = Path(temp)
            self.threads(folder / "threads.json")
            self.comments(folder / "comments.json")
            comments = read(folder / "comments.json")
            # Only our exact abort marker may appear after a lost POST response.
            marker = f"<!-- local-review-run-end:v1 id={self.state['run_id']} outcome=aborted head={head} -->"
            terminal_body = (
                f"{marker}\n\nReview aborted at `{head[:12]}`. "
                "This run does not establish convergence."
            )
            comments = [row for row in comments if row.get("body") not in (marker, terminal_body)
                        or row.get("author") != self.state["actor"]]
            snapshot = {
                "run_id": self.state["run_id"], "head": head,
                "checkpoint_head": self.state["head"],
                "files": self.recovery_files(),
                "ledger": {k: v for k, v in ledger.items() if k != "end"},
                "threads": read(folder / "threads.json"), "comments": comments,
            }
        if self.boundary() != head:
            raise Blocked("head changed during diagnosis; rerun --diagnose")
        return {"snapshot": snapshot, "evidence_sha256": json_digest(snapshot),
                "workers": workers, "blockers": blockers, "end": ledger.get("end")}

    def abort_run(self, evidence: str) -> dict[str, Any]:
        report = self.diagnose_recovery()
        if report["blockers"]:
            raise Blocked("; ".join(report["blockers"]))
        path = self.directory / "abort.json"
        existing = read(path) if path.exists() else None
        if existing is not None and (
            not isinstance(existing, dict)
            or existing.get("version") != 1
            or existing.get("phase") not in ("prepared", "aborted")
            or not isinstance(existing.get("snapshot"), dict)
            or json_digest(existing["snapshot"]) != existing.get("evidence_sha256")
        ):
            raise Blocked("abort receipt is malformed; preserve it for reconciliation")
        if existing is not None and (existing["phase"] == "aborted" or report["end"]):
            # The authenticated marker ended the run. Later PR conversation and
            # commits are not evidence about the preserved checkpoint.
            saved, live, end = existing.get("snapshot"), report["snapshot"], report["end"]
            if existing["evidence_sha256"] != evidence:
                raise Blocked("abort receipt records a different evidence digest; repeat --abort-run with the digest in abort.json")
            if (
                not isinstance(saved, dict)
                or json_digest(saved) != evidence
                or any(
                    saved.get(key) != live[key]
                    for key in ("run_id", "checkpoint_head", "files")
                )
                or not end
                or end["outcome"] != "aborted"
                or end["head"] != saved["head"]
            ):
                raise Blocked("abort receipt conflicts with authenticated terminal evidence")
            if existing["phase"] == "prepared":
                existing["phase"] = "aborted"
                save(path, existing, staging=self.directory / ".abort-staging")
            return existing
        if evidence != report["evidence_sha256"]:
            raise Blocked("recovery evidence changed; rerun --diagnose and inspect before authorizing abort")
        receipt = {"version": 1, "phase": "prepared", "evidence_sha256": evidence,
                   "snapshot": report["snapshot"]}
        if existing is not None:
            if existing.get("evidence_sha256") != evidence or existing.get("snapshot") != report["snapshot"]:
                # A fresh digest explicitly authorizes the new live evidence,
                # but never permits replacement of the preserved checkpoint.
                if any(existing["snapshot"].get(key) != report["snapshot"][key]
                       for key in ("run_id", "checkpoint_head", "files")):
                    raise Blocked("abort intent conflicts with preserved checkpoint files; preserve it for reconciliation")
                history = self.directory / ".abort-staging" / ("intent-" + existing["evidence_sha256"] + ".json")
                if history.exists() and read(history) != existing:
                    raise Blocked("saved abort intent history conflicts; preserve it for reconciliation")
                save(history, existing, staging=self.directory / ".abort-staging")
                save(path, receipt, staging=self.directory / ".abort-staging")
        else:
            if report["end"]:
                raise Blocked("run ended outside this recovery; reconcile before abort")
            save(path, receipt, staging=self.directory / ".abort-staging")
        self.helper("controller", "finish-run", *self.scope(report["snapshot"]["head"]),
                    "--run-id", self.state["run_id"], "--outcome", "aborted")
        receipt["phase"] = "aborted"
        save(path, receipt, staging=self.directory / ".abort-staging")
        return receipt

    def verify_control(self) -> None:
        for name, expected in self.state.get("control_hashes", {}).items():
            if digest(self.control / name) != expected:
                raise Blocked(
                    "pinned controller or launcher changed; reconcile, do not relaunch"
                )

    def ledger_gh(self, args: list[str]) -> str:
        """Read the PR ledger through the helper, which keeps a silent PR local."""
        self.verify_control()
        return command(
            ["node", str(self.control / "review-ledger.js"), "local-gh",
             "--repo", self.args.repo, "--pr", str(self.args.pr), "--", *args]
        )

    def helper(self, name: str, *args: str) -> dict[str, Any]:
        self.verify_control()
        executable = (
            ["node", str(self.control / "review-ledger.js")]
            if name == "ledger"
            else [sys.executable, "-I", str(self.control / "local-review-handoff.py")]
        )
        value = json.loads(command([*executable, *args]))
        if not isinstance(value, dict):
            raise Blocked("helper did not return an object")
        return value

    def scope(self, head: str) -> list[str]:
        return ["--repo", self.args.repo, "--pr", str(self.args.pr), "--head", head]

    def boundary(self) -> str:
        if command(["git", "status", "--porcelain"]):
            raise Blocked("review worktree is dirty; preserve and reconcile it")
        head = command(["git", "rev-parse", "HEAD"])
        pr = json.loads(
            command(
                [
                    "gh",
                    "pr",
                    "view",
                    str(self.args.pr),
                    "--repo",
                    self.args.repo,
                    "--json",
                    "headRefOid,headRefName,headRepository,author,state,isDraft",
                ]
            )
        )
        actor = command(["gh", "api", "user", "--jq", ".login"])
        if (
            pr["state"] != "OPEN"
            or not pr["isDraft"]
            or pr["headRepository"]["nameWithOwner"] != self.args.repo
            or pr["author"]["login"] != actor
            or command(
                [
                    "gh",
                    "repo",
                    "view",
                    "--json",
                    "nameWithOwner",
                    "--jq",
                    ".nameWithOwner",
                ]
            )
            != self.args.repo
        ):
            raise Blocked("requires a self-authored, same-repository open draft PR")
        remote = command(
            [
                "git",
                "ls-remote",
                "--exit-code",
                "origin",
                "refs/heads/" + pr["headRefName"],
            ]
        ).split()[0]
        if not head == remote == pr["headRefOid"]:
            raise Blocked("local, remote, and PR heads disagree")
        if self.state and actor != self.state["actor"]:
            raise Blocked("authenticated actor changed")
        return head

    def repository_root(self) -> Path:
        return Path(command(["git", "rev-parse", "--show-toplevel"])).resolve()

    def target_revision(self) -> str:
        """Pin the live tip of the PR's base branch as the policy revision.

        GitHub's ``baseRefOid`` is refreshed lazily and can trail the base
        branch by several merges, which hides a validation contract that has
        already landed there. Resolve the branch tip from the remote instead
        and fetch it so ``git ls-tree`` can read the contract locally.
        """
        branch = command(
            [
                "gh",
                "pr",
                "view",
                str(self.args.pr),
                "--repo",
                self.args.repo,
                "--json",
                "baseRefName",
                "--jq",
                ".baseRefName",
            ]
        )
        revision = command(
            ["git", "ls-remote", "--exit-code", "origin", "refs/heads/" + branch]
        ).split()[0]
        command(["git", "fetch", "--quiet", "--no-tags", "origin", revision])
        return revision

    def merge_base(self, target: str, head: str) -> str:
        return command(["git", "merge-base", target, head])

    def threads(self, path: Path) -> list[int]:
        owner, name = self.args.repo.split("/")
        query = """query($owner:String!,$name:String!,$number:Int!,$endCursor:String){
          repository(owner:$owner,name:$name){pullRequest(number:$number){
            reviewThreads(first:100,after:$endCursor){
              nodes{id isResolved repository{nameWithOwner} pullRequest{number}
                comments(first:100){nodes{databaseId body createdAt author{login}} pageInfo{hasNextPage}}}
              pageInfo{hasNextPage endCursor}}}}}"""
        pages = json.loads(
            self.ledger_gh(
                [
                    "api",
                    "graphql",
                    "--paginate",
                    "--slurp",
                    "-f",
                    "query=" + query,
                    "-f",
                    "owner=" + owner,
                    "-f",
                    "name=" + name,
                    "-F",
                    f"number={self.args.pr}",
                ]
            )
        )
        ids: list[int] = []
        for page in pages:
            for thread in page["data"]["repository"]["pullRequest"]["reviewThreads"][
                "nodes"
            ]:
                if thread["comments"]["pageInfo"]["hasNextPage"]:
                    raise Blocked(
                        "thread exceeds export limit; reconcile with a complete export"
                    )
                ids.extend(c["databaseId"] for c in thread["comments"]["nodes"])
        save(path, pages)
        return ids

    def comments(self, path: Path) -> None:
        save(
            path,
            [
                row
                for row in self.issue_comments()
                if not row["body"].lstrip().startswith("<!-- local-review-telemetry:")
            ],
        )

    def dco(self, head: str) -> None:
        if not self.state["config"]["require_dco"]:
            return
        for sha in command(
            ["git", "rev-list", "--no-merges", f"{self.state['base']}..{head}"]
        ).splitlines():
            if not re.search(
                r"^Signed-off-by: .+ <.+@.+>$",
                command(["git", "show", "-s", "--format=%B", sha]),
                re.M,
            ):
                raise Blocked(
                    f"DCO sign-off missing on {sha}; no history rewrite is authorized"
                )

    def validation_contract(self, revision: str) -> dict[str, Any] | None:
        """Load the consumer contract from the trusted target revision."""
        entry = subprocess.run(
            [
                "git",
                "ls-tree",
                "-z",
                "--full-tree",
                revision,
                "--",
                VALIDATION_CONTRACT,
            ],
            capture_output=True,
            timeout=120,
        )
        if entry.returncode:
            raise Blocked("git operation failed while locating validation contract")
        if not entry.stdout:
            return None
        try:
            metadata, path = entry.stdout.removesuffix(b"\0").split(b"\t", 1)
            mode, kind, object_id = metadata.split(b" ", 2)
        except ValueError as error:
            raise Blocked("git returned malformed validation contract metadata") from error
        if (
            path != VALIDATION_CONTRACT.encode()
            or kind != b"blob"
            or not mode.startswith(b"100")
            or not re.fullmatch(rb"[0-9a-f]{40,64}", object_id)
        ):
            raise Blocked("validation contract must be a regular file in the base")
        blob = subprocess.run(
            ["git", "cat-file", "blob", object_id.decode()],
            capture_output=True,
            timeout=120,
        )
        if blob.returncode:
            raise Blocked("git operation failed while reading validation contract")
        parsed = parse_validation_contract(blob.stdout)
        return {
            "mode": "contract-v1",
            "path": VALIDATION_CONTRACT,
            "policy_revision": revision,
            "manifest_sha256": hashlib.sha256(blob.stdout).hexdigest(),
            "contract": parsed,
            "base_environment": {
                name: os.environ[name]
                for name in VALIDATION_BASE_ENVIRONMENT
                if name in os.environ
            },
        }

    def changed_paths(self, base: str, head: str) -> list[str]:
        result = subprocess.run(
            [
                "git",
                "diff",
                "--no-renames",
                "--name-only",
                "-z",
                f"{base}...{head}",
            ],
            capture_output=True,
            timeout=120,
        )
        if result.returncode:
            raise Blocked("git operation failed while resolving validation gates")
        try:
            return [
                item.decode("utf-8")
                for item in result.stdout.split(b"\0")
                if item
            ]
        except UnicodeDecodeError as error:
            raise Blocked("validation gate paths must be UTF-8") from error

    def resolved_validation(
        self, head: str, gate_order: list[str] | None = None
    ) -> dict[str, Any]:
        validation = self.state["config"].get("validation")
        if not validation:
            return {
                "mode": "legacy",
                "gates": [],
                "commands": [
                    {
                        "argv": shlex.split(check),
                        "environment": dict(os.environ),
                    }
                    for check in self.state["config"]["checks"]
                ],
            }
        contract = validation["contract"]
        fallback = contract["fallback_gate"]
        paths = self.changed_paths(self.state["base"], head)
        selected: list[str] = []
        unmatched = not paths
        # Checkpoints sort mapping keys; select in that order so a resume matches.
        for name, gate in sorted(contract["gates"].items()):
            if name == fallback:
                continue
            if gate["always"]:
                selected.append(name)
                continue
            if any(
                validation_path_matches(path, pattern)
                for path in paths
                for pattern in gate["paths"]
            ):
                selected.append(name)
        for path in paths:
            if not any(
                validation_path_matches(path, pattern)
                for name, gate in contract["gates"].items()
                if name != fallback and not gate["always"]
                for pattern in gate["paths"]
            ):
                unmatched = True
                break
        if unmatched:
            selected.append(fallback)
        if gate_order is not None:
            if not all(isinstance(name, str) for name in gate_order) or sorted(
                gate_order
            ) != sorted(selected):
                raise Blocked("saved validation gates do not match selected gates")
            selected = gate_order
        commands: list[dict[str, Any]] = []
        seen: dict[str, int] = {}
        for name in selected:
            gate = contract["gates"][name]
            environment = {
                **validation["base_environment"],
                **gate["environment"],
            }
            for argv in gate["commands"]:
                identity = json_digest([argv, environment])
                if identity in seen:
                    commands[seen[identity]]["gates"].append(name)
                    continue
                seen[identity] = len(commands)
                commands.append(
                    {
                        "argv": argv,
                        "environment": environment,
                        "gates": [name],
                    }
                )
        return {
            "mode": validation["mode"],
            "gates": selected,
            "commands": commands,
            "manifest_sha256": validation["manifest_sha256"],
            "changed_paths_sha256": json_digest(paths),
            "environment_sha256": json_digest(
                [command["environment"] for command in commands]
            ),
        }

    def validation_receipt_matches(
        self, saved: Any, expected: dict[str, Any]
    ) -> bool:
        if validation_receipt_identity(saved) == validation_receipt_identity(expected):
            return True
        if not isinstance(saved, dict) or not isinstance(saved.get("gates"), list):
            return False
        if saved.get("gates") == expected.get("gates"):
            return False
        if not self.state or not self.state.get("config", {}).get("validation"):
            return False
        try:
            historical = self.resolved_validation(expected["head"], saved["gates"])
        except Blocked:
            return False
        return validation_receipt_identity(saved) == validation_receipt_identity(
            {**expected, "environment_sha256": historical["environment_sha256"]}
        )

    def initialize(self) -> None:
        if Path.cwd().resolve() != self.repository_root():
            raise Blocked("run the review chain from the repository worktree root")
        head = self.boundary()
        base = command(["git", "rev-parse", "--verify", self.args.base + "^{commit}"])
        legacy_checkpoint = bool(
            self.state
            and "validation_policy_revision" not in self.state["config"]
        )
        if legacy_checkpoint:
            policy_revision = None
            validation = None
        elif self.state:
            policy_revision = self.state["config"]["validation_policy_revision"]
            validation = self.validation_contract(policy_revision)
        else:
            policy_revision = self.target_revision()
            if self.merge_base(policy_revision, head) != base:
                raise Blocked("--base must equal the pull request merge base")
            validation = self.validation_contract(policy_revision)
        checks = self.args.check or []
        if not legacy_checkpoint and validation and checks:
            raise Blocked(
                f"{VALIDATION_CONTRACT} exists in the pinned target policy; remove --check"
            )
        if not legacy_checkpoint and not validation and not checks:
            raise Blocked(
                f"no {VALIDATION_CONTRACT} exists in the pinned target policy; pass --check"
            )
        config: dict[str, Any] = {
            "repo": self.args.repo,
            "pr": self.args.pr,
            "worktree": str(Path.cwd()),
            "tier": self.args.tier,
            "author": self.args.author,
            "trigger": self.args.trigger,
            "mode": "chain" if self.args.chain else "cycle",
            "plan": self.args.chain or self.args.cycle,
            "checks": checks,
            "base_argument": self.args.base,
            "require_dco": self.args.require_dco
            or Path(".github/workflows/dco.yml").is_file(),
        }
        if validation:
            config["validation"] = validation
        if policy_revision is not None:
            config["validation_policy_revision"] = policy_revision
        # Added only when set, so a checkpoint written before the flag existed
        # still resumes with the same arguments.
        scope_decision = getattr(self.args, "scope_decision", None)
        if scope_decision:
            config["scope_decision"] = scope_decision
        decided_by = getattr(self.args, "scope_decided_by", None)
        if decided_by:
            config["scope_decided_by"] = decided_by
        if getattr(self.args, "order_source", None) == "profile":
            config["order_source"] = "profile"
            config["exclude"] = list(getattr(self.args, "exclude", None) or [])
        if getattr(self.args, "restart", False):
            config["restart"] = True
        if getattr(self.args, "restart_aborted", None):
            config["restart_aborted"] = self.args.restart_aborted
        # `restart_aborted` sets `resume` itself when its checkpoint already exists.
        replaced = (
            never_started(self.state)
            and self.state.get("config") != config
            and (not self.args.resume or bool(getattr(self.args, "restart_aborted", None)))
        )
        if self.state and not replaced:
            if self.state.get("version") not in (1, 2):
                raise Blocked("unsupported checkpoint version")
            adopt_scope = {
                key: config[key]
                for key in ("scope_decision", "scope_decided_by")
                if self.args.resume
                and self.state.get("run_id") is None
                and key in config
                and key not in self.state["config"]
            }
            # Compare in memory: a resume this method goes on to reject must
            # not leave an adopted decision behind in the checkpoint.
            recorded = {**self.state["config"], **adopt_scope}
            if not self.args.resume or recorded != config:
                raise Blocked(
                    "checkpoint exists; use --resume with the same plan, tier, and gates"
                )
            self.verify_control()
            migration = getattr(self.args, "migrate_controller", None)
            if migration:
                self.migrate(migration)
            if (
                digest(Path(__file__))
                != self.state["control_hashes"]["review-chain-runner.py"]
            ):
                raise Blocked(
                    "runner version changed; deliberate checkpoint migration required: "
                    "from the original review worktree, run a clean checkout's runner "
                    "with the original arguments plus --resume --migrate-controller "
                    "<that checkout's HEAD sha>"
                )
            if adopt_scope:
                self.state["config"].update(adopt_scope)
                self.persist()
            return
        if self.args.resume and not replaced:
            raise Blocked("no checkpoint to resume")
        if config.get("order_source") == "profile":
            # Reject an invalid cycle before an immutable checkpoint makes
            # correcting it impossible. Only start-run reserves or draws.
            source = Path(__file__).with_name("local-review-handoff.py")
            controller = ModuleType("profile_handoff")
            controller.__file__ = str(source)
            exec(compile(source.read_bytes(), str(source), "exec"), controller.__dict__)
            try:
                request = argparse.Namespace(**vars(self.args))
                request.exclude = [controller._exclusion(item) for item in config["exclude"]]
                controller._plan_order(request, request.cycle, "cycle", None, False)
            except (argparse.ArgumentTypeError, controller.HandoffError) as error:
                raise Blocked(str(error)) from error
        # No checkpoint means no worker was launched. Rebuild a partial
        # snapshot left by failed initialization, without following symlinks.
        if self.control.is_symlink():
            raise Blocked("control directory cannot be a symlink")
        self.control.mkdir(mode=0o700, exist_ok=True)
        source = Path(__file__).resolve().parent
        names = control_names(source)
        for name in OPTIONAL_CONTROL_FILES:
            if name not in names:
                (self.control / name).unlink(missing_ok=True)
        for name in names:
            digest(source / name)
            if (self.control / name).is_symlink():
                raise Blocked("control file cannot be a symlink")
            shutil.copyfile(source / name, self.control / name)
        auth = Path(self.args.authorization_file).read_text().strip()
        if not auth or "<!-- local-review-" in auth:
            raise Blocked(
                "authorization must be nonempty public-safe text, without markers"
            )
        (self.directory / "authorization.txt").write_text(auth)
        os.chmod(self.directory / "authorization.txt", 0o600)
        self.state = {
            "version": 2,
            "config": config,
            "base": base,
            "head": head,
            "start_head": head,
            "actor": command(["gh", "api", "user", "--jq", ".login"]),
            "control_hashes": {n: digest(self.control / n) for n in names},
            "run_id": None,
            "pending": None,
            "completed": [],
            "attempts": [],
            "installation_revision": head,
            "status": "prepared",
        }
        self.persist()

    def migrate(self, revision: str) -> None:
        """Explicitly adopt committed controller bytes, retaining every old file."""
        if self.state.get("migrations", [{}])[-1].get("revision") == revision:
            return
        version = self.state["version"]
        if version not in (1, 2):
            raise Blocked("unsupported checkpoint migration")
        pending = self.state.get("pending")
        if version == 2 and pending and pending["phase"] != "returned":
            raise Blocked("controller migration requires a known returned worker")
        source = Path(__file__).resolve().parent
        root = command(["git", "-C", str(source), "rev-parse", "--show-toplevel"])
        if (
            not re.fullmatch(r"[0-9a-f]{40}", revision)
            or command(["git", "-C", root, "rev-parse", "HEAD"]) != revision
            or command(["git", "-C", root, "status", "--porcelain"])
        ):
            raise Blocked(
                "migration requires a clean checkout at the explicitly verified controller commit"
            )
        head = self.boundary()
        if head != self.state["head"]:
            attempts = [
                a for a in self.state.get("attempts", [])
                if pending and a["attempt_id"] == pending.get("attempt_id")
            ]
            if (
                not pending or pending["phase"] != "returned"
                or pending["before"] != self.state["head"]
                or len(attempts) != 1 or attempts[0].get("phase") != "returned"
                or attempts[0].get("exit_status") != 0
            ):
                raise Blocked("reconcile the pending review head before migration")
            candidate = self.helper(
                "ledger", "validate-result", "--head", head,
                "--engine", pending["engine"], "--round", str(pending["round"]),
                "--base", self.state["base"], "--before", pending["before"],
                "--result-file", str(self.directory / pending["folder"] / "result.json"),
            )
            if candidate["status"] != "changed":
                raise Blocked("migration requires a completed changed candidate at the live head")
        backup = self.directory / ("state-v1.json" if version == 1 else f"state-v2-{revision}.json")
        if not backup.exists():
            save(backup, self.state)
        elif read(backup) != self.state:
            raise Blocked("existing migration snapshot differs; reconcile it")
        replacement = self.directory / ("control-" + revision)
        if replacement.is_symlink():
            raise Blocked("migration control directory cannot be a symlink")
        replacement.mkdir(mode=0o700, exist_ok=True)
        names = control_names(source)
        for name in names:
            expected = digest(source / name)
            target = replacement / name
            if target.exists() or target.is_symlink():
                if digest(target) != expected:
                    raise Blocked("partial migration snapshot changed")
            else:
                shutil.copyfile(source / name, target)
        migration = {
            "revision": revision,
            "prior_state": backup.name,
            "prior_state_sha256": digest(backup),
            "prior_control": self.control.name,
            "prior_control_hashes": self.state["control_hashes"],
        }
        self.control = replacement
        self.state.update(
            version=2,
            control_directory=replacement.name,
            control_hashes={name: digest(replacement / name) for name in names},
            migrations=[*self.state.get("migrations", []), migration],
        )
        if version == 1:
            self.state.update(attempts=[], installation_revision=self.state["head"])
        self.persist()

    def prepare_installation(self) -> None:
        """Own prompt bytes independently of review edits and global skill links."""
        directory = self.directory / "installation"
        if (
            getattr(self.args, "repair_installation", False)
            and not self.installation_repaired
        ):
            if directory.is_symlink():
                raise Blocked("review installation cannot be a symlink")
            if directory.exists():
                preserved = self.directory / (
                    "installation-preserved-" + uuid.uuid4().hex
                )
                directory.rename(preserved)
                self.state.setdefault("installation_history", []).append(
                    {
                        "directory": preserved.name,
                        "installation": self.state.get("installation"),
                    }
                )
            self.state.pop("installation", None)
            self.persist()
            self.installation_repaired = True
        if "installation" in self.state:
            return
        if directory.is_symlink():
            raise Blocked("review installation cannot be a symlink")
        directory.mkdir(mode=0o700, exist_ok=True)
        native = directory / "native"
        if native.exists():
            raise Blocked(
                f"partial review installation requires inspection: {native}; "
                "--resume --repair-installation preserves it and rebuilds at the original pin"
            )
        native.mkdir(mode=0o700)
        revision = self.state["installation_revision"]
        roots = [
            ".codex" if e == "codex" else ".claude"
            for e in self.engines()
            if e != "gemini"
        ]
        files: dict[str, str] = {}
        if roots:
            try:
                archive = subprocess.check_output(
                    ["git", "archive", revision, *roots],
                    timeout=120,
                    stderr=subprocess.PIPE,
                )
            except subprocess.SubprocessError as error:
                raise Blocked(
                    f"cannot archive selected review harnesses {', '.join(roots)} at {revision}; "
                    "verify the installed harnesses, then use --resume --repair-installation"
                ) from error
            with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
                for member in tar:
                    relative = Path(member.name)
                    if (
                        relative.is_absolute()
                        or ".." in relative.parts
                        or relative.parts[0] not in roots
                    ):
                        raise Blocked("unsafe path in review installation")
                    target = native / relative
                    if member.isdir():
                        target.mkdir(parents=True, exist_ok=True)
                    elif member.isfile():
                        data = tar.extractfile(member)
                        assert data
                        target.parent.mkdir(parents=True, exist_ok=True)
                        target.write_bytes(data.read())
                        target.chmod(member.mode & 0o755)
                        files[member.name] = digest(target)
                    else:
                        raise Blocked(
                            f"review installation requires regular files: {member.name}"
                        )
        manifest = directory / "manifest.json"
        for root in roots:
            required = [
                "REVIEW_WORKFLOW.md",
                "references/local-review-ledger.md",
                "skills/critique/scripts/review-ledger.js",
                "skills/critique/scripts/review-ledger.version",
                "skills/critique/scripts/review-ledger.integrity",
                "skills/critique/scripts/package.json",
                *[
                    f"skills/{skill}/SKILL.md"
                    for skill in ("deepcritique", "critique", "refactorpass")
                ],
            ]
            for name in required:
                if f"{root}/{name}" not in files:
                    raise Blocked(f"review installation is incomplete: {root}/{name}")
        save(manifest, {"revision": revision, "files": files})
        self.state["installation"] = {
            "revision": revision,
            "manifest_sha256": digest(manifest),
        }
        self.persist()

    def engines(self) -> list[str]:
        return plan_engines(self.plan())

    def plan(self) -> str:
        """The run's order: a profile start can realize another than the one requested."""
        return str(self.state.get("sequence") or self.state["config"]["plan"])

    def environment(self, engine: str) -> dict[str, str]:
        env = launcher_environment()
        installation = self.directory / "installation"
        env.update(
            ACTIVELOOM_INSTALLATION_MANIFEST=str(installation / "manifest.json"),
            ACTIVELOOM_INSTALLATION_SHA256=self.state["installation"][
                "manifest_sha256"
            ],
            GH_REPO=self.args.repo,
        )
        settings = self.selected_settings(engine)
        env.update(
            ACTIVELOOM_REVIEW_MODEL=settings["model"],
            ACTIVELOOM_REVIEW_EFFORT=settings["effort"],
        )
        if engine == "gemini":
            checkout = installation / "agy"
            pin_file = self.control / "agy-surface.sha"
            if pin_file.exists() or pin_file.is_symlink():
                digest(pin_file)
                match = re.fullmatch(r"([0-9a-f]{40})\s*", pin_file.read_text())
            else:
                # A checkpoint snapshotted before the pin moved into its own
                # file keeps it inline in its pinned launcher.
                match = re.search(
                    r'^agy_surface_sha="([0-9a-f]{40})"$',
                    (self.control / LAUNCHERS[engine]).read_text(),
                    re.M,
                )
            if not match:
                raise Blocked("Agy launcher lacks a trusted surface pin")
            if not checkout.exists():
                command(["git", "init", str(checkout)])
                command(
                    [
                        "git",
                        "-C",
                        str(checkout),
                        "remote",
                        "add",
                        "origin",
                        "https://github.com/loomantix/activeloom.git",
                    ]
                )
                command(
                    [
                        "git",
                        "-C",
                        str(checkout),
                        "fetch",
                        "--depth=1",
                        "origin",
                        match[1],
                    ]
                )
                command(
                    [
                        "git",
                        "-c",
                        "core.hooksPath=/dev/null",
                        "-C",
                        str(checkout),
                        "checkout",
                        "--detach",
                        match[1],
                    ]
                )
            if checkout.is_symlink():
                raise Blocked("Agy installation cannot be a symlink")
            env["ACTIVELOOM_REVIEW_SURFACE"] = str(checkout / ".agents")
        else:
            env["ACTIVELOOM_REVIEW_SURFACE"] = str(
                installation / "native" / (".codex" if engine == "codex" else ".claude")
            )
        return env

    def settings_helper(self) -> ModuleType:
        """Load the settings helper, from the verified control snapshot once pinned."""
        if self._settings is None:
            name = "review-settings.py"
            expected = self.state.get("control_hashes", {}).get(name)
            path = (self.control if expected else Path(__file__).resolve().parent) / name
            digest(path)
            source = path.read_bytes()
            if expected and hashlib.sha256(source).hexdigest() != expected:
                raise Blocked(
                    "pinned controller or launcher changed; reconcile, do not relaunch"
                )
            module = ModuleType("review_settings")
            module.__file__ = str(path)
            exec(compile(source, str(path), "exec"), module.__dict__)
            self._settings = module
        return self._settings

    def settings_call(self, name: str, *args: Any, **kwargs: Any) -> Any:
        helper = self.settings_helper()
        try:
            return getattr(helper, name)(*args, **kwargs)
        except helper.SettingsError as error:
            raise Blocked(str(error)) from error

    def review_settings(self, engine: str) -> dict[str, Any]:
        """Pin an engine's profile settings once; profile edits apply to the next run."""
        helper = self.settings_helper()
        settings, created = self.settings_call(
            "pin",
            self.state,
            engine,
            "reviewer",
            lambda: helper.resolve(
                engine, "reviewer", self.args.repo, self.control / "review-profile.py"
            ),
        )
        if created:
            self.persist()
        return dict(settings)

    def selected_settings(self, engine: str) -> dict[str, Any]:
        self.review_settings(engine)
        return dict(self.settings_call("selected", self.state, engine, "reviewer"))

    def launcher_command(self, engine: str, head: str, number: int) -> list[str]:
        return [
            sys.executable if engine == "codex" else "bash",
            str(self.control / LAUNCHERS[engine]),
            *self.scope(head),
            "--base",
            self.state["base"],
            "--round",
            str(number),
        ]

    def preflight(self) -> None:
        self.verify_control()
        self.prepare_installation()
        head = self.boundary()
        failures = []
        for engine in self.engines():
            try:
                managed(
                    [*self.launcher_command(engine, head, 1), "--preflight-only"],
                    self.directory / f"preflight-{engine}.log",
                    self.environment(engine),
                    180,
                )
            except (Blocked, OSError, subprocess.SubprocessError) as error:
                failures.append(f"{engine}: {error}")
        if failures:
            raise Blocked(
                "selected-engine preflight failed; "
                + "; ".join(failures)
                + "; --resume --repair-installation preserves and replaces damaged installations"
            )

    def launch(self, pending: dict[str, Any]) -> None:
        self.verify_control()
        if self.boundary() != pending["before"]:
            raise Blocked("head changed before reviewer launch")
        decision = self.decision(pending["before"])
        if (
            decision.get("passes") != self.state["completed"]
            or decision.get("status") != "next"
            or (decision.get("engine"), decision.get("round"))
            != (pending["engine"], pending["round"])
        ):
            raise Blocked(
                "ledger changed before launch; reconcile the owed pass and budget"
            )
        folder = self.directory / pending["folder"]
        if digest(folder / "historical.json") != pending["historical_sha256"]:
            raise Blocked("pre-pass comment snapshot changed before launch")
        # Build the environment first: a failure here launched nothing and must
        # leave the owed pass resumable, not an unknown "launching" attempt.
        env = self.environment(pending["engine"])
        if origin := pending.get("validation_origin"):
            failed = self.verify_validation_recovery(pending, origin)
            env["ACTIVELOOM_VALIDATION_FAILURE_LOG"] = str(
                self.directory / failed["folder"] / failed["validation_failure"]["log"]
            )
        if origin := pending.get("capacity_origin"):
            attempts = [
                item for item in self.state["attempts"]
                if item["attempt_id"] == origin
            ]
            if len(attempts) != 1:
                raise Blocked("capacity fallback origin changed")
            self.verify_retry_evidence(pending, attempts[0], "capacity")
        if origin := pending.get("idle_exit_origin"):
            attempts = [
                item for item in self.state["attempts"]
                if item["attempt_id"] == origin
            ]
            if len(attempts) != 1:
                raise Blocked("idle-exit retry origin changed")
            self.verify_retry_evidence(pending, attempts[0], "idle_exit")
        if origin := pending.get("incomplete_exit_origin"):
            attempts = [
                item for item in self.state["attempts"]
                if item["attempt_id"] == origin
            ]
            if len(attempts) != 1:
                raise Blocked("incomplete-exit retry origin changed")
            self.verify_retry_evidence(pending, attempts[0], "incomplete_exit")
        if origin := pending.get("startup_stall_origin"):
            attempts = [
                item for item in self.state["attempts"]
                if item["attempt_id"] == origin
            ]
            if len(attempts) != 1:
                raise Blocked("startup-stall retry origin changed")
            self.verify_retry_evidence(pending, attempts[0], "startup_stall")
        if origin := pending.get("provider_500_origin"):
            attempts = [
                item for item in self.state["attempts"]
                if item["attempt_id"] == origin
            ]
            if len(attempts) != 1:
                raise Blocked("provider-error retry origin changed")
            self.verify_retry_evidence(pending, attempts[0], "provider_500")
        # The policy may have changed since the run started. Check again before
        # the attempt is recorded, so a refusal leaves the owed pass resumable.
        if pending["engine"] == "gemini":
            agy_gate(env, active_run=True)
        attempt = {
            "attempt_id": uuid.uuid4().hex,
            "engine": pending["engine"],
            "round": pending["round"],
            "folder": pending["folder"],
            "review_started": None,
            "exit_status": None,
            "failure_reason": None,
            "phase": "launching",
            "settings": {
                "model": env.get("ACTIVELOOM_REVIEW_MODEL"),
                "effort": env.get("ACTIVELOOM_REVIEW_EFFORT"),
            },
        }
        self.state.setdefault("attempts", []).append(attempt)
        pending.update(phase="launching", attempt_id=attempt["attempt_id"])
        self.persist()
        env.update(
            ACTIVELOOM_RUN_ID=self.state["run_id"],
            ACTIVELOOM_LAUNCH_STATE=str(folder / "launch.json"),
            ACTIVELOOM_ATTEMPT_ID=attempt["attempt_id"],
            AGENT_LOOP_REVIEW_RESULT_FILE=str(folder / "result.json"),
            AGENT_LOOP_REVIEW_HISTORICAL_COMMENT_IDS_FILE=str(
                folder / "historical.json"
            ),
            AGENT_LOOP_PR_NUMBER=str(self.args.pr),
            AGENT_LOOP_PR_HEAD_SHA=pending["before"],
            AGENT_LOOP_REVIEW_BASE_SHA=self.state["base"],
            AGENT_LOOP_REVIEW_ROUND=str(pending["round"]),
            AGENT_LOOP_REVIEW_ENGINE=pending["engine"],
            AGENT_LOOP_LOG_DIR=str(folder),
        )
        if telemetry := self.telemetry_directory(pending):
            env["AGENT_LOOP_TELEMETRY_DIR"] = str(telemetry)
            if pending["engine"] == "gemini":
                # Agy exposes totals only after the worker exits. Let the runner
                # publish once, rather than accepting an earlier empty record.
                env["LOOM_REVIEW_TELEMETRY"] = "off"
                enabled = pending["telemetry"].get("extraction_enabled") is True
                env["LOOM_REVIEW_TELEMETRY_EXTRACT"] = "on" if enabled else "off"
                if enabled:
                    env["ACTIVELOOM_AGY_USAGE_FILE"] = str(folder / "agy-usage.json")
        error: BaseException | None = None
        try:
            print(
                f"Starting {pending['engine']} pass {pending['round']} at {pending['before']}",
                flush=True,
            )
            worker_started = time.monotonic()
            managed(
                self.launcher_command(
                    pending["engine"], pending["before"], pending["round"]
                ),
                folder / "worker.log",
                env,
                3660,
                startup_event=(
                    "thread.started" if pending["engine"] == "codex" else None
                ),
            )
            attempt.update(
                exit_status=0,
                review_started=True,
                phase="returned",
                duration_seconds=(
                    round(time.monotonic() - worker_started, 3)
                    if (pending.get("telemetry") or {}).get("extraction_enabled") is True
                    else None
                ),
            )
            pending["phase"] = "returned"
            # Bind completed-result recovery to the observed worker return.
            # A sidecar introduced later, or an unknown exit, is not proof of a
            # completed pass and must not authorize automatic finalization.
            recovery = folder / "result.json.recovery.json"
            pending["result_recovery_sha256"] = (
                digest(recovery) if recovery.exists() else None
            )
            if pending["engine"] == "gemini":
                receipt = folder / "agy-usage.json"
                try:
                    if receipt.is_file() and not receipt.is_symlink():
                        attempt["usage_sha256"] = digest(receipt)
                except (OSError, Blocked):
                    # A missing measurement must not change the review verdict.
                    attempt["usage_sha256"] = None
                self.classify_incomplete_exit(pending, attempt, folder)
        except (
            Blocked,
            OSError,
            subprocess.SubprocessError,
            KeyboardInterrupt,
        ) as caught:
            error = caught
            attempt["exit_status"] = getattr(caught, "exit_status", None)
            attempt["failure_reason"] = "execution_failed_or_unknown"
            attempt["cleanup_completed"] = (
                getattr(caught, "cleanup_completed", False) is True
            )
            marker = folder / "launch.json"
            if marker.is_file():
                evidence = read(marker)
                if (
                    evidence.get("attempt_id") == attempt["attempt_id"]
                    and evidence.get("version") == 1
                ):
                    attempt["launch_sha256"] = digest(marker)
                    # Only ProcessFailure proves the launcher exited and its
                    # process-group cleanup completed. A preflight marker can
                    # belong to a stalled launcher whose cleanup was denied.
                    if (
                        isinstance(caught, ProcessFailure)
                        and caught.exit_status > 0
                        and evidence.get("phase") == "preflight"
                        and evidence.get("review_started") is False
                    ):
                        attempt.update(
                            review_started=False,
                            phase="preflight_failed",
                            failure_reason=evidence.get("failure_reason"),
                        )
                        pending["phase"] = "preflight_failed"
                    elif evidence.get("phase") == "execution":
                        attempt["phase"] = pending["phase"] = "execution_failed"
                        if (
                            pending["engine"] == "codex"
                            and isinstance(caught, ProcessFailure)
                            and caught.exit_status == 1
                            and capacity_rejected(folder / "worker.log")
                        ):
                            attempt.update(
                                review_started=True,
                                phase="capacity_failed",
                                failure_reason="model_capacity",
                                log_sha256=digest(folder / "worker.log"),
                            )
                            pending["phase"] = "capacity_failed"
                        elif (
                            pending["engine"] == "codex"
                            and isinstance(caught, StartupStalled)
                            and codex_startup_stalled(folder / "worker.log")
                        ):
                            # Cleanup completed (a denial raises CleanupBlocked
                            # instead), and nothing precedes thread.started that
                            # could post, commit or push.
                            attempt.update(
                                review_started=True,
                                phase="startup_stall_failed",
                                failure_reason="codex_startup_stall",
                                log_sha256=digest(folder / "worker.log"),
                            )
                            pending["phase"] = "startup_stall_failed"
                        elif (
                            pending["engine"] == "claude"
                            and isinstance(caught, ProcessFailure)
                            and caught.exit_status == 1
                            and claude_provider_500(folder / "worker.log")
                        ):
                            attempt.update(
                                review_started=True,
                                phase="provider_500_failed",
                                failure_reason="claude_provider_500",
                                log_sha256=digest(folder / "worker.log"),
                            )
                            pending["phase"] = "provider_500_failed"
            if isinstance(caught, CleanupBlocked):
                attempt.update(
                    failure_reason="cleanup_denied",
                    process_group=caught.group,
                )
                # Seal the completed output before allowing a later resume
                # to separate a successful exit from unfinished cleanup.
                # Digest everything first: a half-sealed attempt would disagree
                # with its pending phase, and raising here would replace the
                # cleanup denial the operator has to act on.
                seal = self.seal_completed(folder) if caught.completed else None
                if seal is not None:
                    attempt.update(review_started=True, phase="cleanup_blocked")
                    pending.update(phase="cleanup_blocked", **seal)
        finally:
            self.persist()
        if error and pending["phase"] not in (
            "capacity_failed", "startup_stall_failed", "provider_500_failed"
        ):
            # Retryable and preflight failures relaunch under the same key, and
            # a denied cleanup may leave the worker alive, so only a worker that
            # failed mid-review and was cleaned up settles as blocked here.
            if pending["phase"] == "execution_failed" and not isinstance(
                error, CleanupBlocked
            ):
                self.emit_fallback_telemetry(pending, "blocked")
            raise error

    def seal_completed(self, folder: Path) -> dict[str, Any] | None:
        """Digest a completed worker's output, or None when it cannot be sealed."""
        recovery = folder / "result.json.recovery.json"
        try:
            return {
                "cleanup_result_sha256": digest(folder / "result.json"),
                "cleanup_log_sha256": digest(folder / "worker.log"),
                "result_recovery_sha256": (
                    digest(recovery) if recovery.exists() else None
                ),
            }
        except (Blocked, OSError):
            return None

    def recover_cleanup(self, pending: dict[str, Any]) -> None:
        attempts = [
            item for item in self.state["attempts"]
            if item["attempt_id"] == pending["attempt_id"]
        ]
        if len(attempts) != 1:
            raise Blocked("cleanup recovery attempt changed")
        attempt = attempts[0]
        if (
            attempt.get("phase") != "cleanup_blocked"
            or type(attempt.get("exit_status")) is not int
            or attempt["exit_status"] != 0
            or attempt.get("review_started") is not True
            or attempt.get("failure_reason") != "cleanup_denied"
            or (attempt["engine"], attempt["round"], attempt["folder"])
            != (pending["engine"], pending["round"], pending["folder"])
        ):
            raise Blocked("cleanup recovery requires a recorded successful worker exit")
        group = attempt.get("process_group")
        if type(group) is not int or group <= 0:
            raise Blocked("cleanup recovery process group is unavailable")
        try:
            os.killpg(group, 0)
        except ProcessLookupError:
            pass
        except PermissionError as error:
            raise Blocked("cleanup recovery cannot inspect the process group") from error
        else:
            raise Blocked("cleanup recovery process group still exists")
        folder = self.directory / pending["folder"]
        recovery = folder / "result.json.recovery.json"
        if (
            digest(folder / "result.json") != pending.get("cleanup_result_sha256")
            or digest(folder / "worker.log") != pending.get("cleanup_log_sha256")
            or (digest(recovery) if recovery.exists() else None)
            != pending.get("result_recovery_sha256")
        ):
            raise Blocked("completed worker evidence changed after cleanup failure")
        # Ordinary completion still verifies head, result, ledger and gates.
        # No worker is relaunched and no pass or budget is added here.
        attempt["phase"] = pending["phase"] = "returned"
        attempt["cleanup_reconciled"] = True
        self.persist()

    def classify_incomplete_exit(
        self, pending: dict[str, Any], attempt: dict[str, Any], folder: Path
    ) -> None:
        """Mark a returned Agy pass that ended without its canonical result."""
        marker = folder / "launch.json"
        if (
            any(
                (folder / name).exists() or (folder / name).is_symlink()
                for name in ("result.json", "result.json.recovery.json")
            )
            or marker.is_symlink()
            or not marker.is_file()
            or not agy_incomplete_exit(folder / "worker.log")
        ):
            return
        try:
            evidence = read(marker)
        except (Blocked, OSError, ValueError):
            return  # Unreadable evidence keeps the ordinary missing-result block.
        if (
            not isinstance(evidence, dict)
            or evidence.get("attempt_id") != attempt["attempt_id"]
            or evidence.get("version") != 1
            or evidence.get("phase") != "execution"
        ):
            return
        idle = agy_idle_exit(folder / "worker.log")
        phase = "idle_exit_failed" if idle else "incomplete_exit_failed"
        attempt.update(
            phase=phase,
            failure_reason="agy_idle_exit" if idle else "agy_incomplete_exit",
            launch_sha256=digest(marker),
            log_sha256=digest(folder / "worker.log"),
        )
        pending["phase"] = phase

    def verify_retry_evidence(
        self, pending: dict[str, Any], attempt: dict[str, Any], kind: str
    ) -> None:
        """Verify the original failure both during recovery and at the retry launch."""
        exit_status: int | None
        outputs: tuple[str, ...]
        if kind == "capacity":
            label, failure, exit_status = "capacity fallback", "capacity failure", 1
            proven, outputs = capacity_rejected, ("result.json",)
        elif kind == "startup_stall":
            label, failure, exit_status = (
                "startup-stall retry", "Codex startup stall", None
            )
            proven = codex_startup_stalled
            outputs = ("result.json", "result.json.recovery.json")
        elif kind == "provider_500":
            label, failure, exit_status = (
                "provider-error retry", "Claude provider 500", 1
            )
            proven = claude_provider_500
            outputs = ("result.json", "result.json.recovery.json")
        elif kind == "idle_exit":
            label, failure, exit_status = "idle-exit retry", "Agy idle exit", 0
            proven = agy_idle_exit
            outputs = ("result.json", "result.json.recovery.json")
        elif kind == "incomplete_exit":
            label, failure, exit_status = (
                "incomplete-exit retry",
                "Agy incomplete exit",
                0,
            )
            proven = agy_incomplete_exit
            outputs = ("result.json", "result.json.recovery.json")
        else:
            raise Blocked(f"unknown retry evidence kind: {kind}")
        if (
            self.boundary() != pending["before"]
            or self.state["head"] != pending.get("review_before", pending["before"])
        ):
            raise Blocked(f"{label} requires the unchanged review head")
        decision = self.decision(pending["before"])
        if (
            decision.get("passes") != self.state["completed"]
            or decision.get("status") != "next"
            or (decision.get("engine"), decision.get("round"))
            != (pending["engine"], pending["round"])
        ):
            raise Blocked(f"{label} cannot change the owed pass or budget")
        folder = self.directory / attempt["folder"]
        if (
            attempt.get("engine") != pending["engine"]
            or attempt.get("round") != pending["round"]
            or attempt.get("phase") != f"{kind}_failed"
            or type(attempt.get("exit_status")) is not type(exit_status)
            or attempt["exit_status"] != exit_status
            or attempt.get("review_started") is not True
            or digest(folder / "launch.json") != attempt.get("launch_sha256")
            or digest(folder / "worker.log") != attempt.get("log_sha256")
            or not proven(folder / "worker.log")
            or any(
                (folder / name).exists() or (folder / name).is_symlink()
                for name in outputs
            )
            or digest(folder / "historical.json") != pending["historical_sha256"]
        ):
            raise Blocked(f"{failure} evidence changed or a reviewer result exists")
        prefix = kind.replace("_", "-")
        # A validation repair launches after a completed candidate that
        # may have posted. From then on the failed gate's snapshot, not the
        # pre-pass one, is what a failed worker must have left unchanged.
        gate = None
        if origin := pending.get("validation_origin"):
            gates = [a for a in self.state["attempts"] if a["attempt_id"] == origin]
            if len(gates) != 1:
                raise Blocked("validation recovery origin changed")
            gate = gates[0]
        for name, capture in (("threads", self.threads), ("comments", self.comments)):
            before = folder / f"before-{name}.json"
            if digest(before) != pending.get(f"before_{name}_sha256"):
                raise Blocked("pre-pass review evidence changed")
            if gate is not None:
                before = self.directory / gate["folder"] / f"validation-{name}.json"
                if digest(before) != gate["validation_failure"][name + "_sha256"]:
                    raise Blocked("validation review snapshot changed")
            current = folder / f"{prefix}-{name}.json"
            capture(current)
            if digest(current) != digest(before):
                if (
                    kind in ("idle_exit", "incomplete_exit")
                    and name == "comments"
                    and allowed_agy_incomplete_comments(
                        read(before),
                        read(current),
                        str(self.state["actor"]),
                        pending["before"],
                    )
                ):
                    continue
                raise Blocked(
                    f"review evidence changed; {label} requires reconciliation"
                )

    def copy_recovery_snapshot(
        self, source: Path, target: Path, attempt_id: str
    ) -> None:
        # A killed save can leave a temporary file. Keep it outside the evidence
        # directory so that the recorded recovery transaction remains resumable.
        staged = self.directory / f"recovery-{attempt_id}-{target.name}"
        save(staged, read(source))
        os.replace(staged, target)

    def recover_capacity(self, pending: dict[str, Any]) -> None:
        """Switch once to a pinned fallback without changing run, round or history."""
        self.verify_control()
        engine = pending["engine"]
        self.review_settings(engine)
        if engine != "codex":
            raise Blocked(
                "model is at capacity; no Codex fallback was pinned for this run"
            )
        recovery = pending.get("capacity_recovery")
        self.settings_call(
            "check_fallback", self.state, engine, "reviewer", in_progress=bool(recovery)
        )
        attempt = self.state["attempts"][-1]
        if attempt.get("attempt_id") != pending.get("attempt_id"):
            raise Blocked("capacity fallback transaction changed")
        self.verify_retry_evidence(pending, attempt, "capacity")
        retry = self.stage_retry(
            pending, attempt, "capacity_recovery", "fallback", "capacity fallback"
        )
        fallback = self.settings_call("switch_to_fallback", self.state, engine, "reviewer")
        pending.update(
            folder=str(retry.relative_to(self.directory)), phase="prepared",
            capacity_origin=attempt["attempt_id"],
        )
        pending.pop("capacity_recovery")
        self.persist()
        print(
            f"Capacity fallback: {engine} model {fallback['model']}, effort {fallback['effort']}",
            flush=True,
        )

    def stage_retry(
        self,
        pending: dict[str, Any],
        attempt: dict[str, Any],
        key: str,
        directory: str,
        label: str,
    ) -> Path:
        """Copy the pre-pass snapshots into a fresh retry folder, resumably."""
        folder = self.directory / str(pending["folder"])
        retry = folder / directory
        recovery = pending.get(key)
        if recovery is None:
            if retry.exists() or retry.is_symlink():
                raise Blocked(f"unexpected {label} directory")
            pending[key] = {"attempt_id": attempt["attempt_id"]}
            self.persist()
        elif recovery.get("attempt_id") != attempt["attempt_id"]:
            raise Blocked(f"{label} transaction changed")
        if retry.is_symlink():
            raise Blocked(f"{label} directory cannot be a symlink")
        retry.mkdir(mode=0o700, exist_ok=True)
        names = {"historical.json", "before-threads.json", "before-comments.json"}
        if any(
            p.name not in names or p.is_symlink() or not p.is_file()
            for p in retry.iterdir()
        ):
            raise Blocked(f"unexpected {label} evidence")
        for name in names:
            target = retry / name
            if target.exists():
                if digest(target) != digest(folder / name):
                    raise Blocked(f"{label} snapshot changed")
            else:
                self.copy_recovery_snapshot(
                    folder / name, target, attempt["attempt_id"]
                )
        return retry

    def gate_identity(self, validation: dict[str, Any]) -> str:
        return json_digest(
            [validation, self.state["config"].get("validation_policy_revision")]
        )

    def citable_gate(
        self, pending: dict[str, Any], head: str, result: dict[str, Any],
        validation: dict[str, Any],
    ) -> dict[str, str] | None:
        """Return this run's earlier passing gate when it already covers the pass."""
        earlier = self.passed_gates.get(head)
        if (
            earlier is None
            or earlier["identity"] != self.gate_identity(validation)
            or result["status"] != "clean"
            or head != pending["before"]
            or head != self.state["head"]
            # A repair pass, or one whose repair was refused, owes a real rerun.
            or pending.get("validation_origin")
            or pending.get("validation_repair_refused")
        ):
            return None
        return self.gate_citation(earlier["pass"], head)

    def gate_citation(self, cited_pass: str, head: str) -> dict[str, str]:
        return {
            "pass": cited_pass,
            "head": head,
            "validated_sha256": digest(self.directory / cited_pass / "validated.json"),
        }

    def verify_gate_citation(
        self, citation: Any, expected: dict[str, Any],
    ) -> str:
        """Recheck a saved citation against the runner's own receipt of that gate."""
        if (
            not isinstance(citation, dict)
            or set(citation) != {"pass", "head", "validated_sha256"}
            # A pass folder, or one of its retry folders (nested when retries compose).
            or not re.fullmatch(r"pass-[0-9]+(/[a-z0-9-]+)*", str(citation["pass"]))
            or citation["head"] != expected["head"]
        ):
            raise Blocked("saved validation cites a gate this runner cannot verify")
        receipt = self.directory / citation["pass"] / "validated.json"
        if not receipt.is_file() or digest(receipt) != citation["validated_sha256"]:
            raise Blocked("cited validation gate evidence changed")
        cited = read(receipt)
        if not self.validation_receipt_matches(
            {**cited, "result": expected["result"]}, expected
        ):
            raise Blocked("cited validation gate does not cover this head and gates")
        return str(citation["pass"])

    def record_validation_failure(
        self, pending: dict[str, Any], head: str, result: dict[str, Any],
        index: int, argv: list[str], error: ProcessFailure,
    ) -> bool:
        # The successful candidate is retained; only its exact head may enter
        # the one repair slot. Signals and unknown exits never authorize it.
        if (
            pending.get("validation_origin")
            or pending.get("validation_repair_refused")
            or not {"before_threads_sha256", "before_comments_sha256"} <= set(pending)
            or result["status"] not in ("clean", "changed")
            or pending["before"] != self.state["head"]
            or not 0 < error.exit_status < 124
        ):
            return False
        attempt = self.state["attempts"][-1]
        if (
            attempt["attempt_id"] != pending.get("attempt_id")
            or attempt["phase"] != "returned"
            or attempt["exit_status"] != 0
        ):
            return False
        if self.boundary() != head:
            raise Blocked("validation changed the reviewed head")
        folder = self.directory / pending["folder"]
        log = f"check-{index}.log"
        receipt = {
            "before": pending["before"],
            "head": head, "result_sha256": digest(folder / "result.json"),
            "log": log, "log_sha256": digest(folder / log),
            "argv": argv, "exit_status": error.exit_status,
        }
        for name, capture in (("threads", self.threads), ("comments", self.comments)):
            path = folder / f"validation-{name}.json"
            capture(path)
            receipt[name + "_sha256"] = digest(path)
        attempt["validation_failure"] = receipt
        pending["phase"] = "validation_failed"
        self.persist()
        return True

    def verify_validation_recovery(
        self, pending: dict[str, Any], origin: str,
    ) -> dict[str, Any]:
        self.verify_control()
        attempts = [a for a in self.state["attempts"] if a["attempt_id"] == origin]
        if len(attempts) != 1:
            raise Blocked("validation recovery origin changed")
        attempt = attempts[0]
        receipt = attempt.get("validation_failure", {})
        before = receipt.get("before", receipt.get("head"))
        expected_head = receipt.get("head")
        if (
            attempt.get("phase") != "returned" or attempt.get("exit_status") != 0
            or (attempt.get("engine"), attempt.get("round"))
            != (pending["engine"], pending["round"])
            or pending["before"] != (expected_head if pending.get("validation_origin") else before)
            or self.boundary() != expected_head
            or self.state["head"] != before
            or type(receipt.get("exit_status")) is not int
            or not 0 < receipt["exit_status"] < 124
            or not re.fullmatch(r"check-[0-9]+\.log", str(receipt.get("log")))
        ):
            raise Blocked("validation recovery requires the unchanged completed pass")
        decision = self.decision(expected_head)
        if (
            decision.get("passes") != self.state["completed"]
            or decision.get("status") != "next"
            or (decision.get("engine"), decision.get("round"))
            != (pending["engine"], pending["round"])
        ):
            raise Blocked("validation recovery cannot change the owed pass or budget")
        folder = self.directory / attempt["folder"]
        if (
            digest(folder / "result.json") != receipt["result_sha256"]
            or digest(folder / receipt["log"]) != receipt["log_sha256"]
            or digest(folder / "historical.json") != pending["historical_sha256"]
        ):
            raise Blocked("validation failure evidence changed")
        candidate = self.helper(
            "ledger", "validate-result", "--head", expected_head,
            "--engine", pending["engine"], "--round", str(pending["round"]),
            "--base", self.state["base"], "--before", before,
            "--result-file", str(folder / "result.json"),
        )
        if candidate["status"] not in ("clean", "changed"):
            raise Blocked("validation recovery requires a completed candidate")
        for name, capture in (("threads", self.threads), ("comments", self.comments)):
            if digest(folder / f"before-{name}.json") != pending[f"before_{name}_sha256"]:
                raise Blocked("pre-pass review evidence changed")
            path = folder / f"validation-{name}.json"
            if digest(path) != receipt[name + "_sha256"]:
                raise Blocked("validation review snapshot changed")
            current = folder / f"validation-current-{name}.json"
            capture(current)
            if digest(current) != receipt[name + "_sha256"]:
                raise Blocked("review evidence changed after validation failure")
        return dict(attempt)

    def recover_validation(self, pending: dict[str, Any]) -> None:
        if pending.get("validation_origin"):
            raise Blocked("validation repair already attempted; no further retry")
        origin = pending["attempt_id"]
        try:
            attempt = self.verify_validation_recovery(pending, origin)
        except ProcessFailure:
            raise
        except Blocked as error:
            if "validation_recovery" in pending:
                raise
            # Nothing is staged yet, so an unverifiable repair forfeits its slot
            # and the pass returns to the ordinary gate rerun.
            pending["phase"] = "returned"
            pending["validation_repair_refused"] = True
            self.persist()
            raise Blocked(
                f"automatic validation repair refused ({error}); "
                "--resume reruns the failed gates without a repair attempt"
            ) from error
        retry = self.stage_retry(
            pending, attempt, "validation_recovery", "validation-retry", "validation repair"
        )
        pending.update(
            folder=str(retry.relative_to(self.directory)), phase="prepared",
            validation_origin=origin,
            review_before=pending["before"],
            before=attempt["validation_failure"]["head"],
        )
        pending.pop("validation_recovery")
        self.persist()
        print(
            f"Validation failed: one bounded repair by {pending['engine']} "
            f"in the same run and round {pending['round']}; original evidence retained",
            flush=True,
        )

    def recover_startup_stall(self, pending: dict[str, Any]) -> None:
        """Relaunch a Codex pass that stalled before thread.started, once."""
        self.verify_control()
        if pending["engine"] != "codex" or pending.get("startup_stall_origin"):
            raise Blocked(
                "Codex stalled before starting again; no further retry"
            )
        attempt = self.state["attempts"][-1]
        if attempt.get("attempt_id") != pending.get("attempt_id"):
            raise Blocked("startup-stall retry transaction changed")
        self.verify_retry_evidence(pending, attempt, "startup_stall")
        retry = self.stage_retry(
            pending,
            attempt,
            "startup_stall_recovery",
            "stall-retry",
            "startup-stall retry",
        )
        pending.update(
            folder=str(retry.relative_to(self.directory)), phase="prepared",
            startup_stall_origin=attempt["attempt_id"],
        )
        pending.pop("startup_stall_recovery")
        self.persist()
        print(
            f"Codex startup stall: retrying {pending['engine']} pass "
            f"{pending['round']} once at {pending['before']}",
            flush=True,
        )

    def recover_idle_exit(self, pending: dict[str, Any]) -> None:
        """Relaunch the same pinned Agy pass once without changing round or budget."""
        self.verify_control()
        if (
            pending["engine"] != "gemini"
            or pending.get("idle_exit_origin")
            or pending.get("incomplete_exit_origin")
        ):
            raise Blocked(
                "Agy ended its turn again before writing a result; no further retry"
            )
        attempt = self.state["attempts"][-1]
        if attempt.get("attempt_id") != pending.get("attempt_id"):
            raise Blocked("idle-exit retry transaction changed")
        self.verify_retry_evidence(pending, attempt, "idle_exit")
        retry = self.stage_retry(
            pending, attempt, "idle_exit_recovery", "idle-retry", "idle-exit retry"
        )
        pending.update(
            folder=str(retry.relative_to(self.directory)), phase="prepared",
            idle_exit_origin=attempt["attempt_id"],
        )
        pending.pop("idle_exit_recovery")
        self.persist()
        print(
            f"Agy idle exit: retrying {pending['engine']} pass {pending['round']} "
            f"once at {pending['before']}",
            flush=True,
        )

    def recover_incomplete_exit(self, pending: dict[str, Any]) -> None:
        """Relaunch one clean Agy exit that omitted its canonical result."""
        self.verify_control()
        if (
            pending["engine"] != "gemini"
            or pending.get("incomplete_exit_origin")
            or pending.get("idle_exit_origin")
        ):
            raise Blocked(
                "Agy ended its turn again before writing a result; no further retry"
            )
        attempt = self.state["attempts"][-1]
        if attempt.get("attempt_id") != pending.get("attempt_id"):
            raise Blocked("incomplete-exit retry transaction changed")
        self.verify_retry_evidence(pending, attempt, "incomplete_exit")
        retry = self.stage_retry(
            pending,
            attempt,
            "incomplete_exit_recovery",
            "incomplete-retry",
            "incomplete-exit retry",
        )
        pending.update(
            folder=str(retry.relative_to(self.directory)),
            phase="prepared",
            incomplete_exit_origin=attempt["attempt_id"],
        )
        pending.pop("incomplete_exit_recovery")
        self.persist()
        print(
            f"Agy incomplete exit: retrying {pending['engine']} pass "
            f"{pending['round']} once at {pending['before']}",
            flush=True,
        )

    def recover_provider_500(self, pending: dict[str, Any]) -> None:
        """Retry a clean Claude provider failure once at the same head and round."""
        self.verify_control()
        if pending["engine"] != "claude" or pending.get("provider_500_origin"):
            raise Blocked("Claude provider 500 recurred; no further retry")
        attempt = self.state["attempts"][-1]
        if attempt.get("attempt_id") != pending.get("attempt_id"):
            raise Blocked("provider-error retry transaction changed")
        self.verify_retry_evidence(pending, attempt, "provider_500")
        retry = self.stage_retry(
            pending, attempt, "provider_500_recovery", "provider-retry",
            "provider-error retry",
        )
        pending.update(
            folder=str(retry.relative_to(self.directory)), phase="prepared",
            provider_500_origin=attempt["attempt_id"],
        )
        pending.pop("provider_500_recovery")
        self.persist()
        print(
            f"Claude provider 500: retrying pass {pending['round']} once "
            f"at {pending['before']}",
            flush=True,
        )

    def recover_preflight(self, pending: dict[str, Any]) -> None:
        if not getattr(self.args, "recover_preflight", False):
            raise Blocked(
                "preflight-only failure; repair the installation and use --resume --recover-preflight"
            )
        self.verify_control()
        head = self.boundary()
        if head != pending["before"] or self.state["head"] != pending.get("review_before", head):
            raise Blocked("head changed; preflight recovery requires reconciliation")
        decision = self.decision(head)
        if (
            decision.get("passes") != self.state["completed"]
            or decision.get("status") != "next"
            or (decision.get("engine"), decision.get("round"))
            != (pending["engine"], pending["round"])
        ):
            raise Blocked(
                "ledger changed; preflight recovery cannot change the owed pass or budget"
            )
        folder = self.directory / pending["folder"]
        if (folder / "result.json").exists() or digest(
            folder / "historical.json"
        ) != pending["historical_sha256"]:
            raise Blocked("review evidence changed; reconcile before recovery")
        attempt = self.state["attempts"][-1]
        if (
            attempt.get("attempt_id") != pending.get("attempt_id")
            or attempt.get("review_started") is not False
            or attempt.get("phase") != "preflight_failed"
            or type(attempt.get("exit_status")) is not int
            or attempt["exit_status"] <= 0
            or digest(folder / "launch.json") != attempt.get("launch_sha256")
        ):
            raise Blocked("worker exit is unknown; no proven preflight-only failure")
        if "recovery" not in pending:
            retry = folder / ("retry-" + str(len(self.state["attempts"])))
            if retry.exists() or retry.is_symlink():
                raise Blocked("retry directory already contains evidence; reconcile it")
            pending["recovery"] = {
                "folder": str(retry.relative_to(self.directory)),
                "attempt_id": attempt["attempt_id"],
            }
            self.persist()
        recovery = pending["recovery"]
        retry = self.directory / recovery["folder"]
        if recovery["attempt_id"] != attempt["attempt_id"] or retry.is_symlink():
            raise Blocked("recovery transaction identity changed")
        retry.mkdir(mode=0o700, exist_ok=True)
        if any(
            p.name not in ("historical.json", "history.pending", "before-threads.json", "before-comments.json")
            or p.is_symlink()
            or not p.is_file()
            for p in retry.iterdir()
        ):
            raise Blocked("unexpected retry evidence; reconcile before launch")
        history = retry / "historical.json"
        if history.exists():
            if digest(history) != pending["historical_sha256"]:
                raise Blocked("retry snapshot changed")
        else:
            # Atomic creation prevents a failed copy from leaving a partial snapshot.
            temporary = retry / "history.pending"
            with temporary.open("wb") as stream:
                stream.write((folder / "historical.json").read_bytes())
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, history)
        for name in ("threads", "comments"):
            source = folder / f"before-{name}.json"
            if f"before_{name}_sha256" in pending:
                if digest(source) != pending[f"before_{name}_sha256"]:
                    raise Blocked("pre-pass review snapshot changed")
                target = retry / source.name
                if target.exists():
                    if digest(target) != digest(source):
                        raise Blocked("retry review snapshot changed")
                else:
                    self.copy_recovery_snapshot(source, target, attempt["attempt_id"])
        pending["folder"] = str(retry.relative_to(self.directory))
        pending["phase"] = "prepared"
        pending.pop("recovery")
        self.persist()
        self.launch(pending)

    def legacy_failure(self, pending: dict[str, Any], log: Path) -> dict[str, Any]:
        """Recognize only pre-execution failures proved by the pinned v1 pair."""
        diagnostic = log.read_bytes()
        if diagnostic == b"agy relay surface checkout must be clean\n":
            return {"exit_status": 1, "failure_reason": "dirty_surface"}
        if not re.fullmatch(
            rb"fatal: (?:not a git repository: "
            rb"(/[^\x00-\x1f\x7f]+/\.git/worktrees/[^/\x00-\x1f\x7f]+|\(null\))"
            rb"|gitfile does not point to a valid repository: /[^\x00-\x1f\x7f]+/\.git)\n",
            diagnostic,
        ):
            raise Blocked("legacy log does not prove a preflight-only failure")
        proof = getattr(self.args, "legacy_controller_log", None)
        if not proof:
            raise Blocked(
                "legacy Git failure requires --legacy-controller-log PATH SHA256"
            )
        controller_log = Path(proof[0]).absolute()
        if digest(controller_log) != proof[1]:
            raise Blocked("legacy controller log changed")
        terminal = (
            f"Starting gemini pass {pending['round']} at {pending['before']}\n"
            "review-chain blocked: bash exited 128; inspect worker.log; "
            f"checkpoint: {self.directory}\n"
        ).encode()
        if not controller_log.read_bytes().endswith(terminal):
            raise Blocked(
                "legacy controller log does not prove the matching exit and cleanup"
            )
        # In the recognized launcher the mutating invocation is followed by a
        # Python parser, which exits 1 and adds its own diagnostic on failure.
        # This sole Git diagnostic plus bash exit 128 therefore precedes review.
        # The recognized runner emits its terminal message only after cleanup;
        # denied cleanup or interruption produces a different terminal message.
        return {
            "exit_status": 128,
            "failure_reason": "surface_provenance",
            "legacy_controller_log": str(controller_log),
            "legacy_controller_log_sha256": proof[1],
        }

    def reconcile_legacy_preflight(
        self, pending: dict[str, Any], expected_log: str
    ) -> None:
        """Narrow, operator-requested proof for the supported pre-instrumentation pair."""
        if (
            self.state.get("attempts")
            or pending.get("phase") != "launching"
            or pending.get("engine") != "gemini"
            or not self.state.get("migrations")
        ):
            raise Blocked(
                "legacy preflight reconciliation does not apply to this attempt"
            )
        migration = self.state["migrations"][0]
        if (
            digest(self.directory / migration["prior_state"])
            != migration["prior_state_sha256"]
        ):
            raise Blocked("legacy migration evidence changed")
        for name, sha in migration["prior_control_hashes"].items():
            if digest(self.directory / migration["prior_control"] / name) != sha:
                raise Blocked("legacy controller evidence changed")
        if any(
            migration["prior_control_hashes"].get(name) != sha
            for name, sha in LEGACY_PREFLIGHT_HASHES.items()
        ):
            raise Blocked(
                "unsupported legacy launcher; unknown exits require reconciliation"
            )
        folder = self.directory / pending["folder"]
        log = folder / "worker.log"
        intent = pending.get("legacy_reconciliation")
        allowed = {"worker.log", "historical.json", "before-threads.json"}
        present = {p.name for p in folder.iterdir()}
        if (
            digest(log) != expected_log
            or not allowed <= present
            or present
            - allowed
            - ({"launch.json"} if intent else set())
            - ({"telemetry-boundary"} if pending.get("telemetry") else set())
        ):
            raise Blocked("legacy log does not prove a preflight-only failure")
        failure = self.legacy_failure(pending, log)
        if self.boundary() != pending["before"]:
            raise Blocked("legacy review head changed; reconcile it")
        if not intent:
            intent = {
                "attempt_id": uuid.uuid4().hex,
                "log_sha256": expected_log,
                "failure": failure,
            }
            pending["legacy_reconciliation"] = intent
            self.persist()
        if intent["log_sha256"] != expected_log:
            raise Blocked("legacy reconciliation proof changed")
        if (
            intent.get("failure", {"exit_status": 1, "failure_reason": "dirty_surface"})
            != failure
        ):
            raise Blocked("legacy reconciliation failure proof changed")
        attempt = {
            "attempt_id": intent["attempt_id"],
            "engine": pending["engine"],
            "round": pending["round"],
            "folder": pending["folder"],
            "review_started": False,
            "phase": "preflight_failed",
            "legacy_log_sha256": expected_log,
            **failure,
        }
        evidence = {
            "version": 1,
            "attempt_id": attempt["attempt_id"],
            "phase": "preflight",
            "review_started": False,
            "failure_reason": failure["failure_reason"],
            "proof": "explicit legacy reconciliation against pinned pre-execution exit",
            "legacy_log_sha256": expected_log,
        }
        if "legacy_controller_log" in failure:
            evidence.update(failure)
        marker = folder / "launch.json"
        if marker.exists() or marker.is_symlink():
            if read(marker) != evidence:
                raise Blocked("legacy reconciliation evidence changed")
        else:
            # Stage outside the evidence allowlist. A killed atomic save may
            # leave its temporary file; that must not invalidate the same proof.
            staged = self.directory / (
                "legacy-launch-" + attempt["attempt_id"] + ".json"
            )
            save(staged, evidence)
            os.replace(staged, marker)
        attempt["launch_sha256"] = digest(folder / "launch.json")
        self.state["attempts"].append(attempt)
        pending.update(phase="preflight_failed", attempt_id=attempt["attempt_id"])
        pending.pop("legacy_reconciliation")
        self.persist()

    def recovery_command(self) -> str:
        config = self.state["config"]
        argv = [
            sys.executable,
            str(self.control / "review-chain-runner.py"),
            "--repo",
            config["repo"],
            "--pr",
            str(config["pr"]),
            "--base",
            config["base_argument"],
            "--tier",
            config["tier"],
            "--author",
            config["author"],
            "--" + config["mode"],
            config["plan"],
            "--authorization-file",
            str(self.directory / "authorization.txt"),
            "--resume",
        ]
        if config["mode"] == "cycle":
            argv.append("--until-converged")
        if config["trigger"]:
            argv.extend(["--trigger", str(config["trigger"])])
        if config["require_dco"]:
            argv.append("--require-dco")
        for check in config["checks"]:
            argv.extend(["--check", check])
        if config.get("scope_decision"):
            argv.extend(["--scope-decision", config["scope_decision"]])
        if config.get("scope_decided_by"):
            argv.extend(["--scope-decided-by", config["scope_decided_by"]])
        if config.get("order_source"):
            argv.extend(["--order-source", config["order_source"]])
        for excluded in config.get("exclude", []):
            argv.extend(["--exclude", excluded])
        if config.get("restart"):
            argv.append("--restart")
        if config.get("restart_aborted"):
            argv.extend(["--restart-aborted", config["restart_aborted"]])
        if (self.state.get("pending") or {}).get("phase") == "preflight_failed":
            argv.append("--recover-preflight")
        intent = (self.state.get("pending") or {}).get("legacy_reconciliation")
        if intent:
            argv.extend(
                [
                    "--recover-preflight",
                    "--reconcile-legacy-preflight",
                    intent["log_sha256"],
                ]
            )
            failure = intent.get("failure", {})
            if "legacy_controller_log" in failure:
                argv.extend(
                    [
                        "--legacy-controller-log",
                        failure["legacy_controller_log"],
                        failure["legacy_controller_log_sha256"],
                    ]
                )
        return shlex.join(argv)

    def decision(self, head: str) -> dict[str, Any]:
        result = self.helper("controller", "next-pass", *self.scope(head))
        if result["run_id"] != self.state["run_id"]:
            raise Blocked("active run changed; refuse to adopt a different budget")
        return result

    def recover_classification(self, pending: dict[str, Any], head: str) -> None:
        """Re-derive a completed result without overwriting its original evidence."""
        origin = pending["classification_origin"]
        attempts = [
            attempt for attempt in self.state.get("attempts", [])
            if attempt["attempt_id"] == pending.get("attempt_id")
        ]
        if (
            pending["phase"] != "returned" or len(attempts) != 1
            or attempts[0].get("phase") != "returned"
            or attempts[0].get("exit_status") != 0
        ):
            raise Blocked("classification recovery requires a successfully returned worker")
        source = self.directory / origin["folder"]
        if head != origin["head"]:
            raise Blocked("classification recovery head changed")
        for name, expected in origin["files"].items():
            if digest(source / name) != expected:
                raise Blocked("classification recovery evidence changed")
        original = read(source / "result.json")
        target = source / "classification-recovery"
        if target.is_symlink():
            raise Blocked("classification recovery directory cannot be a symlink")
        target.mkdir(mode=0o700, exist_ok=True)
        for name in origin["files"]:
            if name in ("result.json", "validated.json"):
                continue
            destination = target / name
            if destination.exists() or destination.is_symlink():
                if digest(destination) != origin["files"][name]:
                    raise Blocked("classification recovery snapshot changed")
            else:
                shutil.copyfile(source / name, destination)
        expected_result = {**original, "classification": "material"}
        result_path = target / "result.json"
        if result_path.exists() or result_path.is_symlink():
            digest(result_path)
            if read(result_path) != expected_result:
                raise Blocked("classification recovery result changed")
        self.helper(
            "ledger", "write-result", "--repo", self.args.repo,
            "--pr", str(self.args.pr), "--head", head,
            "--engine", pending["engine"], "--round", str(pending["round"]),
            "--base", self.state["base"], "--before", pending["before"],
            "--result-file", str(result_path), "--classification", "material",
            "--historical-comment-ids-file", str(target / "historical.json"),
        )
        if read(result_path) != expected_result:
            raise Blocked("classification recovery changed the completed candidate")
        pending["folder"] = str(target.relative_to(self.directory))
        pending["result_recovery_sha256"] = None
        self.persist()

    def complete_pass(self, pending: dict[str, Any]) -> None:
        head = self.boundary()
        self.decision(head)
        if pending.get("classification_origin"):
            self.recover_classification(pending, head)
        folder = self.directory / pending["folder"]
        if digest(folder / "historical.json") != pending["historical_sha256"]:
            raise Blocked("pre-pass comment snapshot changed")
        result_path = folder / "result.json"
        if not result_path.exists():
            # An unknown exit may still belong to a live worker that publishes
            # under this key, so only an observed return settles as blocked.
            if pending["phase"] == "returned":
                self.emit_fallback_telemetry(pending, "blocked")
            raise Blocked(
                "reviewer returned no result; pass not counted, explicit recovery required"
            )
        fields = [
            "--head",
            head,
            "--engine",
            pending["engine"],
            "--round",
            str(pending["round"]),
            "--base",
            self.state["base"],
            "--before",
            pending["before"],
            "--result-file",
            str(result_path),
        ]
        result = self.helper("ledger", "validate-result", *fields)
        # A late failure after result creation must not be silently accepted.
        if pending["phase"] != "returned":
            raise Blocked(
                "worker exit is unknown; reconcile before accepting its saved result"
            )
        recovery_sha256 = pending.get("result_recovery_sha256")
        if recovery_sha256:
            recovery = folder / "result.json.recovery.json"
            if digest(recovery) != recovery_sha256:
                raise Blocked("completed result recovery evidence changed")
            self.helper(
                "ledger",
                "recover-result",
                "--repo",
                self.args.repo,
                "--pr",
                str(self.args.pr),
                *fields,
                "--expected-recovery-sha256",
                recovery_sha256,
                "--historical-comment-ids-file",
                str(folder / "historical.json"),
            )
            result = self.helper("ledger", "validate-result", *fields)
        if result["status"] == "blocked":
            self.emit_fallback_telemetry(pending, "blocked")
            if pending.get("validation_origin"):
                # Automatic recovery would consume only the repair's transition
                # and silently drop the original candidate's fixes.
                raise Blocked("blocked validation repair requires explicit recovery")
            self.recover_blocked_pass(pending, head, result)
            return
        if result["status"] == "changed" and result["classification"] == "minor":
            effect = self.helper(
                "ledger", "classify-effect", "--base", pending["before"],
                "--head", head,
            )
            if effect.get("effect") not in ("behavioral", "non-behavioral"):
                raise Blocked("helper did not classify the completed range")
            if effect["effect"] == "behavioral":
                if pending.get("validation_origin"):
                    raise Blocked("classification recovery of a validation repair is unsupported")
                names = ["result.json", "historical.json"]
                names.extend(
                    name for name in ("validated.json", "before-comments.json", "before-threads.json")
                    if (folder / name).exists()
                )
                pending["classification_origin"] = {
                    "folder": pending["folder"], "head": head,
                    "files": {name: digest(folder / name) for name in names},
                }
                self.persist()
                self.complete_pass(pending)
                return
        if origin := pending.get("validation_origin"):
            original = next(a for a in self.state["attempts"] if a["attempt_id"] == origin)
            review_before = pending.get("review_before", pending["before"])
            receipt = original["validation_failure"]
            original_path = self.directory / original["folder"] / "result.json"
            if (
                digest(original_path) != receipt["result_sha256"]
                or receipt.get("before", receipt["head"]) != review_before
                or receipt["head"] != pending["before"]
                or self.state["head"] != review_before
            ):
                raise Blocked("original validation candidate changed after repair")
            prior = self.helper(
                "ledger", "validate-result", "--head", pending["before"],
                "--engine", pending["engine"], "--round", str(pending["round"]),
                "--base", self.state["base"], "--before", review_before,
                "--result-file", str(original_path),
            )
            combined = read(result_path)
            classifications = [prior["classification"], result["classification"]]
            combined.update(
                beforeSha=review_before,
                status="changed" if "changed" in (prior["status"], result["status"]) else "clean",
                classification=("material" if "material" in classifications else
                                "minor" if "minor" in classifications else None),
                findingFingerprints=list(dict.fromkeys(
                    prior["findingFingerprints"] + result["findingFingerprints"]
                )),
            )
            result_path = folder / "combined-result.json"
            if result_path.exists():
                if read(result_path) != combined:
                    raise Blocked("combined validation result changed")
            else:
                save(result_path, combined)
            fields[fields.index("--before") + 1] = review_before
            fields[fields.index("--result-file") + 1] = str(result_path)
            result = self.helper("ledger", "validate-result", *fields)
        self.dco(head)
        validation = self.resolved_validation(head)
        expected_validation = {
            "head": head,
            "result": result["resultSha256"],
        }
        if validation["mode"] != "legacy":
            expected_validation.update(
                {
                    "mode": validation["mode"],
                    "gates": validation["gates"],
                    "manifest_sha256": validation["manifest_sha256"],
                    "changed_paths_sha256": validation["changed_paths_sha256"],
                    "environment_sha256": validation["environment_sha256"],
                }
            )
        if not (folder / "validated.json").exists() and (
            citation := self.citable_gate(pending, head, result, validation)
        ):
            # The same gates already passed on this commit earlier in this run
            # and the pass changed nothing, so cite that run instead of
            # repeating it.
            if self.boundary() != head:
                raise Blocked("reviewed head changed before validation was cited")
            save(
                folder / "validated.json",
                {**expected_validation, "cited_gate": citation},
            )
        if not (folder / "validated.json").exists():
            for index, check in enumerate(validation["commands"]):
                try:
                    managed(
                        check["argv"],
                        folder / f"check-{index}.log",
                        check["environment"],
                    )
                except ProcessFailure as error:
                    if self.record_validation_failure(
                        pending, head, result, index, check["argv"], error
                    ):
                        return
                    raise
            if self.boundary() != head:
                raise Blocked("validation changed the reviewed head")
            save(folder / "validated.json", expected_validation)
            self.passed_gates[head] = {
                "identity": self.gate_identity(validation),
                "pass": pending["folder"],
            }
        saved_validation = read(folder / "validated.json")
        citation = (
            saved_validation.pop("cited_gate", None)
            if isinstance(saved_validation, dict)
            else None
        )
        if not self.validation_receipt_matches(saved_validation, expected_validation):
            raise Blocked("saved validation does not name this exact head and result")
        cited_pass = (
            self.verify_gate_citation(citation, expected_validation)
            if citation is not None
            else None
        )
        self.threads(folder / "threads.json")
        review_before = pending.get("review_before", pending["before"])
        intermediate = (
            command(
                [
                    "git",
                    "rev-list",
                    "--reverse",
                    "--ancestry-path",
                    f"{review_before}..{head}",
                ]
            ).splitlines()
            if head != review_before
            else []
        )
        save(folder / "heads.json", [review_before, *intermediate])
        summary = folder / "summary.txt"
        validation_label = (
            "Legacy caller-supplied validation commands"
            if validation["mode"] == "legacy"
            else "Repository-declared validation gates "
            + ", ".join(validation["gates"])
            + f" (manifest {validation['manifest_sha256']})"
        )
        summary.write_text(
            f"Runner-verified {pending['engine']} pass {pending['round']} at {head}.\n"
            f"Base: {self.state['base']}. Result: {result['status']}.\n"
            + self.settings_line(pending["engine"])
            + validation_label
            + (
                " passed at this exact head:\n"
                if cited_pass is None
                else f" passed at this exact head in {cited_pass} of this run and were"
                " not repeated after this clean pass left the head unchanged:\n"
            )
            + "\n".join(shlex.join(check["argv"]) for check in validation["commands"])
            + "\n"
        )
        self.decision(head)
        attestation = self.helper(
            "ledger",
            "attest",
            "--repo",
            self.args.repo,
            "--pr",
            str(self.args.pr),
            *fields,
            "--expected-result-sha256",
            result["resultSha256"],
            "--threads-file",
            str(folder / "threads.json"),
            "--expected-threads-sha256",
            digest(folder / "threads.json"),
            "--allowed-heads-file",
            str(folder / "heads.json"),
            "--historical-comment-ids-file",
            str(folder / "historical.json"),
            "--content-file",
            str(summary),
        )
        if attestation.get("verified") is not True:
            raise Blocked("helper did not verify the pass attestation")
        next_step = self.decision(head)
        passes = next_step["passes"]
        if len(passes) != len(self.state["completed"]) + 1 or (
            passes[-1]["engine"],
            passes[-1]["round"],
            passes[-1]["head"],
        ) != (pending["engine"], pending["round"], head):
            raise Blocked("ledger did not advance by exactly the authorized pass")
        self.emit_fallback_telemetry(pending, result["status"], head)
        self.state.update(head=head, completed=passes, pending=None, status="running")
        self.persist()

    def recover_blocked_pass(
        self, pending: dict[str, Any], head: str, result: dict[str, Any]
    ) -> None:
        attempts = [a for a in self.state["attempts"] if a["attempt_id"] == pending["attempt_id"]]
        if len(attempts) != 1 or attempts[0].get("exit_status") != 0:
            raise Blocked("blocked-pass recovery requires a successful observed worker return")
        folder = self.directory / pending["folder"]
        check_before = self.state["base"] if pending["before"] == head else pending["before"]
        receipt = self.helper(
            "ledger", "check-blocked-round", *self.scope(head),
            "--base", self.state["base"], "--before", check_before,
            "--engine", pending["engine"], "--round", str(pending["round"]),
        )
        if receipt.get("recoverable") is not True:
            raise Blocked("blocked pass has no verified ordering or label slip")
        self.dco(head)
        validation = self.resolved_validation(head)
        expected = dict(head=head, result=result["resultSha256"], validation=validation, receipt=receipt)
        saved = folder / "blocked-recovery.json"
        if saved.exists():
            if read(saved) != expected:
                raise Blocked("blocked-pass recovery evidence changed")
        else:
            for index, check in enumerate(validation["commands"]):
                managed(check["argv"], folder / f"recovery-check-{index}.log", check["environment"])
            if self.boundary() != head:
                raise Blocked("validation changed the blocked pass's head")
            save(saved, expected)
        self.helper(
            "controller", "recover-pass", *self.scope(head),
            "--base", self.state["base"], "--before", pending["before"],
            "--engine", pending["engine"], "--round", str(pending["round"]),
            "--run-id", self.state["run_id"], "--result-file", str(folder / "result.json"),
        )
        decision = self.decision(head)
        passes = decision["passes"]
        if len(passes) != len(self.state["completed"]) + 1 or passes[-1] != dict(
            engine=pending["engine"], round=pending["round"], head=head, classification="blocked",
        ):
            raise Blocked("ledger did not consume exactly the blocked pass")
        self.state.update(head=head, completed=passes, pending=None, status="running")
        self.persist()

    def telemetry_script(self, engine: str, name: str) -> Path | None:
        """Locate the worker engine's own telemetry helper in the pinned installation."""
        installation = self.directory / "installation"
        if engine == "gemini":
            path = installation / "agy/.agents/skills/critique/scripts" / name
            return path if path.is_file() and not path.is_symlink() else None
        relative = (
            f"{'.codex' if engine == 'codex' else '.claude'}"
            f"/skills/critique/scripts/{name}"
        )
        manifest = installation / "manifest.json"
        recorded = (self.state.get("installation") or {}).get("manifest_sha256")
        path = installation / "native" / relative
        if (
            not recorded
            or not manifest.is_file()
            or digest(manifest) != recorded
            or path.is_symlink()
            or not path.is_file()
            or read(manifest)["files"].get(relative) != digest(path)
        ):
            return None
        return path

    def telemetry_json(self, argv: list[str]) -> dict[str, Any] | None:
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("AGENT_LOOP_", "ACTIVELOOM_"))
        }
        result = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=120,
            env=env,
            stdin=subprocess.DEVNULL,
        )
        if result.returncode:
            return None
        try:
            value = json.loads(result.stdout)
        except ValueError:
            return None
        return value if isinstance(value, dict) else None

    def telemetry_boundary(
        self, engine: str, number: int, head: str, folder: Path
    ) -> dict[str, Any]:
        """Mint the pass key and take the start snapshot before any worker runs.

        Telemetry never blocks a pass: a failure leaves the boundary without a
        key or snapshot, and the reviewer falls back to opening its own.
        """
        directory = folder / "telemetry-boundary"
        boundary: dict[str, Any] = {
            "directory": str(directory.relative_to(self.directory)),
            "key": None,
            "snapshot_sha256": None,
            "extraction_enabled": False,
        }
        try:
            self.verify_control()
            if directory.is_symlink():
                raise Blocked("telemetry directory cannot be a symlink")
            # Only an interrupted preparation, which launched nothing, leaves one.
            if directory.exists():
                shutil.rmtree(directory)
            directory.mkdir(mode=0o700)
            minted = self.telemetry_json(
                [
                    "node",
                    str(self.control / "telemetry-pass-key.js"),
                    self.args.repo,
                    str(self.args.pr),
                    str(self.state["run_id"]),
                    str(self.state["actor"]),
                    engine,
                    "review",
                    str(number),
                    head,
                ]
            )
            key = (minted or {}).get("idempotencyKey")
            if not isinstance(key, str):
                raise Blocked("pass key unavailable")
            save(directory / "pass-key.json", {"idempotencyKey": key})
            boundary["key"] = key
            start = directory / "usage-start.json"
            usage = self.telemetry_script(engine, "usage-snapshot.js")
            if usage is not None:
                measurement = self.telemetry_json(
                    [
                        "node",
                        str(usage),
                        "snapshot",
                        "--out",
                        str(start),
                        "--session-log",
                        str(directory / EPHEMERAL_SESSION_LOG),
                    ]
                )
                boundary["extraction_enabled"] = (
                    (measurement or {}).get("enabled") is True
                )
            # Agy's helper and a disabled extraction gate write no snapshot.
            if start.is_file() and not start.is_symlink():
                boundary["snapshot_sha256"] = digest(start)
        except (Blocked, OSError, ValueError, subprocess.SubprocessError) as error:
            print(f"Telemetry boundary incomplete: {error}", file=sys.stderr, flush=True)
        return boundary

    def telemetry_intact(self, boundary: dict[str, Any]) -> bool:
        directory = self.directory / boundary["directory"]
        start = directory / "usage-start.json"
        recorded = boundary.get("snapshot_sha256")
        try:
            return read(directory / "pass-key.json") == {
                "idempotencyKey": boundary["key"]
            } and (
                digest(start) == recorded
                if recorded
                else not (start.exists() or start.is_symlink())
            )
        except (Blocked, OSError, ValueError):
            return False

    def telemetry_directory(self, pending: dict[str, Any]) -> Path | None:
        """The boundary a worker may reuse, or None when it must open its own."""
        boundary = pending.get("telemetry")
        # A checkpoint written before the runner owned this boundary has none.
        if not boundary or not boundary.get("key"):
            return None
        directory_name = boundary.get("directory")
        if not isinstance(directory_name, str):
            return None
        if not self.telemetry_intact(boundary):
            print(
                "Telemetry boundary changed before launch; the reviewer opens its own",
                file=sys.stderr,
                flush=True,
            )
            return None
        return self.directory / directory_name

    def issue_comments(self) -> list[dict[str, Any]]:
        pages = json.loads(
            self.ledger_gh(
                [
                    "api",
                    f"repos/{self.args.repo}/issues/{self.args.pr}/comments",
                    "--paginate",
                    "--slurp",
                ]
            )
        )
        return [
            {"id": c["id"], "body": c["body"] or "", "author": c["user"]["login"]}
            for page in pages
            for c in page
        ]

    def telemetry_recorded(self, key: str, rows: list[dict[str, Any]]) -> bool:
        """Ask the ledger for presence without passing metrics to a reviewer."""
        outcome = self.helper(
            "ledger", "telemetry-recorded", "--repo", self.args.repo,
            "--pr", str(self.args.pr), "--idempotency-key", key,
        )
        return outcome.get("recorded") is True

    def telemetry_stance(self, pending: dict[str, Any]) -> str:
        adversarial = 2 if self.state["config"]["tier"] == "deep" else 1
        first_read = not any(
            item.get("engine") == pending["engine"] for item in self.state["completed"]
        )
        if pending["round"] <= adversarial or first_read:
            return "adversarial"
        return "convergence"

    def telemetry_findings(
        self, pending: dict[str, Any], rows: list[dict[str, Any]], output: Path
    ) -> dict[str, Any] | str:
        """Derive this pass's finding counts from the ledger, or say why not.

        Unknown counts are never zero, so any gap returns a reason instead.
        """
        folder = self.directory / pending["folder"]
        if digest(folder / "historical.json") != pending["historical_sha256"]:
            return "pre-pass comment snapshot changed"
        historical = set(read(folder / "historical.json"))
        engines = {pending["engine"]} | (
            {"antigravity"} if pending["engine"] == "gemini" else set()
        )
        actor = self.state["actor"]

        # A cleanup lane in the same pass posts findings the ledger cannot
        # attribute to either lane, so its presence must be known.
        before = folder / "before-comments.json"
        recorded = pending.get("before_comments_sha256")
        if not recorded or not before.is_file() or digest(before) != recorded:
            return "pre-pass issue comments unavailable"
        earlier = {row["id"] for row in read(before)}
        cleanup = False
        for row in rows:
            marker = REFACTOR_MARKER.search(row["body"])
            if marker and row["id"] not in earlier and row["author"] == actor:
                cleanup |= marker["engine"] in engines

        self.threads(output / "threads.json")
        severity: dict[tuple[str, int], str] = {}
        prior_fingerprints: set[str] = set()
        prior_fix = False
        posted_findings: set[tuple[str, int]] = set()
        outcomes: dict[tuple[str, int], str] = {}
        for page in read(output / "threads.json"):
            threads = page["data"]["repository"]["pullRequest"]["reviewThreads"]
            for thread in threads["nodes"]:
                for comment in thread["comments"]["nodes"]:
                    if (comment.get("author") or {}).get("login") != actor:
                        continue
                    line = str(comment.get("body") or "").split("\n", 1)[0]
                    prior = comment["databaseId"] in historical
                    match = FINDING_MARKER.fullmatch(line) or DISPOSITION_MARKER.fullmatch(
                        line
                    )
                    if not match:
                        continue
                    ident = (match["fingerprint"], int(match["occurrence"]))
                    own = (
                        not prior
                        and match["engine"] in engines
                        and int(match["round"]) == pending["round"]
                    )
                    if "severity" in match.groupdict():
                        severity[ident] = match["severity"]
                        if prior:
                            prior_fingerprints.add(match["fingerprint"])
                        elif own:
                            posted_findings.add(ident)
                    elif prior:
                        prior_fix |= match["outcome"] == "fixed"
                    elif own:
                        outcomes[ident] = match["outcome"]
        posted = posted_findings | set(outcomes)
        if cleanup and posted:
            return "cleanup and review findings share this pass"
        if prior_fix and {f for f, _ in posted_findings} - prior_fingerprints:
            return "chain-induced regressions need a blame trace"
        ladder = {
            name: {bucket: 0 for bucket in OUTCOME_BUCKETS.values()}
            for name in ("blocking", "major", "minor", "nit")
        }
        for ident, outcome in outcomes.items():
            if ident not in severity:
                return "a disposition has no finding severity"
            ladder[severity[ident]][OUTCOME_BUCKETS[outcome]] += 1
        return {
            "posted": len(posted),
            "bySeverityAndOutcome": ladder,
            "chainInducedRegressions": 0,
        }

    def pass_attempts(self, pending: dict[str, Any]) -> list[dict[str, Any]]:
        """Return the current pass's automatic-retry attempts in launch order."""
        identities = [pending.get("idle_exit_origin"),
                      pending.get("incomplete_exit_origin"),
                      pending.get("attempt_id")]
        expected = [identity for identity in identities if identity is not None]
        if len(expected) != len(set(expected)):
            return []
        by_id = {attempt.get("attempt_id"): attempt
                 for attempt in self.state.get("attempts", [])
                 if attempt.get("attempt_id") in expected}
        return [by_id[identity] for identity in expected if identity in by_id]

    def agy_usage(self, pending: dict[str, Any], output: Path) -> Path | None:
        """Aggregate unchanged receipts bound to every invocation in this pass."""
        if pending["engine"] != "gemini" or not self.telemetry_intact(pending["telemetry"]):
            return None
        attempts = self.pass_attempts(pending)
        expected = 1 + int(bool(pending.get("idle_exit_origin")
                                or pending.get("incomplete_exit_origin")))
        if len(attempts) != expected:
            return None
        fields = {"input_tokens", "output_tokens", "thinking_tokens",
                  "cache_read_tokens", "total_tokens"}
        measurements: list[dict[str, int]] = []
        for attempt in attempts:
            receipt = self.directory / attempt["folder"] / "agy-usage.json"
            if (attempt.get("exit_status") != 0 or attempt.get("review_started") is not True
                    or not attempt.get("usage_sha256") or receipt.is_symlink()
                    or not receipt.is_file() or digest(receipt) != attempt["usage_sha256"]):
                return None
            value = read(receipt)
            if (not isinstance(value, dict) or value.get("version") != 1
                    or value.get("attempt_id") != attempt["attempt_id"]):
                return None
            raw = value.get("usage")
            if (not isinstance(raw, dict) or not raw or not set(raw) <= fields
                    or any(type(v) is not int or not 0 <= v <= 2**53 - 1
                           for v in raw.values())):
                return None
            measurements.append(raw)
        aggregate: dict[str, int] = {}
        for field in fields:
            if all(field in measurement for measurement in measurements):
                total = sum(measurement[field] for measurement in measurements)
                if total > 2**53 - 1:
                    return None
                aggregate[field] = total
        # The CLI does not provide an observed model or per-lens attribution.
        tokens = [{"model": None, "effort": None,
                   "input": aggregate.get("input_tokens"),
                   "output": aggregate.get("output_tokens"),
                   "cacheRead": aggregate.get("cache_read_tokens"), "cacheWrite": None,
                   "reasoning": aggregate.get("thinking_tokens"),
                   "providerBuckets": {"total_tokens": aggregate["total_tokens"]}
                   if "total_tokens" in aggregate else {}}]
        target = output / "telemetry-tokens.json"
        save(target, tokens)
        return target

    def fallback_telemetry(
        self, pending: dict[str, Any], status: str, head: str
    ) -> str:
        boundary = pending.get("telemetry")
        if not boundary or not boundary.get("key"):
            return "not emitted: this pass has no runner-owned boundary"
        engine = pending["engine"]
        usage = self.telemetry_script(engine, "usage-snapshot.js")
        if usage is None:
            return "not emitted: the engine's usage helper is unavailable"
        rows = self.issue_comments()
        try:
            already_recorded = self.telemetry_recorded(boundary["key"], rows)
        except Blocked:
            already_recorded = False
        directory = self.directory / boundary["directory"]
        output = directory / ("runner-" + uuid.uuid4().hex)
        output.mkdir(mode=0o700)
        start = (
            directory / "usage-start.json"
            if self.telemetry_intact(boundary)
            else output / "no-start.json"
        )
        delta = self.telemetry_json(
            [
                "node",
                str(usage),
                "delta",
                "--start",
                str(start),
                "--out-dir",
                str(output),
                "--session-log",
                str(directory / EPHEMERAL_SESSION_LOG),
            ]
        )
        if delta is None or not isinstance(delta.get("tokenSource"), str):
            return "not emitted: the usage helper failed"
        if delta.get("emit") is not True:
            return "not emitted: emission is disabled"
        if delta.get("enabled") is True:
            if tokens := self.agy_usage(pending, output):
                delta.update(tokenSource="terminal-json", tokensFile=str(tokens))
        # The launcher interval is measured even when an ephemeral worker has
        # no token log. Use only a settled, matching attempt; resumption must
        # never include time spent waiting for an operator or invent a duration.
        if delta.get("enabled") is True and delta.get("durationSeconds") is None:
            attempts = self.pass_attempts(pending)
            durations: list[int | float] = []
            for attempt in attempts:
                duration = attempt.get("duration_seconds")
                if (
                    attempt.get("exit_status") != 0
                    or attempt.get("review_started") is not True
                    or (type(duration) is not int and type(duration) is not float)
                    or not math.isfinite(duration)
                    or duration < 0
                ):
                    break
                durations.append(duration)
            if attempts and len(durations) == len(attempts):
                delta["durationSeconds"] = round(sum(durations), 3)
        if already_recorded:
            if delta.get("enabled") is True and delta.get("durationSeconds") is not None:
                # The record may name either end of a head-moving pass; its key binds both.
                for recorded_head in dict.fromkeys((head, pending["before"])):
                    outcome = self.helper(
                        "ledger", "enrich-telemetry-duration", *self.scope(recorded_head),
                        "--base", self.state["base"], "--engine", engine,
                        "--round", str(pending["round"]),
                        "--idempotency-key", boundary["key"],
                        "--duration-seconds", str(delta["durationSeconds"]),
                    )
                    if outcome.get("emitted") is True:
                        return "preserved the reviewer's record with measured duration"
                return "duration enrichment unavailable; preserved the reviewer's record"
            return "the reviewer already emitted this pass's record"
        findings = self.telemetry_findings(pending, rows, output)
        if isinstance(findings, str):
            return f"not emitted: findings measurement unavailable ({findings})"
        save(output / "findings.json", findings)
        arguments = [
            "--repo",
            self.args.repo,
            "--pr",
            str(self.args.pr),
            "--engine",
            engine,
            "--base",
            self.state["base"],
            "--head",
            head,
            "--pass-type",
            "review",
            "--review-tier",
            self.state["config"]["tier"],
            "--trigger",
            "autonomous",
            "--round",
            str(pending["round"]),
            "--stance",
            self.telemetry_stance(pending),
            "--status",
            status,
            "--token-source",
            delta["tokenSource"],
            "--idempotency-key",
            boundary["key"],
            "--telemetry-run-id",
            str(self.state["run_id"]),
            "--findings-file",
            str(output / "findings.json"),
        ]
        stack_helper = self.telemetry_script(engine, "prompt-stack-hash.js")
        stack = (
            self.telemetry_json(
                ["node", str(stack_helper), "--repo-root", str(self.repository_root())]
            )
            if stack_helper
            else None
        ) or {}
        for flag, source, field in (
            ("--engine-version", delta, "engineVersion"),
            ("--duration-seconds", delta, "durationSeconds"),
            ("--tokens-file", delta, "tokensFile"),
            ("--lanes-file", delta, "lanesFile"),
            ("--prompt-stack-sha256", stack, "promptStackSha256"),
            ("--prompt-stack-version", stack, "promptStackVersion"),
            ("--repo-instructions-sha256", stack, "repoInstructionsSha256"),
        ):
            if source.get(field) is not None:
                arguments += [flag, str(source[field])]
        outcome = self.helper("ledger", "emit-telemetry", *arguments)
        if isinstance(outcome.get("recoveryRecord"), dict):
            save(output / "metrics-recovery.json", outcome["recoveryRecord"])
        if outcome.get("emitted") is True:
            return f"emitted {status} record"
        reason = str(outcome.get("error") or "the ledger declined the record")
        recovery = output / "metrics-recovery.json"
        return f"not emitted: {reason}" + (f"; recovery: {recovery}" if recovery.is_file() else "")

    def emit_fallback_telemetry(
        self, pending: dict[str, Any], status: str, head: str | None = None
    ) -> None:
        """Publish the pass's record when its reviewer did not. Never raises."""
        try:
            outcome = self.fallback_telemetry(pending, status, head or pending["before"])
        except Blocked as error:
            outcome = f"not emitted: {error}"
        except Exception as error:  # A telemetry defect must never fail the pass.
            outcome = f"not emitted: {type(error).__name__}"
        print(f"Runner telemetry: {outcome}", file=sys.stderr, flush=True)

    def settings_line(self, engine: str) -> str:
        settings = self.settings_call("selected", self.state, engine, "reviewer")
        if not settings:
            return "Reviewer settings: not recorded by this run.\n"
        return f"Reviewer settings: {self.settings_call('describe', settings)}.\n"

    def run(self) -> str:
        if (self.directory / "abort.json").exists():
            raise Blocked("abort recovery exists; complete --abort-run, then explicitly authorize --restart --restart-aborted <run-id> (new budget)")
        self.initialize()
        if self.state["status"] in ("converged", "plan-complete", "exhausted"):
            if self.boundary() != self.state["head"]:
                raise Blocked("terminal result belongs to a different head")
            return str(self.state["status"])
        self.preflight()
        self.dco(self.boundary())
        if self.state.get("finishing"):
            terminal = self.state["finishing"]
            if self.boundary() != self.state["head"]:
                raise Blocked("head changed during finalization")
            self.helper(
                "controller",
                "finish-run",
                *self.scope(self.state["head"]),
                "--run-id",
                str(self.state["run_id"]),
                "--outcome",
                "converged" if terminal == "converged" else "exhausted",
            )
            self.state.update(status=terminal, finishing=None)
            self.persist()
            return str(terminal)
        if self.state["run_id"] is None:
            config = self.state["config"]
            started = self.helper(
                "controller",
                "start-run",
                *self.scope(self.state["start_head"]),
                "--base",
                self.state["base"],
                "--tier",
                config["tier"],
                "--trigger",
                str(self.args.trigger) if config["tier"] == "deep" else "none",
                # A plan the user named is recorded as explicit and never drawn.
                "--order-source",
                config.get("order_source", "explicit"),
                *(part for item in config.get("exclude", []) for part in ("--exclude", item)),
                "--" + config["mode"],
                config["plan"],
                "--authorization-file",
                str(self.directory / "authorization.txt"),
                *(["--restart"] if config.get("restart") else []),
                *(["--restart-from-run", config["restart_aborted"]] if config.get("restart_aborted") else []),
                *(
                    ["--scope-decision", config["scope_decision"]]
                    if config.get("scope_decision")
                    else []
                ),
                *(
                    ["--scope-decided-by", config["scope_decided_by"]]
                    if config.get("scope_decided_by")
                    else []
                ),
            )
            self.state["run_id"] = started["run_id"]
            if config.get("order_source") == "profile":
                self.state["sequence"] = ",".join(started["sequence"])
            self.state["tier_in_run"] = True
            self.persist()
        if not self.state.get("metadata_posted"):
            engines = [
                "gemini" if e.strip() == "antigravity" else e.strip()
                for e in self.plan().split(",")
            ]
            reviewers = list(dict.fromkeys(e for e in engines if e != self.args.author))
            roster_state = self.helper(
                "ledger",
                "read-roster",
                "--repo",
                self.args.repo,
                "--pr",
                str(self.args.pr),
            )
            if roster_state.get("present") and (
                roster_state["author"] != self.args.author
                or set(roster_state["reviewers"]) != set(reviewers)
            ):
                raise Blocked(
                    "existing roster differs from this plan; explicitly reconcile it first"
                )
            # A single-engine finite plan may run, but cannot claim independent coverage.
            if reviewers and not (
                roster_state.get("present") and roster_state.get("version") == 2
            ):
                roster = self.directory / "roster.txt"
                labels = {"codex": "Codex", "claude": "Claude", "gemini": "Gemini"}
                roster.write_text(
                    f"Review author: {labels[self.args.author]}. Independent reviewers: "
                    + ", ".join(labels[e] for e in reviewers) + ".\n"
                )
                self.helper(
                    "ledger",
                    "post-roster",
                    *self.scope(self.state["head"]),
                    "--author",
                    self.args.author,
                    "--reviewers",
                    ",".join(reviewers),
                    "--content-file",
                    str(roster),
                )
            if not self.state.get("tier_in_run"):
                # Preserve setup recovery for a run started by an older controller.
                tier = self.directory / "tier.txt"
                trigger = self.args.trigger if self.args.tier == "deep" else "none"
                tier.write_text(
                    f"<!-- local-review-tier:v1 tier={self.args.tier} trigger={trigger} head={self.state['head']} -->\n"
                    f"{self.args.tier.title()} review at `{self.state['head'][:12]}` "
                    f"(trigger {trigger}); scope and authorization are in the run-start comment.\n"
                )
                self.helper(
                    "ledger", "post-pr-comment", *self.scope(self.state["head"]),
                    "--body-file", str(tier),
                )
            self.state["metadata_posted"] = True
            self.persist()
        while True:
            if self.state["pending"]:
                pending = self.state["pending"]
                legacy_proof = getattr(self.args, "reconcile_legacy_preflight", None)
                if legacy_proof and pending["phase"] == "launching":
                    self.reconcile_legacy_preflight(pending, legacy_proof)
                if pending["phase"] == "preflight_failed":
                    self.recover_preflight(pending)
                elif pending["phase"] == "capacity_failed":
                    self.recover_capacity(pending)
                elif pending["phase"] == "idle_exit_failed":
                    self.recover_idle_exit(pending)
                elif pending["phase"] == "incomplete_exit_failed":
                    self.recover_incomplete_exit(pending)
                elif pending["phase"] == "startup_stall_failed":
                    self.recover_startup_stall(pending)
                elif pending["phase"] == "provider_500_failed":
                    self.recover_provider_500(pending)
                elif pending["phase"] == "validation_failed":
                    self.recover_validation(pending)
                elif pending["phase"] == "cleanup_blocked":
                    self.recover_cleanup(pending)
                elif pending["phase"] == "prepared":
                    self.launch(pending)
                else:
                    self.complete_pass(pending)
                continue
            head = self.boundary()
            if head != self.state["head"]:
                raise Blocked("head changed outside an owned review pass")
            decision = self.decision(head)
            if decision["passes"] != self.state["completed"]:
                raise Blocked("unexpected pass evidence; reconcile before resuming")
            status = decision["status"]
            if status != "next":
                if status not in ("converged", "plan-complete", "exhausted"):
                    raise Blocked("unknown terminal decision")
                self.state["finishing"] = status
                self.persist()
                self.helper(
                    "controller",
                    "finish-run",
                    *self.scope(head),
                    "--run-id",
                    str(self.state["run_id"]),
                    "--outcome",
                    "converged" if status == "converged" else "exhausted",
                )
                self.state["status"] = status
                self.state["finishing"] = None
                self.persist()
                return str(status)
            engine, number = decision["engine"], decision["round"]
            authorization = self.helper(
                "controller",
                "authorize-pass",
                *self.scope(head),
                "--base",
                self.state["base"],
                "--engine",
                engine,
                "--round",
                str(number),
            )
            if authorization.get("run_id") != self.state["run_id"]:
                raise Blocked("active run changed before launch")
            folder = self.directory / f"pass-{len(self.state['completed']) + 1}"
            # pending is persisted before launch. With no pending pass, only
            # pre-launch snapshot files may be left by an interrupted export.
            if folder.is_symlink():
                raise Blocked("pass directory cannot be a symlink")
            folder.mkdir(mode=0o700, exist_ok=True)
            if any(
                p.is_symlink()
                or not (
                    p.is_file()
                    and p.name
                    in (
                        "before-threads.json",
                        "before-comments.json",
                        "historical.json",
                    )
                    or p.is_dir()
                    and p.name == "telemetry-boundary"
                )
                for p in folder.iterdir()
            ):
                raise Blocked(
                    "unexpected uncheckpointed pass evidence; reconcile before launch"
                )
            ids = self.threads(folder / "before-threads.json")
            self.comments(folder / "before-comments.json")
            save(folder / "historical.json", ids)
            pending = {
                "engine": engine,
                "round": number,
                "before": head,
                "folder": folder.name,
                # launch() alone moves a pass to "launching" once its attempt
                # is recorded; until then nothing has started and resume may
                # relaunch it.
                "phase": "prepared",
                "historical_sha256": digest(folder / "historical.json"),
                "before_threads_sha256": digest(folder / "before-threads.json"),
                "before_comments_sha256": digest(folder / "before-comments.json"),
                "telemetry": self.telemetry_boundary(engine, number, head, folder),
            }
            self.state["pending"] = pending
            self.persist()
            self.launch(pending)


def never_started(state: dict[str, Any]) -> bool:
    """Whether `start-run` never returned a run, so no pass ran and new arguments may replace the plan.

    A run published just before a crash is safe: `start-run` refuses to compete with it.
    """
    return (
        state.get("version") == 2
        and state.get("run_id") is None
        and not state.get("pending")
        and not state.get("finishing")
        and state.get("status") not in TERMINAL_STATUSES
    )


def archive_terminal_checkpoint(directory: Path, *, aborted: bool = False) -> bool:
    checkpoint = directory / "state.json"
    if checkpoint.is_symlink():
        raise Blocked("checkpoint file cannot be a symlink")
    if not checkpoint.exists():
        return False
    state = read(checkpoint)
    if not aborted and never_started(state):
        return False
    if not aborted and (
        state.get("status") not in ("converged", "plan-complete", "exhausted")
        or state.get("pending") is not None
        or state.get("finishing")
    ):
        raise Blocked("cannot restart a nonterminal review checkpoint; use --resume or inspect --diagnose for explicit abort recovery")
    run_id = state.get("run_id")
    if not isinstance(run_id, str) or not re.fullmatch(r"[0-9a-f]{64}", run_id):
        raise Blocked("terminal checkpoint has no valid run id")
    archive = directory.with_name(directory.name + "-run-" + run_id)
    if archive.exists() or archive.is_symlink():
        raise Blocked(
            "terminal checkpoint archive already exists; reconcile before restart"
        )
    directory.rename(archive)
    directory.mkdir(mode=0o700)
    return True


def verify_aborted_archive(args: argparse.Namespace, archive: Path) -> None:
    if archive.is_symlink() or not archive.is_dir():
        raise Blocked("preserved aborted archive must be a regular directory")
    old = Runner(args, archive)
    receipt = read(archive / "abort.json")
    snapshot = receipt.get("snapshot") if isinstance(receipt, dict) else None
    if (
        not isinstance(snapshot, dict)
        or receipt.get("version") != 1
        or receipt.get("phase") != "aborted"
        or receipt.get("evidence_sha256") != json_digest(snapshot)
        or old.state.get("version") != 2
        or old.state.get("run_id") != args.restart_aborted
        or snapshot.get("run_id") != args.restart_aborted
        or snapshot.get("checkpoint_head") != old.state.get("head")
        or old.state.get("config", {}).get("repo") != args.repo
        or old.state.get("config", {}).get("pr") != args.pr
        or not old.state.get("control_hashes")
        or snapshot.get("files") != old.recovery_files()
    ):
        raise Blocked("preserved aborted archive conflicts with its receipt")
    old.verify_control()


def recovery_main(arguments: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Inspect or explicitly abort an interrupted review; never launches a worker.")
    parser.add_argument("--repo", required=True)
    parser.add_argument("--pr", required=True, type=int)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--diagnose", action="store_true")
    action.add_argument("--abort-run", metavar="RUN_ID")
    parser.add_argument("--evidence-sha256")
    args = parser.parse_args(arguments)
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", args.repo) or args.pr < 1:
        parser.error("invalid repository or PR")
    if args.abort_run and (
        not re.fullmatch(r"[0-9a-f]{64}", args.abort_run)
        or not re.fullmatch(r"[0-9a-f]{64}", args.evidence_sha256 or "")
    ):
        parser.error("--abort-run requires the diagnosed run ID and --evidence-sha256")
    if args.diagnose and args.evidence_sha256:
        parser.error("--evidence-sha256 authorizes abort only")
    common = Path(command(["git", "rev-parse", "--git-common-dir"])).resolve()
    directory = common / "activeloom-review" / f"{args.repo.replace('/', '-')}-{args.pr}"
    if not (directory / "state.json").is_file():
        raise Blocked(f"no review checkpoint exists for this PR: {directory}")
    # Open existing lock files only: diagnosis must not create checkpoint state.
    with ExitStack() as stack:
        for path in (directory.parent / (directory.name + ".lock"), directory / "runner.lock"):
            if path.is_symlink() or directory.is_symlink():
                raise Blocked("recovery paths cannot be symlinks")
            lock = stack.enter_context(path.open("r"))
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise Blocked("another runner owns this PR; wait for it to stop before recovery") from error
        digest(directory / "state.json")
        runner = Runner(args, directory)
        if runner.state["config"]["repo"] != args.repo or runner.state["config"]["pr"] != args.pr:
            raise Blocked("checkpoint repository or PR identity differs")
        if args.abort_run:
            if args.abort_run != runner.state.get("run_id"):
                raise Blocked("abort authorization names a different run")
            receipt = runner.abort_run(args.evidence_sha256)
            print(json.dumps({"status": "aborted", "run_id": args.abort_run,
                              "receipt": str(directory / "abort.json"),
                              "head": receipt["snapshot"]["head"],
                              "next": "Separate --restart --restart-aborted <run_id> authorization creates a NEW budget; previous convergence is not implied."}))
            return 0
        report = runner.diagnose_recovery()
        snapshot = report["snapshot"]
        print(json.dumps({"run_id": snapshot["run_id"], "head": snapshot["head"],
                          "checkpoint_head": snapshot["checkpoint_head"],
                          "pending": runner.state.get("pending"),
                          "attempts": runner.state.get("attempts"),
                          "completed": runner.state.get("completed"),
                          "ledger": snapshot["ledger"], "end": report["end"],
                          "workers": report["workers"], "blockers": report["blockers"],
                          "evidence_sha256": report["evidence_sha256"],
                          "checkpoint": str(directory)}, sort_keys=True))
        return 2 if report["blockers"] else 0


def main(argv: list[str] | None = None) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    if arguments == ["--validate-contract"]:
        try:
            return validate_contract_command()
        except (Blocked, OSError, ValueError, KeyError) as error:
            print(f"validation contract invalid: {error}", file=sys.stderr)
            return 2
    if os.environ.get("AGENT_LOOP_REVIEW_RESULT_FILE"):
        raise Blocked("a one-pass reviewer cannot start another chain runner")
    if any(
        a in ("--diagnose", "--abort-run") or a.startswith("--abort-run=")
        for a in arguments
    ):
        try:
            return recovery_main(arguments)
        except (Blocked, OSError, ValueError, KeyError) as error:
            print(f"review-chain blocked: {error}", file=sys.stderr)
            return 2
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--pr", required=True, type=int)
    parser.add_argument("--base", required=True)
    parser.add_argument("--tier", required=True, choices=("lean", "deep"))
    parser.add_argument("--author", required=True, choices=tuple(LAUNCHERS))
    parser.add_argument(
        "--trigger", help="all resolved Deep trigger ids, comma-separated"
    )
    plan = parser.add_mutually_exclusive_group(required=True)
    plan.add_argument("--chain")
    plan.add_argument("--cycle")
    parser.add_argument("--until-converged", action="store_true")
    parser.add_argument(
        "--check",
        action="append",
        help=(
            "legacy required full-suite command (argv syntax; no shell); omit when "
            f"the pinned target policy contains {VALIDATION_CONTRACT}"
        ),
    )
    parser.add_argument(
        "--authorization-file",
        required=True,
        help="public-safe scope and tier rationale",
    )
    parser.add_argument("--require-dco", action="store_true")
    parser.add_argument(
        "--scope-decision",
        choices=("keep", "split"),
        help="scope decision forwarded to start-run when its scope checkpoint fires",
    )
    parser.add_argument(
        "--scope-decided-by",
        choices=("user",),
        help="required with --scope-decision: the runner carries only a decision the user made",
    )
    parser.add_argument(
        "--order-source",
        choices=("explicit", "profile"),
        default="explicit",
        help="profile when --cycle is the review profile's order; the controller may draw it",
    )
    parser.add_argument(
        "--exclude", action="append", metavar="ENGINE:REASON",
        help="with --order-source profile, one engine of that order this run leaves out",
    )
    parser.add_argument("--resume", action="store_true")
    parser.add_argument(
        "--restart",
        action="store_true",
        help="explicitly authorize a new run after the prior run has ended",
    )
    parser.add_argument("--restart-aborted", metavar="RUN_ID",
                        help="bind --restart to one aborted run; repeats resume its successor")
    parser.add_argument(
        "--recover-preflight",
        action="store_true",
        help="retry a proven preflight-only attempt within the same run",
    )
    parser.add_argument(
        "--migrate-controller",
        metavar="COMMIT",
        help="explicitly adopt this clean controller commit for a v1 checkpoint",
    )
    parser.add_argument(
        "--reconcile-legacy-preflight",
        metavar="LOG_SHA256",
        help="explicitly verify a supported v1 pre-execution rejection log",
    )
    parser.add_argument(
        "--legacy-controller-log",
        nargs=2,
        metavar=("PATH", "SHA256"),
        help="original v1 controller output and reviewed hash proving Git exit 128",
    )
    parser.add_argument(
        "--repair-installation",
        action="store_true",
        help="preserve and replace the managed installation at its existing pins",
    )
    args = parser.parse_args(arguments)
    if args.restart_aborted and (not args.restart or not re.fullmatch(r"[0-9a-f]{64}", args.restart_aborted)):
        parser.error("--restart-aborted requires --restart and a full run ID")
    if (
        args.recover_preflight or args.migrate_controller or args.repair_installation
    ) and not args.resume:
        parser.error("recovery and controller migration require --resume")
    if args.reconcile_legacy_preflight and (
        not args.recover_preflight
        or not re.fullmatch(r"[0-9a-f]{64}", args.reconcile_legacy_preflight)
    ):
        parser.error(
            "legacy proof requires --recover-preflight and the reviewed log SHA256"
        )
    if args.legacy_controller_log and (
        not args.reconcile_legacy_preflight
        or not re.fullmatch(r"[0-9a-f]{64}", args.legacy_controller_log[1])
    ):
        parser.error(
            "legacy controller log requires legacy reconciliation and its SHA256"
        )
    if not re.fullmatch(r"[0-9a-f]{40}", args.base):
        parser.error("--base must be a pinned full commit SHA")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", args.repo) or args.pr < 1:
        parser.error("invalid repository or PR")
    if bool(args.cycle) != args.until_converged:
        parser.error("--cycle requires --until-converged; --chain does not use it")
    if args.order_source == "profile" and not args.cycle:
        parser.error("--order-source profile requires --cycle")
    if args.exclude and args.order_source != "profile":
        parser.error("--exclude requires --order-source profile")
    if (args.tier == "deep") != (args.trigger is not None) or any(
        not shlex.split(c) for c in (args.check or [])
    ):
        parser.error("Deep requires a trigger; Lean has none; checks must not be empty")
    if args.trigger is not None and not re.fullmatch(r"[1-6](?:,[1-6])*", args.trigger):
        parser.error("triggers must be comma-separated ids from 1 through 6")
    common = Path(command(["git", "rev-parse", "--git-common-dir"])).resolve()
    directory = (
        common / "activeloom-review" / f"{args.repo.replace('/', '-')}-{args.pr}"
    )
    # Before any lock, archive or checkpoint write: a refusal changes nothing.
    # A terminal checkpoint only reports its result unless --restart replaces it.
    if "gemini" in plan_engines(args.chain or args.cycle):
        checkpoint = directory / "state.json"
        saved: Any = None
        if checkpoint.is_file() and not checkpoint.is_symlink():
            try:
                saved = read(checkpoint)
            except (OSError, ValueError):
                saved = None
        terminal = (
            isinstance(saved, dict)
            and saved.get("status") in TERMINAL_STATUSES
            and not saved.get("pending")
            and not saved.get("finishing")
        )
        saved_config = saved.get("config") if isinstance(saved, dict) else None
        replay_successor = (
            args.restart_aborted is not None
            and isinstance(saved_config, dict)
            and saved_config.get("restart_aborted") == args.restart_aborted
        )
        new_restart = args.restart and not (args.resume or replay_successor)
        if new_restart or not terminal:
            agy_gate(
                launcher_environment(),
                active_run=checkpoint.exists() and not new_restart,
            )
    directory.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    parent_lock_path = directory.parent / (directory.name + ".lock")
    if parent_lock_path.is_symlink():
        raise Blocked("review lock cannot be a symlink")
    with parent_lock_path.open("a") as parent_lock:
        try:
            fcntl.flock(parent_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise Blocked("another runner owns this PR") from error
        directory.mkdir(mode=0o700, exist_ok=True)
        if directory.is_symlink():
            raise Blocked("checkpoint directory cannot be a symlink")
        with ExitStack() as locks:
            lock = locks.enter_context((directory / "runner.lock").open("a"))
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise Blocked("another runner owns this PR") from error
            if args.restart_aborted and (directory / "state.json").exists():
                saved = read(directory / "state.json")
                if saved.get("config", {}).get("restart_aborted") == args.restart_aborted:
                    try:
                        verify_aborted_archive(
                            args, directory.with_name(directory.name + "-run-" + args.restart_aborted)
                        )
                    except (Blocked, OSError, ValueError, KeyError) as error:
                        print(f"review-chain blocked: {error}; checkpoint: {directory}", file=sys.stderr)
                        return 2
                    args.resume = True
            if args.restart and not args.resume:
                try:
                    aborted = False
                    if (directory / "abort.json").exists():
                        old = Runner(args, directory)
                        if args.restart_aborted != old.state.get("run_id"):
                            raise Blocked("aborted checkpoint requires --restart-aborted <its run ID> with --restart")
                        receipt = read(directory / "abort.json")
                        if not isinstance(receipt, dict) or receipt.get("phase") != "aborted":
                            raise Blocked("abort is not complete; repeat the same --abort-run command before restart")
                        old.abort_run(receipt["evidence_sha256"])
                        aborted = True
                        print("Restart creates a NEW review budget; the aborted run does not establish convergence.", file=sys.stderr)
                    elif args.restart_aborted:
                        archive = directory.with_name(directory.name + "-run-" + args.restart_aborted)
                        if (directory / "state.json").exists() or not (archive / "abort.json").is_file():
                            raise Blocked("restart authorization does not name the preserved aborted checkpoint")
                        verify_aborted_archive(args, archive)
                    archived = archive_terminal_checkpoint(directory, aborted=aborted)
                except (Blocked, OSError, ValueError, KeyError) as error:
                    print(
                        f"review-chain blocked: {error}; checkpoint: {directory}",
                        file=sys.stderr,
                    )
                    return 2
                if archived:
                    lock = locks.enter_context((directory / "runner.lock").open("a"))
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            runner = Runner(args, directory)
            return run_with_checkpoint(runner, directory)


def run_with_checkpoint(runner: Runner, directory: Path) -> int:
    try:
        status = runner.run()
    except (
        Blocked,
        OSError,
        ValueError,
        KeyError,
        subprocess.TimeoutExpired,
        KeyboardInterrupt,
    ) as error:
        print(
            f"review-chain blocked: {error}; checkpoint: {directory}",
            file=sys.stderr,
        )
        # A saved abort intent closes --resume; its refusal names the next step.
        if runner.state and not (directory / "abort.json").exists():
            print(
                f"After reconciliation, in {runner.state['config']['worktree']}:\n{runner.recovery_command()}",
                file=sys.stderr,
            )
        return 2
    print(
        json.dumps(
            {
                "status": status,
                "passes": runner.state["completed"],
                "head": runner.state["head"],
            }
        )
    )
    return 0 if status == "converged" else 3


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (Blocked, OSError, ValueError, subprocess.TimeoutExpired) as error:
        print(f"review-chain blocked: {error}", file=sys.stderr)
        raise SystemExit(2) from error
