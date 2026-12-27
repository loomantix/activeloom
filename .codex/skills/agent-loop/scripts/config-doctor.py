#!/usr/bin/env python3
"""Compatibility preflight for consumer agent-loop configuration.

The check is non-mutating: it names every line to change and never edits the
config itself.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path


class DoctorError(RuntimeError):
    """An incompatible consumer configuration."""


def _git(project: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    configured = os.environ.get("AGENT_LOOP_REAL_GIT")
    if not configured:
        raise DoctorError("trusted Git executable is unavailable")
    configured_path = Path(configured)
    if not configured_path.is_absolute():
        raise DoctorError("trusted Git executable is invalid")
    resolved = configured_path.resolve(strict=True)
    if not os.access(resolved, os.X_OK):
        raise DoctorError("trusted Git executable is invalid")
    return subprocess.run(
        [
            str(resolved),
            "--no-replace-objects",
            "-c",
            "core.fsmonitor=",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "core.excludesFile=/dev/null",
            "--no-optional-locks",
            "-C",
            str(project),
            *args,
        ],
        capture_output=True,
        check=False,
    )


# Keys whose settings now come from the per-user review profile.
RETIRED_KEYS = ("claude_effort_policy", "worker_model", "worker_fallback_model", "worker_effort")
# Review hooks whose model and effort flags read the pinned reviewer settings.
REVIEW_HOOK_ENGINES = {"claude_review_hook": "claude", "codex_review_hook": "codex"}
PROFILE_HELPER = ".codex/skills/critique/scripts/review-profile.py"

# One shell word: a quoted string or an unquoted run up to whitespace,
# quotes, redirection, or grouping.
_WORD = r"""(?:\$'(?:[^'\\]|\\.)*'|"[^"]*"|'[^']*'|[^\s'"<>()]+)"""
_FLAG_PATTERNS = {
    "claude": (
        ("model", re.compile(rf"(?<![\w-])(?P<flag>--model)(?:=|\s+)(?P<value>{_WORD})")),
        ("effort", re.compile(rf"(?<![\w-])(?P<flag>--effort)(?:=|\s+)(?P<value>{_WORD})")),
    ),
    "codex": (
        (
            "model",
            re.compile(rf"(?<![\w-])(?P<flag>-m\s+|--model(?:=|\s+))(?P<value>{_WORD})"),
        ),
    ),
}
# `codex -c key=value`, with the token optionally quoted and the TOML value
# optionally quoted inside it.
_CODEX_CONFIG = re.compile(
    r"""(?<![\w-])(?:-c|--config)(?:=|\s+)"""
    r"""(?P<token>(?P<q>['"]?)(?P<key>model|model_reasoning_effort)="""
    r"""(?P<value>\$'(?:[^'\\]|\\.)*'|\\"[^"\\]*\\"|"[^"]*"|'[^']*'|[^\s'"<>()\\]+)(?P=q))"""
)
_CODEX_CONFIG_FIELDS = {"model": "model", "model_reasoning_effort": "effort"}


@dataclass(frozen=True)
class HookLiteral:
    engine: str
    field: str
    flag: str
    value: str

    @property
    def variable(self) -> str:
        return f"AGENT_LOOP_{self.engine.upper()}_{self.field.upper()}"


_CASE = re.compile(r"(?<![\w-])case\s.+?\sin\b", re.DOTALL)


def _substitution_end(hook: str, start: int) -> int | None:
    """Offset of the `)` closing the `$(`, `<(` or `>(` at `start`, or None when it never closes.

    Quotes inside a substitution open a context of their own, even when the
    substitution itself sits inside double quotes.
    """
    stack = ["("]
    index = start + 2
    word_start = True
    while index < len(hook):
        char = hook[index]
        if stack[-1] != '"' and word_start and char == "#":
            end = hook.find("\n", index)
            if end < 0:
                return None
            index = end + 1
            word_start = True
            continue
        word_start = stack[-1] != '"' and char in " \t\n;&|()<>"
        if char == "\\":
            index += 2
            continue
        if stack[-1] == '"':
            if char == '"':
                stack.pop()
            elif hook.startswith("$(", index):
                stack.append("(")
                index += 1
                word_start = True
        elif char == "'":
            close = _single_quote_end(hook, index)
            if close is None:
                return None
            index = close
        elif char in '"(':
            stack.append(char)
            word_start = char == "("
        elif char == ")":
            stack.pop()
            if not stack:
                return index
        index += 1
    return None


def _single_quote_end(text: str, start: int) -> int | None:
    """Offset closing the single quote at `start`; `$'...'` can hold an escaped quote."""
    ansi = start > 0 and text[start - 1] == "$"
    index = start + 1
    while index < len(text):
        if text[index] == "'":
            return index
        index += 2 if ansi and text[index] == "\\" else 1
    return None


def _engine_word(word: str, engine: str) -> bool:
    try:
        name = shlex.split(word)[0]
        # `${CLAUDE_BIN:-claude}` runs its default.
        default = re.fullmatch(r"\$\{\w+:?[-=](.+)\}", name)
        # A package runner names a package, perhaps with a version.
        program = Path(default[1] if default else name).name.split("@")[0]
        return program in (engine, f"{engine}-code")
    except (ValueError, IndexError):
        return engine in word


def _backtick_end(hook: str, start: int) -> int | None:
    index = start + 1
    while index < len(hook):
        if hook[index] == "`":
            return index
        index += 2 if hook[index] == "\\" else 1
    return None


def _command_segments(
    hook: str,
) -> tuple[list[tuple[int, int]], set[int], str, list[tuple[int, int]]]:
    """Return command spans, quoted offsets, a scan with substitutions masked, and their bodies.

    Commands split at unquoted ; & | and newlines outside substitutions. The
    bodies are the outermost backtick and `$(...)` commands, quoted or not, and unquoted
    `<(...)` and `>(...)` ones; single quotes hold none. When the scanner cannot
    tell where a substitution ends, everything after it is a body too.
    """
    segments: list[tuple[int, int]] = []
    quoted: set[int] = set()
    start = 0
    quote = ""
    substitutions: list[tuple[int, int]] = []
    scan = list(hook)
    index = 0
    word_start = True
    open_ended = False
    while index < len(hook):
        char = hook[index]
        # Mask the whole comment so quotes and substitutions in examples
        # cannot affect the scan. Keep subsequent offsets intact.
        if word_start and char == "#":
            end = hook.find("\n", index)
            if end == -1:
                end = len(hook)
            scan[index:end] = " " * (end - index)
            index = end
            continue
        word_start = not quote and char in " \t\n;&|()<>"
        if char == "\\" and quote != "'":
            if quote:
                quoted.update((index, index + 1))
            index += 2
            continue
        if (quote != "'" and hook.startswith(("$(", "`"), index)) or (
            not quote and hook.startswith(("<(", ">("), index)
        ):
            body = index + (1 if char == "`" else 2)
            end = _backtick_end(hook, index) if char == "`" else _substitution_end(hook, index)
            # The `)` after a `case` pattern looks like the end of the substitution.
            if not open_ended:
                open_ended = end is None or (char != "`" and bool(_CASE.search(hook, body, end)))
                substitutions.append((body, len(hook) if open_ended or end is None else end))
            if end is not None:
                # Keep the leading character and original offsets. The expansion
                # is dynamic, but it must not split a word or a command.
                scan[index + 1 : end + 1] = "x" * (end - index)
                if quote:
                    quoted.update(range(index, end + 1))
                word_start = False
                index = end + 1
                continue
        if quote:
            quoted.add(index)
            if char == quote:
                quote = ""
        elif char == "'":
            end = _single_quote_end(hook, index)
            end = len(hook) - 1 if end is None else end
            quoted.update(range(index + 1, end + 1))
            index = end + 1
            continue
        elif char == '"':
            quote = char
        elif (char == "&" and (hook[index - 1 : index] in ("<", ">") or hook[index + 1 : index + 2] == ">")) or (
            char == "|" and hook[index - 1 : index] == ">"
        ):
            pass  # `2>&1`, `&>file` and `>|file` redirect; they do not end the command.
        elif char in ";&|\n":
            segments.append((start, index))
            start = index + 1
        index += 1
    segments.append((start, len(hook)))
    return segments, quoted, "".join(scan), substitutions


def _unquote(word: str) -> str:
    if len(word) >= 3 and word.startswith("$'") and word.endswith("'"):
        return re.sub(r"\\(['\"\\])", r"\1", word[2:-1])
    if len(word) >= 4 and word.startswith('\\"') and word.endswith('\\"'):
        return word[2:-2]
    if len(word) >= 2 and word[0] == word[-1] and word[0] in "'\"":
        return word[1:-1]
    return word


# These commands use an engine name as data. Nested substitutions in their
# arguments are scanned independently before this check.
_MENTION_COMMANDS = {
    "echo", "printf", ":", "true", "false", "test", "[", "[[", "type", "which", "hash", "alias", "help", "man",
}


# Options of the wrappers `_mentions_only` looks past: those that stand alone,
# and those whose value is the next word.
_WRAPPER_OPTIONS: dict[str, tuple[set[str], set[str]]] = {
    "env": ({"-", "-i", "--ignore-environment", "-v", "--debug"}, {"-u", "--unset", "-C", "--chdir"}),
    "exec": ({"-c", "-l", "-cl", "-lc"}, {"-a"}),
    "command": ({"-p"}, set()),
    "builtin": (set(), set()),
}


def _mentions_only(segment: str) -> bool:
    """Whether the command consuming the arguments only prints or looks them up.

    Looks past assignments and simple wrappers. Any word it does not know, such
    as another wrapper option, makes the answer False, so the segment is checked.
    """
    try:
        words = shlex.split(segment)
    except ValueError:
        return False
    wrapper = ""
    while words:
        word = words.pop(0)
        # A redirection target is not the command.
        if "<" in word or ">" in word:
            return False
        if wrapper and word.startswith("-"):
            flags, valued = _WRAPPER_OPTIONS[wrapper]
            if word == "--":
                wrapper = ""
            elif wrapper == "command" and re.fullmatch(r"-p*[vV][pvV]*", word):
                return True
            elif word in valued:
                # An expansion can supply more words than the option takes.
                if not words or re.search(r"[$`<>]", words.pop(0)):
                    return False
            elif word not in flags and not re.fullmatch(r"--(?:unset|chdir)=[^$`<>]+", word):
                return False
            continue
        if re.match(r"[A-Za-z_][A-Za-z0-9_]*=", word):
            continue
        name = Path(word).name
        if name not in _WRAPPER_OPTIONS:
            return name in _MENTION_COMMANDS
        wrapper = name
    return False


_VALUED_WRAPPER_FLAGS = {flag for _, valued in _WRAPPER_OPTIONS.values() for flag in valued}

# A flag quoted as one whole word is still a flag.
_QUOTED_FLAG = re.compile(
    r"""(?<!\S)(?:\$'(?P<ansi>--?[\w-]+(?:=[^\s"'\\$`]*)?)'|(?P<q>["'])(?P<plain>--?[\w-]+(?:=[^\s"'\\$`]*)?)(?P=q))(?=\s|$)"""
)


def _quoted_text(scan: str, quoted: set[int], start: int, end: int) -> list[str]:
    """The quoted strings between two offsets, as the command they are passed to receives them."""
    texts: list[str] = []
    index = start
    while index < end:
        if index not in quoted:
            index += 1
            continue
        parts: list[str] = []
        while index < end and index in quoted:
            stop = index
            while stop in quoted:
                stop += 1
            text = scan[index : stop - 1]
            if scan[index - 1] == '"':
                text = re.sub(r'\\(["\\$`])', r"\1", text)
            elif scan[max(index - 2, 0)] == "$":
                text = re.sub(r"\\(['\"\\])", r"\1", text)
            parts.append(text)
            index = stop
            # Adjacent quoted spans in the same shell word (e.g. "a"'b') concatenate.
            if index < end and scan[index] in "\"'" and index + 1 in quoted:
                index += 1
            elif index + 1 < end and scan[index : index + 2] == "$'" and index + 2 in quoted:
                index += 2
        texts.append("".join(parts))
    return texts


def _hook_literals(key: str, hook: str) -> list[HookLiteral]:
    """Model and effort flags with a literal value, in commands that run the hook's engine CLI.

    A value that expands a variable is not a literal and is left alone.
    """
    engine = REVIEW_HOOK_ENGINES[key]
    # Shell quote removal applies to executable words too, including paths.
    program = re.compile(r"""(?<![^\s()<>])(?:[^\s()<>\\"']|\\.|"(?:[^"\\]|\\.)*"|'[^']*')+(?=[\s()<>]|$)""")
    hook = _QUOTED_FLAG.sub(lambda m: m["ansi"] or m["plain"], hook)
    segments, quoted, scan, substitutions = _command_segments(hook)
    literals: list[HookLiteral] = []
    for body_start, body_end in substitutions:
        body = hook[body_start:body_end]
        if hook[body_start - 1] == "`":
            body = re.sub(r"\\([`$\\])", r"\1", body)
        literals.extend(_hook_literals(key, body))
    for seg_start, seg_end in segments:
        segment = scan[seg_start:seg_end]
        # A mention command consumes its words up to an unquoted `)`. What follows
        # one, as after a `case` pattern, may be a command of its own.
        launch_from = 0
        if _mentions_only(segment):
            launch_from = next(
                (i for i, char in enumerate(segment) if char == ")" and seg_start + i not in quoted),
                len(segment),
            )
        launch = None
        skip_value = False
        for match in program.finditer(segment):
            if match.start() < launch_from or seg_start + match.start() in quoted:
                continue
            word = match.group()
            if skip_value:
                skip_value = False
                continue
            if word in _VALUED_WRAPPER_FLAGS:
                skip_value = True
                continue
            if _engine_word(word, engine):
                launch = match
                break
        # Quoted text ahead of a launch can be a command of its own, as in
        # `bash -c '...'`, `eval '...'` or `RUN='...'`. After one it is a prompt.
        text_end = seg_start + launch.start() if launch else seg_end
        for text in _quoted_text(scan, quoted, seg_start + launch_from, text_end):
            literals.extend(_hook_literals(key, text))
        if launch is None:
            continue
        # (field, flag, start of the match, raw value)
        found: list[tuple[str, str, int, str]] = []
        for field, pattern in _FLAG_PATTERNS[engine]:
            for match in pattern.finditer(segment, launch.end()):
                flag = match["flag"].strip().rstrip("=")
                found.append((field, flag, match.start(), match["value"]))
        if engine == "codex":
            for match in _CODEX_CONFIG.finditer(segment, launch.end()):
                field = _CODEX_CONFIG_FIELDS[match["key"]]
                found.append((field, f"-c {match['key']}", match.start(), match["value"]))
        for field, flag, start, raw in sorted(found, key=lambda item: item[2]):
            value = _unquote(raw)
            # Flag-like text inside a quoted argument — a prompt, typically — is
            # not a flag on the command line.
            if seg_start + start in quoted:
                continue
            if not value or any(char in value for char in "$`\\"):
                continue
            literals.append(HookLiteral(engine, field, flag, value))
    return literals


def _warn(message: str) -> None:
    print(f"agent-loop config doctor: warning: {message}", file=sys.stderr)


def _config(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        match = re.fullmatch(r"([a-z_]+)\s*=\s*(.*)", line)
        if match is None:
            raise DoctorError(f"invalid config line: {raw}")
        key, value = match.groups()
        if key in values:
            raise DoctorError(f"duplicate config key: {key}")
        values[key] = value.rstrip()
    return values


def _version(command: list[str], label: str) -> str:
    # `command[0]` may be a PATH lookup (`node`) rather than an interpreter we
    # know exists, so a missing runtime must read as a doctor failure instead
    # of an uncaught OSError traceback.
    try:
        result = subprocess.run(command, capture_output=True, text=True, check=False)
    except OSError as error:
        raise DoctorError(f"{label} could not be executed: {error}") from error
    if result.returncode != 0:
        detail = result.stderr.strip() or "<no stderr>"
        raise DoctorError(
            f"{label} compatibility query failed (exit {result.returncode}): {detail}"
        )
    return result.stdout.strip()


def _hash_object(project: Path, path: Path, label: str) -> str:
    # Must go through `_git` like every other Git call here: the controller
    # exports AGENT_LOOP_REAL_GIT so the pin cannot be steered by PATH, and a
    # bare "git" would let a shim choose the OID this check compares against —
    # while the expected side is read with the trusted binary.
    result = _git(project, "hash-object", "--no-filters", str(path))
    if result.returncode != 0:
        detail = (
            result.stderr.decode("utf-8", errors="replace").strip() or "<no stderr>"
        )
        raise DoctorError(f"{label} could not be hashed: {detail}")
    return result.stdout.decode("utf-8", errors="replace").strip()


def _require_base_blob(project: Path, base_ref: str, relative: str) -> tuple[str, str]:
    result = _git(project, "ls-tree", "-z", base_ref, "--", relative)
    if result.returncode != 0:
        detail = (
            result.stderr.decode("utf-8", errors="replace").strip() or "<no stderr>"
        )
        raise DoctorError(f"could not inspect pinned base review surface: {detail}")
    records = [record for record in result.stdout.split(b"\0") if record]
    if len(records) != 1:
        raise DoctorError(f"pinned base review surface is missing: {relative}")
    metadata, separator, path = records[0].partition(b"\t")
    fields = metadata.split()
    if (
        separator != b"\t"
        or path != relative.encode()
        or len(fields) != 3
        or fields[0] not in {b"100644", b"100755"}
        or fields[1] != b"blob"
    ):
        raise DoctorError(
            f"pinned base review surface is not a regular blob: {relative}"
        )
    return fields[0].decode(), fields[2].decode()


def _base_blob(project: Path, oid: str, label: str) -> bytes:
    result = _git(project, "cat-file", "blob", oid)
    if result.returncode != 0:
        detail = (
            result.stderr.decode("utf-8", errors="replace").strip() or "<no stderr>"
        )
        raise DoctorError(f"could not materialize pinned {label}: {detail}")
    return result.stdout


def _verify_claude_ledger_protocol(
    project: Path, ledger_oid: str, package_oid: str
) -> None:
    with tempfile.TemporaryDirectory(prefix="agent-loop-claude-ledger-") as directory:
        root = Path(directory)
        ledger = root / "review-ledger.js"
        package = root / "package.json"
        ledger.write_bytes(_base_blob(project, ledger_oid, "Claude review ledger"))
        package.write_bytes(_base_blob(project, package_oid, "Claude ledger package"))
        if (
            _version(
                ["node", str(ledger), "--protocol-version"], "Claude review ledger"
            )
            != "3"
        ):
            raise DoctorError(
                "Claude review-ledger protocol is incompatible with contract v4"
            )


def _verify_protocols(ledger: Path, state: Path, review_push: Path) -> None:
    if _version(["node", str(ledger), "--protocol-version"], "review ledger") != "3":
        raise DoctorError("review-ledger protocol is incompatible with contract v3")
    if (
        _version([sys.executable, "-I", str(state), "--state-version"], "run state")
        != "4"
    ):
        raise DoctorError("agent-loop state protocol is incompatible")
    if (
        _version(
            [sys.executable, "-I", str(state), "--batch-state-version"],
            "batch state",
        )
        != "1"
    ):
        raise DoctorError("agent-loop batch state protocol is incompatible")
    if _version([str(review_push), "--protocol-version"], "review push") != "2":
        raise DoctorError("review-push protocol is incompatible")


@dataclass(frozen=True)
class ReviewerSettings:
    model: str
    effort: str
    source: str


def _origin_repo(root: Path) -> str | None:
    """owner/name of a GitHub origin remote, or None."""
    try:
        result = subprocess.run(
            [os.environ.get("AGENT_LOOP_REAL_GIT") or "git", "-C", str(root), "remote", "get-url", "origin"],
            capture_output=True, text=True, check=False,
        )
    except OSError:
        return None
    match = re.search(r"github\.com[:/]([^/\s]+/[^/\s]+?)(?:\.git)?/?$", result.stdout.strip())
    return match.group(1) if result.returncode == 0 and match else None


class _SettingsResolver:
    """The reviewer settings a hook's literals are checked against.

    The wrapper passes `--settings-from-env` after pinning the run, so the
    doctor checks the values the run launches with. A standalone run resolves
    the per-user review profile the way the wrapper's pin step does.
    """

    def __init__(self, root: Path, repo: str | None, from_env: bool) -> None:
        self.root = root
        self.repo = repo
        self.from_env = from_env
        self.cache: dict[str, ReviewerSettings] = {}

    def get(self, engine: str) -> ReviewerSettings:
        if engine not in self.cache:
            self.cache[engine] = self._env(engine) if self.from_env else self._profile(engine)
        return self.cache[engine]

    @staticmethod
    def _env(engine: str) -> ReviewerSettings:
        prefix = f"AGENT_LOOP_{engine.upper()}"
        model = os.environ.get(f"{prefix}_MODEL", "")
        effort = os.environ.get(f"{prefix}_EFFORT", "")
        if not model or not effort:
            raise DoctorError(
                f"--settings-from-env needs {prefix}_MODEL and {prefix}_EFFORT, "
                "which the wrapper exports after pinning the run"
            )
        return ReviewerSettings(model, effort, "the run's pinned settings")

    def _profile(self, engine: str) -> ReviewerSettings:
        helper = self.root / PROFILE_HELPER
        if not helper.is_file():
            raise DoctorError(f"required review profile helper is missing: {PROFILE_HELPER}")
        command = [sys.executable, "-I", str(helper), "resolve", "--engine", engine]
        repo = self.repo or _origin_repo(self.root)
        if repo:
            command += ["--repo", repo]
        # The profile is what a new run pins; a review-chain run pin in this
        # shell does not describe it.
        env = {
            name: value
            for name, value in os.environ.items()
            if name not in ("ACTIVELOOM_REVIEW_MODEL", "ACTIVELOOM_REVIEW_EFFORT")
        }
        result = subprocess.run(command, capture_output=True, text=True, check=False, env=env)
        if result.returncode != 0:
            detail = result.stderr.strip().splitlines()
            reason = detail[-1] if detail else f"exit {result.returncode}"
            raise DoctorError(
                f"cannot resolve {engine} reviewer settings to check the review hook literals "
                f"against ({reason}); run the review-setup skill, or edit the hooks so they "
                "read the pinned settings instead"
            )
        try:
            resolved = json.loads(result.stdout)
            source = f"the {resolved['source']}"
            return ReviewerSettings(resolved["model"], resolved["effort"], source)
        except (ValueError, KeyError, TypeError) as error:
            raise DoctorError(f"review profile helper printed unexpected output: {error}") from error


def _check_retired_keys(values: dict[str, str]) -> None:
    for key in RETIRED_KEYS:
        if key not in values:
            continue
        if values[key]:
            raise DoctorError(
                f"{key} is retired: reviewer and worker settings come from the per-user review "
                "profile. Remove it from the config"
            )
        _warn(f"{key} is retired and has no effect; remove it from the config")


def _check_hook_literals(values: dict[str, str], resolver: _SettingsResolver) -> None:
    """Refuse a review-hook model or effort literal that differs from the resolved settings."""
    for key in REVIEW_HOOK_ENGINES:
        for literal in _hook_literals(key, values.get(key, "")):
            settings = resolver.get(literal.engine)
            expected = settings.model if literal.field == "model" else settings.effort
            if literal.value != expected:
                raise DoctorError(
                    f"{key} passes {literal.flag} {literal.value}, but {settings.source} set "
                    f"{literal.engine} {literal.field} {expected}. Edit the hook so it reads "
                    f"${literal.variable}"
                )
            _warn(
                f"{key} passes {literal.flag} {literal.value} literally; it matches "
                f"{settings.source}, but a developer whose profile differs is refused. "
                f"Edit the hook so it reads ${literal.variable}"
            )


def doctor(
    project: Path,
    base_ref: str | None,
    *,
    repo: str | None = None,
    settings_from_env: bool = False,
) -> None:
    root = project.resolve()
    skill = root / ".codex/skills/agent-loop"
    config_path = skill / "agent-loop.config"
    prompt_path = skill / "prompt.txt"
    instructions_path = root / "agent-loop-instructions.md"
    ledger = root / ".codex/skills/critique/scripts/review-ledger.js"
    state = skill / "scripts/agent-loop-state.py"
    review_push = skill / "scripts/review-push.sh"
    review_launcher = skill / "scripts/run-codex-review.sh"
    for path in (
        config_path,
        prompt_path,
        instructions_path,
        ledger,
        state,
        review_push,
        review_launcher,
    ):
        if not path.is_file() or path.is_symlink():
            raise DoctorError(
                f"required agent-loop file is missing: {path.relative_to(root)}"
            )
    values = _config(config_path)
    _check_retired_keys(values)
    contract = values.get("review_contract_version")
    if contract not in {"3", "4"}:
        raise DoctorError("review_contract_version must be 3 or 4")
    prompt = prompt_path.read_text(encoding="utf-8")
    instructions = instructions_path.read_text(encoding="utf-8")
    for token in ("AGENT_LOOP_ISSUE_TITLE", "AGENT_LOOP_ISSUE_BODY"):
        if token not in prompt:
            raise DoctorError(f"worker prompt must read {token}")
    if re.search(r"\bgh\s+(?:api|issue|pr|repo)\b", prompt + "\n" + instructions):
        raise DoctorError("worker prompt or instructions require masked gh")
    if "local commit" not in prompt.lower() or "do not push" not in prompt.lower():
        raise DoctorError("worker prompt must require a local commit and forbid push")
    if (
        "AGENT_LOOP_ISSUE_TITLE" not in instructions
        or "AGENT_LOOP_ISSUE_BODY" not in instructions
    ):
        raise DoctorError(
            "worker instructions must describe wrapper-provided issue context"
        )

    hooks = {
        "codex": values.get("codex_review_hook", ""),
        "claude": values.get("claude_review_hook", ""),
    }
    if contract == "4":
        if not base_ref:
            raise DoctorError("contract v4 compatibility requires --base-ref")
        launcher_relative = ".codex/skills/agent-loop/scripts/run-codex-review.sh"
        launcher_mode, launcher_oid = _require_base_blob(
            root, base_ref, launcher_relative
        )
        if launcher_mode != "100755":
            raise DoctorError("pinned review launcher is not executable")
        local_launcher_oid = _hash_object(root, review_launcher, "review launcher")
        if local_launcher_oid != launcher_oid:
            raise DoctorError("review launcher differs from the pinned base blob")
        expected_hooks = {
            "codex": '"$AGENT_LOOP_CODEX_REVIEW_LAUNCHER" --engine codex',
            "claude": '"$AGENT_LOOP_CODEX_REVIEW_LAUNCHER" --engine claude',
        }
        for engine, expected in expected_hooks.items():
            if hooks[engine] != expected:
                raise DoctorError(
                    f"{engine}_review_hook must use the dedicated contract-v4 review launcher"
                )
        if (
            _version([str(review_launcher), "--contract-version"], "review launcher")
            != "4"
        ):
            raise DoctorError("review launcher is incompatible with contract v4")
        wrapper_paths = _version(
            [str(review_launcher), "--wrapper-paths"], "wrapper review tools"
        ).splitlines()
        if not wrapper_paths or len(wrapper_paths) != len(set(wrapper_paths)):
            raise DoctorError("wrapper required review tools are invalid")
        for relative in wrapper_paths:
            if not (
                relative.startswith(".codex/skills/agent-loop/scripts/")
                or relative == ".codex/skills/issues/scripts/ready.py"
                or relative == ".codex/skills/critique/scripts/review-ledger.js"
            ):
                raise DoctorError(
                    f"wrapper required review path is invalid: {relative}"
                )
            local_path = root / relative
            if not local_path.is_file() or local_path.is_symlink():
                raise DoctorError(f"required review tool is missing: {relative}")
            mode, oid = _require_base_blob(root, base_ref, relative)
            expected_mode = (
                "100644"
                if relative == ".codex/skills/critique/scripts/review-ledger.js"
                else "100755"
            )
            if mode != expected_mode:
                raise DoctorError(f"pinned review tool has an unsafe mode: {relative}")
            local_oid = _hash_object(root, local_path, f"review tool {relative}")
            if local_oid != oid:
                raise DoctorError(
                    f"review tool differs from the pinned base blob: {relative}"
                )
        _verify_protocols(ledger, state, review_push)
        supervisor = root / ".codex/skills/agent-loop/scripts/process-supervisor.py"
        if _version(
            [sys.executable, "-I", str(supervisor), "--self-test"],
            "hook process supervisor",
        ) != ("linux-subreaper-v1"):
            raise DoctorError("hook process supervisor self-test failed")
        claude_surface_oids: dict[str, str] = {}
        for engine, prefix in (("codex", ".codex/"), ("claude", ".claude/")):
            required_paths = _version(
                [str(review_launcher), "--required-paths", engine],
                f"{engine} review surface",
            ).splitlines()
            if not required_paths or len(required_paths) != len(set(required_paths)):
                raise DoctorError(f"{engine} required review surface is invalid")
            for relative in required_paths:
                if not relative.startswith(prefix):
                    raise DoctorError(
                        f"{engine} required review path is invalid: {relative}"
                    )
                _, oid = _require_base_blob(root, base_ref, relative)
                if engine == "claude":
                    claude_surface_oids[relative] = oid
        _verify_claude_ledger_protocol(
            root,
            claude_surface_oids[".claude/skills/critique/scripts/review-ledger.js"],
            claude_surface_oids[".claude/skills/critique/scripts/package.json"],
        )
    else:
        _verify_protocols(ledger, state, review_push)
        obsolete = (
            "AGENT_LOOP_REVIEW_OUTCOME_FILE",
            "local-review-pass:v1",
            "local-review-complete:v1",
            "local-review-disposition:v1",
            "review-ledger.py",
        )
        for engine, hook in hooks.items():
            if any(token in hook for token in obsolete):
                raise DoctorError(
                    f"{engine}_review_hook contains obsolete review ownership"
                )
            if (
                "AGENT_LOOP_REVIEW_RESULT_FILE" not in hook
                or "write-result" not in hook
            ):
                raise DoctorError(
                    f"{engine}_review_hook must preserve the contract-v3 result and push helper contract"
                )
            # v4 pins both hook strings byte-for-byte, so this stays the only
            # thing standing between a v3 consumer and a hook that pushes
            # directly instead of through the wrapper-owned helper.
            if "AGENT_LOOP_REVIEW_PUSH_HELPER" not in hook or re.search(
                r"\bgit\s+push\b", hook
            ):
                raise DoctorError(
                    f"{engine}_review_hook must preserve the contract-v3 result and push helper contract"
                )
            # Accept any shell delimiter after the skill name; the point is to
            # reject a different skill (a retired `grill` name, or a
            # `deepcritique`-prefixed word), not to enumerate separators.
            if not re.search(r"(?:^|[ /])deepcritique(?![\w-])", hook):
                raise DoctorError(f"{engine}_review_hook must invoke deepcritique")
    _check_hook_literals(values, _SettingsResolver(root, repo, settings_from_env))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-dir", required=True)
    parser.add_argument("--base-ref")
    parser.add_argument(
        "--repo", help="owner/name for repository overrides; default: the origin remote"
    )
    parser.add_argument(
        "--settings-from-env",
        action="store_true",
        help="check hook literals against the AGENT_LOOP_* settings the wrapper pinned",
    )
    args = parser.parse_args()
    doctor(
        Path(args.project_dir),
        args.base_ref,
        repo=args.repo,
        settings_from_env=args.settings_from_env,
    )
    print("agent-loop config doctor: compatible")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (DoctorError, OSError) as error:
        print(f"agent-loop config doctor: {error}", file=sys.stderr)
        raise SystemExit(1) from error
