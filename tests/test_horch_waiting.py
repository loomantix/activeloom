"""Contract for horch's waiting-on-you ledger and inbox (`horch/scripts/waiting.py`)."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import textwrap
import threading
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "prompts/skills/horch/scripts/waiting.py"
ROOTS = [ROOT / root / "skills/horch/scripts/waiting.py" for root in (".claude", ".codex", ".agents")]
REPO = "example-org/example-repo"
HEAD = "a" * 40
WS_ID = "w9"
OWNER = ["--owner-pane", "w9:p1", "--owner-agent", "demo-horch"]


def load(path: Path = SOURCE) -> ModuleType:
    spec = importlib.util.spec_from_file_location("horch_waiting", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


wt = load()


class Env:
    """A private cache root plus fake `herdr` and `gh` shell scripts on PATH.

    The helper runs in-process (`wt.main`) unless a script path is given, which keeps
    the fast lane cheap; the distribution and concurrency tests still spawn it.
    """

    def __init__(self, tmp: Path, monkeypatch: pytest.MonkeyPatch):
        self.tmp = tmp
        self.cache = tmp / "cache"
        self.bin = tmp / "bin"
        self.bin.mkdir()
        self.agents = tmp / "agents.json"
        self.herdr_log = tmp / "herdr.log"
        self.gh_reply = tmp / "gh.json"
        self.tabs = tmp / "tabs.json"
        self.runs = tmp / "runs.json"
        self.tabs.write_text("[]\n")
        self.runs.write_text("[]\n")
        self.set_agents([{"pane_id": "w9:p1", "name": "demo-horch", "workspace_id": WS_ID}])
        self.gh_reply.write_text("null")
        self._script("herdr", f"""
            for a in "$@"; do printf '%s\\037' "$a"; done >> '{self.herdr_log}'
            printf '\\n' >> '{self.herdr_log}'
            if [ "$1 $2" = "agent list" ]; then
              grep -q '^null$' '{self.agents}' && exit 1
              printf '{{"result": {{"agents": '; cat '{self.agents}'; printf '}}}}'
            fi
            if [ "$1 $2" = "tab list" ]; then
              printf '{{"result": {{"tabs": '; cat '{self.tabs}'; printf '}}}}'
            fi
            """)
        self._script("gh", f"""
            for a in "$@"; do printf '%s\037' "$a"; done >> '{tmp / "gh.log"}'
            printf '\n' >> '{tmp / "gh.log"}'
            if [ "$1" = "run" ]; then grep -q '^null$' '{self.runs}' && exit 1; cat '{self.runs}'; exit 0; fi
            grep -q '^null$' '{self.gh_reply}' && exit 1
            printf '{{"data": {{"repository": '; cat '{self.gh_reply}'; printf '}}}}'
            """)
        self.env = {**os.environ, "PATH": f"{self.bin}:{os.environ.get('PATH', '')}", "XDG_CACHE_HOME": str(self.cache)}
        monkeypatch.setenv("PATH", self.env["PATH"])
        monkeypatch.setenv("XDG_CACHE_HOME", str(self.cache))

    def _script(self, name: str, body: str) -> None:
        path = self.bin / name
        path.write_text("#!/bin/sh\n" + textwrap.dedent(body))
        path.chmod(0o755)

    def set_agents(self, agents: list[dict[str, Any]] | None) -> None:
        self.agents.write_text(json.dumps(agents) + "\n")

    def state(self, workspace: str = "demo", repo: str = REPO) -> Path:
        return self.cache / "activeloom-herd" / repo.replace("/", "__") / "horch" / workspace

    def run(self, *args: str, script: Path | None = None) -> subprocess.CompletedProcess[str]:
        if script is not None:
            return subprocess.run([sys.executable, "-I", str(script), *args], capture_output=True, text=True,
                                  timeout=60, check=False, env=self.env)
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            try:
                code = wt.main(list(args))
            except SystemExit as error:
                code = error.code if isinstance(error.code, int) else 2
        return subprocess.CompletedProcess(list(args), code, stdout.getvalue(), stderr.getvalue())

    def writer(self, command: str, *extra: str, workspace: str = "demo", owner: list[str] = OWNER,
               script: Path | None = None) -> subprocess.CompletedProcess[str]:
        return self.run(command, "--state-dir", str(self.state(workspace)), "--repo", REPO, "--workspace", workspace,
                        "--workspace-id", WS_ID, *owner, *extra, script=script)

    def raise_item(self, *extra: str, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return self.writer("raise", *extra, **kwargs)

    def listed(self, *extra: str) -> dict[str, Any]:
        done = self.run("list", "--json", *extra)
        assert done.returncode == 0, done.stdout + done.stderr
        result: dict[str, Any] = json.loads(done.stdout)
        return result

    def herdr_calls(self) -> list[list[str]]:
        if not self.herdr_log.exists():
            return []
        return [line.split("\x1f")[:-1] for line in self.herdr_log.read_text().splitlines()]


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Env:
    return Env(tmp_path, monkeypatch)


MERGE = ["--kind", "merge", "--reason", "merge-ready", "--target-type", "pr", "--target", "7", "--head", HEAD]


def out(done: subprocess.CompletedProcess[str]) -> dict[str, Any]:
    result: dict[str, Any] = json.loads(done.stdout)
    return result


# --- distribution -----------------------------------------------------------------


@pytest.mark.parametrize("script", ROOTS, ids=lambda p: p.parts[-5])
def test_every_harness_root_ships_the_source_and_round_trips(script: Path, env: Env) -> None:
    assert script.read_bytes() == SOURCE.read_bytes()
    assert os.access(script, os.X_OK)
    signoff = load(script).SIGNOFF
    assert signoff == script.parents[2] / "hgrill/scripts/signoff.py" and signoff.is_file()
    raised = env.raise_item(*MERGE, script=script)
    assert raised.returncode == 0, raised.stdout
    assert env.listed()["items"][0]["reason"] == "merge-ready"


def test_sync_targets_ship_the_rendered_helper_to_every_harness() -> None:
    manifest = yaml.safe_load((ROOT / "scripts/sync-targets.yml").read_text())
    rendered = set((ROOT / "prompts/rendered-files.txt").read_text().split())
    for harness in manifest["harnesses"].values():
        path = f"{harness['root']}/skills/horch/scripts/waiting.py"
        rows = [row for row in harness["targets"] if row.get("source") == path]
        assert rows == [{"source": path, "destination": path, "substitutions": [], "mode": "0755"}], path
        assert path in rendered


def test_horch_skill_lists_exactly_the_helper_reasons() -> None:
    skill = (ROOT / "prompts/skills/horch/SKILL.md").read_text()
    section = skill[skill.index("## Waiting ledger"):skill.index("## Problems")]
    reasons_line = next(line for line in section.splitlines() if line.startswith("- **Raise**"))
    listed = set(re.findall(r"`([a-z]+(?:-[a-z]+)*)`", reasons_line.split("The reasons, by kind:")[1]))
    assert listed - wt.KINDS == set(wt.REASONS)
    for reason, (kind, _, _) in wt.REASONS.items():
        assert f"`{kind}` — " in reasons_line, kind
        segment = reasons_line.split(f"`{kind}` — ")[1].split(";")[0]
        if reason in segment:
            continue
        pytest.fail(f"{reason} is not listed under {kind}")


def test_horch_skill_states_each_reasons_target_types() -> None:
    skill = (ROOT / "prompts/skills/horch/SKILL.md").read_text()
    section = skill[skill.index("## Waiting ledger"):skill.index("## Problems")]
    line = next(line for line in section.splitlines() if line.startswith("- **Target types.**"))
    stated: dict[str, set[str]] = {}
    for clause in line.split("these: ", 1)[1].rstrip(".").split("; "):
        types_part, reasons_part = clause.split(" for ", 1)
        types = (set(wt.TARGET_TYPES) if types_part == "any of the three"
                 else set(re.findall(r"`([a-z]+)`", types_part)))
        for reason in re.findall(r"`([a-z]+(?:-[a-z]+)*)`", reasons_part):
            assert reason not in stated, reason
            stated[reason] = types
    assert stated == {reason: set(targets) for reason, (_, targets, _) in wt.REASONS.items()}


# --- writes -----------------------------------------------------------------------


def test_raise_is_idempotent_and_keeps_since(env: Env) -> None:
    first = out(env.raise_item(*MERGE))
    assert first["status"] == "raised" and first["count"] == 1
    ledger = json.loads((env.state() / "waiting.json").read_text())
    ledger["items"][0]["since"] = ledger["items"][0]["seen"] = "2026-01-01T00:00:00Z"
    (env.state() / "waiting.json").write_text(json.dumps(ledger))
    again = out(env.raise_item(*MERGE))
    assert again == {**first, "status": "updated"}
    item = json.loads((env.state() / "waiting.json").read_text())["items"][0]
    assert item["since"] == "2026-01-01T00:00:00Z" and item["seen"] > item["since"]


def test_new_head_or_run_or_occurrence_is_a_new_item(env: Env) -> None:
    env.raise_item(*MERGE)
    env.raise_item(*MERGE[:-1], "b" * 40)
    env.raise_item(*MERGE, "--run-id", "run-2")
    env.raise_item(*MERGE, "--occurrence", "second")
    assert out(env.raise_item(*MERGE))["count"] == 4


def test_ledger_and_files_are_private(env: Env) -> None:
    env.raise_item(*MERGE)
    assert (env.state() / "waiting.json").stat().st_mode & 0o077 == 0
    assert env.state().stat().st_mode & 0o077 == 0


def test_oversize_write_preserves_readable_ledger(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    first = out(env.raise_item(*MERGE))
    path = env.state() / "waiting.json"
    before = path.read_bytes()
    monkeypatch.setattr(wt, "MAX_LEDGER_BYTES", len(before))
    assert env.raise_item(*MERGE).returncode == 0
    assert env.raise_item(*MERGE, "--occurrence", "another").returncode == 2
    assert [item["id"] for item in env.listed()["items"]] == [first["id"]]
    assert not list(env.state().glob(".waiting-*.json"))
    assert out(env.writer("resolve", "--id", first["id"]))["status"] == "resolved"


def test_resolve_removes_exactly_one_id(env: Env) -> None:
    keep = out(env.raise_item(*MERGE, "--run-id", "run-1"))["id"]
    drop = out(env.raise_item(*MERGE))["id"]
    assert out(env.writer("resolve", "--id", drop))["status"] == "resolved"
    assert out(env.writer("resolve", "--id", drop))["status"] == "absent"
    assert [row["id"] for row in env.listed()["items"]] == [keep]
    by_coords = env.writer("resolve", "--reason", "merge-ready", "--target-type", "pr", "--target", "7",
                           "--head", HEAD, "--run-id", "run-1")
    assert out(by_coords) == {"badge": "cleared", "count": 0, "id": keep, "status": "resolved"}


def test_raise_clamps_seen_when_clock_steps_backward(env: Env) -> None:
    env.raise_item(*MERGE)
    path = env.state() / "waiting.json"
    ledger = json.loads(path.read_text())
    ledger["items"][0]["since"] = ledger["items"][0]["seen"] = "2099-01-01T00:00:00Z"
    path.write_text(json.dumps(ledger))
    again = env.raise_item(*MERGE)
    assert again.returncode == 0 and out(again)["status"] == "updated"
    item = json.loads(path.read_text())["items"][0]
    assert item["since"] == "2099-01-01T00:00:00Z" and item["seen"] == "2099-01-01T00:00:00Z"


def test_resolve_refuses_id_with_coordinates(env: Env) -> None:
    done = env.writer("resolve", "--id", "0" * 32, "--reason", "merge-ready")
    assert done.returncode == 2


@pytest.mark.parametrize("extra", [
    ["--reason", "merge-ready", "--target-type", "pr"],
    ["--reason", "merge-ready", "--target-type", "issue", "--target", "7"],
    ["--reason", "scope-needed", "--target-type", "workspace", "--target", "3"],
    ["--reason", "merge-ready", "--target-type", "pr", "--target", "7", "--head", "abc"],
    ["--reason", "merge-ready", "--target-type", "pr", "--target", "7", "--run-id", "https://x/y"],
    ["--reason", "merge-ready", "--target-type", "pr", "--target", "7", "--occurrence", "two words"],
])
def test_resolve_rejects_malformed_coordinates(env: Env, extra: list[str]) -> None:
    env.raise_item(*MERGE)
    done = env.writer("resolve", *extra)
    assert done.returncode == 2, done.stdout
    assert len(env.listed()["items"]) == 1


@pytest.mark.parametrize("extra", [
    ["--kind", "block", "--reason", "merge-ready", "--target-type", "pr", "--target", "7"],
    ["--kind", "merge", "--reason", "merge-ready", "--target-type", "issue", "--target", "7"],
    ["--kind", "merge", "--reason", "merge-ready", "--target-type", "pr"],
    ["--kind", "question", "--reason", "scope-needed", "--target-type", "workspace", "--target", "3"],
    ["--kind", "merge", "--reason", "merge-ready", "--target-type", "pr", "--target", "7", "--head", "abc"],
    ["--kind", "merge", "--reason", "merge-ready", "--target-type", "pr", "--target", "7", "--occurrence", "two words"],
    ["--kind", "merge", "--reason", "merge-ready", "--target-type", "pr", "--target", "7", "--run-id", "https://x/y"],
    ["--kind", "merge", "--reason", "merge-ready", "--target-type", "pr", "--target", "7", "--pane", "w9:p2"],
    ["--kind", "merge", "--reason", "merge-ready", "--target-type", "pr", "--target", "7", "--hold-label", "hold"],
    ["--kind", "signoff", "--reason", "grill-signoff", "--target-type", "issue", "--target", "7",
     "--hold-label", "x; rm -rf ~"],
    ["--kind", "signoff", "--reason", "grill-signoff", "--target-type", "issue", "--target", "7",
     "--hold-label", "https://evil.example/x"],
])
def test_raise_rejects_invalid_pairs_prose_commands_and_urls(env: Env, extra: list[str]) -> None:
    done = env.raise_item(*extra)
    assert done.returncode == 2, done.stdout
    assert not (env.state() / "waiting.json").exists()


@pytest.mark.parametrize("extra", [
    ["--kind", "merge", "--reason", "approve-and-merge", "--target-type", "pr", "--target", "7"],
    ["--kind", "merge", "--reason", "merge-ready", "--target-type", "pr", "--target", "7", "--summary", "free text"],
    ["--kind", "merge", "--reason", "merge-ready", "--target-type", "pr", "--target", "7",
     "--action", "approve-restart --repo x"],
])
def test_cli_has_no_free_text_or_command_fields(env: Env, extra: list[str]) -> None:
    assert env.raise_item(*extra).returncode == 2


def test_validator_rejects_an_unknown_key_and_a_stored_command(env: Env) -> None:
    env.raise_item(*MERGE)
    path = env.state() / "waiting.json"
    ledger = json.loads(path.read_text())
    with_summary = json.loads(json.dumps(ledger))
    with_summary["items"][0]["summary"] = "please merge"
    with pytest.raises(wt.WaitingError):
        wt.validate_ledger(with_summary)
    with_action = json.loads(json.dumps(ledger))
    with_action["items"][0]["action"] = "approve-restart --repo x --pr 7"
    with pytest.raises(wt.WaitingError):
        wt.validate_ledger(with_action)
    forged = json.loads(json.dumps(ledger))
    forged["items"][0]["target"] = 8
    with pytest.raises(wt.WaitingError, match="id does not match"):
        wt.validate_ledger(forged)


def test_writer_refuses_a_corrupt_ledger_without_overwriting(env: Env) -> None:
    env.raise_item(*MERGE)
    path = env.state() / "waiting.json"
    path.write_text("{not json")
    done = env.raise_item(*MERGE)
    assert done.returncode == 2 and out(done)["reason"] == "ledger is corrupt"
    assert path.read_text() == "{not json"


def test_concurrent_raises_all_land(env: Env) -> None:
    env.raise_item(*MERGE)
    results: list[int] = []

    def worker(k: int) -> None:
        results.append(env.raise_item(*MERGE, "--run-id", f"run-{k}", script=SOURCE).returncode)

    threads = [threading.Thread(target=worker, args=(k,)) for k in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert results == [0] * 8
    assert len(env.listed()["items"]) == 9


def test_lock_timeout_fails_without_writing(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    import fcntl

    env.raise_item(*MERGE)
    monkeypatch.setattr(wt, "LOCK_TIMEOUT_SECONDS", 0.2)
    fd = os.open(env.state() / "waiting.lock", os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        with pytest.raises(wt.WaitingError, match="lock timeout"):
            with wt.Ledger(env.state()).lock():
                pass
    finally:
        os.close(fd)


def test_symlinked_ledger_is_refused(env: Env, tmp_path: Path) -> None:
    env.state().mkdir(parents=True, mode=0o700)
    (tmp_path / "elsewhere.json").write_text("{}")
    (env.state() / "waiting.json").symlink_to(tmp_path / "elsewhere.json")
    assert env.raise_item(*MERGE).returncode == 2
    assert (tmp_path / "elsewhere.json").read_text() == "{}"


# --- ownership --------------------------------------------------------------------


OTHER = ["--owner-pane", "w9:p5", "--owner-agent", "demo-horch-2"]


def test_another_owner_is_refused_until_adopt(env: Env) -> None:
    env.raise_item(*MERGE)
    assert env.raise_item(*MERGE, owner=OTHER).returncode == 3
    refused = env.writer("adopt", owner=OTHER)
    assert refused.returncode == 3 and "still live" in out(refused)["reason"]
    env.set_agents([])
    adopted = out(env.writer("adopt", owner=OTHER))
    assert adopted["status"] == "adopted" and adopted["count"] == 1
    assert adopted["previous_badge"] == "cleared"
    assert env.raise_item(*MERGE, owner=OTHER).returncode == 0
    assert env.raise_item(*MERGE).returncode == 3


def test_adopt_treats_a_recycled_pane_as_gone(env: Env) -> None:
    env.raise_item(*MERGE)
    env.set_agents([{"pane_id": "w9:p1", "name": "pr12-herder", "workspace_id": WS_ID}])
    assert out(env.writer("adopt", owner=OTHER))["status"] == "adopted"


def test_adopt_refuses_when_herdr_cannot_confirm(env: Env) -> None:
    env.raise_item(*MERGE)
    env.set_agents(None)
    done = env.writer("adopt", owner=OTHER)
    assert done.returncode == 3 and "herdr unavailable" in out(done)["reason"]


def test_adopt_by_the_same_owner_resyncs(env: Env) -> None:
    raised = out(env.raise_item(*MERGE))
    adopted = out(env.writer("adopt"))
    assert adopted == {"badge": "set", "count": 1, "items": [raised["id"]], "status": "already-owner"}


def test_incomplete_owner_identity_cannot_authorize_clear_or_adopt(env: Env) -> None:
    env.raise_item(*MERGE, owner=[*OWNER, "--owner-session", "original"])
    path = env.state() / "waiting.json"
    before = path.read_bytes()
    row = {"pane_id": "w9:p1", "name": "demo-horch", "workspace_id": WS_ID}
    for partial in (row, {"pane_id": "w9:p1"}, {}):
        env.set_agents([partial])
        assert env.listed()["workspaces"][0]["owner"] == "unknown"
        assert env.run("clear", "--repo", REPO, "--workspace", "demo").returncode == 3
        assert env.writer("adopt", owner=OTHER).returncode == 3
        assert path.read_bytes() == before
    env.set_agents([{**row, "agent_session": {"value": "original"}}])
    assert env.listed()["workspaces"][0]["owner"] == "live"
    env.set_agents([{**row, "agent_session": {"value": "replacement"}}])
    assert out(env.writer("adopt", owner=OTHER))["status"] == "adopted"


@pytest.mark.parametrize(("recorded", "caller"), [(None, "s1"), ("s1", None)])
def test_same_pane_adopts_itself_when_session_evidence_changes(
        env: Env, recorded: str | None, caller: str | None) -> None:
    def owner(session: str | None) -> list[str]:
        return [*OWNER, "--owner-session", session] if session else OWNER

    env.set_agents([{"pane_id": "w9:p1", "name": "demo-horch", "workspace_id": WS_ID,
                     "agent_session": {"value": "s1"}}])
    env.raise_item(*MERGE, owner=owner(recorded))
    assert env.raise_item(*MERGE, owner=owner(caller)).returncode == 3
    assert out(env.writer("adopt", owner=owner(caller)))["status"] == "already-owner"
    assert env.raise_item(*MERGE, owner=owner(caller)).returncode == 0


def test_same_pane_claim_with_a_different_live_session_still_needs_the_old_owner_gone(env: Env) -> None:
    env.set_agents([{"pane_id": "w9:p1", "name": "demo-horch", "workspace_id": WS_ID,
                     "agent_session": {"value": "s1"}}])
    env.raise_item(*MERGE, owner=[*OWNER, "--owner-session", "s1"])
    done = env.writer("adopt", owner=[*OWNER, "--owner-session", "s2"])
    assert done.returncode == 3 and "still live" in out(done)["reason"]


# --- badge ------------------------------------------------------------------------


def test_badge_tracks_the_count_and_clears_at_zero(env: Env) -> None:
    raised = out(env.raise_item(*MERGE))
    assert raised["badge"] == "set"
    env.writer("resolve", "--id", raised["id"])
    metadata = [call for call in env.herdr_calls() if call[:2] == ["pane", "report-metadata"]]
    assert metadata[0] == ["pane", "report-metadata", "w9:p1", "--source", "activeloom.horch-waiting",
                           "--token", "horch_waiting=\u23f31"]
    assert metadata[-1][-2:] == ["--clear-token", "horch_waiting"]
    assert not any("--ttl-ms" in call for call in metadata)


def test_badge_failure_never_fails_the_write(env: Env) -> None:
    (env.bin / "herdr").write_text("#!/bin/sh\nexit 1\n")
    done = env.raise_item(*MERGE)
    assert done.returncode == 0 and out(done)["badge"] == "failed"
    assert (env.state() / "waiting.json").exists()


# --- list -------------------------------------------------------------------------


def test_list_groups_by_urgency_and_reads_only(env: Env) -> None:
    env.raise_item(*MERGE)
    env.raise_item("--kind", "question", "--reason", "build-question", "--target-type", "issue", "--target", "3")
    env.raise_item("--kind", "block", "--reason", "ci-failed", "--target-type", "pr", "--target", "9", "--head", HEAD)
    before = (env.state() / "waiting.json").stat()
    inbox = env.listed()
    assert [row["group"] for row in inbox["items"]] == ["decide", "blocked", "act"]
    assert {row["status"] for row in inbox["items"]} == {"unchecked"}
    assert inbox["items"][0]["url"] == f"https://github.com/{REPO}/issues/3"
    after = (env.state() / "waiting.json").stat()
    assert (before.st_mtime_ns, before.st_ino) == (after.st_mtime_ns, after.st_ino)
    text = env.run("list").stdout
    assert text.index("DECISIONS") < text.index("BLOCKED") < text.index("READY FOR YOU")
    assert "approve" not in text


def test_list_isolates_bad_ledgers(env: Env, tmp_path: Path) -> None:
    env.raise_item(*MERGE)
    corrupt = env.state("broken")
    corrupt.mkdir(parents=True, mode=0o700)
    (corrupt / "waiting.json").write_text("[")
    future = env.state("future")
    future.mkdir(parents=True, mode=0o700)
    (future / "waiting.json").write_text(json.dumps({"schema": "horch-waiting:v9"}))
    linked = env.state("linked")
    linked.mkdir(parents=True, mode=0o700)
    (tmp_path / "target.json").write_text("{}")
    (linked / "waiting.json").symlink_to(tmp_path / "target.json")
    done = env.run("list", "--json")
    assert done.returncode == 0
    inbox = json.loads(done.stdout)
    assert len(inbox["items"]) == 1
    reasons = {bad["path"].rsplit("/", 1)[1]: bad["reason"] for bad in inbox["degraded_workspaces"]}
    assert reasons == {"broken": "ledger is corrupt", "future": "ledger fields differ from the contract",
                       "linked": "ledger is not a regular file"}
    assert "UNREADABLE LEDGER" in env.run("list").stdout


def test_unreadable_directory_does_not_hide_other_repos(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    env.raise_item(*MERGE)
    denied = env.state(repo="other/repo").parent
    denied.mkdir(parents=True)
    original = Path.iterdir

    def iterdir(path: Path) -> Any:
        if path == denied:
            raise PermissionError(13, "denied")
        return original(path)

    monkeypatch.setattr(Path, "iterdir", iterdir)
    inbox = env.listed()
    assert [item["repo"] for item in inbox["items"]] == [REPO]
    assert inbox["degraded_workspaces"] == [{"path": "other__repo/horch", "reason": "read error 13"}]


def test_oversized_integer_only_degrades_its_workspace(env: Env) -> None:
    env.raise_item(*MERGE)
    broken = env.state("broken")
    broken.mkdir(parents=True, mode=0o700)
    (broken / "waiting.json").write_text('{"schema": ' + "1" * 5000 + "}")
    inbox = env.listed()
    assert [item["workspace"] for item in inbox["items"]] == ["demo"]
    assert inbox["degraded_workspaces"] == [{"path": f"{REPO.replace('/', '__')}/horch/broken",
                                             "reason": "ledger is corrupt"}]


def test_list_json_carries_every_field_a_re_raise_needs(env: Env) -> None:
    env.raise_item("--kind", "signoff", "--reason", "grill-signoff", "--target-type", "issue", "--target", "4",
                   "--occurrence", "second", "--source", "grill-4", "--pane", "w9:p3", "--hold-label", "agent: hold")
    row = env.listed()["items"][0]
    assert {key: row[key] for key in ("occurrence", "pane_id", "hold_label", "source")} == {
        "occurrence": "second", "pane_id": "w9:p3", "hold_label": "agent: hold", "source": "grill-4"}


@pytest.mark.parametrize("field", ["since", "seen", "updated"])
def test_bad_calendar_date_only_degrades_its_workspace(env: Env, field: str) -> None:
    env.raise_item(*MERGE)
    env.raise_item(*MERGE, workspace="broken")
    path = env.state("broken") / "waiting.json"
    data = json.loads(path.read_text())
    record = data if field == "updated" else data["items"][0]
    record[field] = "2026-02-30T00:00:00Z" if field == "since" else "9999-02-30T00:00:00Z"
    path.write_text(json.dumps(data))
    inbox = env.listed()
    assert [item["workspace"] for item in inbox["items"]] == ["demo"]
    assert inbox["degraded_workspaces"][0]["reason"] == f"invalid {field}"


def test_list_flags_an_orchestrator_that_is_not_running(env: Env) -> None:
    env.raise_item(*MERGE)
    env.set_agents([])
    inbox = env.listed()
    assert inbox["workspaces"][0]["owner"] == "absent"
    assert "orchestrator not running" in env.run("list").stdout
    env.set_agents(None)
    assert env.listed()["workspaces"][0]["owner"] == "unknown"


def test_refresh_hides_only_verified_resolutions(env: Env) -> None:
    env.raise_item(*MERGE)
    env.raise_item("--kind", "block", "--reason", "post-ship-failed", "--target-type", "pr", "--target", "7",
                   "--head", HEAD)
    env.raise_item("--kind", "block", "--reason", "ci-failed", "--target-type", "pr", "--target", "9", "--head", HEAD)
    env.raise_item("--kind", "signoff", "--reason", "grill-signoff", "--target-type", "issue", "--target", "4",
                   "--hold-label", "agent: hold")
    env.raise_item("--kind", "signoff", "--reason", "grill-signoff", "--target-type", "issue", "--target", "5",
                   "--hold-label", "agent: hold")
    env.raise_item("--kind", "question", "--reason", "scope-needed", "--target-type", "workspace")
    env.gh_reply.write_text(json.dumps({
        "p7": {"state": "MERGED", "title": "Ship it\x1b[2J", "headRefOid": HEAD},
        "p9": {"state": "OPEN", "title": "CI", "headRefOid": "c" * 40},
        "i4": {"state": "CLOSED", "title": "Held", "labels": {"nodes": [{"name": "agent: hold"}]}},
        "i5": {"state": "OPEN", "title": "Released", "labels": {"nodes": [], "pageInfo": {"hasNextPage": False}}},
    }))
    inbox = env.listed("--refresh")
    assert inbox["hidden_resolved"] == 1
    rows = {(row["reason"], row["target"]): row for row in inbox["items"]}
    assert set(rows) == {("post-ship-failed", 7), ("ci-failed", 9), ("grill-signoff", 4), ("grill-signoff", 5),
                         ("scope-needed", None)}
    assert rows[("ci-failed", 9)]["status"] == "head-moved"
    assert rows[("grill-signoff", 4)]["status"] == "verified"
    # A removed hold label alone cannot settle a sign-off: `list` runs no helper to read the callout.
    assert rows[("grill-signoff", 5)]["reconcile"] == {"outcome": "unverifiable", "code": "helper-missing"}
    assert rows[("scope-needed", None)]["status"] == "unchecked"
    assert "\x1b" not in rows[("post-ship-failed", 7)]["title"]
    assert "title" not in (env.state() / "waiting.json").read_text()
    assert "1 hidden (resolved upstream)" in env.run("list", "--refresh").stdout


@pytest.mark.parametrize("state", ["MERGED", "CLOSED"])
def test_closed_targets_hide_every_wait_except_the_survivors(env: Env, state: str) -> None:
    survivors = {("post-ship-failed", "block"), ("manual-deploy", "promotion")}
    assert {reason for reason, _ in survivors} == wt.SURVIVE_CLOSE
    for reason, kind in sorted(survivors):
        env.raise_item("--kind", kind, "--reason", reason, "--target-type", "pr", "--target", "7")
    env.raise_item(*MERGE)
    env.raise_item("--kind", "block", "--reason", "ci-failed", "--target-type", "pr", "--target", "7")
    env.raise_item("--kind", "promotion", "--reason", "promotion-approval", "--target-type", "pr", "--target", "7")
    env.gh_reply.write_text(json.dumps({"p7": {"state": state, "title": "T", "headRefOid": HEAD}}))
    inbox = env.listed("--refresh")
    assert inbox["hidden_resolved"] == 3
    assert {(row["reason"], row["status"]) for row in inbox["items"]} == {
        (reason, "verified") for reason, _ in survivors}


def test_refresh_marks_own_closure_waits_verified_on_closed_targets(env: Env) -> None:
    env.set_agents([
        {"name": "demo-horch", "pane_id": "w9:p1", "workspace_id": WS_ID, "agent_status": "working",
         "state_change_seq": 1},
        {"name": "pr7-herder", "pane_id": "w9:p3", "workspace_id": WS_ID, "agent_status": "idle", "state_change_seq": 5},
    ])
    source = ["--source", "pr7-herder", "--pane", "w9:p3"]
    env.raise_item("--kind", "question", "--reason", "session-question", "--target-type", "pr", "--target", "7", *source)
    env.raise_item("--kind", "question", "--reason", "build-question", "--target-type", "pr", "--target", "7", *source)
    env.raise_item("--kind", "block", "--reason", "missing-skill", "--target-type", "pr", "--target", "7", *source)
    env.raise_item("--kind", "review", "--reason", "agy-gate", "--target-type", "issue", "--target", "5")
    env.raise_item("--kind", "question", "--reason", "session-question", "--target-type", "pr", "--target", "8")
    env.gh_reply.write_text(json.dumps({
        "p7": {"state": "MERGED", "title": "Merged", "headRefOid": HEAD},
        "p8": {"state": "MERGED", "title": "Sourceless", "headRefOid": HEAD},
        "i5": {"state": "CLOSED", "title": "Closed"},
    }))
    inbox = env.listed("--refresh")
    assert inbox["hidden_resolved"] == 1
    assert {(row["reason"], row["status"]) for row in inbox["items"]} == {
        ("session-question", "verified"), ("build-question", "verified"),
        ("missing-skill", "verified"), ("agy-gate", "verified"),
    }
    waiting = {"outcome": "open", "code": "waiting"}
    assert {row["reason"]: row["reconcile"] for row in inbox["items"]} == {
        "session-question": waiting, "build-question": waiting, "missing-skill": waiting,
        "agy-gate": {"outcome": "unverifiable", "code": "helper-missing"},
    }


@pytest.mark.parametrize("labels", [
    {"nodes": [], "pageInfo": {"hasNextPage": True}},
    {"nodes": []},
    {"nodes": [None], "pageInfo": {"hasNextPage": False}},
])
def test_incomplete_labels_cannot_settle_signoff(env: Env, labels: dict[str, Any]) -> None:
    env.raise_item("--kind", "signoff", "--reason", "grill-signoff", "--target-type", "issue",
                   "--target", "4", "--hold-label", "agent: hold")
    env.gh_reply.write_text(json.dumps({"i4": {"state": "OPEN", "labels": labels}}))
    inbox = env.listed("--refresh")
    assert inbox["hidden_resolved"] == 0
    assert inbox["items"][0]["status"] == "uncertain"


def test_refresh_keeps_everything_visible_when_gh_fails(env: Env) -> None:
    env.raise_item(*MERGE)
    env.gh_reply.write_text("null")
    inbox = env.listed("--refresh")
    assert inbox["hidden_resolved"] == 0
    assert inbox["items"][0]["status"] == "unavailable"


# --- focus and clear --------------------------------------------------------------


def test_focus_jumps_only_to_a_verified_pane(env: Env) -> None:
    item = out(env.raise_item(*MERGE, "--source", "pr7-herder", "--pane", "w9:p3"))["id"]
    env.set_agents([{"pane_id": "w9:p3", "name": "pr7-herder", "workspace_id": WS_ID},
                    {"pane_id": "w9:p1", "name": "demo-horch", "workspace_id": WS_ID}])
    assert out(env.run("focus", "--id", item)) == {"agent": "pr7-herder", "pane_id": "w9:p3", "status": "focused"}
    env.set_agents([{"pane_id": "w9:p3", "name": "someone-else", "workspace_id": WS_ID},
                    {"pane_id": "w9:p1", "name": "demo-horch", "workspace_id": WS_ID}])
    assert out(env.run("focus", "--id", item))["pane_id"] == "w9:p1"
    env.set_agents([{"pane_id": "w9:p1", "name": "demo-horch", "workspace_id": "w2"}])
    assert out(env.run("focus", "--id", item)) == {"status": "unverified",
                                                   "url": f"https://github.com/{REPO}/pull/7"}
    focused = [call for call in env.herdr_calls() if call[:2] == ["agent", "focus"]]
    assert focused == [["agent", "focus", "w9:p3"], ["agent", "focus", "w9:p1"]]


def test_clear_needs_a_verified_absent_owner(env: Env) -> None:
    env.raise_item(*MERGE)
    clear = ["clear", "--repo", REPO, "--workspace", "demo"]
    assert env.run(*clear).returncode == 3
    env.set_agents(None)
    assert env.run(*clear).returncode == 3
    env.set_agents([{"pane_id": "w9:p1", "name": None, "workspace_id": WS_ID}])
    cleared = out(env.run(*clear))
    assert cleared == {"badge": "cleared", "removed": 1, "status": "cleared"}
    assert not (env.state() / "waiting.json").exists()
    assert out(env.run(*clear)) == {"status": "absent"}


def test_clear_on_absent_workspace_creates_no_directory(env: Env) -> None:
    missing = env.state("typo")
    assert not missing.exists()
    done = env.run("clear", "--repo", REPO, "--workspace", "typo")
    assert done.returncode == 0 and out(done) == {"status": "absent"}
    assert not missing.exists()
