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
import shutil
import subprocess
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path


class DoctorError(RuntimeError):
    """An incompatible consumer configuration."""


# Words that are shell syntax or builtins rather than a program. A hook that
# starts with one of these is composed inline and its launch surface sits
# further in, so static resolution stops rather than guessing.
_SHELL_WORDS = frozenset(
    {
        "if", "then", "for", "while", "until", "case", "{", "(", "!", ":", ".",
        "source", "eval", "exec", "cd", "export", "declare", "typeset", "set", "unset", "test", "[", "[[",
        "command", "builtin", "time", "true", "false",
    }
)


def _hook_program(hook: str) -> str | None:
    """The first command word of a hook, or None when it cannot be resolved statically."""
    _, _, scan, _ = _command_segments(hook)
    for match in _PREFIX_WORD.finditer(scan):
        token = match.group()
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", token):
            continue  # a leading environment assignment
        if token in _SHELL_WORDS or not re.fullmatch(r"[A-Za-z0-9_.+-]+", token):
            return None
        return token
    return None


# Keys whose settings now come from the per-user review profile.
RETIRED_KEYS = ("claude_effort_policy", "worker_model", "worker_fallback_model", "worker_effort")
# Review hooks whose model and effort flags read the pinned reviewer settings.
REVIEW_HOOK_ENGINES = {"claude_review_hook": "claude", "codex_review_hook": "codex"}
PROFILE_HELPER = ".claude/skills/critique/scripts/review-profile.py"

# One shell word: a quoted string or an unquoted run up to whitespace,
# quotes, redirection, or grouping.
_WORD = r"""(?:"[^"]*"|'[^']*'|[^\s'"<>()]+)"""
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
# optionally quoted inside it, including as `\"...\"`.
_CODEX_CONFIG = re.compile(
    r"""(?<![\w-])(?:-c|--config)(?:=|\s+)"""
    r"""(?P<token>(?P<q>['"]?)(?P<key>model|model_reasoning_effort)="""
    r"""(?P<value>\\"[^"\\]*\\"|"[^"]*"|'[^']*'|[^\s'"<>()\\]+)(?P=q))"""
)
_CODEX_CONFIG_FIELDS = {"model": "model", "model_reasoning_effort": "effort"}
# The engine CLI's own model and effort variables, set in an assignment before
# its launch word: `VAR=value claude`, `env VAR=value claude`. The Claude CLI
# gives its effort variable precedence over `--effort`.
_ENV_FIELDS = {"claude": {"ANTHROPIC_MODEL": "model", "CLAUDE_CODE_EFFORT_LEVEL": "effort"}}
# Adjacent quoted and unquoted pieces belong to the same assignment word.
_PREFIX_WORD = re.compile(r"""\(|\)|(?:\$'(?:[^'\\]|\\.)*'|[^\s()'\"\\]|\\.|"(?:[^"\\]|\\.)*"|'[^']*')+""")
_REDIR_OP = re.compile(r"^(?:\d*|\{\w+\})(?:<<<|<<-|<<|<>|>>|>&|<&|>\|?|<)(.*)$")


@dataclass(frozen=True)
class HookLiteral:
    engine: str
    field: str
    flag: str
    value: str
    start: int
    end: int
    replacement: str

    @property
    def variable(self) -> str:
        return _setting_variable(self.engine, self.field)


def _setting_variable(engine: str, field: str) -> str:
    return f"AGENT_LOOP_{engine.upper()}_{field.upper()}"


# A `case` pattern ends in `)`, which looks like the end of a substitution.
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
        if (quote != "'" and hook.startswith(("$(", "`"), index)) or (
            not quote and hook.startswith(("<(", ">("), index)
        ):
            body = index + (1 if char == "`" else 2)
            end = _backtick_end(hook, index) if char == "`" else _substitution_end(hook, index)
            if not open_ended:
                open_ended = end is None or (char != "`" and bool(_CASE.search(hook, body, end)))
                substitutions.append((body, len(hook) if open_ended or end is None else end))
            if end is not None:
                # Keep the original offsets, and one dynamic word: the expansion
                # must not split a word or a command, and a process substitution
                # can be the target of another redirection.
                scan[index : end + 1] = "$" + "x" * (end - index)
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
        elif (char == ")" or (index > start and hook.startswith("]]", index - 1))) and re.match(r"[ \t]*[^ \t\n;|&<>)]", hook[index + 1 :]):
            # End a subshell, case pattern or `[[ ]]` before scanning the command after it.
            segments.append((start, index + 1))
            start = index + 1
        elif hook[max(index - 1, 0) : index + 1] in (">|", ">&", "<&") and index != escaped_end:
            pass  # `>|file` and `>&file` redirect; they do not end the command.
        elif char in ";&|\n":
            segments.append((start, index))
            start = index + 1
        index += 1
    segments.append((start, len(hook)))
    return segments, quoted, "".join(scan), substitutions


def _unquote(word: str) -> str:
    if len(word) >= 4 and word.startswith('\\"') and word.endswith('\\"'):
        return word[2:-2]
    if len(word) >= 2 and word[0] == word[-1] and word[0] in "'\"":
        return word[1:-1]
    return word


def _assignment_literal(
    engine: str,
    fields: dict[str, str],
    match: re.Match[str],
    offset: int,
    *,
    allow_quoted_name: bool,
) -> tuple[str | None, HookLiteral | None]:
    """Keep the assigned name even when a dynamic value supersedes a literal."""
    word = match.group()
    if allow_quoted_name:
        try:
            parts = shlex.split(word)
        except ValueError:
            return None, None
        if len(parts) != 1:
            return None, None
        name, sep, value = parts[0].partition("=")
        raw = word.partition("=")[2]
    else:
        name, sep, raw = word.partition("=")
        value = ""
    if not sep or not re.fullmatch(r"[A-Za-z_]\w*", name):
        return None, None
    if name not in fields or not raw or any(c in raw for c in "$`\\"):
        return name, None
    if not allow_quoted_name:
        try:
            parts = shlex.split(word)
        except ValueError:
            return name, None
        if len(parts) != 1:
            return name, None
        value = parts[0].partition("=")[2]
    if not value:
        return name, None
    start = offset + match.start()
    field = fields[name]
    variable = _setting_variable(engine, field)
    replacement = f'{name}="${variable}"'
    return name, HookLiteral(engine, field, name, value, start, start + len(word), replacement)


# Commands that print, test or look up their arguments rather than run them.
# The launch scan ends at one, so an engine word they print is not a launch.
_MENTION_COMMANDS = frozenset(
    {"echo", "printf", ":", "true", "false", "test", "[", "[[", "type", "which", "hash", "alias", "help", "man"}
)
# Ordinary commands that never run their arguments. They end the scan only as the
# segment's own command: later in a segment the word may be a wrapper's operand.
_NON_LAUNCHERS = frozenset(
    {"cd", "chmod", "chown", "cp", "git", "ln", "ls", "mkdir", "mv", "rm", "touch"}
)


def _plain_word(word: str) -> str:
    """The word with its static quoting removed, or the word as written if it does not parse."""
    try:
        parts = shlex.split(word)
    except ValueError:
        return word
    return parts[0] if len(parts) == 1 else word


def _launch_words(segment: str) -> Iterator[re.Match[str]]:
    """Remove shell redirections before any wrapper consumes its operands."""
    words = _PREFIX_WORD.finditer(segment)
    for match in words:
        redir = _REDIR_OP.fullmatch(match.group())
        if redir is None:
            yield match
        elif not redir.group(1):
            next(words, None)


_OPTIONS_WITH_VALUE = {
    "doas": {"-a", "-C", "-u"},
    "exec": {"-a"},
    "flock": {"-w", "--wait", "--timeout", "-E", "--conflict-exit-code"},
    "runuser": {
        "-u", "--user", "-g", "--group", "-G", "--supp-group",
        "-s", "--shell", "-w", "--whitelist-environment",
    },
    "timeout": {"-k", "--kill-after", "-s", "--signal"},
    "sudo": {
        "-u", "--user", "-g", "--group", "-D", "--chdir", "-R", "--chroot",
        "-p", "--prompt", "-C", "--close-from", "-T", "--command-timeout",
        "-h", "--host", "-r", "--role", "-t", "--type",
    },
}


def _takes_next_word(wrapper: str, option: str) -> bool:
    options = _OPTIONS_WITH_VALUE[wrapper]
    if option.startswith("--"):
        return option in options
    # A short option can end a bundle (-Eu test) or carry its value (-Eutest).
    for index, char in enumerate(option[1:], 1):
        if "-" + char in options:
            return index == len(option) - 1
    return False


def _scan_launch_and_env(
    engine: str,
    segment: str,
    offset: int,
    quoted: set[int],
    exports: dict[str, HookLiteral],
    printed: bool = False,
) -> tuple[re.Match[str] | None, list[HookLiteral]]:
    """Locate the engine launch word after wrapper prefixes and collect its env literals.

    A word the prefix parser does not know, such as `nice` or `xargs` and its
    options, does not end the scan. The scan skips it and picks up at the next
    word it knows: an unquoted engine word is a launch, as it was for every
    wrapper before the prefix parser, and `env`, the wrappers in
    `_OPTIONS_WITH_VALUE`, assignments and redirections keep their meaning. The
    scan ends at a comment, at a command that prints, tests or looks up its
    arguments, and at a segment whose own command never runs them. The operands
    of a wrapper outside `_OPTIONS_WITH_VALUE` are not recognised, so one named
    like a printing command or the engine can hide a literal. Assignments before
    the launch word stay in force unless `env` or a later assignment removes
    them: a wrapper normally passes its environment on, and refusing a conflict
    is the safe side when one does not. `printed` means a shell runs what this
    command prints, so a printing command does not end the scan.
    """
    fields = _ENV_FIELDS.get(engine)
    found = exports.copy() if fields else {}
    in_env = False
    env_opts = False
    wrapper = ""
    after_command = False
    skipped = False
    # A dynamic operand can disappear, making the next word an operand too.
    uncertain = printed
    words = _launch_words(segment)

    def take_operand() -> str:
        nonlocal uncertain
        operand = next(words, None)
        if operand is None:
            return ""
        raw = operand.group()
        uncertain = uncertain or bool(re.search(r"[$`*?\[]", raw))
        return _plain_word(raw)

    for match in words:
        word = match.group()
        plain = _plain_word(word)
        if word.startswith("#"):
            return None, []
        if wrapper:
            # A user, lock path or duration can itself look like a command.
            if plain.startswith("-") and plain not in {"-", "--"}:
                if _takes_next_word(wrapper, plain):
                    take_operand()
                continue
            positional = wrapper in {"flock", "timeout"}
            wrapper = ""
            if plain == "--":
                if positional:
                    take_operand()
                continue
            if positional:
                uncertain = uncertain or "$" in word or "`" in word
                continue
        if after_command and plain.startswith("-"):
            # `command -v` and `command -V` look a name up without running it.
            if "v" in plain.lower():
                return None, []
            continue
        after_command = word == "command"
        if word in {"(", ")", "{", "}", "!", "if", "then", "else", "do", "command", "time"}:
            continue
        if not in_env and word == "-p":
            continue
        command = Path(plain).name if "=" not in plain and not plain.startswith("-") else ""
        if command in _OPTIONS_WITH_VALUE:
            wrapper = command
            # `sudo` takes assignments as operands, so their names may be quoted.
            in_env = command == "sudo"
            env_opts = False
            continue
        if command == "env":
            in_env = True
            env_opts = True
            continue
        if in_env and env_opts and plain.startswith("-"):
            word = plain
            if word == "--":
                env_opts = False
            elif word in {"-i", "--ignore-environment", "-"}:
                found.clear()
            elif word in {"-u", "--unset"}:
                found.pop(take_operand(), None)
            elif word.startswith("--unset="):
                found.pop(word.removeprefix("--unset="), None)
            elif word in {"-C", "--chdir", "-a", "--argv0"}:
                take_operand()
            elif word.startswith("--"):
                uncertain = uncertain or "=" not in word or word.startswith("--split-string=")
            else:
                # Parse bundled short options such as `-iu FOO` or `-iC /tmp`.
                chars = word[1:]
                for idx, ch in enumerate(chars):
                    if ch == "i":
                        found.clear()
                    elif ch == "u":
                        rest = chars[idx + 1 :]
                        if rest:
                            found.pop(rest, None)
                        else:
                            found.pop(take_operand(), None)
                        break
                    elif ch in "Ca":
                        if not chars[idx + 1 :]:
                            take_operand()
                        break
                    elif ch != "v":
                        # Includes -S, whose split string can itself supply options.
                        uncertain = True
                        break
            continue
        # Bare prefix assignments reject quotes around NAME; env and sudo operands accept them.
        name, literal = _assignment_literal(
            engine, fields or {}, match, offset, allow_quoted_name=in_env
        )
        if name is not None:
            if fields:
                if literal is not None:
                    found[name] = literal
                else:
                    found.pop(name, None)
            continue
        if (
            offset + match.start() not in quoted
            and word == _unquote(word)
            and Path(word).name == engine
        ):
            return match, list(found.values())
        if (command in _MENTION_COMMANDS and not uncertain) or (not skipped and command in _NON_LAUNCHERS):
            return None, []
        # An unknown wrapper, its option or operand, or the command an `env`
        # runs: skip it and keep looking for the launch word.
        skipped = True
        in_env = False
        env_opts = False
    return None, []


_SHELLS = frozenset({"sh", "bash", "dash", "zsh", "ksh", "eval"})
_KEYWORDS = frozenset({"(", ")", "{", "}", "!", "if", "then", "else", "elif", "do", "while", "until", "time", "builtin", "command"})


def _runs_input(segment: str) -> bool:
    """Whether a command runs the text it is given: a shell, `eval` or `source`."""
    words = [_plain_word(match.group()) for match in _launch_words(segment)]
    leading = next(
        (word for word in words if word not in _KEYWORDS and not re.match(r"[A-Za-z_]\w*\+?=", word)), ""
    )
    return leading in {".", "source"} or any(Path(word).name in _SHELLS for word in words)


def _in_command_position(prefix: str) -> bool:
    """Whether the word after `prefix` is a command to run, directly or behind a wrapper."""
    if prefix.rstrip('"').endswith("="):
        return False
    for match in _launch_words(prefix):
        word = _plain_word(match.group())
        if word in _KEYWORDS or re.match(r"[A-Za-z_]\w*\+?=", word):
            continue
        # Unknown prefixes can be wrappers, including options of shell keywords.
        return Path(word).name not in _MENTION_COMMANDS | _NON_LAUNCHERS | set(REVIEW_HOOK_ENGINES.values())
    return True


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


def _printed_and_run(
    hook: str, scan: str, segments: list[tuple[int, int]], substitutions: list[tuple[int, int]]
) -> tuple[list[bool], set[int]]:
    """The segments, and the starts of the substitutions, whose output a shell runs."""
    runs = [_runs_input(scan[start:end]) for start, end in segments]
    fed = [False] * len(segments)
    bodies: set[int] = set()
    for index in range(len(segments) - 1, -1, -1):
        start, end = segments[index]
        for body_start, body_end in substitutions:
            if start <= body_start <= end and hook[body_start - 2 : body_start] == ">(":
                fed[index] = fed[index] or _runs_input(hook[body_start:body_end])
        if hook[end : end + 1] == "|" and hook[end + 1 : end + 2] != "|":
            # The segment inside `|&` is empty.
            after = index + 2 if hook[end + 1 : end + 2] == "&" else index + 1
            fed[index] = fed[index] or runs[after] or fed[after]
        for body_start, _ in substitutions:
            if start <= body_start <= end and (
                runs[index]
                or fed[index]
                or (hook[body_start - 1] == "`" and _in_command_position(scan[start : body_start - 1]))
                or (hook[body_start - 2 : body_start] == "$(" and _in_command_position(scan[start : body_start - 2]))
            ):
                bodies.add(body_start)
    return fed, bodies


def _update_exports(
    engine: str,
    segment: str,
    offset: int,
    exports: dict[str, HookLiteral],
    shell_vars: dict[str, HookLiteral | None],
    exported_names: set[str],
) -> None:
    """Track explicit exports, shell assignments, and resets between simple commands."""
    fields = _ENV_FIELDS.get(engine)
    if not fields:
        return
    words = _PREFIX_WORD.finditer(segment)
    cmd = ""
    leading_assignments: list[tuple[str, HookLiteral | None]] = []
    for match in words:
        word = match.group()
        if word in {"(", ")", "{", "}", "!", "if", "then", "else", "do", "builtin"}:
            continue
        name, literal = _assignment_literal(
            engine, fields, match, offset, allow_quoted_name=False
        )
        if name is not None:
            leading_assignments.append((name, literal))
            continue
        cmd = word
        break
    if not cmd:
        for name, literal in leading_assignments:
            shell_vars[name] = literal
            if name in exported_names:
                if literal is not None:
                    exports[name] = literal
                else:
                    exports.pop(name, None)
        return
    if cmd == "unset":
        for match in words:
            word = match.group()
            if word in {"--", "-v"}:
                continue
            if word == "-f":
                return
            if word.startswith("-"):
                continue
            name = _unquote(word)
            exports.pop(name, None)
            shell_vars.pop(name, None)
            exported_names.discard(name)
        return
    if cmd not in {"export", "declare", "typeset"}:
        return
    mode = "export" if cmd == "export" else "local"
    parse_opts = True
    for match in words:
        word = match.group()
        if parse_opts and word == "--":
            parse_opts = False
            continue
        if parse_opts and word.startswith("-") and "=" not in word:
            if "x" in word[1:]:
                mode = "export"
            if "n" in word[1:] and cmd == "export":
                mode = "unexport"
            continue
        if parse_opts and word.startswith("+") and "=" not in word and cmd in {"declare", "typeset"}:
            if "x" in word[1:]:
                mode = "unexport"
            continue
        parse_opts = False
        name, literal = _assignment_literal(
            engine, fields, match, offset, allow_quoted_name=True
        )
        if name is not None:
            shell_vars[name] = literal
            if mode == "export":
                exported_names.add(name)
                if literal is not None:
                    exports[name] = literal
                else:
                    exports.pop(name, None)
            elif mode == "unexport":
                exported_names.discard(name)
                exports.pop(name, None)
            elif name in exported_names:
                if literal is not None:
                    exports[name] = literal
                else:
                    exports.pop(name, None)
            continue
        bare = _unquote(word)
        if re.fullmatch(r"[A-Za-z_]\w*", bare):
            if mode == "export":
                exported_names.add(bare)
                prior = shell_vars.get(bare)
                if prior is not None:
                    exports[bare] = prior
                else:
                    exports.pop(bare, None)
            elif mode == "unexport":
                exported_names.discard(bare)
                exports.pop(bare, None)
        else:
            break


def _hook_literals(key: str, hook: str) -> list[HookLiteral]:
    """Model and effort flags with a literal value, in commands that run the hook's engine CLI,
    and the CLI's own model and effort variables assigned before its launch word.

    A value that expands a variable is not a literal and is left alone, and so
    is flag-like text inside a quoted argument such as the prompt. A model flag
    is replaced whole by a form that drops it for a pinned model of `inherit`.
    """
    # A persistent export can reach several launches.
    literals = set(_scan_commands(REVIEW_HOOK_ENGINES[key], hook, {}, {}, set(), _runs_printed_text(hook)))
    return sorted(literals, key=lambda literal: literal.start)


def _scan_commands(
    engine: str,
    hook: str,
    exports: dict[str, HookLiteral],
    shell_vars: dict[str, HookLiteral | None],
    exported_names: set[str],
    printed: bool = False,
) -> list[HookLiteral]:
    """The literals of one command list, starting from the caller's shell state.

    `printed` means a shell runs what the list prints.
    """
    segments, quoted, scan, substitutions = _command_segments(hook)
    fed, run_bodies = _printed_and_run(hook, scan, segments, substitutions)
    literals: list[HookLiteral] = []
    scopes: list[tuple[dict[str, HookLiteral], dict[str, HookLiteral | None], set[str]]] = []
    for (seg_start, seg_end), is_fed in zip(segments, fed, strict=True):
        segment = scan[seg_start:seg_end]
        for idx, ch in enumerate(segment):
            if ch == "(" and seg_start + idx not in quoted:
                scopes.append((exports.copy(), shell_vars.copy(), exported_names.copy()))
        for body_start, body_end in substitutions:
            # An open-ended body can start at the separator that ends its segment.
            if seg_start <= body_start <= seg_end:
                # A substitution runs in a subshell that inherits the state so
                # far. Blanking what precedes it keeps every offset absolute.
                body = " " * body_start + hook[body_start:body_end]
                literals.extend(
                    _scan_commands(
                        engine, body, exports.copy(), shell_vars.copy(), exported_names.copy(),
                        printed or body_start in run_bodies,
                    )
                )
        launch, env_lits = _scan_launch_and_env(engine, segment, seg_start, quoted, exports, printed or is_fed)
        if launch is None:
            next_pipe = hook[seg_end : seg_end + 1] == "|" and hook[seg_end : seg_end + 2] != "||"
            prev_pipe = (
                seg_start > 0
                and hook[seg_start - 1] == "|"
                and hook[max(0, seg_start - 2) : seg_start] != "||"
            )
            next_bg = hook[seg_end : seg_end + 1] == "&" and hook[seg_end : seg_end + 2] != "&&"
            if not (next_pipe or prev_pipe or next_bg):
                _update_exports(engine, segment, seg_start, exports, shell_vars, exported_names)
        else:
            found: list[HookLiteral] = []

            def add(
                field: str, flag: str, option: str, match: re.Match[str], span: str, prefix: str
            ) -> None:
                """`option` prints the flag before a value; `prefix` precedes the value in `span`."""
                value = _unquote(match["value"])
                if seg_start + match.start() in quoted or not value or any(c in value for c in "$`\\"):
                    return
                variable = _setting_variable(engine, field)
                if field == "model":
                    start, end = match.span()
                    replacement = (
                        f'$([ "${variable}" = inherit ] || printf -- \'{option}%s\' "${variable}")'
                    )
                else:
                    start, end = match.span(span)
                    replacement = f'{prefix}"${variable}"'
                found.append(
                    HookLiteral(engine, field, flag, value, seg_start + start, seg_start + end, replacement)
                )

            for field, pattern in _FLAG_PATTERNS[engine]:
                for match in pattern.finditer(segment, launch.end()):
                    flag = match["flag"].strip().rstrip("=")
                    add(field, flag, f"{flag} ", match, "value", "")
            if engine == "codex":
                for match in _CODEX_CONFIG.finditer(segment, launch.end()):
                    name = match["key"]
                    add(_CODEX_CONFIG_FIELDS[name], f"-c {name}", f"-c {name}=", match, "token", f"{name}=")
            for body_start, body_end in substitutions:
                # An unquoted substitution can print the launch's own flags.
                if hook[body_start - 1] in "(`" and hook[body_start - 2] not in "<>" and (
                    seg_start + launch.end() < body_start <= seg_end and body_start not in quoted
                ):
                    body_quoted = _command_segments(" " * body_start + hook[body_start:body_end])[1]
                    for field, pattern in (*_FLAG_PATTERNS[engine], ("", _CODEX_CONFIG)):
                        for match in pattern.finditer(hook, body_start, body_end) if field or engine == "codex" else ():
                            value = _unquote(match["value"])
                            if match.start() in body_quoted or not value or any(c in value for c in "$`\\%"):
                                continue
                            name = field or _CODEX_CONFIG_FIELDS[match["key"]]
                            flag = match["flag"].strip().rstrip("=") if field else f"-c {match['key']}"
                            found.append(HookLiteral(
                                engine, name, flag, value, *match.span(), f'"${_setting_variable(engine, name)}"',
                            ))
            found.extend(env_lits)
            literals.extend(found)
        for idx, ch in enumerate(segment):
            if ch == ")" and seg_start + idx not in quoted and scopes:
                exports, shell_vars, exported_names = scopes.pop()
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


@dataclass(frozen=True)
class ReviewerSettings:
    model: str
    effort: str
    source: str


def _origin_repo(root: Path) -> str | None:
    """owner/name of a GitHub origin remote, or None."""
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "remote", "get-url", "origin"],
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
        command = [sys.executable, str(helper), "resolve", "--engine", engine]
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
                f"profile. Remove it from the config"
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
                    f"{literal.engine} {literal.field} {expected}. Edit the hook so it "
                    f"reads ${literal.variable}"
                )
            _warn(
                f"{key} passes {literal.flag} {literal.value} literally; it matches "
                f"{settings.source}, but a developer whose profile differs is refused. "
                f"Edit the hook so it reads ${literal.variable}"
            )


def doctor(project: Path, *, repo: str | None = None, settings_from_env: bool = False) -> None:
    root = project.resolve()
    skill = root / ".claude/skills/agent-loop"
    config_path = skill / "agent-loop.config"
    prompt_path = skill / "prompt.txt"
    instructions_path = root / "agent-loop-instructions.md"
    ledger = root / ".claude/skills/critique/scripts/review-ledger.js"
    state = skill / "scripts/agent-loop-state.py"
    review_push = skill / "scripts/review-push.sh"
    for path in (config_path, prompt_path, instructions_path, ledger, state, review_push):
        if not path.is_file():
            raise DoctorError(f"required agent-loop file is missing: {path.relative_to(root)}")
    values = _config(config_path)
    _check_retired_keys(values)
    if values.get("review_contract_version") != "3":
        raise DoctorError("review_contract_version must be 3")
    if _version(["node", str(ledger), "--protocol-version"], "review ledger") != "3":
        raise DoctorError("review-ledger protocol is incompatible with contract v3")
    if _version([sys.executable, str(state), "--state-version"], "run state") != "4":
        raise DoctorError("agent-loop state protocol is incompatible")
    if (
        _version([sys.executable, str(state), "--batch-state-version"], "batch state")
        != "1"
    ):
        raise DoctorError("agent-loop batch state protocol is incompatible")
    if _version([str(review_push), "--protocol-version"], "review push") != "1":
        raise DoctorError("review-push protocol is incompatible")

    prompt = prompt_path.read_text(encoding="utf-8")
    instructions = instructions_path.read_text(encoding="utf-8")
    for token in ("AGENT_LOOP_ISSUE_TITLE", "AGENT_LOOP_ISSUE_BODY"):
        if token not in prompt:
            raise DoctorError(f"worker prompt must read {token}")
    if re.search(r"\bgh\s+(?:api|issue|pr|repo)\b", prompt + "\n" + instructions):
        raise DoctorError("worker prompt or instructions require masked gh")
    if "local commit" not in prompt.lower() or "do not push" not in prompt.lower():
        raise DoctorError("worker prompt must require a local commit and forbid push")
    if "AGENT_LOOP_ISSUE_TITLE" not in instructions or "AGENT_LOOP_ISSUE_BODY" not in instructions:
        raise DoctorError("worker instructions must describe wrapper-provided issue context")
    if "AGENT_LOOP_HANDOFF_FILE" not in prompt + "\n" + instructions:
        # The wrapper recognizes a bail by the handoff file. A worker told to
        # write its handoff anywhere else is reported as producing no commit.
        _warn(
            "worker prompt and instructions do not name AGENT_LOOP_HANDOFF_FILE; a worker bail "
            "that writes its handoff elsewhere is reported as 'produced no local commit'"
        )

    hooks = {
        "codex": values.get("codex_review_hook", ""),
        "claude": values.get("claude_review_hook", ""),
    }
    for engine, hook in hooks.items():
        if not hook:
            raise DoctorError(f"{engine}_review_hook is missing")
        obsolete = (
            "AGENT_LOOP_REVIEW_OUTCOME_FILE",
            "local-review-pass:v1",
            "local-review-complete:v1",
            "local-review-disposition:v1",
            "review-ledger.py",
        )
        if any(token in hook for token in obsolete):
            raise DoctorError(f"{engine}_review_hook contains obsolete review ownership")
        if "AGENT_LOOP_REVIEW_RESULT_FILE" not in hook or "write-result" not in hook:
            raise DoctorError(f"{engine}_review_hook must use helper-owned contract-v3 results")
        if "AGENT_LOOP_REVIEW_PUSH_HELPER" not in hook or re.search(r"\bgit\s+push\b", hook):
            raise DoctorError(f"{engine}_review_hook must use the wrapper-owned review push helper")
        # A missing reviewer CLI used to surface only at that engine's leg,
        # after the issue was claimed and the draft PR opened. Resolve it here,
        # before selection or claim, where the wrapper runs this doctor.
        program = _hook_program(hook)
        if program is not None and shutil.which(program) is None:
            raise DoctorError(
                f"{engine}_review_hook invokes '{program}', which is not installed on PATH; "
                "a run would claim the issue and open its draft PR before failing at this leg"
            )
    if re.search(r"\bcodex\s+exec\b", hooks["codex"]) and not re.search(
        r"<\s*/dev/null", hooks["codex"]
    ):
        # The wrapper closes stdin for every hook itself. The redirect still
        # matters for a hook string that is copied and run by hand: codex exec
        # reads stdin to EOF when it is not a TTY and blocks on an open pipe.
        _warn(
            "codex_review_hook runs codex exec without '</dev/null'; the wrapper closes "
            "stdin, but the same command run by hand with an open stdin blocks until its timeout"
        )
    # The wrapper exports CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1 for every hook.
    # A hook that sets it back or unsets it lets a one-shot Claude CLI end its
    # turn with a command still running, which exits 0 without a result.
    for key in ("codex_review_hook", "claude_review_hook", "worker_hook", "setup_hook", "preparation_hook", "validation_hook"):
        hook = values.get(key, "")
        if re.search(r"CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=(?!1(?:\s|;|$))", hook) or re.search(
            r"(?:\bunset\s+|\benv\s+(?:\S+\s+)*-u\s*)CLAUDE_CODE_DISABLE_BACKGROUND_TASKS\b", hook
        ):
            _warn(
                f"{key} overrides CLAUDE_CODE_DISABLE_BACKGROUND_TASKS; the wrapper sets it to 1 so a "
                "Claude CLI cannot end its turn with a background command still running"
            )
    if not re.search(r"(?:^|[ /])deepcritique(?:[ $\"']|$)", hooks["codex"]):
        raise DoctorError("codex_review_hook must invoke deepcritique")
    if not re.search(r"(?:^|[ /])deepcritique(?:[ $\"']|$)", hooks["claude"]):
        raise DoctorError("claude_review_hook must invoke deepcritique")
    _check_hook_literals(values, _SettingsResolver(root, repo, settings_from_env))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-dir", required=True)
    parser.add_argument(
        "--repo", help="owner/name for repository overrides; default: the origin remote"
    )
    parser.add_argument(
        "--settings-from-env",
        action="store_true",
        help="check hook literals against the AGENT_LOOP_* settings the wrapper pinned",
    )
    args = parser.parse_args()
    doctor(Path(args.project_dir), repo=args.repo, settings_from_env=args.settings_from_env)
    print("agent-loop config doctor: compatible")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (DoctorError, OSError) as error:
        print(f"agent-loop config doctor: {error}", file=sys.stderr)
        raise SystemExit(1) from error
