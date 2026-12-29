"""The run controller draws, pins and inherits one reviewer order per PR (#760)."""

from __future__ import annotations

import importlib.util
import itertools
import json
import random
import shutil
import subprocess
import sys
import threading
from collections import Counter
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

if TYPE_CHECKING:
    from tests.controller_remote import ControllerRemote
else:
    remote_spec = importlib.util.spec_from_file_location(
        "controller_remote", Path(__file__).with_name("controller_remote.py")
    )
    assert remote_spec and remote_spec.loader
    remote_module = importlib.util.module_from_spec(remote_spec)
    remote_spec.loader.exec_module(remote_module)
    ControllerRemote = remote_module.ControllerRemote

ROOT = Path(__file__).resolve().parents[1]
HEAD = "a" * 40
BASE = "b" * 40
REPO = "example/repo"
pytestmark = pytest.mark.usefixtures("offline_github")


class NoDraw:
    """An RNG that fails the test if the controller draws again."""

    def randrange(self, _: int) -> int:
        raise AssertionError("the controller drew a second order")


@pytest.fixture
def controller(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> ModuleType:
    path = ROOT / ".codex/skills/critique/scripts/local-review-handoff.py"
    spec = importlib.util.spec_from_file_location("order_controller", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "_verify_signed_pr_history", lambda *_: None)
    monkeypatch.setattr(
        module, "_scope_signals", lambda *_: {"behaviour_commits": 0, "missing_patch_files": []}
    )
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("ACTIVELOOM_REVIEW_PROFILE", str(tmp_path / "review-profile.json"))
    monkeypatch.delenv("ACTIVELOOM_REVIEW_SILENT", raising=False)
    return module


def profile(tmp_path: Path, *assignments: str) -> None:
    helper = ROOT / ".codex/skills/review-setup/scripts/review-profile.py"
    target = tmp_path / "review-profile.json"
    target.unlink(missing_ok=True)
    subprocess.run(
        [sys.executable, "-I", str(helper), "init", "--accept-defaults",
         "order.deep=codex,claude,gemini", "order.lean=claude,codex", *assignments],
        env={"ACTIVELOOM_REVIEW_PROFILE": str(target), "PATH": "/usr/bin:/bin"},
        check=True, capture_output=True,
    )


class Remote:
    """The real controller over an offline PR whose comments a test controls."""

    def __init__(self, controller: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        self.controller = controller
        self.remote = ControllerRemote(controller, monkeypatch, tmp_path / "remote")
        self.authorization = tmp_path / "authorization.txt"
        self.authorization.write_text("Review the scoped change.")
        self.before_post: Any = None
        self.fail_posts = 0

        def post(repo: str, pr: int, marker: str, body: str, *, lifecycle_write: bool = False) -> tuple[int, bool]:
            assert lifecycle_write
            if self.before_post is not None:
                self.before_post()
            if self.fail_posts:
                self.fail_posts -= 1
                controller._fail("GitHub operation failed: connection reset")
            for row in self.remote.rows:
                if row["body"] == body:
                    return int(row["id"]), True
            comment_id = 20 + len(self.remote.rows)
            self.remote.rows.append({"id": comment_id, "body": body})
            return comment_id, False

        monkeypatch.setattr(controller, "_post_issue_comment", post)

    def start(self, capsys: pytest.CaptureFixture[str], *flags: str, tier: str = "deep") -> dict[str, Any]:
        args = self.controller._parser().parse_args([
            "start-run", "--repo", REPO, "--pr", "7", "--head", HEAD, "--base", BASE,
            "--tier", tier, "--authorization-file", str(self.authorization), *flags,
        ])
        capsys.readouterr()
        args.handler(args)
        result: dict[str, Any] = json.loads(capsys.readouterr().out)
        return result

    def end(self, run_id: str, outcome: str = "aborted") -> None:
        self.remote.rows.append({
            "id": 20 + len(self.remote.rows),
            "body": f"<!-- local-review-run-end:v1 id={run_id} outcome={outcome} head={HEAD} -->",
        })

    def records(self) -> list[dict[str, Any]]:
        rows = [{"user": {"login": self.remote.actor}, **row} for row in self.remote.rows]
        result: list[dict[str, Any]] = self.controller._run_records(rows)
        return result


@pytest.fixture
def remote(controller: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Remote:
    return Remote(controller, monkeypatch, tmp_path)


# Assignment ---------------------------------------------------------------


@pytest.mark.parametrize("participants", [["codex", "claude", "gemini"], ["claude", "codex"]])
def test_uniform_draw_reaches_every_order_within_ten_percent(
    controller: ModuleType, participants: list[str], capsys: pytest.CaptureFixture[str],
) -> None:
    rng = random.Random(760)
    draws = 6000
    orders: Counter[tuple[str, ...]] = Counter()
    cells: Counter[tuple[str, int]] = Counter()
    for _ in range(draws):
        sequence, mode, policy, reason = controller._assign_order(participants, "random", {}, rng)
        assert (mode, policy, reason) == ("random", "uniform-v1", "drawn")
        orders[tuple(sequence)] += 1
        cells.update((engine, slot) for slot, engine in enumerate(sequence))
    assert set(orders) == set(itertools.permutations(participants))
    expected = draws / len(participants)
    with capsys.disabled():
        print(f"\n{len(participants)} engines, {draws} seeded draws (expected {expected:.0f} per cell)")
        print("engine   " + " ".join(f"slot{slot + 1:>5}" for slot in range(len(participants))))
        for engine in participants:
            print(f"{engine:<8} " + " ".join(f"{cells[engine, slot]:>9}" for slot in range(len(participants))))
    for engine in participants:
        for slot in range(len(participants)):
            assert abs(cells[engine, slot] - expected) <= 0.1 * expected, (engine, slot)


def test_fixed_mode_keeps_the_configured_order(controller: ModuleType) -> None:
    assert controller._assign_order(["codex", "claude"], "fixed", {}, NoDraw()) == (
        ["codex", "claude"], "fixed", "none", "profile"
    )


def test_constrained_shapes_draw_among_legal_orders_or_block(controller: ModuleType) -> None:
    engines = ["codex", "claude", "gemini"]
    seen = {
        tuple(controller._assign_order(engines, "random", {"codex": 0}, random.Random(seed))[0])
        for seed in range(40)
    }
    assert seen == {("codex", "claude", "gemini"), ("codex", "gemini", "claude")}
    assert controller._assign_order(engines, "random", {"codex": 0, "claude": 1}, NoDraw()) == (
        ["codex", "claude", "gemini"], "fixed", "none", "constrained"
    )
    with pytest.raises(controller.HandoffError, match="no legal reviewer order"):
        controller._assign_order(engines, "random", {"codex": 0, "claude": 0}, NoDraw())
    assert controller._required_positions(engines) == {}


# Marker evidence ----------------------------------------------------------


SEQUENCE = "<!-- local-review-sequence:v1 engines=claude,codex -->\n\n"
RANDOM = "<!-- local-review-order:v1 mode=random policy=uniform-v1 reason=drawn excluded=gemini:unavailable -->"


def test_order_marker_is_parsed_beside_its_plan(controller: ModuleType) -> None:
    order = controller._content_order(SEQUENCE + RANDOM + "\n\nbody", ["claude", "codex"], "cycle")
    assert order["mode"] == "random" and order["excluded"] == ["gemini:unavailable"]
    assert controller._content_order(SEQUENCE + "body", ["claude", "codex"], "cycle") is None


@pytest.mark.parametrize(
    ("content", "sequence", "plan_mode"),
    [
        (SEQUENCE + RANDOM + "\n\n" + RANDOM + "\n\nbody", ["claude", "codex"], "cycle"),
        (SEQUENCE + "body\n" + RANDOM, ["claude", "codex"], "cycle"),
        (RANDOM + "\n\nbody", None, "cycle"),
        ("<!-- local-review-plan:v1 mode=chain engines=claude,codex -->\n\n" + RANDOM + "\n\nb",
         ["claude", "codex"], "chain"),
        (SEQUENCE + RANDOM.replace("gemini:unavailable", "codex:unavailable") + "\n\nb",
         ["claude", "codex"], "cycle"),
        (SEQUENCE + "<!-- local-review-order:v1 mode=fixed policy=none reason=single excluded=none -->\n\nb",
         ["claude", "codex"], "cycle"),
        (SEQUENCE + "<!-- local-review-order:v1 mode=explicit policy=none reason=named "
         "excluded=gemini:unavailable -->\n\nb", ["claude", "codex"], "cycle"),
        (SEQUENCE + "<!-- local-review-order:v1 mode=random policy=none reason=drawn excluded=none -->\n\nb",
         ["claude", "codex"], "cycle"),
    ],
)
def test_malformed_duplicate_or_conflicting_order_evidence_fails_closed(
    controller: ModuleType, content: str, sequence: list[str] | None, plan_mode: str,
) -> None:
    with pytest.raises(controller.HandoffError, match="order evidence"):
        controller._content_order(content, sequence, plan_mode)


# Caller contract ----------------------------------------------------------


def test_fresh_sequenced_start_requires_an_order_source(
    remote: Remote, capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(remote.controller.HandoffError, match="requires --order-source"):
        remote.start(capsys, "--cycle", "codex,claude")
    with pytest.raises(remote.controller.HandoffError, match="only with --order-source profile"):
        remote.start(capsys, "--order-source", "explicit", "--cycle", "codex,claude",
                     "--exclude", "gemini:unavailable")
    assert remote.remote.rows == []


def test_explicit_plans_run_as_named(
    remote: Remote, capsys: pytest.CaptureFixture[str],
) -> None:
    started = remote.start(capsys, "--order-source", "explicit", "--cycle", "claude,codex")
    assert started["sequence"] == ["claude", "codex"] == started["requested"]
    assert started["order"] == {"mode": "explicit", "policy": "none", "reason": "named", "excluded": []}
    assert remote.records()[0]["order"]["mode"] == "explicit"


def test_single_engine_chain_records_fixed_single(
    remote: Remote, capsys: pytest.CaptureFixture[str],
) -> None:
    started = remote.start(capsys, "--order-source", "explicit", "--chain", "codex")
    assert started["order"]["reason"] == "single" and started["order"]["mode"] == "fixed"
    assert "<!-- local-review-plan:v1 mode=chain engines=codex -->\n\n<!-- local-review-order:v1 " \
        "mode=fixed policy=none reason=single excluded=none -->" in remote.remote.rows[0]["body"]


def test_profile_fixed_order_and_exclusions(
    remote: Remote, capsys: pytest.CaptureFixture[str], tmp_path: Path,
) -> None:
    profile(tmp_path)
    started = remote.start(capsys, "--order-source", "profile", "--cycle", "codex,claude",
                           "--exclude", "gemini:policy-ineligible")
    assert started["sequence"] == ["codex", "claude"]
    assert started["order"] == {
        "mode": "fixed", "policy": "none", "reason": "profile", "excluded": ["gemini:policy-ineligible"],
    }


@pytest.mark.parametrize(
    ("flags", "message"),
    [
        (["--cycle", "codex,claude"], "every omitted engine needs --exclude"),
        (["--cycle", "claude,codex,gemini"], "reordering are refused"),
        (["--cycle", "codex,claude,claude"], "distinct"),
        (["--cycle", "codex,gemini", "--exclude", "claude:unavailable", "--exclude", "claude:unavailable"],
         "more than once"),
        (["--exclude", "codex:unavailable", "--exclude", "claude:authorship-ineligible"],
         "a review cycle needs two or three distinct engines"),
        (["--chain", "codex,claude"], "name a chain with --order-source explicit"),
    ],
)
def test_profile_source_refuses_unexplained_or_illegal_participation(
    remote: Remote, capsys: pytest.CaptureFixture[str], tmp_path: Path, flags: list[str], message: str,
) -> None:
    profile(tmp_path)
    with pytest.raises(remote.controller.HandoffError, match=message):
        remote.start(capsys, "--order-source", "profile", *flags)
    assert remote.remote.rows == []


def test_exclusion_reasons_are_allowlisted(
    remote: Remote, capsys: pytest.CaptureFixture[str], tmp_path: Path,
) -> None:
    with pytest.raises(SystemExit):
        remote.start(capsys, "--order-source", "profile", "--exclude", "gemini:slow")
    profile(tmp_path)
    with pytest.raises(remote.controller.HandoffError, match="does not hold"):
        remote.start(capsys, "--order-source", "profile", "--exclude", "gemini:unavailable", tier="lean")


# Draw, pin and inherit ----------------------------------------------------


def test_profile_random_draws_binds_and_announces_the_realized_order(
    remote: Remote, capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile(tmp_path, "order_mode.deep=random")
    monkeypatch.setattr(remote.controller, "_ORDER_RNG", SimpleNamespace(randrange=lambda n: n - 1))
    started = remote.start(capsys, "--order-source", "profile", "--trigger", "1",
                           "--cycle", "codex,claude,gemini")
    assert started["requested"] == ["codex", "claude", "gemini"]
    assert started["sequence"] == ["gemini", "claude", "codex"]
    assert started["order"]["mode"] == "random" and started["order"]["policy"] == "uniform-v1"
    body = remote.remote.rows[0]["body"]
    assert "engines=gemini,claude,codex -->\n\n<!-- local-review-order:v1 mode=random" in body
    assert "Gemini → Claude → Codex" in body
    record = remote.records()[0]
    assert record["sequence"] == ["gemini", "claude", "codex"] and record["order"]["reason"] == "drawn"

    # Replaying the identical start reuses the run; nothing is drawn again.
    monkeypatch.setattr(remote.controller, "_ORDER_RNG", NoDraw())
    replayed = remote.start(capsys, "--order-source", "profile", "--trigger", "1",
                            "--cycle", "codex,claude,gemini")
    assert replayed["replayed"] and replayed["run_id"] == started["run_id"]
    assert replayed["sequence"] == started["sequence"]


def test_restarts_inherit_the_pin_and_refuse_reshuffles(
    remote: Remote, capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile(tmp_path, "order_mode.deep=random")
    monkeypatch.setattr(remote.controller, "_ORDER_RNG", SimpleNamespace(randrange=lambda n: n - 1))
    first = remote.start(capsys, "--order-source", "profile")
    remote.end(first["run_id"])
    monkeypatch.setattr(remote.controller, "_ORDER_RNG", NoDraw())
    # A profile change mid-PR does not affect it.
    profile(tmp_path, "order_mode.deep=fixed")
    inherited = remote.start(capsys, "--restart")
    assert inherited["sequence"] == first["sequence"] and inherited["order"] == first["order"]
    remote.end(inherited["run_id"])
    again = remote.start(capsys, "--restart", "--order-source", "profile")
    assert again["sequence"] == first["sequence"] and again["order"]["mode"] == "random"
    remote.end(again["run_id"])
    with pytest.raises(remote.controller.HandoffError, match="reshuffling the same roster is refused"):
        remote.start(capsys, "--restart", "--order-source", "explicit", "--cycle", "codex,claude,gemini")
    with pytest.raises(remote.controller.HandoffError, match="reshuffling the same roster is refused"):
        remote.start(capsys, "--restart", "--order-source", "explicit", "--chain", "codex,claude,gemini,codex")
    with pytest.raises(remote.controller.HandoffError, match="participation changed"):
        remote.start(capsys, "--restart", "--order-source", "profile", "--exclude", "gemini:unavailable")
    changed = remote.start(capsys, "--restart", "--order-source", "explicit", "--cycle", "claude,codex")
    assert changed["order"]["mode"] == "explicit" and changed["sequence"] == ["claude", "codex"]
    assert remote.records()[-1]["supersedes"] == remote.records()[-2]["comment_id"]


def test_uncertain_publication_replays_the_reserved_order(
    remote: Remote, capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile(tmp_path, "order_mode.deep=random")
    calls: list[int] = []

    def once(n: int) -> int:
        calls.append(n)
        return 1

    monkeypatch.setattr(remote.controller, "_ORDER_RNG", SimpleNamespace(randrange=once))
    remote.fail_posts = 1
    with pytest.raises(remote.controller.HandoffError, match="connection reset"):
        remote.start(capsys, "--order-source", "profile")
    assert remote.remote.rows == []
    started = remote.start(capsys, "--order-source", "profile")
    assert calls == [6]
    assert started["sequence"] == list(list(itertools.permutations(["codex", "claude", "gemini"]))[1])


def test_pending_draw_rejects_conflicting_retries(
    remote: Remote, capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile(tmp_path, "order_mode.deep=random")
    flags = ("--order-source", "profile", "--exclude", "gemini:unavailable")
    monkeypatch.setattr(remote.controller, "_ORDER_RNG", SimpleNamespace(randrange=lambda n: n - 1))
    remote.fail_posts = 1
    with pytest.raises(remote.controller.HandoffError, match="connection reset"):
        remote.start(capsys, *flags)
    monkeypatch.setattr(remote.controller, "_ORDER_RNG", NoDraw())
    with pytest.raises(remote.controller.HandoffError, match="pending profile"):
        remote.start(capsys, "--order-source", "explicit", "--cycle", "codex,claude")
    with pytest.raises(remote.controller.HandoffError, match="pending profile"):
        remote.start(capsys)
    with pytest.raises(remote.controller.HandoffError, match="conflicts"):
        remote.start(capsys, *flags[:-1], "gemini:policy-ineligible")
    profile(tmp_path, "order_mode.deep=fixed")
    with pytest.raises(remote.controller.HandoffError, match="conflicts"):
        remote.start(capsys, *flags)
    assert remote.remote.rows == []
    profile(tmp_path, "order_mode.deep=random")
    assert remote.start(capsys, *flags)["sequence"] == ["claude", "codex"]


def reserve_unpublished(remote: Remote, capsys: pytest.CaptureFixture[str], tmp_path: Path,
                        monkeypatch: pytest.MonkeyPatch) -> None:
    """Draw `gemini,claude,codex`, then lose the publication."""
    profile(tmp_path, "order_mode.deep=random")
    monkeypatch.setattr(remote.controller, "_ORDER_RNG", SimpleNamespace(randrange=lambda n: n - 1))
    remote.fail_posts = 1
    with pytest.raises(remote.controller.HandoffError, match="connection reset"):
        remote.start(capsys, "--order-source", "profile")
    monkeypatch.setattr(remote.controller, "_ORDER_RNG", NoDraw())


@pytest.mark.parametrize("change", [
    ("--order-source", "profile", "--exclude", "gemini:unavailable"),
    ("--order-source", "explicit", "--cycle", "claude,codex"),
    ("--order-source", "explicit", "--cycle", "codex,claude,gemini"),
])
def test_every_refusal_of_an_unpublished_reservation_names_a_start_that_works(
    remote: Remote, capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    change: tuple[str, ...],
) -> None:
    reserve_unpublished(remote, capsys, tmp_path, monkeypatch)
    with pytest.raises(remote.controller.HandoffError) as refused:
        remote.start(capsys, *change)
    command = "--order-source explicit --cycle gemini,claude,codex"
    assert command in str(refused.value)
    assert remote.remote.rows == []
    started = remote.start(capsys, *command.split())
    assert started["sequence"] == ["gemini", "claude", "codex"]
    # The published run still says the order was drawn, not named.
    assert started["order"]["mode"] == "random" and started["order"]["reason"] == "drawn"


def test_profile_order_in_the_runners_flat_directory(
    controller: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    profile(tmp_path, "order_mode.deep=random")
    control = tmp_path / "control"
    control.mkdir()
    source = ROOT / ".codex/skills/critique/scripts"
    for name in ("local-review-handoff.py", "review-profile.py", "review-profile.defaults.json"):
        shutil.copyfile(source / name, control / name)
    monkeypatch.setattr(controller, "__file__", str(control / "local-review-handoff.py"))
    assert controller._profile_plan(REPO, "deep") == (["codex", "claude", "gemini"], "random")


@pytest.mark.parametrize("marker", ["damaged", "<!-- local-review-order:v1 mode=explicit policy=none reason=named excluded=none -->"])
def test_explicit_recovery_refuses_damaged_profile_evidence(
    remote: Remote, capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, marker: str,
) -> None:
    reserve_unpublished(remote, capsys, tmp_path, monkeypatch)
    path = remote.controller._order_store(REPO, 7) / "pr-7.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), "marker": marker}))
    with pytest.raises(remote.controller.HandoffError, match="malformed"):
        remote.start(capsys, "--order-source", "explicit", "--cycle", "gemini,claude,codex")
    assert remote.remote.rows == []


def test_a_changed_roster_replaces_an_unpublished_reservation_only_with_restart(
    remote: Remote, capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    reserve_unpublished(remote, capsys, tmp_path, monkeypatch)
    explicit = ("--order-source", "explicit", "--cycle")
    with pytest.raises(remote.controller.HandoffError, match="reordering a drawn roster is refused"):
        remote.start(capsys, *explicit, "codex,claude,gemini", "--restart")
    started = remote.start(capsys, *explicit, "claude,codex", "--restart")
    assert started["sequence"] == ["claude", "codex"]
    assert started["order"]["mode"] == "explicit"


@pytest.mark.parametrize("damage", ["{", "[]", "marker", "duplicate", "single"])
def test_restart_authority_replaces_a_damaged_reservation(
    remote: Remote, capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str,
) -> None:
    reserve_unpublished(remote, capsys, tmp_path, monkeypatch)
    path = remote.controller._order_store(REPO, 7) / "pr-7.json"
    explicit = ("--order-source", "explicit", "--cycle", "gemini,claude,codex")
    record = json.loads(path.read_text())
    if damage == "marker":
        record["marker"] = "damaged"
    elif damage == "duplicate":
        record["sequence"] = ["codex", "claude", "codex"]
        explicit = ("--order-source", "explicit", "--cycle", "codex,claude")
    elif damage == "single":
        record["sequence"] = ["codex"]
        explicit = ("--order-source", "explicit", "--chain", "codex")
    path.write_text(damage if damage in ("{", "[]") else json.dumps(record))
    with pytest.raises(remote.controller.HandoffError, match="--restart --order-source explicit"):
        remote.start(capsys, *explicit)
    started = remote.start(capsys, *explicit, "--restart")
    assert started["order"]["mode"] == ("fixed" if damage == "single" else "explicit")


def test_restart_authority_reorders_an_unpublished_fixed_order(
    remote: Remote, capsys: pytest.CaptureFixture[str], tmp_path: Path,
) -> None:
    profile(tmp_path, "order_mode.deep=fixed")
    remote.fail_posts = 1
    with pytest.raises(remote.controller.HandoffError, match="connection reset"):
        remote.start(capsys, "--order-source", "profile")
    explicit = ("--order-source", "explicit", "--cycle", "gemini,claude,codex")
    with pytest.raises(remote.controller.HandoffError, match="needs restart authority"):
        remote.start(capsys, *explicit)
    assert remote.start(capsys, *explicit, "--restart")["sequence"] == ["gemini", "claude", "codex"]


def test_public_reservations_preserve_repository_boundaries(controller: ModuleType) -> None:
    participants = ["codex", "claude"]
    for repo in ("a-b/c", "a/b-c"):
        controller._reserve_order(repo, 7, participants, lambda name=repo: (participants, name))
    for repo in ("a-b/c", "a/b-c"):
        assert controller._reserve_order(repo, 7, participants, NoDraw)[1] == repo
    controller._reserve_order("Example/Repo", 8, participants, lambda: (participants, "mixed-case"))
    assert controller._reserve_order("example/repo", 8, participants, NoDraw)[1] == "mixed-case"


def test_same_host_concurrent_starts_commit_one_order(
    controller: ModuleType,
) -> None:
    barrier = threading.Barrier(8)
    results: list[tuple[list[str], str]] = []
    errors: list[BaseException] = []

    def worker(index: int) -> None:
        def draw() -> tuple[list[str], str]:
            return (["codex", "claude"] if index % 2 else ["claude", "codex"]), f"marker-{index}"

        try:
            barrier.wait()
            results.append(controller._reserve_order(REPO, 7, ["claude", "codex"], draw))
        except BaseException as error:  # noqa: BLE001 - surfaced below
            errors.append(error)

    threads = [threading.Thread(target=worker, args=(index,)) for index in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert not errors and len(results) == 8
    assert len({(tuple(sequence), marker) for sequence, marker in results}) == 1
    with pytest.raises(controller.HandoffError, match="names other participants"):
        controller._reserve_order(REPO, 7, ["claude", "gemini"], lambda: pytest.fail("redrew"))


def test_cross_machine_race_fails_closed_and_never_redraws(
    remote: Remote, capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile(tmp_path, "order_mode.deep=random")
    controller = remote.controller
    other = "<!-- local-review-sequence:v1 engines=codex,claude,gemini -->\n\n" \
        "<!-- local-review-order:v1 mode=random policy=uniform-v1 reason=drawn excluded=none -->\n\nother host"
    other_id = controller._run_digest(tier="deep", max_rounds=4, base=BASE, start_head=HEAD,
                                      supersedes=None, content=other)
    competing = {"id": 15, "body": f"<!-- local-review-run:v1 id={other_id} tier=deep max-rounds=4 "
                 f"base={BASE} start-head={HEAD} supersedes=none content-sha256={other_id} -->\n{other}"}

    def other_machine_publishes() -> None:
        remote.before_post = None
        remote.remote.rows.append(competing)

    remote.before_post = other_machine_publishes
    monkeypatch.setattr(controller, "_ORDER_RNG", SimpleNamespace(randrange=lambda n: n - 1))
    with pytest.raises(controller.HandoffError, match="competing run .* never redrawn"):
        remote.start(capsys, "--order-source", "profile")
    monkeypatch.setattr(controller, "_ORDER_RNG", NoDraw())
    with pytest.raises(controller.HandoffError):
        remote.start(capsys, "--order-source", "profile")


def test_silent_stores_reserve_in_isolation(
    controller: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    public = controller._order_store(REPO, 7)
    assert public == tmp_path / "state" / "activeloom" / "review-order" / "example%2Frepo"
    monkeypatch.setattr(controller, "SILENT_SCOPE", (REPO, 7))
    stores = []
    for name in ("first-clone", "second-clone"):
        monkeypatch.setenv("ACTIVELOOM_SILENT_ROOT", str(tmp_path / name))
        stores.append(controller._order_store(REPO, 7))
        controller._reserve_order(REPO, 7, ["claude", "codex"],
                                  lambda name=name: (["claude", "codex"], name))
    assert stores[0] == tmp_path / "first-clone" / "example-repo-7" / "order"
    assert stores[0] != stores[1] and not public.exists()
    monkeypatch.setenv("ACTIVELOOM_SILENT_ROOT", str(tmp_path / "first-clone"))
    assert controller._reserve_order(REPO, 7, ["claude", "codex"], NoDraw)[1] == "first-clone"


def test_owner_transition_inherits_the_source_runs_order(
    controller: ModuleType, monkeypatch: pytest.MonkeyPatch,
) -> None:
    content = SEQUENCE + RANDOM + "\n\nprior run"
    run_id = controller._run_digest(tier="deep", max_rounds=4, base=BASE, start_head=HEAD,
                                    supersedes=None, content=content)
    row = {"id": 30, "user": {"login": "old-actor"},
           "body": f"<!-- local-review-run:v1 id={run_id} tier=deep max-rounds=4 base={BASE} "
                   f"start-head={HEAD} supersedes=none content-sha256={run_id} -->\n{content}"}
    monkeypatch.setattr(controller, "_pr_comments", lambda *_: [row])
    source: dict[str, Any] = {"commentId": 30, "actor": "old-actor", "id": run_id}
    lifecycle: dict[str, Any] = {"state": "transitioned", "run": source}
    pinned = controller._pinned_run(REPO, 7, lifecycle, None)
    assert pinned["sequence"] == ["claude", "codex"] and pinned["order"]["mode"] == "random"
    forged: dict[str, Any] = {"state": "transitioned", "run": {**source, "actor": "someone-else"}}
    missing = controller._pinned_run(REPO, 7, forged, None)
    assert missing["unrecoverable"]
    # An earlier profile reservation on this host must not deadlock explicit recovery.
    controller._reserve_order(REPO, 7, ["claude", "codex"], lambda: (["claude", "codex"], RANDOM))
    for source_name in (None, "profile"):
        args = SimpleNamespace(repo=REPO, pr=7, tier="deep", order_source=source_name)
        with pytest.raises(controller.HandoffError, match="cannot be recovered"):
            controller._resolve_order(args, None, "cycle", missing, False)
    args = SimpleNamespace(repo=REPO, pr=7, tier="deep", order_source="explicit")
    assert controller._resolve_order(args, "codex,claude", "cycle", missing, False)[0] == "codex,claude"


def test_prepublication_validation_failure_does_not_reserve_or_deadlock(
    remote: Remote, capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile(tmp_path, "order_mode.deep=random", "order_mode.lean=random")
    monkeypatch.setattr(remote.controller, "_ORDER_RNG", NoDraw())
    # Mismatched tier/trigger fails before reserving, so the 2-engine lean order
    # is never written and cannot deadlock the corrected 3-engine deep start.
    with pytest.raises(remote.controller.HandoffError, match="must match the resolved tier"):
        remote.start(capsys, "--order-source", "profile", "--trigger", "3", tier="lean")
    assert not (remote.controller._order_store(REPO, 7) / "pr-7.json").exists()
    # A scope checkpoint refusal also leaves no reservation behind.
    monkeypatch.setattr(
        remote.controller, "_scope_signals", lambda *_: {"behaviour_commits": 10, "missing_patch_files": []}
    )
    with pytest.raises(remote.controller.HandoffError, match="scope checkpoint"):
        remote.start(capsys, "--order-source", "profile", "--trigger", "3", tier="deep")
    assert not (remote.controller._order_store(REPO, 7) / "pr-7.json").exists()
    monkeypatch.setattr(
        remote.controller, "_scope_signals", lambda *_: {"behaviour_commits": 0, "missing_patch_files": []}
    )
    monkeypatch.setattr(remote.controller, "_ORDER_RNG", SimpleNamespace(randrange=lambda n: n - 1))
    started = remote.start(capsys, "--order-source", "profile", "--trigger", "3", tier="deep")
    assert started["sequence"] == ["gemini", "claude", "codex"]


@pytest.mark.parametrize(("marker", "plan"), [
    ("<!-- local-review-order:v1 mode=random policy=bad reason=drawn excluded=none -->", "claude,codex"),
    ("<!-- local-review-order:v1 mode=random policy=bad reason=drawn excluded=none -->", "codex,claude"),
    ("garbage mode=random text", "claude,codex"),
    ("<!-- local-review-order:v1 mode=fixed policy=none reason=profile excluded=claude:unavailable -->", "claude,codex"),
])
def test_damaged_reservation_marker_is_replaceable_with_restart(
    remote: Remote, marker: str, plan: str,
) -> None:
    store = remote.controller._order_store(REPO, 7)
    store.mkdir(parents=True, exist_ok=True)
    (store / "pr-7.json").write_text(
        json.dumps({"version": 1, "repo": REPO, "pr": 7, "sequence": ["claude", "codex"], "marker": marker}),
        encoding="utf-8",
    )
    args = SimpleNamespace(repo=REPO, pr=7, tier="deep", order_source="explicit", exclude=[], restart=False)
    with pytest.raises(remote.controller.HandoffError, match="malformed profile order reservation"):
        remote.controller._plan_order(args, plan, "cycle", None, False)
    args.restart = True
    realized, mode, new_marker, _, _ = remote.controller._plan_order(args, plan, "cycle", None, False)
    assert (realized, mode) == (plan, "cycle")
    assert new_marker is not None and "mode=explicit" in new_marker
