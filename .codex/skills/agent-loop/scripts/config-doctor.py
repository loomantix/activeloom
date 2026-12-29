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

# Keep adjacent quoted and unquoted pieces together until quote removal.
_SHELL_WORD = r"""(?:\$'(?:[^'\\]|\\.)*'|\$(?!')|[^$\s()<>\\"']|\\.|"(?:[^"\\]|\\.)*"|'[^']*')+"""
_PROGRAM = re.compile(rf"(?<![^\s()<>]){_SHELL_WORD}(?=[\s()<>]|$)")
_ARGUMENT = re.compile(
    rf"(?P<redirect>(?:(?<!\S)\d+)?(?:&>>?|<<<|<<-?|<>|<&|>>|>&|>\||[<>]))\s*{_SHELL_WORD}"
    rf"|(?P<word>{_SHELL_WORD})"
)
_FLAGS = {"claude": {"--model": "model", "--effort": "effort"}, "codex": {"-m": "model", "--model": "model"}}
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
        name = _shell_value(word)
        # `${CLAUDE_BIN:-claude}` runs its default.
        default = re.fullmatch(r"\$\{\w+:?[-=](.+)\}", name)
        # A package runner names a package, perhaps with a version.
        program = Path(default[1] if default else name).name.split("@")[0]
        return program in (engine, f"{engine}-code")
    except (ValueError, IndexError):
        return engine in word


def _names_engine(word: str, raw: str, engine: str, names: frozenset[str]) -> bool:
    """Whether a word runs the engine: by name, through one of `names`, or by looking it up.

    `word` has its substitutions masked; `raw` is the same text unmasked.
    """
    text = raw.strip('"')
    if default := re.fullmatch(r"\$\{\w+:?[-=](.+)\}", text, re.DOTALL):
        text = default[1].strip('"')
    if lookup := re.fullmatch(r"\$\((.*)\)|`(.*)`", text, re.DOTALL):
        body = lookup[1] or lookup[2] or ""
        return _mentions_only(body) and any(_engine_word(part, engine) for part in body.split())
    variable = re.fullmatch(r"\$(?:(\w+)|\{(\w+)(?::?[-=?+].*)?\})", text, re.DOTALL)
    if variable and (variable[1] or variable[2]) in names:
        return True
    return _engine_word(word, engine)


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
    escaped_end = -1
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
            escaped_end = index
            continue
        # `${ cmd; }` and `${| cmd; }` run commands too. Their end is not
        # tracked, so everything after the start is a body.
        if quote != "'" and not open_ended and re.match(r"\$\{[\s|(]", hook[index : index + 3]):
            open_ended = True
            substitutions.append((index + 2, len(hook)))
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
                # A process substitution passes a dynamic path, even as the
                # target of another redirect. Keep it as one argument.
                if char in "<>":
                    scan[index] = "$"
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
        elif (char == "&" and hook[index + 1 : index + 2] == ">") or (
            index != escaped_end and hook[max(index - 1, 0) : index + 1] in ("<&", ">&", ">|")
        ):
            pass  # `2>&1`, `&>file` and `>|file` redirect; they do not end the command.
        elif char in ";&|\n":
            segments.append((start, index))
            start = index + 1
        index += 1
    segments.append((start, len(hook)))
    return segments, quoted, "".join(scan), substitutions


_ANSI_ESCAPES = {"a": "\a", "b": "\b", "e": "\x1b", "E": "\x1b", "f": "\f", "n": "\n", "r": "\r", "t": "\t", "v": "\v"}


def _ansi_text(text: str) -> str:
    """The text inside `$'...'` as Bash decodes it."""
    def decode(match: re.Match[str]) -> str:
        code = match[1]
        if code[0] in "xuU" and len(code) > 1:
            return chr(min(int(code[1:], 16), 0x10FFFF))
        if code[0] in "01234567":
            return chr(int(code, 8))
        return _ANSI_ESCAPES.get(code, code if code in "'\"\\?" else match[0])

    pattern = r"\\(x[0-9a-fA-F]{1,2}|u[0-9a-fA-F]{1,4}|U[0-9a-fA-F]{1,8}|[0-7]{1,3}|.)"
    return re.sub(pattern, decode, text, flags=re.DOTALL)


def _unquote(word: str) -> str:
    if len(word) >= 3 and word.startswith("$'") and word.endswith("'"):
        return _ansi_text(word[2:-1])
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
            if name == "alias":
                return not any("=" in arg for arg in words)
            return name in _MENTION_COMMANDS
        wrapper = name
    return False


def _shell_value(word: str) -> str:
    # shlex understands ordinary quote concatenation but treats the `$` of
    # `$'...'` and `$"..."` as a literal dollar sign.
    def plain(match: re.Match[str]) -> str:
        piece = match[0]
        if piece.startswith("$'"):
            return shlex.quote(_unquote(piece))
        return piece.removeprefix("$")

    word = re.sub(r"""\$'(?:[^'\\]|\\.)*'|\$?"(?:[^"\\]|\\.)*"|'[^']*'|\\.""", plain, word, flags=re.DOTALL)
    try:
        return shlex.split(word)[0]
    except (ValueError, IndexError):
        return word


def _argument_literals(engine: str, tail: str) -> list[HookLiteral]:
    # Bash removes redirects and their targets before passing argv. Substitutions
    # in those targets have already been scanned independently.
    tail = tail.replace("\\\n", "")
    args = [_shell_value(m["word"]) for m in _ARGUMENT.finditer(tail) if m["word"]]
    literals = []
    for index, arg in enumerate(args):
        flag, equals, value = arg.partition("=")
        if engine == "codex" and re.match(r"-[mc][^=]", arg):
            flag, value = arg[:2], arg[2:]
        elif not equals:
            value = args[index + 1] if index + 1 < len(args) else ""
        field = _FLAGS[engine].get(flag)
        if engine == "codex" and flag in ("-c", "--config"):
            key, _, value = value.partition("=")
            key = key.strip()
            field = _CODEX_CONFIG_FIELDS.get(key)
            flag = f"-c {key}"
            value = _unquote(value.strip())
        if field and value and not any(char in value for char in "$`\\"):
            literals.append(HookLiteral(engine, field, flag, value))
    return literals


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
                text = _ansi_text(text)
            parts.append(text)
            index = stop
            # Adjacent quoted spans in the same shell word (e.g. "a"'b') concatenate.
            if index < end and scan[index] in "\"'" and index + 1 in quoted:
                index += 1
            elif index + 1 < end and scan[index : index + 2] == "$'" and index + 2 in quoted:
                index += 2
        texts.append("".join(parts))
    return texts


_SHELLS = {"sh", "bash", "dash", "zsh", "ksh"}
_SHELL_KEYWORDS = {"if", "then", "elif", "else", "while", "until", "do", "{", "!", "time", "coproc"}
_ASSIGNMENT = re.compile(r"([A-Za-z_]\w*)\+?=")


def _leading_command(words: list[str]) -> str | None:
    """The command word after leading keywords, assignments and wrappers, or None if none yet."""
    remaining = list(words)
    wrapper = ""
    while remaining:
        word = remaining.pop(0)
        if wrapper and word.startswith("-"):
            flags, valued = _WRAPPER_OPTIONS[wrapper]
            if word == "--":
                wrapper = ""
            elif word in valued:
                if not remaining:
                    return None
                remaining.pop(0)
            elif word not in flags and not re.fullmatch(r"--(?:unset|chdir)=.+", word):
                return None
            continue
        if _ASSIGNMENT.match(word) or (not wrapper and word in _SHELL_KEYWORDS):
            continue
        name = Path(word).name
        if name in _WRAPPER_OPTIONS:
            wrapper = name
            continue
        return word
    return None


def _in_command_position(prefix: str) -> bool:
    """Whether a substitution after `prefix` sits where the shell runs its output as a command."""
    if prefix.rstrip('"').endswith("="):
        return False
    # `[[ ... ]] then` starts another command.
    cleaned = re.sub(r"^.*\]\]\s", "", prefix, flags=re.DOTALL).strip(' \t\n"$(')
    if not cleaned:
        return True
    words = [_shell_value(match.group()) for match in _PROGRAM.finditer(cleaned)]
    command = _leading_command(words)
    # Unknown commands may wrap a launch. A redirect target is not the command either.
    return (
        command is None or "<" in cleaned or ">" in cleaned
        or Path(command).name not in _MENTION_COMMANDS | set(REVIEW_HOOK_ENGINES.values())
    )


def _runs_input(segment: str) -> bool:
    """Whether a command runs text it is given: a shell, `eval` or `source`."""
    words = [_shell_value(match.group()) for match in _PROGRAM.finditer(segment)]
    return _leading_command(words) in (".", "source") or any(
        Path(word).name in _SHELLS | {"eval"} for word in words
    )


# Characters that separate words in raw hook text, whatever the quoting.
_BREAK = r"[\s'\"`;&|()<>{}]"


# Commands that only read or print the text they are given.
_READERS = frozenset({"cat", "grep", "head", "tail", "wc", "cut", "tr", "jq"})


def _leaves_output_loose(hook: str, fed: bool = False) -> bool:
    """Whether output can reach a file, or a command not known to only read it.

    `fed` means the hook's own commands receive another command's output.
    """
    segments, quoted, scan, substitutions = _command_segments(hook)
    readers = _READERS | _MENTION_COMMANDS | set(REVIEW_HOOK_ENGINES.values())
    previous = 0
    for start, end in segments:
        segment = scan[start:end]
        if not segment.strip():
            continue
        name = re.match(r"\s*([\w-]+|:|\[)(?=\s|$)", segment)
        reads = name is not None and name[1] in readers
        piped = "".join(scan[previous:start].split()) in ("|", "|&")
        previous = end
        if (piped or fed) and not reads:
            return True
        for match in re.finditer(r">[>|]?\s*", segment):
            target = hook[start + match.end() :]
            if start + match.start() not in quoted and not re.match(
                r"&(?:\d+|-)(?![^\s;&|)])|>\(|/dev/(?:null|stdout|stderr|tty|fd/\d+)(?![^\s;&|)])", target
            ):
                return True
        for body_start, body_end in substitutions:
            kind = hook[body_start - 2 : body_start]
            if start <= body_start <= end and (
                (kind == "<(" and not reads)
                or _leaves_output_loose(hook[body_start:body_end], kind == ">(")
            ):
                return True
    return False


def _runs_printed_text(hook: str) -> bool:
    """Whether anything in the hook can run text that another of its commands prints.

    Printed text can reach a shell through a pipe, file, variable or function.
    This looks for the receiving end rather than following each route, so doubt
    means the printed words are checked: only output that stays on a standard
    stream, or that a known reader takes, is left alone.
    """
    word = r"""(?:"(?:[^"\\]|\\.)*"|'[^']*'|[^\s;&|'"])+"""
    runner = rf"(?:^|(?<=/)|(?<={_BREAK}))(sh|bash|dash|zsh|ksh|eval)(?=$|{_BREAK})"
    for match in re.finditer(runner, hook):
        rest = hook[match.end():]
        # A command string without an expansion is scanned where it stands.
        pattern = rf"(?:\s+{word})+" if match[1] == "eval" else rf"(?:\s+-\w+)*\s+-\w*c\s+{word}"
        given = re.match(pattern, rest)
        if given is None or re.search(r"[$`]", given[0]):
            return True
    if re.search(rf"(?:^|(?<={_BREAK})|(?<=/))(?:source|read|mapfile|readarray|xargs(?!\s+(?:echo|printf)\s))(?=$|{_BREAK})", hook):
        return True
    # `. file`, `printf -v name`, and a function whose output can be a command.
    if re.search(r"(?:^|[;&|({`\n]|\b(?:then|do|else|builtin|command))\s*\.\s|\bprintf\s+-v|\w\s*\(\s*\)|\bfunction\s", hook):
        return True
    # `$_`, `${!name}` and `coproc` reach output without naming a variable it is assigned to.
    if re.search(r"\$_\b|\$\{[_!]|\bcoproc\s", hook):
        return True
    for match in re.finditer(r"([A-Za-z_]\w*)(?:\[[^\]]*\])?(?:\+|:)?=", hook):
        if re.search(r"\$\(|`", hook[match.end():]) and len(re.findall(rf"\b{match[1]}\b", hook)) > 1:
            return True
    return _leaves_output_loose(hook)


def _command_text_start(segment: str) -> int | None:
    """Offset after `bash -c`, `su -c`, `flock -c` or `eval`, whose next text is a command."""
    runner = False
    for match in _PROGRAM.finditer(segment):
        value = _shell_value(match.group())
        name = Path(value).name
        if name == "eval" or (runner and re.fullmatch(r"-[A-Za-z]*c|--command", value)):
            return match.end()
        runner = runner or name in _SHELLS | {"su", "runuser", "flock"}
    return None


def _hook_literals(
    key: str, hook: str, names: frozenset[str] = frozenset(), printed: bool = False
) -> list[HookLiteral]:
    """Model and effort flags with a literal value, in commands that run the hook's engine CLI.

    A value that expands a variable is not a literal and is left alone. `names`
    are variables an enclosing command set to the engine. `printed` means a shell
    runs this command's output, so the words it prints are checked too.
    """
    engine = REVIEW_HOOK_ENGINES[key]
    printed = printed or _runs_printed_text(hook)
    segments, quoted, scan, substitutions = _command_segments(hook)
    for match in (match for start, end in segments for match in _PROGRAM.finditer(scan, start, end)):
        raw = hook[match.start():match.end()]
        assigned = _ASSIGNMENT.match(raw) or re.match(r'"?\$\{(\w+):?=', raw)
        if assigned:
            offset = assigned.end() if raw[0] not in '"$' else 0
            if _names_engine(match.group()[offset:], raw[offset:], engine, names):
                names |= {assigned[1]}
    # Text piped into a shell runs, however many commands it passes through.
    runs = [_runs_input(scan[start:end]) for start, end in segments]
    fed = [False] * len(segments)
    sub_segments: list[tuple[int, str, int]] = []
    for body_start, body_end in substitutions:
        body = hook[body_start:body_end]
        if hook[body_start - 1] == "`":
            body = re.sub(r"\\([`$\\])", r"\1", body)
        index = next(i for i, (_, end) in enumerate(segments) if body_start <= end)
        if hook[body_start - 2 : body_start] == ">(" and _runs_input(body):
            fed[index] = True
        sub_segments.append((body_start, body, index))
    for index in range(len(segments) - 2, -1, -1):
        start, end = segments[index]
        piped = hook[end] == "|" and start < end and hook[end + 1 : end + 2] != "|"
        # The empty segment inside `|&`.
        piped = piped or (hook[end] == "&" and start == end and hook[end - 1 : end] == "|")
        fed[index] = fed[index] or (piped and (runs[index + 1] or fed[index + 1]))
    literals: list[HookLiteral] = []
    for body_start, body, index in sub_segments:
        seg_start, _ = segments[index]
        # `$(echo ...)` in place of a command runs what it prints.
        is_procsub = hook[body_start - 2 : body_start] in ("<(", ">(")
        prefix_end = body_start - (1 if hook[body_start - 1] == "`" else 2)
        command = not is_procsub and _in_command_position(scan[seg_start:prefix_end])
        literals.extend(_hook_literals(key, body, names, printed or runs[index] or fed[index] or command))
    for (seg_start, seg_end), is_fed in zip(segments, fed, strict=True):
        segment = scan[seg_start:seg_end]
        # A mention command consumes its words up to an unquoted `)`. What follows
        # one, as after a `case` pattern, may be a command of its own.
        launch_from = 0
        if not (printed or is_fed) and _mentions_only(segment):
            launch_from = next(
                (i for i, char in enumerate(segment) if char == ")" and seg_start + i not in quoted),
                len(segment),
            )
        launch = None
        skip_value = False
        wrapper = ""
        for match in _PROGRAM.finditer(segment):
            if match.start() < launch_from or seg_start + match.start() in quoted:
                continue
            word = match.group()
            if skip_value:
                skip_value = False
                continue
            if wrapper and word in _WRAPPER_OPTIONS[wrapper][1]:
                skip_value = True
                continue
            value = _shell_value(word)
            # A command string can use escaped spaces instead of quotes.
            if "\\ " in word and len(value) < len(word) and " " in value:
                literals.extend(_hook_literals(key, value, names))
            if not value.startswith("-") or value == "--":
                name = Path(value).name
                wrapper = name if name in _WRAPPER_OPTIONS else ""
            # An assignment or option can hold a path named after the engine.
            if value.startswith("-") or _ASSIGNMENT.match(word):
                continue
            raw = hook[seg_start + match.start() : seg_start + match.end()]
            if _names_engine(word, raw, engine, names):
                launch = match
                break
        # Quoted text ahead of a launch can be a command of its own, as in
        # `bash -c '...'`, `eval '...'` or `RUN='...'`. After one it is a prompt,
        # unless it is passed to a shell: the engine word was then an argument.
        text_end = seg_start + launch.start() if launch else seg_end
        texts = _quoted_text(scan, quoted, seg_start + launch_from, text_end)
        command_text = _command_text_start(segment[launch_from:]) if launch else None
        if command_text is not None:
            start = max(text_end, seg_start + launch_from + command_text)
            texts += _quoted_text(scan, quoted, start, seg_end)
        for text in texts:
            literals.extend(_hook_literals(key, text, names))
        if launch is not None:
            literals.extend(_argument_literals(engine, segment[launch.end():]))
            # An unquoted substitution can print the launch's own flags.
            for body_start, body, index in sub_segments:
                if (
                    segments[index] == (seg_start, seg_end) and body_start > seg_start + launch.end()
                    and body_start not in quoted and hook[body_start - 2 : body_start] not in ("<(", ">(")
                ):
                    literals.extend(item for item in _argument_literals(engine, body) if "%" not in item.value)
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
