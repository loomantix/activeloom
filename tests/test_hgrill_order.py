"""hgrill engine-order rotation: `grill.order` and the grill-assign/lookup/complete pin."""

from __future__ import annotations

import importlib.util
import itertools
import json
import subprocess
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "prompts/skills/hreview/scripts/herd-config.py"
REPO = "acme/widgets"
ISSUE = 7


def load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("herd_config_grill_order", SOURCE)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


herd = load()


class Fixed:
    """A deterministic stand-in for SystemRandom: always picks `index`."""

    def __init__(self, index: int) -> None:
        self.index = index
        self.calls: list[int] = []

    def randrange(self, stop: int) -> int:
        self.calls.append(stop)
        return self.index


def url(comment: int) -> str:
    return f"https://github.com/{REPO}/issues/{ISSUE}#issuecomment-{comment}"


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Isolated cache, all engines available, agy allowed, issue lock held."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    state: dict[str, Any] = {"unavailable": set(), "agy": {"launch_permitted": True}, "agy_calls": 0}

    def agy() -> dict[str, Any]:
        state["agy_calls"] += 1
        answer: dict[str, Any] = state["agy"]
        return answer

    monkeypatch.setattr(herd, "_grill_unavailable", lambda repo: set(state["unavailable"]))
    monkeypatch.setattr(herd, "_grill_agy_check", agy)
    monkeypatch.setattr(herd, "_GRILL_RANDOM", Fixed(0))
    assert lock() == 0
    return state


def lock() -> int:
    return int(herd.main(["lock", "--repo", REPO, "--skill", "hgrill", "--key", f"issue-{ISSUE}"]))


def unlock() -> int:
    return int(herd.main(["unlock", "--repo", REPO, "--skill", "hgrill", "--key", f"issue-{ISSUE}"]))


def loaded(grill: dict[str, Any] | None = None) -> dict[str, Any]:
    config = herd.validate_repo({"schema_version": 1, **({"grill": grill} if grill is not None else {})})
    return {"source": {"ref": "origin/main", "commit": "a" * 40, "present": True}, "config": config}


def assign(grill: dict[str, Any] | None = None, kind: str = "grill") -> dict[str, Any]:
    return dict(herd.grill_assign(REPO, ISSUE, kind, loaded(grill)))


def record_path() -> Path:
    path, _, _ = herd._grill_paths(REPO, ISSUE)
    return Path(path)


# --- configuration ---------------------------------------------------------------


def test_order_defaults_to_fixed() -> None:
    assert herd.validate_repo({"schema_version": 1})["grill"]["order"] == "fixed"
    assert herd.validate_repo({"schema_version": 1, "grill": {}})["grill"]["order"] == "fixed"


@pytest.mark.parametrize("value", ["fixed", "random"])
def test_order_accepts_fixed_and_random(value: str) -> None:
    assert herd.validate_repo({"schema_version": 1, "grill": {"order": value}})["grill"]["order"] == value


@pytest.mark.parametrize("value", ["balanced", "RANDOM", "", None, True, ["random"]])
def test_order_rejects_anything_else(value: Any) -> None:
    with pytest.raises(herd.ConfigError) as caught:
        herd.validate_repo({"schema_version": 1, "grill": {"order": value}})
    assert any(error.startswith("grill.order: must be one of fixed, random") for error in caught.value.errors)


def test_schema_lists_the_same_order_values() -> None:
    schema = json.loads((SOURCE.parent / "herd-config.schema.json").read_text())
    order = schema["properties"]["grill"]["properties"]["order"]
    assert tuple(order["enum"]) == herd.GRILL_ORDERS
    assert order["default"] == "fixed"


# --- the draw ----------------------------------------------------------------------


def test_fixed_preserves_configured_relative_order(env: dict[str, Any]) -> None:
    env["unavailable"] = {"codex"}
    chain = assign({"engines": ["gemini", "codex", "claude"]})
    assert chain["order"] == ["gemini", "claude"]
    assert chain["mode"] == "fixed" and chain["policy"] is None
    assert chain["configured"] == ["gemini", "codex", "claude"]
    assert chain["excluded"] == [{"engine": "codex", "reason": "unavailable"}]
    assert herd._GRILL_RANDOM.calls == []


@pytest.mark.parametrize("engines", [["claude", "codex"], ["claude", "codex", "gemini"]])
def test_random_reaches_every_legal_order(engines: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    orders = list(itertools.permutations(engines))
    seen = set()
    for index in range(len(orders)):
        source = Fixed(index)
        monkeypatch.setattr(herd, "_GRILL_RANDOM", source)
        seen.add(tuple(herd.grill_draw(engines, "random")))
        assert source.calls == [len(orders)]
    assert seen == set(orders)
    assert len(seen) == (2 if len(engines) == 2 else 6)


def test_default_source_is_system_random() -> None:
    import secrets

    assert isinstance(load()._GRILL_RANDOM, secrets.SystemRandom)


def test_random_assignment_records_mode_and_policy(env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(herd, "_GRILL_RANDOM", Fixed(5))
    chain = assign({"order": "random"})
    assert chain["order"] == ["gemini", "codex", "claude"]
    assert chain["mode"] == "random" and chain["policy"] == "uniform-v1"
    assert chain["config"] == {"ref": "origin/main", "commit": "a" * 40}
    assert chain["status"] == "active" and chain["kind"] == "grill"


def test_policy_ineligible_gemini_is_excluded_then_the_rest_permuted(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    env["agy"] = {"launch_permitted": False, "reason": "manual", "message": "manual mode"}
    monkeypatch.setattr(herd, "_GRILL_RANDOM", Fixed(1))
    chain = assign({"order": "random"})
    assert chain["order"] == ["codex", "claude"]
    assert chain["excluded"] == [{"engine": "gemini", "reason": "policy-ineligible", "detail": "manual"}]
    assert herd._GRILL_RANDOM.calls == [2]


@pytest.mark.parametrize("reason", ["check-failed", "helper-missing"])
def test_a_failed_agy_check_blocks(env: dict[str, Any], reason: str) -> None:
    env["agy"] = {"launch_permitted": False, "reason": reason, "message": "no answer"}
    with pytest.raises(herd.GrillOrderError) as caught:
        assign()
    assert caught.value.reason == "check-failed"
    assert not record_path().exists()


def test_an_unavailable_gemini_is_not_policy_checked(env: dict[str, Any]) -> None:
    env["unavailable"] = {"gemini"}
    env["agy"] = {"launch_permitted": False, "reason": "check-failed", "message": "would block"}
    assert assign()["excluded"] == [{"engine": "gemini", "reason": "unavailable"}]
    assert env["agy_calls"] == 0


def test_fewer_than_two_eligible_blocks(env: dict[str, Any]) -> None:
    env["unavailable"] = {"codex", "gemini"}
    with pytest.raises(herd.GrillOrderError) as caught:
        assign()
    assert caught.value.reason == "too-few-engines"
    assert not record_path().exists()


def test_unreadable_profile_blocks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))

    def broken(args: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args, 2, "", "review profile: cannot read")

    monkeypatch.setattr(herd, "_profile_command", broken)
    with pytest.raises(herd.GrillOrderError) as caught:
        herd._grill_unavailable(REPO)
    assert caught.value.reason == "check-failed"


def test_profile_availability_is_read_from_show(monkeypatch: pytest.MonkeyPatch) -> None:
    report = {"configured": True, "engines": {"claude": {}, "codex": {"availability": "unavailable"},
                                              "gemini": {"availability": "available"}}}

    def show(args: list[str]) -> subprocess.CompletedProcess[str]:
        assert args == ["show", "--repo", REPO]
        return subprocess.CompletedProcess(args, 0, json.dumps(report), "")

    monkeypatch.setattr(herd, "_profile_command", show)
    assert herd._grill_unavailable(REPO) == {"codex"}
    report = {"configured": False}
    assert herd._grill_unavailable(REPO) == set()


# --- the pin -------------------------------------------------------------------------


def test_assign_persists_before_returning_and_lookup_reads_it(env: dict[str, Any]) -> None:
    chain = assign()
    on_disk = json.loads(record_path().read_text())
    assert on_disk["version"] == 1 and on_disk["active"] == chain and on_disk["history"] == []
    assert herd.grill_lookup(REPO, ISSUE, False, []) == {"chain": chain}
    assert record_path().parent.stat().st_mode & 0o777 == 0o700


def test_assign_needs_the_issue_lock(env: dict[str, Any]) -> None:
    assert unlock() == 0
    with pytest.raises(herd.GrillOrderError) as caught:
        assign()
    assert caught.value.reason == "lock-not-held"


def test_assign_refuses_while_a_chain_is_active(env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    first = assign({"order": "random"})
    monkeypatch.setattr(herd, "_GRILL_RANDOM", Fixed(3))
    with pytest.raises(herd.GrillOrderError) as caught:
        assign({"order": "random"})
    assert caught.value.reason == "active-chain"
    assert herd.grill_lookup(REPO, ISSUE, False, [])["chain"] == first


def test_crash_before_persistence_commits_nothing(env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    def crash(path: Path, value: Any) -> None:
        raise OSError("disk gone")

    monkeypatch.setattr(herd, "_write_atomic", crash)
    with pytest.raises(OSError):
        assign()
    monkeypatch.undo()
    assert herd.grill_lookup(REPO, ISSUE, False, []) == {"chain": None}


def test_retry_after_persistence_reuses_the_pin(env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    pinned = assign({"order": "random"})
    # The driver crashed after the write; a retry looks up instead of drawing.
    monkeypatch.setattr(herd, "_GRILL_RANDOM", Fixed(4))
    assert herd.grill_lookup(REPO, ISSUE, False, [])["chain"]["order"] == pinned["order"]
    assert herd._GRILL_RANDOM.calls == []


def test_lookup_keeps_the_pin_across_config_drift(env: dict[str, Any]) -> None:
    pinned = assign({"engines": ["claude", "codex", "gemini"]})
    env["unavailable"] = {"claude"}
    # Configuration and availability changed; the pinned chain does not.
    assert herd.grill_lookup(REPO, ISSUE, False, [])["chain"] == pinned


def test_complete_records_pass_links_once_and_replicates_draw_fresh(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    first = assign({"order": "random"})
    links = [url(1), url(2), url(3)]
    done = herd.grill_complete(REPO, ISSUE, links, False)
    assert done["status"] == "completed" and done["pass_urls"] == links
    assert herd.grill_lookup(REPO, ISSUE, False, []) == {"chain": None}
    monkeypatch.setattr(herd, "_GRILL_RANDOM", Fixed(5))
    second = assign({"order": "random"})
    assert second["chain_id"] != first["chain_id"]
    assert second["order"] == ["gemini", "codex", "claude"] != first["order"]
    history = json.loads(record_path().read_text())["history"]
    assert [chain["chain_id"] for chain in history] == [first["chain_id"]]


def test_complete_needs_one_link_per_pass(env: dict[str, Any]) -> None:
    assign()
    with pytest.raises(herd.GrillOrderError) as caught:
        herd.grill_complete(REPO, ISSUE, [url(1), url(2)], False)
    assert caught.value.reason == "url-count"
    with pytest.raises(herd.UsageError):
        herd.grill_complete(REPO, ISSUE, [url(1), url(1), url(2)], False)
    with pytest.raises(herd.UsageError):
        herd.grill_complete(REPO, ISSUE, [url(1), url(2), url(3).replace("github.com", "githubXcom")], False)
    with pytest.raises(herd.UsageError):
        herd.grill_complete(REPO, ISSUE, [url(1), url(2), "https://github.com/acme/other/issues/7#issuecomment-3"],
                            False)
    assert herd.grill_lookup(REPO, ISSUE, False, [])["chain"]["status"] == "active"


def test_abandon_discards_without_links(env: dict[str, Any]) -> None:
    assign()
    with pytest.raises(herd.UsageError):
        herd.grill_complete(REPO, ISSUE, [url(1)], True)
    assert herd.grill_complete(REPO, ISSUE, [], True)["status"] == "abandoned"
    assert herd.grill_lookup(REPO, ISSUE, False, []) == {"chain": None}
    with pytest.raises(herd.GrillOrderError) as caught:
        herd.grill_complete(REPO, ISSUE, [], True)
    assert caught.value.reason == "no-chain"


def test_complete_needs_the_issue_lock(env: dict[str, Any]) -> None:
    assign()
    assert unlock() == 0
    with pytest.raises(herd.GrillOrderError) as caught:
        herd.grill_complete(REPO, ISSUE, [], True)
    assert caught.value.reason == "lock-not-held"


# --- owner corrections -----------------------------------------------------------------


def finished(env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, index: int, links: list[str]) -> dict[str, Any]:
    monkeypatch.setattr(herd, "_GRILL_RANDOM", Fixed(index))
    assign({"order": "random"})
    return dict(herd.grill_complete(REPO, ISSUE, links, False))


def test_owner_correction_finds_the_latest_completed_chain(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    finished(env, monkeypatch, 0, [url(1), url(2), url(3)])
    assign({"order": "random"})
    herd.grill_complete(REPO, ISSUE, [], True)  # an abandoned chain never counts
    latest = finished(env, monkeypatch, 4, [url(11), url(12), url(13)])
    assert herd.grill_lookup(REPO, ISSUE, True, [url(11), url(12), url(13)]) == {"chain": latest}


def test_owner_correction_blocks_on_any_link_mismatch(env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    finished(env, monkeypatch, 0, [url(1), url(2), url(3)])
    finished(env, monkeypatch, 1, [url(11), url(12), url(13)])
    for links in ([url(1), url(2), url(3)], [url(12), url(11), url(13)], [url(11), url(12)]):
        with pytest.raises(herd.GrillOrderError) as caught:
            herd.grill_lookup(REPO, ISSUE, True, links)
        assert caught.value.reason == "url-mismatch"


def test_owner_correction_blocks_while_a_chain_is_unfinished(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    finished(env, monkeypatch, 0, [url(1), url(2), url(3)])
    assign()
    with pytest.raises(herd.GrillOrderError) as caught:
        herd.grill_lookup(REPO, ISSUE, True, [url(1), url(2), url(3)])
    assert caught.value.reason == "active-chain"


def test_owner_correction_needs_the_pass_links(env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    finished(env, monkeypatch, 0, [url(1), url(2), url(3)])
    with pytest.raises(herd.UsageError):
        herd.grill_lookup(REPO, ISSUE, True, [])


def test_owner_correction_without_local_state_blocks(env: dict[str, Any]) -> None:
    with pytest.raises(herd.GrillOrderError) as caught:
        herd.grill_lookup(REPO, ISSUE, True, [url(1), url(2)])
    assert caught.value.reason == "no-chain"


def write_state_md(text: str) -> None:
    _, _, state_md = herd._grill_paths(REPO, ISSUE)
    Path(state_md).parent.mkdir(parents=True, exist_ok=True)
    Path(state_md).write_text(text)


def test_legacy_state_md_pin_is_accepted_without_inference(env: dict[str, Any]) -> None:
    write_state_md(
        "pinned order: claude, codex, gemini\n"
        f"pass 1 claude: settled {url(1)}\n"
        f"pass 2 codex: settled {url(2)}\n"
        f"pass 3 gemini: settled {url(3)}\n"
        f"reconcile {url(4)}\n"
    )
    chain = herd.grill_lookup(REPO, ISSUE, True, [url(1), url(2), url(3)])["chain"]
    assert chain["legacy"] is True
    assert chain["order"] == ["claude", "codex", "gemini"]
    assert chain["mode"] is None and chain["policy"] is None and chain["excluded"] is None


@pytest.mark.parametrize(
    "text",
    [
        f"pass 1 claude: {url(1)}\npass 2 codex: {url(2)}\n",  # third link missing
        f"pass 1 claude or codex: {url(1)}\npass 2 codex: {url(2)}\npass 3 gemini: {url(3)}\n",
        f"pass 1 claude: {url(1)}\npass 2 claude: {url(2)}\npass 3 gemini: {url(3)}\n",
        f"pass 1 claude: {url(1)}\npass 2 codex: {url(2)}\nretry gemini {url(1)}\npass 3 gemini: {url(3)}\n",
    ],
)
def test_ambiguous_legacy_state_md_blocks(env: dict[str, Any], text: str) -> None:
    write_state_md(text)
    with pytest.raises(herd.GrillOrderError) as caught:
        herd.grill_lookup(REPO, ISSUE, True, [url(1), url(2), url(3)])
    assert caught.value.reason == "ambiguous"


@pytest.mark.parametrize("links", [[3, 1, 2], [1, 2], [3, 1]])
def test_legacy_correction_cannot_reorder_or_drop_local_passes(env: dict[str, Any], links: list[int]) -> None:
    write_state_md(f"pass 1 claude: {url(1)}\npass 2 codex: {url(2)}\npass 3 gemini: {url(3)}\n")
    with pytest.raises(herd.GrillOrderError) as caught:
        herd.grill_lookup(REPO, ISSUE, True, [url(n) for n in links])
    assert caught.value.reason == "ambiguous"


def test_legacy_link_match_is_not_a_prefix_match(env: dict[str, Any]) -> None:
    write_state_md(f"pass 1 claude: {url(1)}\npass 2 codex: {url(2)}\nother gemini {url(10)}\n")
    chain = herd.grill_lookup(REPO, ISSUE, True, [url(1), url(2)])["chain"]
    assert chain["order"] == ["claude", "codex"]


@pytest.mark.parametrize(
    "mutate",
    [
        lambda r: r.update(version=2),
        lambda r: r.update(version=True),
        lambda r: r.pop("active"),
        lambda r: r["active"].update(order=["claude", "claude"]),
        lambda r: r["active"].update(policy=None),
        lambda r: r["active"].update(excluded=[{"engine": "gemini", "reason": "tired"}]),
        lambda r: r["active"].update(order=["codex", "claude"]),  # gemini vanished unexplained
        lambda r: r["active"].update(mode="fixed", policy=None, order=["gemini", "codex", "claude"]),
        lambda r: r.update(history=[dict(r["active"], status="completed")]),  # no links
    ],
)
def test_corrupt_or_contradictory_record_blocks(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, mutate: Any
) -> None:
    monkeypatch.setattr(herd, "_GRILL_RANDOM", Fixed(5))
    assign({"order": "random"})
    record = json.loads(record_path().read_text())
    mutate(record)
    record_path().write_text(json.dumps(record))
    with pytest.raises(herd.GrillOrderError) as caught:
        herd.grill_lookup(REPO, ISSUE, False, [])
    assert caught.value.reason == "corrupt"
    with pytest.raises(herd.GrillOrderError):
        assign()


@pytest.mark.parametrize("contents", [b"{not json", b"\xff"])
def test_unparseable_record_blocks(env: dict[str, Any], contents: bytes) -> None:
    record_path().parent.mkdir(parents=True, exist_ok=True)
    record_path().write_bytes(contents)
    with pytest.raises(herd.GrillOrderError) as caught:
        herd.grill_lookup(REPO, ISSUE, True, [url(1), url(2)])
    assert caught.value.reason == "corrupt"


# --- command line ------------------------------------------------------------------------


def git(cwd: Path, *args: str) -> str:
    env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@example.com", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
           "PATH": "/usr/bin:/bin:/usr/local/bin"}
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True, env=env).stdout.strip()


def test_cli_reads_order_from_the_integration_branch(
    env: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    origin, work = tmp_path / "origin.git", tmp_path / "work"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    git(tmp_path, "init", "-q", "-b", "main", str(work))
    git(work, "remote", "add", "origin", str(origin))
    (work / herd.REPO_FILE).write_text(json.dumps({"schema_version": 1, "grill": {"order": "random"}}))
    git(work, "add", "-A")
    git(work, "commit", "-q", "-m", "init")
    git(work, "push", "-q", "origin", "main")
    # A working-tree edit must not change what the helper reads.
    (work / herd.REPO_FILE).write_text(json.dumps({"schema_version": 1, "grill": {"order": "fixed"}}))
    monkeypatch.setattr(herd, "_GRILL_RANDOM", Fixed(2))
    base = ["--repo", REPO, "--issue", str(ISSUE)]
    assert herd.main(["grill-assign", *base, "--kind", "product-grill", "--repo-dir", str(work)]) == 0
    chain = json.loads(capsys.readouterr().out)
    assert chain["mode"] == "random" and chain["kind"] == "product-grill"
    assert chain["order"] == ["codex", "claude", "gemini"]
    assert chain["config"]["commit"] == git(work, "rev-parse", "origin/main")

    assert herd.main(["grill-assign", *base, "--kind", "grill", "--repo-dir", str(work)]) == herd.GRILL_ORDER_EXIT
    assert "grill order refused [active-chain]" in capsys.readouterr().err

    links = [f"--pass-url={url(n)}" for n in (1, 2, 3)]
    assert herd.main(["grill-complete", *base, *links]) == 0
    capsys.readouterr()
    assert herd.main(["grill-lookup", *base, "--completed", *links]) == 0
    assert json.loads(capsys.readouterr().out)["chain"]["order"] == ["codex", "claude", "gemini"]
