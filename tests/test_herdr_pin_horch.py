"""Fixture tests for the optional pin-horch Herdr plugin; no live Herdr."""

from __future__ import annotations

import copy
import importlib.util
import json
import tempfile
import threading
import time
import tomllib
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = ROOT / "herdr" / "plugins" / "pin-horch"


def _load() -> Any:
    spec = importlib.util.spec_from_file_location("pin_horch_sync", PLUGIN_DIR / "sync.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


pin = _load()


def snapshot(
    workspaces: list[str],
    tabs: dict[str, tuple[str, str]],
    panes: dict[str, tuple[str, dict[str, str] | None]],
    agents: dict[str, str],
) -> dict[str, Any]:
    """tabs: tab_id -> (workspace_id, label); panes: pane_id -> (tab_id, tokens); agents: pane_id -> name."""
    tab_ws = {tab_id: ws for tab_id, (ws, _) in tabs.items()}
    return {
        "workspaces": [{"workspace_id": ws, "label": f"space-{ws}"} for ws in workspaces],
        "tabs": [{"tab_id": t, "workspace_id": ws, "label": label} for t, (ws, label) in tabs.items()],
        "panes": [
            {"pane_id": p, "tab_id": t, "workspace_id": tab_ws[t], **({"tokens": tok} if tok is not None else {})}
            for p, (t, tok) in panes.items()
        ],
        "agents": [{"pane_id": p, "name": name} for p, name in agents.items()],
    }


class FakeHerdr:
    """A thread-safe in-memory Herdr socket that applies metadata like the real server."""

    def __init__(self, snap: dict[str, Any], snapshot_delay: float = 0.0) -> None:
        self.snap = copy.deepcopy(snap)
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.fail_on: str | None = None
        self.snapshot_delay = snapshot_delay
        self._lock = threading.Lock()

    def __call__(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method == self.fail_on:
            raise pin.RpcError(f"{method}: simulated failure")
        with self._lock:
            self.calls.append((method, copy.deepcopy(params)))
            if method == "session.snapshot":
                result = {"snapshot": copy.deepcopy(self.snap)}
            elif method == "pane.report_metadata":
                for pane in self.snap["panes"]:
                    if pane["pane_id"] == params["pane_id"]:
                        tokens = pane.setdefault("tokens", {})
                        for key, value in params["tokens"].items():
                            if value is None:
                                tokens.pop(key, None)
                            else:
                                tokens[key] = value
                result = {}
            else:
                result = {}
        if method == "session.snapshot" and self.snapshot_delay:
            time.sleep(self.snapshot_delay)
        return result

    def tokens(self, pane_id: str) -> dict[str, str]:
        return next(dict(p.get("tokens") or {}) for p in self.snap["panes"] if p["pane_id"] == pane_id)

    def writes(self) -> list[tuple[str, Any]]:
        return [(p["pane_id"], p["tokens"][pin.TOKEN]) for m, p in self.calls if m == "pane.report_metadata"]


@pytest.fixture
def state_dir(tmp_path: Path) -> Path:
    return tmp_path / "state"


def env_for(state_dir: Path, pane: str | None = None) -> dict[str, str]:
    env = {"HERDR_PLUGIN_STATE_DIR": str(state_dir)}
    if pane:
        env["HERDR_PLUGIN_CONTEXT_JSON"] = json.dumps({"focused_pane_id": pane, "invocation_source": "keybinding"})
    return env


def overrides(state_dir: Path) -> dict[str, str]:
    data: dict[str, str] = json.loads((state_dir / pin.STATE_FILE).read_text())["overrides"]
    return data


def two_space_snapshot() -> dict[str, Any]:
    return snapshot(
        ["w1", "w2"],
        {"w1:t1": ("w1", "horch"), "w1:t2": ("w1", "work"), "w2:t1": ("w2", "build")},
        {"w1:p1": ("w1:t1", None), "w1:p2": ("w1:t2", None), "w2:p1": ("w2:t1", None)},
        {"w1:p1": "claude", "w1:p2": "space-pr12-herder", "w2:p1": "space-orchestrator"},
    )


# --- manifest --------------------------------------------------------------


def test_manifest_declares_id_version_platforms_and_events() -> None:
    manifest = tomllib.loads((PLUGIN_DIR / "herdr-plugin.toml").read_text())
    assert manifest["id"] == "activeloom.pin-horch"
    assert manifest["min_herdr_version"] == "0.9.5"
    assert manifest["platforms"] == ["linux", "macos"]
    assert {e["on"] for e in manifest["events"]} == {
        "pane.agent_detected", "pane.created", "pane.moved", "tab.created", "tab.renamed",
        "tab.moved", "workspace.created", "workspace.moved", "workspace.reordered", "workspace.closed",
    }
    actions = {a["id"]: a for a in manifest["actions"]}
    assert actions["toggle-pane"]["title"] == "Toggle pin"
    assert set(actions) == {"sync", "toggle-pane"}
    commands = [manifest["startup"][0]["command"], *(a["command"] for a in actions.values()), *(e["command"] for e in manifest["events"])]
    assert all(cmd[:3] == ["python3", "-I", "sync.py"] for cmd in commands)


# --- recognition -----------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "tab", "expected"),
    [
        ("horch", "", True),
        ("space-horch", "", True),
        ("orchestrator", "", True),
        ("space-orchestrator", "notes", True),
        ("horch-1", "", True),
        ("space-orchestrator-2", "", True),
        ("claude", "horch", True),
        ("", "Horch main", True),
        ("", "horch_2", True),
        ("", "horchestra", False),
        ("", "my horch", False),
        ("claude", "\U0001f319 horch", True),
        ("claude", "\u2b50 horch-2", True),
        ("claude", "\U0001f319 horchestra", False),
        ("pr12-herder", "\U0001f319 horch", False),
        ("claude", "work", False),
        # Workers, including workspace-prefixed and mt<n>, never pin automatically.
        ("pr12-herder", "horch", False),
        ("space-pr12-herder", "horch", False),
        ("i705-build", "horch", False),
        ("space-g3-claude", "", False),
        ("up4-sync", "", False),
        ("mt3", "horch", False),
        ("space-mt3", "horch", False),
        ("build-705", "horch", False),
        # Overlapping worker/orchestrator names stay workers inside and outside a horch tab.
        ("horch-pr12-herder", "horch", False),
        ("horch-pr12-herder", "work", False),
        ("orchestrator-i9-build", "horch", False),
        ("space-horch-mt2", "work", False),
        ("space_horch_pr12", "horch", False),
        ("horch pr12", "", False),
        ("space_i9_build", "horch", False),
        ("space-horch-42x", "", True),
    ],
)
def test_auto_recognition(name: str, tab: str, expected: bool) -> None:
    assert pin.auto_pinned(name, tab) is expected


def test_every_afk_tab_mark_keeps_the_orchestrator_pinned() -> None:
    spec = importlib.util.spec_from_file_location("afk_marks", ROOT / "prompts/skills/afk/scripts/afk.py")
    assert spec and spec.loader
    afk = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(afk)
    assert afk.TAB_PREFIXES
    for prefix in afk.TAB_PREFIXES:
        assert pin.auto_pinned("claude", afk.format_tab_label(prefix, "horch")) is True


def test_manual_override_wins_over_worker_exclusion_and_recognition() -> None:
    assert pin.effective_pinned("pin", pin.auto_pinned("space-pr12-herder", "work")) is True
    assert pin.effective_pinned("unpin", pin.auto_pinned("horch", "horch")) is False
    assert pin.effective_pinned(None, True) is True


# --- token updates ---------------------------------------------------------


def test_workspace_numbering_follows_snapshot_order() -> None:
    snap = snapshot(
        ["w9", "w2", "w5"],
        {"w9:t1": ("w9", "horch"), "w2:t1": ("w2", "horch"), "w5:t1": ("w5", "work")},
        {"w9:p1": ("w9:t1", None), "w2:p1": ("w2:t1", None), "w5:p1": ("w5:t1", None)},
        {"w5:p1": "horch-1"},
    )
    assert pin.desired_tokens(snap, {}) == {"w9:p1": "0001", "w2:p1": "0002", "w5:p1": "0003"}


def test_updates_write_only_changes_and_clear_stale_tokens() -> None:
    snap = snapshot(
        ["w1", "w2"],
        {"w1:t1": ("w1", "horch"), "w1:t2": ("w1", "work"), "w2:t1": ("w2", "horch")},
        {
            "w1:p1": ("w1:t1", {pin.TOKEN: "0001"}),  # unchanged
            "w1:p2": ("w1:t2", {pin.TOKEN: "0001", "pin": "zz"}),  # stale
            "w2:p1": ("w2:t1", {pin.TOKEN: "0001"}),  # renumbered
        },
        {"w1:p2": "claude"},
    )
    assert pin.token_updates(snap, {}) == [("w1:p2", None), ("w2:p1", "0002")]


def test_sync_preserves_unrelated_tokens_and_sets_sort(state_dir: Path) -> None:
    snap = two_space_snapshot()
    snap["panes"][0]["tokens"] = {"pin": "0007", "lane": "a"}
    herdr = FakeHerdr(snap)
    assert pin.run([], env_for(state_dir), herdr) == 0
    assert herdr.tokens("w1:p1") == {"pin": "0007", "lane": "a", pin.TOKEN: "0001"}
    assert herdr.tokens("w2:p1") == {pin.TOKEN: "0002"}
    assert herdr.tokens("w1:p2") == {}
    for method, params in herdr.calls:
        if method == "pane.report_metadata":
            assert params["tokens"].keys() == {pin.TOKEN}
            assert params["source"] == "plugin:activeloom.pin-horch"
    assert herdr.calls[-1] == ("agent.view.set", {"source": pin.SOURCE, "sort": [
        {"field": {"token": "horch_pin"}, "order": "asc"},
        {"field": "attention", "order": "desc"},
        {"field": "state_change_seq", "order": "desc"},
    ]})
    herdr.calls.clear()
    assert pin.run([], env_for(state_dir), herdr) == 0
    assert herdr.writes() == []  # second sync writes nothing


# --- toggles ---------------------------------------------------------------


def test_toggle_pins_an_unpinned_pane_then_returns_to_auto(state_dir: Path) -> None:
    herdr = FakeHerdr(two_space_snapshot())
    assert pin.run(["--toggle"], env_for(state_dir, "w1:p2"), herdr) == 0
    assert overrides(state_dir) == {"w1:p2": "pin"}
    assert herdr.tokens("w1:p2") == {pin.TOKEN: "0001"}
    assert pin.run(["--toggle"], env_for(state_dir, "w1:p2"), herdr) == 0
    assert overrides(state_dir) == {}
    assert herdr.tokens("w1:p2") == {}


def test_toggle_unpins_an_auto_pinned_pane_then_returns_to_auto(state_dir: Path) -> None:
    herdr = FakeHerdr(two_space_snapshot())
    assert pin.run(["--toggle"], env_for(state_dir, "w2:p1"), herdr) == 0
    assert overrides(state_dir) == {"w2:p1": "unpin"}
    assert herdr.tokens("w2:p1") == {}
    assert pin.run(["--toggle"], env_for(state_dir, "w2:p1"), herdr) == 0
    assert overrides(state_dir) == {}
    assert herdr.tokens("w2:p1") == {pin.TOKEN: "0002"}


def test_toggle_targets_the_invocation_pane_not_the_live_focus(state_dir: Path) -> None:
    snap = two_space_snapshot()
    snap["focused_pane_id"] = "w1:p1"
    herdr = FakeHerdr(snap)
    assert pin.run(["--toggle"], env_for(state_dir, "w1:p2"), herdr) == 0
    assert overrides(state_dir) == {"w1:p2": "pin"}


def test_toggle_on_a_missing_or_closed_pane_keeps_saved_overrides(state_dir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    herdr = FakeHerdr(two_space_snapshot())
    assert pin.run(["--toggle"], env_for(state_dir, "w1:p2"), herdr) == 0
    before = (state_dir / pin.STATE_FILE).read_bytes()
    assert pin.run(["--toggle"], env_for(state_dir, "w7:p3"), herdr) == 1
    assert "w7:p3 is missing or closed" in capsys.readouterr().err
    assert (state_dir / pin.STATE_FILE).read_bytes() == before


def test_toggle_without_an_invocation_pane_is_reported(state_dir: Path) -> None:
    with pytest.raises(pin.PinError, match="no invocation pane"):
        pin.run(["--toggle"], env_for(state_dir), FakeHerdr(two_space_snapshot()))


@pytest.mark.parametrize(("first", "second", "expected"), [
    ("w1:p2", "w1:p2", {}),
    ("w1:p2", "w2:p1", {"w1:p2": "pin", "w2:p1": "unpin"}),
])
def test_concurrent_toggles_are_serialized(state_dir: Path, first: str, second: str, expected: dict[str, str]) -> None:
    shared = FakeHerdr(two_space_snapshot(), snapshot_delay=0.05)
    errors: list[BaseException] = []

    def toggle(pane: str) -> None:
        try:
            assert pin.run(["--toggle"], env_for(state_dir, pane), shared) == 0
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=toggle, args=(p,)) for p in (first, second)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    assert overrides(state_dir) == expected
    assert pin.desired_tokens(shared.snap, expected) == {
        p["pane_id"]: (p.get("tokens") or {}).get(pin.TOKEN) for p in shared.snap["panes"]
    }


# --- state and RPC failures ------------------------------------------------


def test_missing_state_file_is_a_fresh_install(state_dir: Path) -> None:
    herdr = FakeHerdr(two_space_snapshot())
    assert pin.run([], env_for(state_dir), herdr) == 0
    assert not (state_dir / pin.STATE_FILE).exists()


@pytest.mark.parametrize("content", [b"\xff", b"{not json", b'["w1:p1"]', b'{"version": 1, "overrides": {"w1:p1": "maybe"}}'])
def test_unreadable_state_is_preserved_and_reported(state_dir: Path, content: bytes) -> None:
    state_dir.mkdir()
    (state_dir / pin.STATE_FILE).write_bytes(content)
    herdr = FakeHerdr(two_space_snapshot())
    for argv in ([], ["--toggle"]):
        with pytest.raises(pin.StateError, match="left unchanged"):
            pin.run(argv, env_for(state_dir, "w1:p1"), herdr)
    assert (state_dir / pin.STATE_FILE).read_bytes() == content
    assert herdr.writes() == []


def test_snapshot_rpc_failure_is_reported_without_saving(state_dir: Path) -> None:
    herdr = FakeHerdr(two_space_snapshot())
    herdr.fail_on = "session.snapshot"
    with pytest.raises(pin.RpcError, match="simulated"):
        pin.run(["--toggle"], env_for(state_dir, "w1:p2"), herdr)
    assert not (state_dir / pin.STATE_FILE).exists()


def test_metadata_failure_after_toggle_keeps_choice_and_sync_recovers(state_dir: Path) -> None:
    herdr = FakeHerdr(two_space_snapshot())
    herdr.fail_on = "pane.report_metadata"
    with pytest.raises(pin.RpcError, match="was saved; run the 'Sync pinned horch sessions' action"):
        pin.run(["--toggle"], env_for(state_dir, "w1:p2"), herdr)
    assert overrides(state_dir) == {"w1:p2": "pin"}
    assert herdr.tokens("w1:p2") == {}
    herdr.fail_on = None
    assert pin.run([], env_for(state_dir), herdr) == 0
    assert herdr.tokens("w1:p2") == {pin.TOKEN: "0001"}


def test_main_reports_failures_with_a_nonzero_exit(state_dir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(state_dir))
    monkeypatch.setenv("HERDR_SOCKET_PATH", str(state_dir / "absent.sock"))
    assert pin.main([]) == 1
    assert "cannot reach the Herdr socket" in capsys.readouterr().err


@pytest.mark.parametrize(("response", "message"), [
    (b'{"id":"x","error":{"code":"not_found","message":"pane not found"}}\n', "pane not found"),
    (b"\xff\n", "invalid UTF-8"),
])
def test_socket_error_response_is_an_rpc_error(response: bytes, message: str) -> None:
    import socket as socketlib

    with tempfile.TemporaryDirectory(prefix="herdr-sock-") as directory:
        path = Path(directory) / "s.sock"
        server = socketlib.socket(socketlib.AF_UNIX, socketlib.SOCK_STREAM)
        server.bind(str(path))
        server.listen(1)

        def answer() -> None:
            conn, _ = server.accept()
            with conn:
                conn.makefile("r").readline()
                conn.sendall(response)

        thread = threading.Thread(target=answer)
        thread.start()
        try:
            with pytest.raises(pin.RpcError, match=message):
                pin.socket_rpc(str(path))("pane.report_metadata", {})
        finally:
            thread.join()
            server.close()


def test_save_is_atomic_and_leaves_no_temp_files(state_dir: Path) -> None:
    state_dir.mkdir()
    pin.save_overrides(state_dir / pin.STATE_FILE, {"b": "unpin", "a": "pin"})
    assert sorted(p.name for p in state_dir.iterdir()) == [pin.STATE_FILE]
    assert pin.load_overrides(state_dir / pin.STATE_FILE) == {"a": "pin", "b": "unpin"}
