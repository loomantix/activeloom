#!/usr/bin/env python3
"""Offer the recommended herdr setup for ActiveLoom's herd skills.

Asks once, on a terminal, before changing anything:

    Strongly recommended: pin horch sessions in herdr and add the
    waiting-decisions badge to each session row. Set that up now? [Y/n]

On yes it installs the ``activeloom.pin-horch`` plugin (from GitHub at
``--ref``, or linked from the tree this script sits in), adds the
``$horch_waiting`` token to the first row of ``[ui.sidebar.agents]`` in
herdr's ``config.toml`` after a timestamped backup, then runs
``herdr config check`` and ``herdr server reload-config``.

It skips with a one-line hint, writing nothing, when herdr is not on PATH,
stdin or stdout is not a terminal, or ``--no-herdr-setup`` is given. ``--yes`` is
explicit consent for scripted use; callers must never infer it.

Exit status: 0 when skipped, declined, already set up or set up; 1 when a
step the user consented to failed; 2 for a usage error.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

if sys.version_info >= (3, 11):
    import tomllib

PLUGIN_ID = "activeloom.pin-horch"
PROTOTYPE_ID = "local.pin-horch"
PLUGIN_SUBDIR = "herdr/plugins/pin-horch"
DEFAULT_REPO = "loomantix/activeloom"
TOKEN = "$horch_waiting"
DOCS = "https://github.com/loomantix/activeloom/blob/main/docs/herd-orchestration.md#recommended-herdr-setup"
QUESTION = (
    "Strongly recommended: pin horch sessions in herdr and add the "
    "waiting-decisions badge to each session row. Set that up now? [Y/n] "
)
# Used only when the config has no [ui.sidebar.agents] table at all: herdr's
# default rows plus the badge.
DEFAULT_ROWS_LINE = 'rows = [["state_icon", "workspace", "tab", "$horch_waiting"], ["agent"]]'
TIMEOUT = 60


class EditError(Exception):
    """The config cannot be edited safely without the user's hand."""


# --- TOML scanning ---------------------------------------------------------

_HEADER = re.compile(r"\[\s*([A-Za-z0-9_\-]+(?:\s*\.\s*[A-Za-z0-9_\-]+)*)\s*\]\s*(?:#.*)?$")


@dataclass
class _Scan:
    """What one pass over a TOML document found."""

    headers: list[tuple[int, int, str]]  # (start, end of line, dotted name)
    depth: list[int]  # bracket/brace nesting before each character
    comment: list[bool]  # whether each character is inside a comment
    string: list[bool]  # whether each character is inside a string literal


def _scan(text: str) -> _Scan:
    """Walk ``text`` once, skipping strings and comments.

    Records table headers (a ``[`` at depth 0 that starts a line), the
    nesting depth before every character and which characters are comments
    or string literals, so ``[`` inside strings or multi-line arrays is
    never taken for structure.
    """
    n = len(text)
    headers: list[tuple[int, int, str]] = []
    depth = [0] * (n + 1)
    comment = [False] * (n + 1)
    string = [False] * (n + 1)
    level = 0
    i = 0
    line_start = True
    while i < n:
        depth[i] = level
        ch = text[i]
        if ch == "\n":
            line_start = True
            i += 1
            continue
        if ch in " \t\r":
            i += 1
            continue
        starts_line, line_start = line_start, False
        if ch == "#":
            while i < n and text[i] != "\n":
                depth[i], comment[i] = level, True
                i += 1
            continue
        if ch in "\"'":
            j = _string_end(text, i)
            for k in range(i, j):
                depth[k], string[k] = level, True
            i = j
            continue
        if ch == "[" and level == 0 and starts_line:
            end = text.find("\n", i)
            end = n if end == -1 else end
            match = _HEADER.match(text[i:end])
            if match:
                name = ".".join(part.strip() for part in match.group(1).split("."))
                headers.append((i, end, name))
                for k in range(i, end):
                    depth[k] = 0
                i = end
                continue
            headers.append((i, end, ""))
        if ch in "[{":
            level += 1
        elif ch in "]}":
            level -= 1
            if level < 0:
                raise EditError("unbalanced brackets in config.toml")
        i += 1
    depth[n] = level
    return _Scan(headers, depth, comment, string)


def _string_end(text: str, i: int) -> int:
    """Offset just past the string literal that opens at ``i``."""
    ch = text[i]
    triple = text.startswith(ch * 3, i)
    quote = ch * 3 if triple else ch
    j = i + len(quote)
    while j < len(text):
        if ch == '"' and text[j] == "\\":
            j += 2
            continue
        if text.startswith(quote, j):
            end = j + len(quote)
            # A closing triple quote may carry up to two quote characters of content.
            while triple and end < len(text) and text[end] == ch and end - j < 5:
                end += 1
            return end
        if not triple and text[j] == "\n":
            break
        j += 1
    raise EditError("unterminated string in config.toml")


def _row_has_token(row: Any) -> bool:
    return isinstance(row, list) and any(
        cell == TOKEN or (isinstance(cell, dict) and cell.get("token") == TOKEN) for cell in row
    )


def _agents_table(doc: dict[str, Any]) -> Any:
    ui = doc.get("ui")
    sidebar = ui.get("sidebar") if isinstance(ui, dict) else None
    return sidebar.get("agents") if isinstance(sidebar, dict) else None


def badge_present(text: str) -> bool:
    """Whether any Agents row already names ``$horch_waiting``."""
    agents = _agents_table(tomllib.loads(text))
    rows = agents.get("rows") if isinstance(agents, dict) else None
    return isinstance(rows, list) and any(_row_has_token(row) for row in rows)


def add_badge(text: str) -> str | None:
    """Return ``text`` with ``$horch_waiting`` added, or None if already there.

    Extends the first existing Agents row in place, keeping every other byte,
    and adds a rows line or table only where none exists. The result must
    parse to exactly the original plus the new token, or EditError is raised.
    """
    try:
        before = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise EditError(f"config.toml does not parse: {exc}") from exc
    if badge_present(text):
        return None
    agents = _agents_table(before)
    scan = _scan(text)
    header = next((h for h in scan.headers if h[2] == "ui.sidebar.agents"), None)
    default_rows = tomllib.loads(DEFAULT_ROWS_LINE)["rows"]

    if header is None:
        if agents is not None:
            raise EditError("[ui.sidebar.agents] is set with dotted keys or an inline table")
        sep = "" if not text or text.endswith("\n\n") else ("\n" if text.endswith("\n") else "\n\n")
        new = f"{text}{sep}[ui.sidebar.agents]\n{DEFAULT_ROWS_LINE}\n"
        expected_rows = default_rows
    else:
        header_end = header[1]
        table_end = next((h[0] for h in scan.headers if h[0] > header_end), len(text))
        outer = _find_rows_array(text, scan, header_end, table_end)
        if outer is None:
            if header_end < len(text):
                new = f"{text[: header_end + 1]}{DEFAULT_ROWS_LINE}\n{text[header_end + 1 :]}"
            else:
                new = f"{text}\n{DEFAULT_ROWS_LINE}\n"
            expected_rows = default_rows
        else:
            rows = agents.get("rows") if isinstance(agents, dict) else None
            if not isinstance(rows, list) or not rows or not isinstance(rows[0], list):
                raise EditError("[ui.sidebar.agents] rows is not a list of rows")
            new = _extend_first_row(text, scan, outer, table_end)
            expected_rows = [[*rows[0], TOKEN], *rows[1:]]

    try:
        after = tomllib.loads(new)
    except tomllib.TOMLDecodeError as exc:
        raise EditError(f"the edit would not parse ({exc})") from exc
    expected = json.loads(json.dumps(before, default=str))
    expected.setdefault("ui", {}).setdefault("sidebar", {}).setdefault("agents", {})["rows"] = expected_rows
    if json.loads(json.dumps(after, default=str)) != expected:
        raise EditError("the edit changed more than the Agents rows")
    return new


def _find_rows_array(text: str, scan: _Scan, start: int, end: int) -> int | None:
    """Offset of the ``[`` opening the table's rows array, or None."""
    key = re.compile(r"[ \t]*(?:rows|\"rows\"|'rows')[ \t]*=[ \t]*")
    i = start + 1
    while i < end:
        line_end = text.find("\n", i)
        line_end = end if line_end == -1 or line_end > end else line_end
        match = key.match(text, i, line_end)
        if match and scan.depth[i] == 0 and not scan.comment[i] and not scan.string[i]:
            value = match.end()
            if value < line_end and text[value] == "[":
                return value
            raise EditError("[ui.sidebar.agents] rows is not an array")
        i = line_end + 1
    return None


def _extend_first_row(text: str, scan: _Scan, outer: int, end: int) -> str:
    """Insert the token after the last item of the first inner row."""
    level = scan.depth[outer] + 1  # depth inside the outer array
    j = outer + 1
    while j < end and not (
        text[j] == "[" and scan.depth[j] == level and not scan.comment[j] and not scan.string[j]
    ):
        j += 1
    k = j + 1
    while k < end and not (
        text[k] == "]" and scan.depth[k] == level + 1 and not scan.comment[k] and not scan.string[k]
    ):
        k += 1
    if j >= end or k >= end:
        raise EditError("could not find the first Agents row")
    m = k - 1
    while m > j and (text[m].isspace() or scan.comment[m]):
        m -= 1
    if m == j:
        piece = f'"{TOKEN}"'
    elif text[m] == ",":
        piece = f' "{TOKEN}",'
    else:
        piece = f', "{TOKEN}"'
    return f"{text[: m + 1]}{piece}{text[m + 1 :]}"


# --- herdr ------------------------------------------------------------------


def _run(cmd: list[str], *, config: Path | None = None) -> subprocess.CompletedProcess[str]:
    env = None if config is None else {**os.environ, "HERDR_CONFIG_PATH": str(config)}
    try:
        return subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=TIMEOUT,
            check=False,
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return subprocess.CompletedProcess(cmd, 127, "", str(exc))


def _detail(proc: subprocess.CompletedProcess[str]) -> str:
    out = (proc.stderr or proc.stdout or "").strip().splitlines()
    return out[-1] if out else f"exit {proc.returncode}"


def installed_plugins(herdr: str) -> tuple[dict[str, bool] | None, str]:
    """Map installed plugin IDs to enabled, or None and why herdr cannot say."""
    proc = _run([herdr, "plugin", "list", "--json"])
    if proc.returncode != 0:
        return None, _detail(proc)
    try:
        data = json.loads(proc.stdout)
        plugins = data["result"]["plugins"]
        return {p["plugin_id"]: bool(p.get("enabled", True)) for p in plugins}, ""
    except (ValueError, KeyError, TypeError) as exc:
        return None, f"unreadable plugin list ({exc})"


def default_config() -> Path:
    if override := os.environ.get("HERDR_CONFIG_PATH"):
        return Path(override)
    return Path.home() / ".config" / "herdr" / "config.toml"


def _read_config(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _replace_config(path: Path, original: bytes | None, new: bytes | None, mode: int) -> None:
    """Check for intervening edits immediately before publishing or undoing a change."""
    tmp = None
    try:
        if new is not None:
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
                tmp = Path(stream.name)
                stream.write(new)
            tmp.chmod(mode)
        if path.is_symlink() or _read_config(path) != original:
            raise OSError("config changed during setup, leaving the latest version alone")
        if tmp is None:
            path.unlink()
        else:
            os.replace(tmp, path)
            tmp = None
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def write_config(path: Path, original: bytes | None, new: str) -> Path | None:
    """Back up ``path`` (if it exists) and replace it atomically."""
    backup = None
    mode = 0o600
    if original is not None:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        backup = path.with_name(f"{path.name}.bak-{stamp}")
        n = 1
        mode = path.stat().st_mode & 0o777
        while True:
            try:
                fd = os.open(backup, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                break
            except FileExistsError:
                backup = path.with_name(f"{path.name}.bak-{stamp}-{n}")
                n += 1
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(original)
        except BaseException:
            backup.unlink(missing_ok=True)
            raise
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        _replace_config(path, original, new.encode("utf-8"), mode)
    except BaseException:
        if backup is not None:
            backup.unlink(missing_ok=True)
        raise
    return backup


def _say(msg: str) -> None:
    print(msg, flush=True)


def setup(args: argparse.Namespace, herdr: str) -> int:
    config: Path = args.config
    failed = False

    plugins, list_error = installed_plugins(herdr)
    try:
        config = config.resolve()
        original = _read_config(config)
        new_text = add_badge((original or b"").decode("utf-8"))
        config_error = None
    except (EditError, OSError, RuntimeError, UnicodeDecodeError) as exc:
        new_text, config_error = None, str(exc)

    plugin_done = plugins is not None and PLUGIN_ID in plugins
    prototype = plugins is not None and PROTOTYPE_ID in plugins
    disabled = plugins is not None and plugins.get(PLUGIN_ID) is False
    # Unknown plugin state is never taken for "not installed": that would
    # reinstall over a working plugin and ask again on every run.
    if plugins is None:
        _say(f"herdr: could not list plugins ({list_error}); leaving the plugin alone.")
    elif prototype and plugin_done:
        _say(f"herdr: a {PROTOTYPE_ID} prototype is also installed; remove it with `herdr plugin unlink {PROTOTYPE_ID}`.")
    elif prototype:
        # Two pinning plugins would sort the same list against each other.
        _say(
            f"herdr: not installing {PLUGIN_ID} while the {PROTOTYPE_ID} prototype is installed; "
            f"run `herdr plugin unlink {PROTOTYPE_ID}`, then run setup again."
        )
    plugin_needed = plugins is not None and not plugin_done and not prototype
    if disabled:
        _say(f"herdr: {PLUGIN_ID} is disabled. To enable pinning, run `herdr plugin enable {PLUGIN_ID}`.")
    if not plugin_needed and new_text is None:
        if config_error is not None:
            _say(f"herdr: left {config} unchanged: {config_error}. Add \"{TOKEN}\" to an Agents row by hand ({DOCS}).")
            return 1
        if plugin_done and not prototype and not disabled and not args.quiet_when_done:
            _say("herdr: recommended setup already in place (pin-horch plugin, $horch_waiting badge).")
        return 0

    if not args.yes:
        try:
            answer = input(QUESTION).strip().lower()
        except EOFError:
            answer = "n"
        if answer not in ("", "y", "yes"):
            _say(f"herdr: skipped. To set it up later: {_later(args)}")
            return 0

    # 1. Plugin.
    if plugin_done:
        state = "enabled" if plugins and plugins[PLUGIN_ID] else "installed but disabled"
        _say(f"herdr: {PLUGIN_ID} already {state}.")
    elif plugin_needed:
        if args.ref:
            source = f"{args.repo}/{PLUGIN_SUBDIR}"
            cmd = [herdr, "plugin", "install", source, "--ref", args.ref, "--yes"]
            what = f"installed {PLUGIN_ID} from {source} at {args.ref}"
        else:
            plugin_dir = Path(__file__).resolve().parent / "plugins" / "pin-horch"
            if not (plugin_dir / "herdr-plugin.toml").is_file():
                _say(f"herdr: plugin source not found at {plugin_dir}; pass --ref <release tag>.")
                return 1
            cmd = [herdr, "plugin", "link", "--enabled", str(plugin_dir)]
            what = f"linked {PLUGIN_ID} from {plugin_dir}"
        proc = _run(cmd)
        if proc.returncode == 0:
            _say(f"herdr: {what}.")
            sync = _run([herdr, "plugin", "action", "invoke", "sync", "--plugin", PLUGIN_ID])
            if sync.returncode != 0:
                _say(
                    "herdr: the first sync did not run "
                    f"({_detail(sync)}); it runs at the next server start or pane event."
                )
        else:
            failed = True
            _say(f"herdr: plugin install failed: {_detail(proc)}")

    # 2. Sidebar row.
    wrote_config = False
    if config_error is not None:
        failed = True
        _say(f"herdr: left {config} unchanged: {config_error}. Add \"{TOKEN}\" to an Agents row by hand ({DOCS}).")
    elif new_text is None:
        _say(f"herdr: {config} already shows {TOKEN}.")
    else:
        try:
            backup = write_config(config, original, new_text)
            wrote_config = True
        except OSError as exc:
            failed = True
            _say(f"herdr: could not write {config}: {exc}")
        else:
            where = f" (backup: {backup})" if backup else ""
            _say(f"herdr: added {TOKEN} to the Agents row in {config}{where}.")

    # 3. Validate and reload.
    check = _run([herdr, "config", "check"], config=config)
    if check.returncode != 0:
        _say(f"herdr: config check failed: {_detail(check)}")
        if wrote_config and new_text is not None:
            try:
                _replace_config(config, new_text.encode("utf-8"), original, config.stat().st_mode & 0o777)
            except OSError as exc:
                _say(f"herdr: could not undo the edit to {config}: {exc}")
            else:
                _say(f"herdr: restored {config}." if original is not None else f"herdr: removed new {config}.")
        return 1
    _say("herdr: config check ok.")
    reload = _run([herdr, "server", "reload-config"], config=config)
    if reload.returncode == 0:
        _say("herdr: server reloaded the config.")
    else:
        _say(f"herdr: reload-config did not run ({_detail(reload)}); the server reads the config at its next start.")
    return 1 if failed else 0


def _later(args: argparse.Namespace) -> str:
    """How to come back to the offer. A --ref run comes from a temporary
    download (npx), so its own path would be gone; point at the docs."""
    if args.ref:
        return DOCS
    return f"run `python3 -I {Path(__file__).resolve()}` on a terminal, or see {DOCS}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--ref", help="install the plugin from GitHub at this ref instead of linking it")
    parser.add_argument("--repo", default=DEFAULT_REPO, help="GitHub repository the plugin installs from")
    parser.add_argument("--config", type=Path, default=None, help="herdr config.toml (default HERDR_CONFIG_PATH or ~/.config/herdr/config.toml)")
    parser.add_argument("--herdr", default=None, help="herdr executable (default: herdr on PATH)")
    parser.add_argument("--yes", action="store_true", help="consent without asking (explicit, scripted use only)")
    parser.add_argument("--no-herdr-setup", action="store_true", help="skip the offer")
    parser.add_argument("--quiet-when-done", action="store_true", help="print nothing when already set up")
    args = parser.parse_args(argv)
    if args.config is None:
        args.config = default_config()

    if args.no_herdr_setup:
        _say(f"herdr: recommended setup skipped (--no-herdr-setup); see {DOCS}")
        return 0
    herdr = args.herdr or shutil.which("herdr")
    if not herdr:
        _say(f"herdr: not installed; the herd skills run on herdr, recommended setup: {DOCS}")
        return 0
    if not args.yes and not (sys.stdin.isatty() and sys.stdout.isatty()):
        _say(f"herdr: recommended setup not offered (not a terminal). To set it up: {_later(args)}")
        return 0
    if sys.version_info < (3, 11):
        _say(f"herdr: automatic setup needs Python 3.11 or later. For manual setup see {DOCS}")
        return 0
    return setup(args, herdr)


if __name__ == "__main__":
    sys.exit(main())
