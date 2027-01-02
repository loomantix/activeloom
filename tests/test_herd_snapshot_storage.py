"""Contract for herd snapshot and scratch storage (`herd-config.py snapshot|release|gc|migrate-legacy`).

Snapshots are shared read-only worktrees keyed by object store and commit; a run
leases them from its scratch directory; release, collection and migration never
remove anything an active run or held lock still owns. See
docs/decisions/0021-herd-snapshot-storage.md.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

pytestmark = pytest.mark.regression

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "prompts/skills/hreview/scripts"
REPO = "acme/widgets"
DAY = 86400.0


def load(name: str, module: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(module, SCRIPTS / name)
    assert spec and spec.loader
    loaded = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loaded)
    return loaded


herd = load("herd-config.py", "herd_config_storage")
entry = load("reviewer-entry.py", "reviewer_entry_storage")


def git(*args: str, cwd: Path) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def make_repo(path: Path, files: int = 5) -> tuple[Path, str]:
    path.mkdir(parents=True)
    git("init", "--quiet", "--initial-branch=main", cwd=path)
    for index in range(files):
        (path / f"file{index}.txt").write_text(f"{index}\n")
    (path / "sub").mkdir()
    (path / "sub/tool.py").write_text("print('tool')\n")
    git("add", ".", cwd=path)
    git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "--quiet", "-m", "init", cwd=path)
    return path, git("rev-parse", "HEAD", cwd=path)


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    temp_dir = tmp_path / "tmp"
    temp_dir.mkdir()
    monkeypatch.setenv("TMPDIR", str(temp_dir))
    monkeypatch.setenv("ACTIVELOOM_HERD_USER_CONFIG", str(tmp_path / "herd.json"))
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        monkeypatch.delenv(name, raising=False)
    return tmp_path


@pytest.fixture
def source(env: Path) -> tuple[Path, str]:
    return make_repo(env / "primary")


def storage(env: Path) -> Path:
    return (env / "cache/activeloom-herd").resolve()


def snap(source: tuple[Path, str], key: str = "pr-1", role: str = "policy", skill: str = "hreview") -> dict[str, Any]:
    result: dict[str, Any] = herd.materialize_snapshot(REPO, skill, key, source[1], role, source[0])
    return result


def worktrees(repo: Path) -> list[str]:
    return [line.split(" ", 1)[1] for line in git("worktree", "list", "--porcelain", cwd=repo).splitlines()
            if line.startswith("worktree ")]


def states(monkeypatch: pytest.MonkeyPatch, mapping: dict[int, str | None]) -> list[int]:
    calls: list[int] = []

    def fake(repo: str, pr: int) -> str | None:
        calls.append(pr)
        return mapping.get(pr)

    monkeypatch.setattr(herd, "_github_state", fake)
    return calls


def age(path: Path, seconds: float) -> None:
    """Backdate every entry under `path`, the tree itself included."""
    moment = time.time() - seconds
    for directory, dirs, files in os.walk(path):
        for name in [*dirs, *files]:
            os.utime(Path(directory) / name, (moment, moment), follow_symlinks=False)
    os.utime(path, (moment, moment))


# --- paths and configuration -------------------------------------------------------


@pytest.mark.fast
def test_default_root_is_the_user_cache_not_tmp(env: Path) -> None:
    paths = herd.state_paths(REPO, "hreview", "pr-3")
    assert paths["scratch"] == str(storage(env) / "scratch/acme__widgets/hreview/pr-3")
    assert paths["snapshots"] == str(storage(env) / "snapshots")
    assert not paths["scratch"].startswith(str(env / "tmp"))
    # Durable state, locks and approvals do not follow storage.root.
    custom = herd.state_paths(REPO, "hreview", "pr-3", env / "elsewhere")
    assert custom["state"] == paths["state"] and custom["lock"] == paths["lock"]
    assert custom["approvals"] == paths["approvals"]


@pytest.mark.fast
def test_default_root_without_xdg_is_home_cache(env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("XDG_CACHE_HOME")
    monkeypatch.setenv("HOME", str(env / "home"))
    assert herd.default_storage_root() == env / "home/.cache/activeloom-herd"


@pytest.mark.fast
def test_configured_root_moves_scratch_and_snapshots(env: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (env / "herd.json").write_text(json.dumps({"schema_version": 1, "storage": {"root": str(env / "disk/herd")}}))
    assert herd.main(["paths", "--repo", REPO, "--skill", "hreview", "--key", "pr-4"]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["scratch"] == str((env / "disk/herd").resolve() / "scratch/acme__widgets/hreview/pr-4")
    assert Path(printed["scratch"]).is_dir()
    assert printed["state"].startswith(str(env / "cache"))


@pytest.mark.fast
def test_user_storage_defaults_and_home_expansion(env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(env / "home"))
    config = herd.validate_user({"schema_version": 1})
    assert config["storage"] == {"root": str(storage(env)), "snapshot_ttl_days": 7}
    tilde = herd.validate_user({"schema_version": 1, "storage": {"root": "~/herd", "snapshot_ttl_days": 2}})
    assert tilde["storage"] == {"root": str(env / "home/herd"), "snapshot_ttl_days": 2}
    assert herd.validate_user(tilde) == tilde


@pytest.mark.fast
@pytest.mark.parametrize(
    ("storage_value", "message"),
    [
        ({"root": "relative/dir"}, "storage.root"),
        ({"root": "/tmp/has space"}, "storage.root"),
        ({"root": ""}, "storage.root"),
        ({"snapshot_ttl_days": 0}, "storage.snapshot_ttl_days"),
        ({"snapshot_ttl_days": True}, "storage.snapshot_ttl_days"),
        ({"ttl": 3}, "unknown key 'ttl'"),
        ([], "storage: must be an object"),
    ],
)
def test_invalid_storage_settings_are_refused(env: Path, storage_value: Any, message: str) -> None:
    with pytest.raises(herd.ConfigError) as caught:
        herd.validate_user({"schema_version": 1, "storage": storage_value})
    assert any(message in error for error in caught.value.errors), caught.value.errors


# --- deduplication -------------------------------------------------------------------


def test_one_snapshot_per_commit_across_runs_roles_and_rounds(source: tuple[Path, str], env: Path) -> None:
    first = snap(source, "pr-1", "policy")
    again = snap(source, "pr-1", "policy")
    tooling = snap(source, "pr-1", "tooling")
    other_pr = snap(source, "pr-2", "policy")
    other_skill = snap(source, "pr-2", "tooling", skill="auto-glance")
    assert first["reused"] is False
    assert all(result["reused"] for result in (again, tooling, other_pr, other_skill))
    assert len({result["path"] for result in (first, again, tooling, other_pr, other_skill)}) == 1
    snapshot = Path(first["path"])
    assert snapshot.parent.parent == storage(env) / "snapshots"
    assert snapshot.name == source[1]
    assert worktrees(source[0]).count(str(snapshot)) == 1
    # The run's scratch holds a lease record, not a copy.
    scratch = Path(first["scratch"])
    assert json.loads((scratch / "snapshots.json").read_text())["tooling"]["path"] == str(snapshot)
    assert sorted(path.name for path in scratch.iterdir()) == ["snapshots.json"]
    assert len(list((snapshot.parent / f"{source[1]}.refs").glob("*.json"))) == 4


def test_snapshot_passes_reviewer_entry_input_checks(source: tuple[Path, str], env: Path,
                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    snapshot = Path(snap(source)["path"])
    monkeypatch.chdir(source[0])
    entry.verify_checkout(snapshot, source[1], input_tree=True)
    common = ("git", "rev-parse", "--path-format=absolute", "--git-common-dir")
    assert entry.run(*common, cwd=snapshot) == entry.run(*common)
    assert entry.run("git", "branch", "--show-current", cwd=snapshot) == ""


def test_snapshot_is_read_only_and_locked(source: tuple[Path, str]) -> None:
    snapshot = Path(snap(source)["path"])
    assert not os.stat(snapshot / "file0.txt").st_mode & 0o222
    assert not os.stat(snapshot / "sub").st_mode & 0o222
    if os.geteuid() != 0:
        with pytest.raises(PermissionError):
            (snapshot / "new.txt").write_text("x")
    listing = git("worktree", "list", "--porcelain", cwd=source[0])
    assert f"worktree {snapshot}" in listing and "locked activeloom-herd snapshot" in listing
    # A user's `git worktree prune` leaves it registered.
    git("worktree", "prune", cwd=source[0])
    assert str(snapshot) in worktrees(source[0])


def git_version() -> tuple[int, ...]:
    return tuple(map(int, re.findall(r"\d+", git("version", cwd=ROOT))[:2]))


def assert_snapshot_runs_no_hook(source: tuple[Path, str], env: Path) -> None:
    # Plain Git must run the hook, or its absence from the snapshot proves nothing.
    git("worktree", "add", "--detach", str(env / "control"), source[1], cwd=source[0])
    assert (env / "control/hook-ran.txt").exists()
    snapshot = Path(snap(source)["path"])
    assert not (snapshot / "hook-ran.txt").exists()
    assert herd._snapshot_ok(snapshot, source[1])


@pytest.mark.parametrize("scope", ["global", "local"])
def test_snapshot_ignores_post_checkout_hooks(
    source: tuple[Path, str], env: Path, monkeypatch: pytest.MonkeyPatch, scope: str
) -> None:
    hooks_dir = env / f"hooks-{scope}"
    hooks_dir.mkdir()
    hook = hooks_dir / "post-checkout"
    hook.write_text("#!/bin/sh\necho ran > hook-ran.txt\n")
    hook.chmod(0o755)
    if scope == "global":
        global_config = env / "gitconfig"
        global_config.write_text(f"[core]\n\thooksPath = {hooks_dir}\n")
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(global_config))
    else:
        git("config", "--local", "core.hooksPath", str(hooks_dir), cwd=source[0])
    assert_snapshot_runs_no_hook(source, env)


@pytest.mark.skipif(git_version() < (2, 55), reason="Git before 2.55 has no per-event hook switch")
@pytest.mark.parametrize("event", ["post-checkout", "post-index-change", "reference-transaction"])
def test_snapshot_ignores_config_defined_hooks(
    source: tuple[Path, str], env: Path, monkeypatch: pytest.MonkeyPatch, event: str
) -> None:
    global_config = env / "gitconfig"
    global_config.write_text(f'[hook "setup"]\n\tevent = {event}\n\tcommand = echo ran > hook-ran.txt\n')
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(global_config))
    assert_snapshot_runs_no_hook(source, env)


def test_different_object_stores_get_different_snapshots(source: tuple[Path, str], env: Path) -> None:
    clone = env / "clone"
    subprocess.run(["git", "clone", "--quiet", str(source[0]), str(clone)], check=True)
    mine = Path(snap(source)["path"])
    theirs = Path(herd.materialize_snapshot(REPO, "hreview", "pr-9", source[1], "policy", clone)["path"])
    assert mine != theirs and mine.name == theirs.name == source[1]
    assert str(theirs) in worktrees(clone) and str(theirs) not in worktrees(source[0])


def test_missing_commit_is_fetched_from_origin(env: Path, source: tuple[Path, str]) -> None:
    clone = env / "clone"
    subprocess.run(["git", "clone", "--quiet", str(source[0]), str(clone)], check=True)
    (source[0] / "later.txt").write_text("later\n")
    git("add", ".", cwd=source[0])
    git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "--quiet", "-m", "later", cwd=source[0])
    later = git("rev-parse", "HEAD", cwd=source[0])
    result = herd.materialize_snapshot(REPO, "hreview", "pr-1", later, "policy", clone)
    assert (Path(result["path"]) / "later.txt").is_file()


def test_unknown_commit_and_bad_inputs_are_refused(source: tuple[Path, str]) -> None:
    with pytest.raises(herd.UsageError):
        herd.materialize_snapshot(REPO, "hreview", "pr-1", "0" * 40, "policy", source[0])
    with pytest.raises(herd.UsageError):
        herd.materialize_snapshot(REPO, "hreview", "pr-1", source[1][:12], "policy", source[0])
    with pytest.raises(herd.UsageError):
        herd.materialize_snapshot(REPO, "hreview", "pr-1", source[1], "candidate", source[0])


def test_damaged_snapshot_is_rebuilt_only_without_live_leases(source: tuple[Path, str], env: Path) -> None:
    first = snap(source, "pr-1")
    snapshot = Path(first["path"])
    snapshot.chmod(0o755)
    (snapshot / "stray.pyc").write_text("x")
    with pytest.raises(herd.UsageError, match="another run holds a lease"):
        snap(source, "pr-2")
    assert (snapshot / "stray.pyc").exists()
    herd._remove_tree(Path(first["scratch"]))
    rebuilt = snap(source, "pr-2")
    assert rebuilt["reused"] is False and not (snapshot / "stray.pyc").exists()
    assert worktrees(source[0]).count(str(snapshot)) == 1


def test_run_repairs_its_own_damaged_snapshot(source: tuple[Path, str], env: Path) -> None:
    first = snap(source, "pr-1", role="policy")
    tooling = snap(source, "pr-1", role="tooling")
    snapshot = Path(first["path"])
    snapshot.chmod(0o755)
    (snapshot / "stray.pyc").write_text("x")
    repaired = snap(source, "pr-1", role="policy")
    assert repaired["reused"] is False and repaired["lease"] == first["lease"]
    assert not (snapshot / "stray.pyc").exists()
    assert Path(first["lease"]).is_file() and Path(tooling["lease"]).is_file()
    assert entry.verify_checkout(snapshot, source[1], input_tree=True) is None
    assert worktrees(source[0]).count(str(snapshot)) == 1


def test_own_lease_does_not_hide_another_live_lease(source: tuple[Path, str], env: Path) -> None:
    snap(source, "pr-1")
    other = snap(source, "pr-2", role="tooling", skill="hloop")
    snapshot = Path(other["path"])
    snapshot.chmod(0o755)
    (snapshot / "stray.pyc").write_text("x")
    with pytest.raises(herd.UsageError, match=r"another run holds a lease on it \(acme/widgets hloop pr-2 tooling\)"):
        snap(source, "pr-1")
    assert (snapshot / "stray.pyc").exists() and Path(other["lease"]).is_file()


def test_corrupt_or_unreadable_refs_blocks_self_repair(
    source: tuple[Path, str], env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = snap(source, "pr-1")
    other = snap(source, "pr-2")
    Path(other["lease"]).write_text("{not json")
    snapshot = Path(first["path"])
    snapshot.chmod(0o755)
    (snapshot / "stray.pyc").write_text("x")
    with pytest.raises(herd.UsageError, match=re.escape(other["lease"])):
        snap(source, "pr-1")
    assert (snapshot / "stray.pyc").exists()

    refs = Path(first["lease"]).parent
    iterdir = Path.iterdir

    def deny_refs(path: Path) -> Any:
        if path == refs:
            raise PermissionError(13, "Permission denied", str(path))
        return iterdir(path)

    monkeypatch.setattr(Path, "iterdir", deny_refs)
    with pytest.raises(herd.UsageError, match=r"cannot be read \(PermissionError:"):
        snap(source, "pr-1")
    assert (snapshot / "stray.pyc").exists()


@pytest.mark.parametrize("damage", ["unlocked", "writable"])
def test_incomplete_snapshot_is_never_shared(source: tuple[Path, str], damage: str) -> None:
    first = snap(source)
    tree = Path(first["path"])
    if damage == "unlocked":
        git("worktree", "unlock", str(tree), cwd=source[0])
    else:
        (tree / "sub/tool.py").chmod(0o644)
    with pytest.raises(herd.UsageError, match="another run holds a lease"):
        snap(source, "pr-2")
    assert tree.is_dir()
    herd._remove_tree(Path(first["scratch"]))
    assert snap(source, "pr-2")["reused"] is False
    assert not (tree / "sub/tool.py").stat().st_mode & 0o222
    assert "locked activeloom-herd snapshot" in git("worktree", "list", "--porcelain", cwd=source[0])


def test_snapshot_is_rebuilt_after_its_directory_is_deleted(source: tuple[Path, str], env: Path) -> None:
    # Clearing the cache leaves the snapshot's locked registration behind.
    first = snap(source, "pr-1")
    herd._remove_tree(Path(first["path"]))
    rebuilt = snap(source, "pr-2")
    assert rebuilt["reused"] is False and rebuilt["path"] == first["path"]
    assert worktrees(source[0]).count(first["path"]) == 1
    assert entry.verify_checkout(Path(rebuilt["path"]), source[1], input_tree=True) is None


# --- concurrency -----------------------------------------------------------------------


def test_parallel_sessions_materialize_one_snapshot(source: tuple[Path, str], env: Path) -> None:
    command = [sys.executable, "-I", str(SCRIPTS / "herd-config.py"), "snapshot", "--repo", REPO,
               "--skill", "hreview", "--role", "policy", "--sha", source[1], "--source", str(source[0])]
    children = [subprocess.Popen([*command, "--key", f"pr-{index}"], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 text=True, env=dict(os.environ)) for index in range(1, 7)]
    results = []
    for child in children:
        out, err = child.communicate(timeout=120)
        assert child.returncode == 0, err
        results.append(json.loads(out))
    assert len({result["path"] for result in results}) == 1
    assert sum(not result["reused"] for result in results) == 1
    assert worktrees(source[0]).count(results[0]["path"]) == 1
    refs = Path(results[0]["path"]).parent / f"{source[1]}.refs"
    assert len(list(refs.glob("*.json"))) == 6


def test_gc_skips_a_store_another_session_holds(source: tuple[Path, str], env: Path) -> None:
    result = snap(source)
    snapshot = Path(result["path"])
    herd._remove_tree(Path(result["scratch"]))
    age(snapshot.parent, 30 * DAY)
    with herd._store_lock(snapshot.parent) as held:
        assert held
        report = herd.collect_garbage(storage(env), 7, scratch=False)
    assert report["snapshots"] == [{"path": str(snapshot.parent), "action": "kept", "reason": "store-busy"}]
    assert snapshot.is_dir()


# --- release -----------------------------------------------------------------------------


def test_release_refuses_open_prs_and_held_locks(source: tuple[Path, str], env: Path,
                                                 monkeypatch: pytest.MonkeyPatch,
                                                 capsys: pytest.CaptureFixture[str]) -> None:
    states(monkeypatch, {1: "OPEN", 2: "MERGED", 3: None})
    for key in ("pr-1", "pr-2", "pr-3"):
        snap(source, key)
    scratch = storage(env) / "scratch/acme__widgets/hreview"
    assert herd.main(["release", "--repo", REPO, "--key", "pr-1"]) == herd.ACTIVE_EXIT
    assert json.loads(capsys.readouterr().out)["released"][0]["reason"] == "pr-open"
    assert herd.main(["release", "--repo", REPO, "--key", "pr-3"]) == herd.ACTIVE_EXIT
    assert json.loads(capsys.readouterr().out)["released"][0]["reason"] == "state-unknown"
    assert herd.main(["lock", "--repo", REPO, "--skill", "hreview", "--key", "pr-2"]) == 0
    assert herd.main(["release", "--repo", REPO, "--skill", "hreview", "--key", "pr-2"]) == herd.ACTIVE_EXIT
    assert "lock-held" in capsys.readouterr().out
    assert all((scratch / key).is_dir() for key in ("pr-1", "pr-2", "pr-3"))


def test_release_of_a_merged_pr_keeps_durable_state(source: tuple[Path, str], env: Path,
                                                    monkeypatch: pytest.MonkeyPatch,
                                                    capsys: pytest.CaptureFixture[str]) -> None:
    states(monkeypatch, {5: "MERGED"})
    hreview = snap(source, "pr-5", skill="hreview")
    glance = snap(source, "pr-5", "tooling", skill="auto-glance")
    keep = snap(source, "pr-6")
    assert herd.main(["paths", "--repo", REPO, "--skill", "hreview", "--key", "pr-5"]) == 0
    state = Path(json.loads(capsys.readouterr().out)["state"])
    (state / "state.md").write_text("run ids only\n")
    stamp = Path(hreview["path"]).parent / f"{source[1]}.refs/.last-used"
    os.utime(stamp, (0, 0))
    assert herd.main(["release", "--repo", REPO, "--key", "pr-5"]) == 0
    released = json.loads(capsys.readouterr().out)["released"]
    assert {item["reason"] for item in released} == {"pr-merged"} and all(item["removed"] for item in released)
    assert not Path(hreview["scratch"]).exists() and not Path(glance["scratch"]).exists()
    assert not Path(hreview["lease"]).exists() and not Path(glance["lease"]).exists()
    assert Path(keep["lease"]).exists() and Path(keep["scratch"]).is_dir()
    assert (state / "state.md").read_text() == "run ids only\n"
    assert stamp.stat().st_mtime > time.time() - 60
    # Releasing an absent directory is a no-op.
    assert herd.release_scratch(REPO, "hreview", "pr-5", storage(env))["reason"] == "absent"


def test_release_keeps_private_red_team_findings(source: tuple[Path, str], env: Path,
                                                 monkeypatch: pytest.MonkeyPatch,
                                                 capsys: pytest.CaptureFixture[str]) -> None:
    states(monkeypatch, {5: "MERGED"})
    hreview = snap(source, "pr-5", skill="hreview")
    red = snap(source, "pr-5", skill="hred-team")
    finding = Path(red["scratch"]) / "private-1.md"
    finding.write_text("details\n")
    assert herd.main(["release", "--repo", REPO, "--key", "pr-5"]) == herd.ACTIVE_EXIT
    released = {item.get("skill", "hreview"): item for item in json.loads(capsys.readouterr().out)["released"]}
    assert released["hred-team"]["reason"] == "private-findings" and released["hred-team"]["removed"] is False
    assert released["hreview"]["removed"] is True and not Path(hreview["scratch"]).exists()
    assert finding.read_text() == "details\n" and Path(red["lease"]).exists()
    report = herd.collect_garbage(storage(env), 7)
    assert [item["reason"] for item in report["scratch"]] == ["private-findings"] and finding.exists()
    finding.unlink()
    assert herd.release_scratch(REPO, "hred-team", "pr-5", storage(env))["removed"] is True


@pytest.mark.fast
@pytest.mark.parametrize("operation", ["gc", "release"])
def test_cleanup_refuses_scratch_alias_to_state(env: Path, monkeypatch: pytest.MonkeyPatch, operation: str) -> None:
    states(monkeypatch, {1: "MERGED"})
    root = storage(env)
    paths = herd.state_paths(REPO, "hreview", "pr-1")
    state = Path(paths["state"])
    state.mkdir(parents=True)
    (state / "state.md").touch()
    if operation == "gc":
        (root / "scratch").symlink_to(root, target_is_directory=True)
        with pytest.raises(herd.UsageError, match="symlink"):
            herd.collect_garbage(root, 7)
    else:
        skill = Path(paths["scratch"]).parent
        skill.parent.mkdir(parents=True)
        skill.symlink_to(state.parent, target_is_directory=True)
        with pytest.raises(herd.UsageError, match="symlink"):
            herd.release_scratch(REPO, "hreview", "pr-1", root)
    assert (state / "state.md").is_file()


@pytest.mark.fast
def test_release_of_other_keys_waits_for_idle(env: Path) -> None:
    scratch = Path(herd.state_paths(REPO, "hgrill", "issue-8", storage(env))["scratch"])
    scratch.mkdir(parents=True)
    (scratch / "notes.txt").write_text("x")
    with pytest.raises(herd.ActiveError) as caught:
        herd.release_scratch(REPO, "hgrill", "issue-8", storage(env))
    assert caught.value.reason == "recent"
    age(scratch, 2 * DAY)
    assert herd.release_scratch(REPO, "hgrill", "issue-8", storage(env))["reason"] == "idle"
    assert not scratch.exists()


# --- collection ----------------------------------------------------------------------------


def test_gc_protects_leased_and_recent_snapshots_and_reclaims_expired(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    primary, first = make_repo(env / "primary")
    (primary / "second.txt").write_text("2\n")
    git("add", ".", cwd=primary)
    git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "--quiet", "-m", "2", cwd=primary)
    second = git("rev-parse", "HEAD", cwd=primary)
    (primary / "third.txt").write_text("3\n")
    git("add", ".", cwd=primary)
    git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "--quiet", "-m", "3", cwd=primary)
    third = git("rev-parse", "HEAD", cwd=primary)
    states(monkeypatch, {1: "OPEN", 2: "CLOSED", 3: "MERGED"})

    leased = snap((primary, first), "pr-1")  # open PR: live lease, however old
    released = snap((primary, second), "pr-2")  # closed PR: gc releases it, which stamps the snapshot
    abandoned = snap((primary, third), "pr-3")  # scratch already gone (a crashed session): stale lease
    store = Path(leased["path"]).parent
    herd._remove_tree(Path(abandoned["scratch"]))
    for result in (leased, released, abandoned):
        age(store / f"{result['sha']}.refs", 30 * DAY)
        age(Path(result["path"]), 30 * DAY)

    dry = herd.collect_garbage(storage(env), 7, dry_run=True)
    assert [entry["action"] for entry in dry["scratch"]] == ["kept", "removed"]
    assert {entry["path"]: entry["action"] for entry in dry["snapshots"]}[abandoned["path"]] == "removed"
    assert Path(released["scratch"]).is_dir() and Path(abandoned["path"]).is_dir()
    assert Path(abandoned["lease"]).exists()

    report = herd.collect_garbage(storage(env), 7)
    by_path = {entry["path"]: entry for entry in report["snapshots"]}
    assert by_path[leased["path"]]["reason"] == "leased"
    assert by_path[released["path"]]["reason"] == "recent"
    assert by_path[abandoned["path"]] == {"path": abandoned["path"], "action": "removed", "reason": "expired"}
    assert Path(leased["path"]).is_dir() and Path(released["path"]).is_dir()
    assert not Path(released["scratch"]).exists() and Path(leased["scratch"]).is_dir()
    assert not Path(abandoned["path"]).exists() and not (store / f"{third}.refs").exists()
    assert abandoned["path"] not in worktrees(primary)

    # Once the released snapshot's TTL passes, the next collection reclaims it.
    age(store / f"{second}.refs", 8 * DAY)
    later = herd.collect_garbage(storage(env), 7)
    assert {entry["path"]: entry["action"] for entry in later["snapshots"]}[released["path"]] == "removed"
    assert Path(leased["path"]).is_dir()


@pytest.mark.parametrize("blocked", ["scratch/acme__widgets/hgrill", "snapshots"])
def test_gc_reports_listing_errors_and_continues(
    source: tuple[Path, str], env: Path, monkeypatch: pytest.MonkeyPatch, blocked: str
) -> None:
    good = snap(source)
    states(monkeypatch, {1: "MERGED"})
    denied = storage(env) / blocked
    denied.mkdir(parents=True, exist_ok=True)
    iterdir = Path.iterdir

    def listing(path: Path) -> Any:
        if path == denied:
            raise PermissionError(13, "Permission denied", str(path))
        return iterdir(path)

    monkeypatch.setattr(Path, "iterdir", listing)
    report = herd.collect_garbage(storage(env), 7)
    assert report["errors"] == 1
    entries = {item["path"]: item for item in report["scratch"] + report["snapshots"]}
    assert entries[str(denied)]["action"] == "error"
    assert entries[str(denied)]["error"].startswith("PermissionError:")
    assert entries[good["scratch"]]["action"] == "removed"
    if blocked != "snapshots":
        assert entries[good["path"]]["reason"] == "recent"


def test_gc_records_an_undeletable_scratch_entry_and_continues(
    env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    primary, first = make_repo(env / "primary")
    (primary / "second.txt").write_text("2\n")
    git("add", ".", cwd=primary)
    git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "--quiet", "-m", "2", cwd=primary)
    second = git("rev-parse", "HEAD", cwd=primary)
    states(monkeypatch, {1: "MERGED", 2: "MERGED"})
    stuck = snap((primary, first), "pr-1")
    freed = snap((primary, second), "pr-2")
    rmtree = herd.shutil.rmtree

    def refuse(path: Any, *args: Any, **kwargs: Any) -> None:
        # A file another user (a container's root) owns: chmod cannot help, deletion fails.
        if Path(path) == Path(stuck["scratch"]):
            raise PermissionError(13, "Permission denied", str(Path(path) / "root-owned"))
        rmtree(path, *args, **kwargs)

    monkeypatch.setattr(herd.shutil, "rmtree", refuse)
    report = herd.collect_garbage(storage(env), 7)
    by_path = {item["path"]: item for item in report["scratch"]}
    assert by_path[stuck["scratch"]]["action"] == "error"
    assert by_path[stuck["scratch"]]["error"].startswith("PermissionError:")
    assert by_path[freed["scratch"]]["action"] == "removed"
    assert not Path(freed["scratch"]).exists() and Path(stuck["scratch"]).is_dir()
    # The snapshots are still collected: the stuck run keeps its lease, the freed one was just
    # stamped by its release, and the stuck run's lock is free again.
    snapshots = {item["path"]: item for item in report["snapshots"]}
    assert snapshots[stuck["path"]]["reason"] == "leased"
    assert snapshots[freed["path"]] == {"path": freed["path"], "action": "kept", "reason": "recent"}
    assert report["errors"] == 1
    assert not Path(herd.state_paths(REPO, "hreview", "pr-1")["lock"]).exists()

    (env / "herd.json").write_text(json.dumps({"schema_version": 1}))
    assert herd.main(["gc"]) == herd.CLEANUP_ERROR_EXIT
    out, err = capsys.readouterr()
    assert json.loads(out)["errors"] == 1 and "1 entries could not be collected" in err


def test_gc_records_an_undeletable_snapshot_and_continues(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    primary, first = make_repo(env / "primary")
    (primary / "second.txt").write_text("2\n")
    git("add", ".", cwd=primary)
    git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "--quiet", "-m", "2", cwd=primary)
    second = git("rev-parse", "HEAD", cwd=primary)
    results = [snap((primary, sha), f"pr-{index}") for index, sha in enumerate((first, second), 1)]
    for result in results:
        herd._remove_tree(Path(result["scratch"]))
    age(Path(results[0]["path"]).parent, 30 * DAY)
    remove = herd._remove_snapshot

    def refuse(store: Path, sha: str, **kwargs: Any) -> None:
        if sha == first:
            raise PermissionError(13, "Permission denied", str(store / sha / "root-owned"))
        remove(store, sha, **kwargs)

    monkeypatch.setattr(herd, "_remove_snapshot", refuse)
    report = herd.collect_garbage(storage(env), 7, scratch=False)
    by_path = {item["path"]: item for item in report["snapshots"]}
    assert by_path[results[0]["path"]]["action"] == "error"
    assert by_path[results[1]["path"]]["action"] == "removed"
    assert report["errors"] == 1
    assert Path(results[0]["path"]).is_dir() and not Path(results[1]["path"]).exists()


def test_gc_counts_an_unreadable_lease_as_live(source: tuple[Path, str], env: Path) -> None:
    result = snap(source)
    Path(result["lease"]).write_text("{not json")
    herd._remove_tree(Path(result["scratch"]))
    age(Path(result["path"]).parent, 30 * DAY)
    report = herd.collect_garbage(storage(env), 7, scratch=False)
    assert report["snapshots"][0]["reason"] == "leased"
    assert Path(result["path"]).is_dir()


def test_gc_reports_unreadable_refs_and_unreadable_scratch_on_dry_run(
    source: tuple[Path, str], env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    result = snap(source, "job-1")
    scratch_dir = Path(result["scratch"])
    refs_dir = Path(result["lease"]).parent
    age(Path(result["path"]).parent, 30 * DAY)
    iterdir = Path.iterdir

    def deny(path: Path) -> Any:
        if path in (scratch_dir, refs_dir):
            raise PermissionError(13, "Permission denied", str(path))
        return iterdir(path)

    monkeypatch.setattr(Path, "iterdir", deny)
    (env / "herd.json").write_text(json.dumps({"schema_version": 1}))
    assert herd.main(["gc", "--dry-run"]) == herd.CLEANUP_ERROR_EXIT
    out, err = capsys.readouterr()
    report = json.loads(out)
    assert report["errors"] == 2 and "2 entries could not be collected" in err
    assert {item["path"]: item["action"] for item in report["scratch"]}[result["scratch"]] == "error"
    assert {item["path"]: item["action"] for item in report["snapshots"]}[result["path"]] == "error"
    assert Path(result["path"]).is_dir() and scratch_dir.is_dir()


def test_gc_cli_uses_configured_ttl(source: tuple[Path, str], env: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (env / "herd.json").write_text(json.dumps({"schema_version": 1, "storage": {"snapshot_ttl_days": 40}}))
    result = snap(source)
    herd._remove_tree(Path(result["scratch"]))
    age(Path(result["path"]).parent, 30 * DAY)
    assert herd.main(["gc", "--snapshots-only"]) == 0
    assert json.loads(capsys.readouterr().out)["snapshots"][0]["reason"] == "recent"
    assert herd.main(["gc", "--snapshots-only", "--ttl-days", "7"]) == 0
    assert json.loads(capsys.readouterr().out)["snapshots"][0]["action"] == "removed"
    assert herd.main(["gc", "--ttl-days", "0"]) == 2


# --- legacy migration -------------------------------------------------------------------------


def test_migrate_legacy_removes_only_inactive_runs_and_prunes_worktrees(
    source: tuple[Path, str], env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    states(monkeypatch, {10: "MERGED", 11: "OPEN", 12: "CLOSED"})
    legacy = env / "tmp/activeloom-herd/acme__widgets"
    for key in ("pr-10", "pr-11", "pr-12"):
        run = legacy / "hreview" / key
        run.mkdir(parents=True)
        (run / "authorization.txt").write_text("x")
        for name in ("policy", "tooling"):
            git("worktree", "add", "--quiet", "--detach", str(run / name), source[1], cwd=source[0])
    grill = legacy / "hgrill/issue-4"
    grill.mkdir(parents=True)
    (grill / "state.txt").write_text("x")
    assert herd.main(["lock", "--repo", REPO, "--skill", "hreview", "--key", "pr-12"]) == 0
    capsys.readouterr()
    (env / "tmp/activeloom-herd/claude-settings.draft.json").write_text("{}")

    assert herd.main(["migrate-legacy", "--dry-run"]) == 0
    dry = json.loads(capsys.readouterr().out)
    assert [entry["action"] for entry in dry["entries"]] == ["kept", "removed", "kept", "kept"]
    assert (legacy / "hreview/pr-10/policy").is_dir()

    assert herd.main(["migrate-legacy"]) == 0
    report = json.loads(capsys.readouterr().out)
    reasons = {Path(entry["path"]).name: (entry["action"], entry["reason"]) for entry in report["entries"]}
    assert reasons == {"issue-4": ("kept", "recent"), "pr-10": ("removed", "pr-merged"),
                       "pr-11": ("kept", "pr-open"), "pr-12": ("kept", "lock-held")}
    assert not (legacy / "hreview/pr-10").exists()
    assert (legacy / "hreview/pr-11/policy/file0.txt").is_file()
    registered = worktrees(source[0])
    assert str(legacy / "hreview/pr-10/policy") not in registered
    assert str(legacy / "hreview/pr-11/policy") in registered
    assert report["pruned_object_stores"] == [str((source[0] / ".git").resolve())]
    assert (env / "tmp/activeloom-herd/claude-settings.draft.json").exists()

    age(grill, 2 * DAY)
    report = herd.migrate_legacy(env / "tmp/activeloom-herd")
    assert not (legacy / "hgrill").exists()


@pytest.mark.fast
def test_migration_refuses_durable_cache(env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state = storage(env) / "acme__widgets/hreview/pr-1"
    state.mkdir(parents=True)
    (state / "state.md").touch()
    states(monkeypatch, {1: "MERGED"})
    monkeypatch.setenv("TMPDIR", str(env / "cache"))
    assert herd.main(["migrate-legacy"]) == 2
    alias = env / "alias"
    alias.symlink_to(storage(env))
    assert herd.main(["migrate-legacy", "--legacy-root", str(alias)]) == 2
    assert (state / "state.md").exists()


@pytest.mark.fast
@pytest.mark.parametrize("legacy", [True, False])
def test_lock_acquired_during_state_lookup_protects_run(
    env: Path, monkeypatch: pytest.MonkeyPatch, legacy: bool
) -> None:
    paths = herd.state_paths(REPO, "hreview", "pr-1")
    run = env / "tmp/activeloom-herd/acme__widgets/hreview/pr-1" if legacy else Path(paths["scratch"])
    run.mkdir(parents=True)
    lock = Path(paths["lock"])

    def acquire(repo: str, pr: int) -> str:
        lock.mkdir(parents=True)
        return "CLOSED"

    monkeypatch.setattr(herd, "_github_state", acquire)
    if legacy:
        assert herd.migrate_legacy(herd.legacy_scratch_root())["entries"][0]["reason"] == "lock-held"
    else:
        with pytest.raises(herd.ActiveError, match="lock"):
            herd.release_scratch(REPO, "hreview", "pr-1", storage(env))
    assert run.is_dir() and lock.is_dir()


def test_gc_skips_scratch_with_busy_store(
    source: tuple[Path, str], env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    states(monkeypatch, {1: "MERGED"})
    result = snap(source)
    flock = herd.fcntl.flock

    def nonblocking(fd: int, flags: int) -> None:
        assert flags != herd.fcntl.LOCK_EX
        flock(fd, flags)

    with herd._store_lock(Path(result["path"]).parent):
        monkeypatch.setattr(herd.fcntl, "flock", nonblocking)
        report = herd.collect_garbage(storage(env), 7)
    assert report["scratch"][0]["reason"] == "store-busy"
    assert Path(result["scratch"]).is_dir() and Path(result["lease"]).is_file()
    assert not Path(herd.state_paths(REPO, "hreview", "pr-1")["lock"]).exists()


@pytest.mark.fast
def test_migrate_legacy_with_no_legacy_root_is_a_no_op(env: Path) -> None:
    assert herd.migrate_legacy(env / "missing")["entries"] == []


@pytest.mark.fast
def test_lock_and_unlock_succeed_when_user_config_is_invalid(env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bad = env / "config/activeloom/herd.json"
    bad.parent.mkdir(parents=True, exist_ok=True)
    bad.write_text("{not json\n", encoding="utf-8")
    monkeypatch.setenv("ACTIVELOOM_HERD_USER_CONFIG", str(bad))
    assert herd.main(["lock", "--repo", REPO, "--skill", "hreview", "--key", "pr-1"]) == 0
    assert herd.main(["unlock", "--repo", REPO, "--skill", "hreview", "--key", "pr-1"]) == 0


@pytest.mark.fast
def test_github_state_handles_missing_gh_and_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    def missing(*_args: object, **_kwargs: object) -> object:
        raise FileNotFoundError("gh")

    monkeypatch.setattr(herd.subprocess, "run", missing)
    assert herd._github_state(REPO, 1) is None

    def timed_out(*_args: object, **_kwargs: object) -> object:
        raise subprocess.TimeoutExpired(["gh"], 30)

    monkeypatch.setattr(herd.subprocess, "run", timed_out)
    assert herd._github_state(REPO, 1) is None


def test_remove_snapshot_cleans_broken_symlink_and_unlocks_missing_locked_worktree(
    source: tuple[Path, str], env: Path
) -> None:
    repo, sha = source
    result = snap(source)
    target = Path(result["path"])
    store = target.parent
    # Simulate deleted snapshot directory while locked registration stays; GC should unlock + prune it.
    herd._remove_tree(target)
    Path(result["lease"]).unlink()
    age(store / f"{sha}.refs", 10 * DAY)
    report = herd.collect_garbage(storage(env), 7, scratch=False)
    assert report["snapshots"] == [{"path": str(target), "action": "removed", "reason": "expired"}]
    assert str(target) not in worktrees(repo)

    # A broken symlink at target must not wedge materialize_snapshot.
    target.symlink_to(env / "does-not-exist")
    rebuilt = snap(source, key="pr-2")
    assert rebuilt["reused"] is False
    assert target.is_dir() and not target.is_symlink()


@pytest.mark.fast
@pytest.mark.parametrize("legacy", [True, False])
def test_private_findings_written_during_state_lookup_are_preserved(
    env: Path, monkeypatch: pytest.MonkeyPatch, legacy: bool
) -> None:
    paths = herd.state_paths(REPO, "hred-team", "pr-9")
    run = env / "tmp/activeloom-herd/acme__widgets/hred-team/pr-9" if legacy else Path(paths["scratch"])
    run.mkdir(parents=True)

    def write_finding(_repo: str, _pr: int) -> str:
        (run / "private-sec1.md").write_text("secret\n", encoding="utf-8")
        return "MERGED"

    monkeypatch.setattr(herd, "_github_state", write_finding)
    if legacy:
        assert herd.migrate_legacy(herd.legacy_scratch_root())["entries"][0]["reason"] == "private-findings"
    else:
        with pytest.raises(herd.ActiveError) as exc:
            herd.release_scratch(REPO, "hred-team", "pr-9", storage(env))
        assert exc.value.reason == "private-findings"
    assert (run / "private-sec1.md").is_file()


def test_snapshot_requires_key(source: tuple[Path, str], env: Path) -> None:
    repo, sha = source
    with pytest.raises(SystemExit) as exc:
        herd.main(["snapshot", "--repo", REPO, "--skill", "hreview", "--role", "policy",
                   "--sha", sha, "--source", str(repo)])
    assert exc.value.code == 2
    with pytest.raises(herd.UsageError, match="--key"):
        herd.materialize_snapshot(REPO, "hreview", None, sha, "policy", repo, storage(env))


def test_migrate_legacy_rejects_symlink_and_nested_or_custom_storage_overlap(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    custom = env / "custom-storage"
    custom.mkdir()
    cfg = env / "config/activeloom/herd.json"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(json.dumps({"schema_version": 1, "storage": {"root": str(custom)}}) + "\n", encoding="utf-8")
    monkeypatch.setenv("ACTIVELOOM_HERD_USER_CONFIG", str(cfg))

    nested = storage(env) / "scratch"
    nested.mkdir(parents=True)
    assert herd.main(["migrate-legacy", "--legacy-root", str(nested)]) == 2
    assert herd.main(["migrate-legacy", "--legacy-root", str(custom / "scratch")]) == 2

    real_legacy = env / "real-legacy"
    real_legacy.mkdir()
    link = env / "legacy-link"
    link.symlink_to(real_legacy)
    assert herd.main(["migrate-legacy", "--legacy-root", str(link)]) == 2


@pytest.mark.fast
@pytest.mark.parametrize("bad", ["nan", "-1", "inf"])
def test_idle_hours_rejects_nan_and_negative(env: Path, bad: str) -> None:
    assert herd.main(["gc", "--idle-hours", bad]) == 2
    assert herd.main(["release", "--repo", REPO, "--key", "build-1", "--idle-hours", bad]) == 2
    assert herd.main(["migrate-legacy", "--idle-hours", bad]) == 2
