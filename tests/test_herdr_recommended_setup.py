"""Tests for herdr/recommended-setup.py with synthetic configs and a fake herdr."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import stat
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "herdr" / "recommended-setup.py"


def _load() -> Any:
    spec = importlib.util.spec_from_file_location("herdr_recommended_setup", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses look the module up
    spec.loader.exec_module(module)
    return module


rs = _load()
TOKEN = "$horch_waiting"


def rows_of(text: str) -> Any:
    return tomllib.loads(text)["ui"]["sidebar"]["agents"]["rows"]


# --- config editing ----------------------------------------------------------


def test_single_line_row_extended_in_place() -> None:
    text = (
        "# my config\n"
        "[ui.sidebar.agents]\n"
        'rows = [["state_icon", "workspace", { token = "tab", fg = "#A6D8FF", dim = false }]]\n'
        "\n[ui.sidebar.spaces]\n"
        'rows = [["state_icon", "workspace"]]\n'
    )
    new = rs.add_badge(text)
    assert new is not None
    assert rows_of(new) == [["state_icon", "workspace", {"token": "tab", "fg": "#A6D8FF", "dim": False}, TOKEN]]
    assert tomllib.loads(new)["ui"]["sidebar"]["spaces"] == {"rows": [["state_icon", "workspace"]]}
    # Only the token was inserted; every other byte is kept.
    assert new.replace(f', "{TOKEN}"', "") == text


def test_only_first_row_changes_and_later_rows_kept() -> None:
    text = '[ui.sidebar.agents]\nrows = [["state_icon", "tab"], ["agent"]]\n'
    new = rs.add_badge(text)
    assert rows_of(new) == [["state_icon", "tab", TOKEN], ["agent"]]


def test_multiline_rows_with_comments_and_trailing_comma() -> None:
    text = (
        "[ui.sidebar.agents]\n"
        "rows = [\n"
        "  [\n"
        '    "state_icon",\n'
        '    "workspace", # where\n'
        "  ],\n"
        '  ["agent"],  # second ] row\n'
        "]\n"
    )
    new = rs.add_badge(text)
    assert rows_of(new) == [["state_icon", "workspace", TOKEN], ["agent"]]
    assert "# where" in new and "# second ] row" in new


def test_brackets_inside_strings_and_comments_do_not_confuse() -> None:
    text = (
        'title = "[ui.sidebar.agents]"\n'
        "# [ui.sidebar.agents]\n"
        "[ui.sidebar.agents]  # the real one\n"
        "rows = [[{ token = \"tab\", fg = \"#]]]\" }]]\n"
    )
    new = rs.add_badge(text)
    assert rows_of(new) == [[{"token": "tab", "fg": "#]]]"}, TOKEN]]
    assert tomllib.loads(new)["title"] == "[ui.sidebar.agents]"


def test_idempotent_when_token_present_as_string_or_inline_table() -> None:
    plain = f'[ui.sidebar.agents]\nrows = [["tab"], ["agent", "{TOKEN}"]]\n'
    styled = f'[ui.sidebar.agents]\nrows = [["tab", {{ token = "{TOKEN}", fg = "#E5C07B" }}]]\n'
    assert rs.add_badge(plain) is None
    assert rs.add_badge(styled) is None
    once = rs.add_badge('[ui.sidebar.agents]\nrows = [["tab"]]\n')
    assert rs.add_badge(once) is None


def test_missing_table_appends_recommended_rows() -> None:
    text = '[ui.sidebar.spaces]\nrows = [["workspace"]]\n'
    new = rs.add_badge(text)
    assert new.startswith(text)
    assert rows_of(new) == [["state_icon", "workspace", "tab", TOKEN], ["agent"]]
    assert rows_of(rs.add_badge("")) == rows_of(new)


def test_table_without_rows_gets_rows_line() -> None:
    text = '[ui.sidebar.agents]\nfoo = 1\n[other]\nx = 2\n'
    new = rs.add_badge(text)
    agents = tomllib.loads(new)["ui"]["sidebar"]["agents"]
    assert agents["foo"] == 1 and TOKEN in agents["rows"][0]
    assert tomllib.loads(new)["other"] == {"x": 2}


def test_scanner_ignores_string_comment_brackets_and_stops_at_array_of_tables() -> None:
    bracket_text = (
        "[ui.sidebar.agents]\n"
        'note = """\nrows = [["fake"]]\n"""\n'
        "rows = [\n"
        "  # [ comment before first row\n"
        '  ["state_icon", "[tab]", # ]\n'
        '   "workspace"],\n'
        "]\n"
    )
    new = rs.add_badge(bracket_text)
    assert new is not None
    assert rows_of(new) == [["state_icon", "[tab]", "workspace", TOKEN]]

    aot_text = '[ui.sidebar.agents]\nfoo = 1\n\n[[workspaces]]\nrows = [["other"]]\n'
    new_aot = rs.add_badge(aot_text)
    assert new_aot is not None
    parsed = tomllib.loads(new_aot)
    assert TOKEN in parsed["ui"]["sidebar"]["agents"]["rows"][0]
    assert parsed["workspaces"] == [{"rows": [["other"]]}]


@pytest.mark.parametrize(
    "text",
    [
        '[ui]\nsidebar.agents.rows = [["tab"]]\n',
        '[ui.sidebar]\nagents = { rows = [["tab"]] }\n',
        "[ui.sidebar.agents]\nrows = []\n",
        '[ui.sidebar.agents]\nrows = "tab"\n',
        "not = [valid\n",
    ],
)
def test_unsafe_shapes_refused(text: str) -> None:
    with pytest.raises(rs.EditError):
        rs.add_badge(text)


# --- the offer, against a fake herdr ----------------------------------------

FAKE_HERDR = """#!{python}
import json, os, sys
args = sys.argv[1:]
with open(os.environ["FAKE_HERDR_LOG"], "a") as fh:
    fh.write(json.dumps(args) + "\\n")
state = json.load(open(os.environ["FAKE_HERDR_STATE"]))
key = " ".join(args[:2])
if key == "plugin list":
    print(json.dumps({{"result": {{"plugins": [{{"plugin_id": p, "enabled": not state.get("disabled")}} for p in state["plugins"]]}}}}))
if key == "config check":
    with open(os.environ["FAKE_HERDR_STATE"] + ".checked", "w") as fh:
        fh.write(os.environ["HERDR_CONFIG_PATH"])
sys.exit(state.get("rc", {{}}).get(key, 0))
"""


@pytest.fixture
def fake(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    (tmp_path / "bin").mkdir()
    exe = tmp_path / "bin" / "herdr"
    exe.write_text(FAKE_HERDR.format(python=sys.executable))
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    log = tmp_path / "log.jsonl"
    state = tmp_path / "state.json"
    monkeypatch.setenv("FAKE_HERDR_LOG", str(log))
    monkeypatch.setenv("FAKE_HERDR_STATE", str(state))
    config = tmp_path / "herdr" / "config.toml"

    def set_state(plugins: list[str] | None = None, rc: dict[str, int] | None = None, disabled: bool = False) -> None:
        state.write_text(json.dumps({"plugins": plugins or [], "rc": rc or {}, "disabled": disabled}))

    def calls() -> list[list[str]]:
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    set_state()
    return {"exe": str(exe), "config": config, "set_state": set_state, "calls": calls}


def run(
    fake: dict[str, Any], monkeypatch: pytest.MonkeyPatch, *extra: str,
    answer: str | None = None, tty: bool = True, output_tty: bool = True,
) -> int:
    stdin = io.StringIO(answer + "\n" if answer is not None else "")
    stdin.isatty = lambda: tty  # type: ignore[method-assign]
    monkeypatch.setattr(sys, "stdin", stdin)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: output_tty)
    return int(rs.main(["--herdr", fake["exe"], "--config", str(fake["config"]), *extra]))


def mutating(calls: list[list[str]]) -> list[list[str]]:
    return [c for c in calls if c[:2] != ["plugin", "list"]]


def test_yes_installs_at_ref_edits_with_backup_checks_and_reloads(
    fake: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config: Path = fake["config"]
    config.parent.mkdir(parents=True)
    original = '[ui.sidebar.agents]\nrows = [["state_icon", "tab"]]\n'
    config.write_text(original)
    assert run(fake, monkeypatch, "--ref", "v9.9.9", answer="") == 0
    assert TOKEN in rows_of(config.read_text())[0]
    backups = list(config.parent.glob("config.toml.bak-*"))
    assert len(backups) == 1 and backups[0].read_text() == original
    assert mutating(fake["calls"]()) == [
        ["plugin", "install", "loomantix/activeloom/herdr/plugins/pin-horch", "--ref", "v9.9.9", "--yes"],
        ["plugin", "action", "invoke", "sync", "--plugin", "activeloom.pin-horch"],
        ["config", "check"],
        ["server", "reload-config"],
    ]
    out = capsys.readouterr().out
    assert "Strongly recommended" in out and "config check ok" in out and "reloaded" in out


def test_without_ref_links_the_plugin_next_to_the_script(fake: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    assert run(fake, monkeypatch, answer="y") == 0
    first = mutating(fake["calls"]())[0]
    assert first[:3] == ["plugin", "link", "--enabled"]
    assert Path(first[3]) == ROOT / "herdr" / "plugins" / "pin-horch"
    assert rows_of(fake["config"].read_text())[0][-1] == TOKEN  # created, no backup needed
    assert not list(fake["config"].parent.glob("*.bak-*"))


@pytest.mark.parametrize("answer", ["n", "no", "nope"])
def test_decline_writes_nothing(fake: dict[str, Any], monkeypatch: pytest.MonkeyPatch, answer: str) -> None:
    assert run(fake, monkeypatch, answer=answer) == 0
    assert mutating(fake["calls"]()) == []
    assert not fake["config"].exists()


def test_non_interactive_skips_without_asking(
    fake: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(fake, monkeypatch, answer="y", tty=False) == 0
    assert fake["calls"]() == []
    out = capsys.readouterr().out
    assert "not a terminal" in out and len(out.strip().splitlines()) == 1


def test_redirected_prompt_needs_explicit_consent(
    fake: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(fake, monkeypatch, answer="", output_tty=False) == 0
    assert fake["calls"]() == [] and not fake["config"].exists()
    assert "not a terminal" in capsys.readouterr().out
    assert run(fake, monkeypatch, "--yes", tty=False, output_tty=False) == 0
    assert TOKEN in rows_of(fake["config"].read_text())[0]


def test_flag_declines_with_one_line_hint(
    fake: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(fake, monkeypatch, "--no-herdr-setup", answer="y") == 0
    assert fake["calls"]() == [] and not fake["config"].exists()
    assert len(capsys.readouterr().out.strip().splitlines()) == 1


def test_herdr_missing_prints_one_line_hint(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    assert rs.main(["--config", str(tmp_path / "c.toml")]) == 0
    out = capsys.readouterr().out.strip().splitlines()
    assert len(out) == 1 and "not installed" in out[0]
    assert not (tmp_path / "c.toml").exists()


def test_already_set_up_does_not_ask(fake: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    fake["set_state"](plugins=["activeloom.pin-horch"])
    config: Path = fake["config"]
    config.parent.mkdir(parents=True)
    config.write_text(f'[ui.sidebar.agents]\nrows = [["tab", "{TOKEN}"]]\n')
    assert run(fake, monkeypatch, answer="n") == 0
    assert mutating(fake["calls"]()) == []
    out = capsys.readouterr().out
    assert "already in place" in out and "Strongly" not in out


def test_plugin_present_only_edits_config(fake: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    fake["set_state"](plugins=["activeloom.pin-horch", "local.pin-horch"])
    assert run(fake, monkeypatch, answer="") == 0
    assert mutating(fake["calls"]()) == [["config", "check"], ["server", "reload-config"]]


def test_unlistable_plugins_are_not_reinstalled_or_asked_about(
    fake: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake["set_state"](plugins=[rs.PLUGIN_ID], rc={"plugin list": 1})
    config: Path = fake["config"]
    config.parent.mkdir(parents=True)
    config.write_text(f'[ui.sidebar.agents]\nrows = [["tab", "{TOKEN}"]]\n')
    assert run(fake, monkeypatch, "--quiet-when-done", answer="") == 0
    out = capsys.readouterr().out
    assert "could not list plugins" in out and "Strongly" not in out
    assert mutating(fake["calls"]()) == []


def test_unlistable_plugins_still_offer_the_badge(fake: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    fake["set_state"](rc={"plugin list": 1})
    assert run(fake, monkeypatch, "--ref", "v9.9.9", answer="") == 0
    assert TOKEN in rows_of(fake["config"].read_text())[0]
    assert mutating(fake["calls"]()) == [["config", "check"], ["server", "reload-config"]]


def test_prototype_blocks_the_install_but_not_the_badge(
    fake: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake["set_state"](plugins=[rs.PROTOTYPE_ID])
    assert run(fake, monkeypatch, "--ref", "v9.9.9", answer="") == 0
    assert TOKEN in rows_of(fake["config"].read_text())[0]
    assert mutating(fake["calls"]()) == [["config", "check"], ["server", "reload-config"]]
    out = capsys.readouterr().out
    assert f"herdr plugin unlink {rs.PROTOTYPE_ID}" in out and "Strongly" in out


def test_prototype_alone_is_reported_without_asking(
    fake: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake["set_state"](plugins=[rs.PROTOTYPE_ID])
    config: Path = fake["config"]
    config.parent.mkdir(parents=True)
    config.write_text(f'[ui.sidebar.agents]\nrows = [["{TOKEN}"]]\n')
    assert run(fake, monkeypatch, "--quiet-when-done", answer="") == 0
    out = capsys.readouterr().out
    assert "herdr plugin unlink" in out and "Strongly" not in out and "already in place" not in out
    assert mutating(fake["calls"]()) == []


@pytest.mark.parametrize("flags", [(), ("--quiet-when-done",)])
def test_both_plugins_with_badge_warn_without_prompting(
    fake: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], flags: tuple[str, ...]
) -> None:
    fake["set_state"](plugins=[rs.PLUGIN_ID, rs.PROTOTYPE_ID])
    config: Path = fake["config"]
    config.parent.mkdir()
    config.write_text(f'[ui.sidebar.agents]\nrows = [["{TOKEN}"]]\n')
    assert run(fake, monkeypatch, *flags) == 0
    out = capsys.readouterr().out
    assert f"herdr plugin unlink {rs.PROTOTYPE_ID}" in out
    assert "already in place" not in out and "Strongly" not in out
    assert not mutating(fake["calls"]())


def test_disabled_plugin_is_reported_even_when_quiet(
    fake: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake["set_state"](plugins=[rs.PLUGIN_ID], disabled=True)
    config = fake["config"]
    config.parent.mkdir()
    config.write_text(f'[ui.sidebar.agents]\nrows = [["{TOKEN}"]]\n')
    assert run(fake, monkeypatch, "--quiet-when-done") == 0
    out = capsys.readouterr().out
    assert "herdr plugin enable" in out and "already in place" not in out
    assert not mutating(fake["calls"]())


def test_old_python_skips_with_hint(
    fake: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "version_info", (3, 10))
    assert run(fake, monkeypatch, answer="y") == 0
    assert "Python 3.11" in capsys.readouterr().out
    assert not fake["calls"]()


def test_config_override_and_explicit_path_are_checked(
    fake: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    override = tmp_path / "custom.toml"
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HERDR_CONFIG_PATH", str(override))
    checked = tmp_path / "state.json.checked"
    assert rs.main(["--herdr", fake["exe"], "--yes"]) == 0
    assert TOKEN in override.read_text() and checked.read_text() == str(override)
    assert not (tmp_path / ".config").exists()
    assert run(fake, monkeypatch, answer="y") == 0
    assert checked.read_text() == str(fake["config"])


@pytest.mark.parametrize("status", [0, 1])
def test_symlink_survives_edit_and_rollback(
    fake: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, status: int
) -> None:
    fake["set_state"](plugins=[rs.PLUGIN_ID], rc={"config check": status})
    config = fake["config"]
    config.parent.mkdir()
    target = tmp_path / "managed.toml"
    original = b"# managed\r\n"
    target.write_bytes(original)
    config.symlink_to(target)
    assert run(fake, monkeypatch, answer="y") == status
    assert config.is_symlink()
    assert next(tmp_path.glob("managed.toml.bak-*")).read_bytes() == original
    if status:
        assert target.read_bytes() == original
    else:
        assert TOKEN in target.read_text()


def test_failed_check_removes_new_file(fake: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    fake["set_state"](plugins=[rs.PLUGIN_ID], rc={"config check": 1})
    assert run(fake, monkeypatch, answer="y") == 1
    assert not fake["config"].exists()
    assert ["server", "reload-config"] not in fake["calls"]()


@pytest.mark.parametrize("during", ["prompt", "check"])
def test_intervening_edits_survive_setup(
    fake: dict[str, Any], monkeypatch: pytest.MonkeyPatch, during: str
) -> None:
    config = fake["config"]
    config.parent.mkdir()
    config.write_text("# original")
    fake["set_state"](plugins=[rs.PLUGIN_ID], rc={"config check": 1 if during == "check" else 0})
    run_command = rs._run

    def answer(question: str) -> str:
        if during == "prompt":
            config.write_text("# edited")
        return "y"

    def command(cmd: list[str], **kwargs: Any) -> Any:
        if during == "check" and cmd[1:] == ["config", "check"]:
            config.write_text("# edited")
        return run_command(cmd, **kwargs)

    monkeypatch.setattr("builtins.input", answer)
    monkeypatch.setattr(rs, "_run", command)
    assert run(fake, monkeypatch) == 1
    assert config.read_text() == "# edited"
    if during == "prompt":
        assert not list(config.parent.glob("*.bak-*"))


def test_failed_config_check_restores_backup(fake: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    fake["set_state"](plugins=["activeloom.pin-horch"], rc={"config check": 1})
    config: Path = fake["config"]
    config.parent.mkdir(parents=True)
    original = '[ui.sidebar.agents]\nrows = [["tab"]]\n'
    config.write_text(original)
    assert run(fake, monkeypatch, answer="") == 1
    assert config.read_text() == original
    assert ["server", "reload-config"] not in fake["calls"]()
    assert "restored" in capsys.readouterr().out


def test_unsafe_config_left_alone_and_reported(fake: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    config: Path = fake["config"]
    config.parent.mkdir(parents=True)
    original = '[ui]\nsidebar.agents.rows = [["tab"]]\n'
    config.write_text(original)
    assert run(fake, monkeypatch, "--ref", "v1", answer="") == 1
    assert config.read_text() == original
    assert not list(config.parent.glob("*.bak-*"))
    assert "by hand" in capsys.readouterr().out


def test_unsafe_config_with_plugin_done_reports_without_prompting(
    fake: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake["set_state"](plugins=[rs.PLUGIN_ID])
    config: Path = fake["config"]
    config.parent.mkdir(parents=True)
    original = '[ui]\nsidebar.agents.rows = [["tab"]]\n'
    config.write_text(original)

    def fail_prompt(_question: str) -> str:
        raise AssertionError("must not prompt when nothing can be applied")

    monkeypatch.setattr("builtins.input", fail_prompt)
    assert run(fake, monkeypatch) == 1
    assert config.read_text() == original
    assert "by hand" in capsys.readouterr().out


def test_run_detaches_stdin(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured.update(kwargs)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    rs._run(["herdr", "config", "check"])
    assert captured["stdin"] is subprocess.DEVNULL


def test_install_failure_still_edits_config_and_reports(fake: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    fake["set_state"](rc={"plugin install": 3})
    assert run(fake, monkeypatch, "--ref", "v1", answer="") == 1
    assert TOKEN in rows_of(fake["config"].read_text())[0]


def test_reload_failure_is_reported_not_fatal(fake: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    fake["set_state"](plugins=["activeloom.pin-horch"], rc={"server reload-config": 1})
    assert run(fake, monkeypatch, answer="") == 0
    assert "next start" in capsys.readouterr().out


def test_file_mode_preserved(fake: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    config: Path = fake["config"]
    config.parent.mkdir(parents=True)
    config.write_text('[ui.sidebar.agents]\nrows = [["tab"]]\n')
    # Not 0o600: a temporary file is created with that mode on its own.
    os.chmod(config, 0o640)
    fake["set_state"](plugins=["activeloom.pin-horch"])
    assert run(fake, monkeypatch, answer="") == 0
    assert stat.S_IMODE(config.stat().st_mode) == 0o640


def test_ref_runs_never_point_at_their_own_temporary_path(
    fake: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(fake, monkeypatch, "--ref", "v1", answer="n") == 0
    assert run(fake, monkeypatch, "--ref", "v1", tty=False) == 0
    out = capsys.readouterr().out
    assert str(SCRIPT) not in out and out.count(rs.DOCS) == 2
