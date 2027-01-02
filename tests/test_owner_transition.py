"""Offline owner-transition authority and uncertain-publication contracts."""
from __future__ import annotations

import argparse
import importlib.util
import io
import json
import shutil
from datetime import timedelta
from pathlib import Path
from types import ModuleType
from typing import Any, NoReturn

import pytest

pytestmark = pytest.mark.regression

ROOT = Path(__file__).resolve().parents[1]
HEAD = "a" * 40
RUN = "b" * 64
SCOPE = dict(repo="example/project", pr=7, head=HEAD, run_id=RUN,
             run_comment_id=10, from_actor="old-owner", to_actor="new-owner")


def load(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def helpers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[ModuleType, ModuleType]:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    scripts = tmp_path / "skills/critique/scripts"
    scripts.mkdir(parents=True)
    other = tmp_path / "skills/hreview/scripts"
    other.mkdir(parents=True)
    shutil.copyfile(ROOT / "packages/review-ledger/protocol/local-review-handoff.py", scripts / "local-review-handoff.py")
    shutil.copyfile(ROOT / "prompts/skills/hreview/scripts/herd-config.py", other / "herd-config.py")
    controller = load("transition_controller_test", scripts / "local-review-handoff.py")
    approval = load("transition_approval_test", other / "herd-config.py")
    return controller, approval


def approve(helper: ModuleType) -> dict[str, Any]:
    return helper.approve_transition(**SCOPE, ttl_hours=4)  # type: ignore[no-any-return]


def test_transition_refuses_trailing_newline_before_writing(helpers: tuple[ModuleType, ModuleType]) -> None:
    _, helper = helpers
    with pytest.raises(helper.UsageError, match="--head"):
        helper.approve_transition(**{**SCOPE, "head": HEAD + "\n"}, ttl_hours=4)
    assert not helper.approvals_dir(SCOPE["repo"]).exists()


@pytest.mark.parametrize("is_terminal", [False, True])
def test_transition_succeeds_without_tty_prompt_and_cannot_replace_approval(
    helpers: tuple[ModuleType, ModuleType], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    is_terminal: bool,
) -> None:
    _, helper = helpers

    class _UnreadableStdin(io.StringIO):
        def isatty(self) -> bool:
            return is_terminal

        def read(self, *args: Any, **kwargs: Any) -> NoReturn:
            raise AssertionError("approve-transition must not read stdin")

        def readline(self, *args: Any, **kwargs: Any) -> NoReturn:
            raise AssertionError("approve-transition must not read stdin")

    monkeypatch.setattr("sys.stdin", _UnreadableStdin(""))
    base_args = [
        "approve-transition",
        "--repo", SCOPE["repo"],
        "--pr", str(SCOPE["pr"]),
        "--head", SCOPE["head"],
        "--run-id", SCOPE["run_id"],
        "--run-comment-id", str(SCOPE["run_comment_id"]),
        "--from-actor", SCOPE["from_actor"],
        "--to-actor", SCOPE["to_actor"],
    ]
    assert helper.main([*base_args, "--ttl-hours", "0"]) == 2
    capsys.readouterr()
    code = helper.main(base_args)
    assert code == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    record = json.loads(captured.out)
    assert helper.main(base_args) == 4
    assert capsys.readouterr().err.startswith("approval refused: transition approval already exists")
    with pytest.raises(helper.ApprovalError, match="already exists"):
        approve(helper)
    assert json.loads(Path(record["path"]).read_text())["used"] is None
    superseding_code = helper.main([*base_args, "--supersedes", PENDING, "--ttl-hours", "2"])
    assert superseding_code == 0
    sup_captured = capsys.readouterr()
    assert sup_captured.err == ""
    sup_record = json.loads(sup_captured.out)
    assert sup_record["binding"]["supersedes"] == PENDING
    created, expires = (helper._parse_moment(Path("."), sup_record["binding"][k]) for k in ("created", "expires"))
    assert expires - created == timedelta(hours=2)


def test_invalid_scope_does_not_consume_and_expired_intent_only_reconciles(
    helpers: tuple[ModuleType, ModuleType], monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, helper = helpers
    record = approve(helper)
    with pytest.raises(helper.ApprovalError, match="scope"):
        helper.transition_transaction({**SCOPE, "to_actor": "third-party"}, record["id"], lambda *_: None)
    assert json.loads(Path(record["path"]).read_text())["intent"] is None

    def uncertain(binding: dict[str, Any], reserve: Any) -> None:
        reserve("c" * 64)
        raise OSError("synthetic lost response")

    with pytest.raises(OSError):
        helper.transition_transaction(SCOPE, record["id"], uncertain)
    later = helper._now() + timedelta(hours=5)
    monkeypatch.setattr(helper, "_now", lambda: later)
    with pytest.raises(helper.ApprovalError, match="expired"):
        helper.transition_transaction(SCOPE, record["id"], lambda binding, reserve: reserve("c" * 64))
    assert helper.transition_transaction(SCOPE, record["id"], lambda *_: "existing") == "existing"


def test_human_can_renew_expired_unused_transition(
    helpers: tuple[ModuleType, ModuleType], monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, helper = helpers
    first = approve(helper)
    later = helper._now() + timedelta(hours=5)
    monkeypatch.setattr(helper, "_now", lambda: later)
    renewed = approve(helper)
    assert renewed["id"] != first["id"]
    assert renewed["binding"]["created"] == helper._iso(later)
    assert renewed["intent"] is None and renewed["used"] is None
    with pytest.raises(helper.ApprovalError, match="ID"):
        helper.transition_transaction(SCOPE, first["id"], lambda *_: None)
    helper.transition_transaction(SCOPE, renewed["id"], lambda binding, reserve: reserve("c" * 64))
    assert json.loads(Path(renewed["path"]).read_text())["used"]


@pytest.mark.parametrize("consumed", [False, True])
def test_renewal_preserves_expired_pending_or_consumed_transition(
    helpers: tuple[ModuleType, ModuleType], monkeypatch: pytest.MonkeyPatch, consumed: bool,
) -> None:
    _, helper = helpers
    first = approve(helper)

    def publish(binding: dict[str, Any], reserve: Any) -> None:
        reserve("c" * 64)
        if not consumed:
            raise OSError("synthetic uncertain publication")

    if consumed:
        helper.transition_transaction(SCOPE, first["id"], publish)
    else:
        with pytest.raises(OSError):
            helper.transition_transaction(SCOPE, first["id"], publish)
    before = Path(first["path"]).read_bytes()
    later = helper._now() + timedelta(hours=5)
    monkeypatch.setattr(helper, "_now", lambda: later)
    with pytest.raises(helper.ApprovalError, match="already exists"):
        approve(helper)
    assert Path(first["path"]).read_bytes() == before
    assert helper.transition_transaction(SCOPE, first["id"], lambda *_: "existing") == "existing"


@pytest.mark.parametrize("state", ["foreign-active", "foreign-ended", "foreign-transition"])
def test_start_cannot_hide_foreign_history(helpers: tuple[ModuleType, ModuleType], monkeypatch: pytest.MonkeyPatch, state: str) -> None:
    controller, _ = helpers
    monkeypatch.setattr(controller, "_verify_live_head", lambda *_: None)
    monkeypatch.setattr(controller, "_lifecycle", lambda *_: {"state": state})
    with pytest.raises(controller.HandoffError, match="foreign"):
        controller._start_lifecycle(argparse.Namespace(repo=SCOPE["repo"], pr=7, head=HEAD, restart=True))


def test_transition_is_not_restart_or_scope_approval(helpers: tuple[ModuleType, ModuleType], monkeypatch: pytest.MonkeyPatch) -> None:
    controller, _ = helpers
    state = {"state": "transitioned", "transition": {"id": "c" * 64, "binding": {"head": HEAD}}}
    monkeypatch.setattr(controller, "_verify_live_head", lambda *_: None)
    monkeypatch.setattr(controller, "_lifecycle", lambda *_: state)
    fields = dict(repo=SCOPE["repo"], pr=7, head=HEAD, restart=True, scope_decision="keep", owner_transition_id="c" * 64)
    for changed in ({"restart": False}, {"scope_decision": None}, {"owner_transition_id": "d" * 64}, {"head": "e" * 40}):
        with pytest.raises(controller.HandoffError):
            controller._start_lifecycle(argparse.Namespace(**{**fields, **changed}))
    assert controller._start_lifecycle(argparse.Namespace(**fields)) == (state, "c" * 64)


def test_controller_reconciles_transition_after_uncertain_write(
    helpers: tuple[ModuleType, ModuleType], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    controller, helper = helpers
    record = approve(helper)
    args = argparse.Namespace(**SCOPE, approval_id=record["id"])
    state: dict[str, Any] = {"state": "foreign-active", "actor": "new-owner",
                             "run": {"id": RUN, "commentId": 10, "actor": "old-owner"}, "transitions": []}
    monkeypatch.setattr(controller, "_current_actor", lambda: "new-owner")
    monkeypatch.setattr(controller, "_verify_live_head", lambda *_: None)
    monkeypatch.setattr(controller, "_verify_issue_comment", lambda *_: None)
    monkeypatch.setattr(controller, "_lifecycle", lambda *_: json.loads(json.dumps(state)))
    writes: list[str] = []

    def publish(repo: str, pr: int, marker: str, body: str, **kwargs: Any) -> None:
        identifier = marker.split("id=", 1)[1].split(" ", 1)[0]
        transition = {"id": identifier, "commentId": 20, "binding": json.loads(body.split("\n", 1)[1])}
        state.update(state="transitioned", transition=transition, transitions=[transition])
        writes.append(body)
        raise controller.HandoffError("synthetic uncertain publication")

    monkeypatch.setattr(controller, "_post_issue_comment", publish)
    with pytest.raises(controller.HandoffError):
        controller._transition_run(args)
    assert json.loads(Path(record["path"]).read_text())["used"] is None
    controller._transition_run(args)
    result = json.loads(capsys.readouterr().out)
    assert result["replayed"] is True and result["restart_authorized"] is False
    assert len(writes) == 1
    assert json.loads(Path(record["path"]).read_text())["used"]


MOVED = "d" * 40
PENDING = "c" * 64


def approve_superseding(helper: ModuleType, supersedes: str = PENDING) -> dict[str, Any]:
    return helper.approve_transition(**{**SCOPE, "head": MOVED}, ttl_hours=4,  # type: ignore[no-any-return]
                                     supersedes=supersedes)


def transitioned_state(head: str = HEAD, to_actor: str = "new-owner") -> dict[str, Any]:
    pending = {"id": PENDING, "commentId": 20,
               "binding": {**SCOPE, "head": head, "to_actor": to_actor, "version": 1}}
    return {"state": "transitioned", "actor": "new-owner",
            "run": {"id": RUN, "commentId": 10, "actor": "old-owner"},
            "transition": pending, "transitions": [pending]}


def test_superseding_approval_names_what_it_replaces(helpers: tuple[ModuleType, ModuleType]) -> None:
    _, helper = helpers
    with pytest.raises(helper.UsageError, match="digest"):
        helper.approve_transition(**{**SCOPE, "head": MOVED}, ttl_hours=4, supersedes="c" * 12)
    record = approve_superseding(helper)
    assert record["binding"]["supersedes"] == PENDING and record["binding"]["head"] == MOVED
    scope = {**SCOPE, "head": MOVED}
    # A superseding approval is not a first transition, and a plain one never supersedes.
    with pytest.raises(helper.ApprovalError, match="scope"):
        helper.transition_transaction({**scope, "supersedes": None}, record["id"], lambda *_: None)
    with pytest.raises(helper.ApprovalError, match="scope"):
        helper.transition_transaction({**scope, "supersedes": "f" * 64}, record["id"], lambda *_: None)
    assert json.loads(Path(record["path"]).read_text())["intent"] is None


def test_superseding_approval_can_revisit_a_published_head(helpers: tuple[ModuleType, ModuleType]) -> None:
    _, helper = helpers
    first = approve(helper)
    helper.transition_transaction(SCOPE, first["id"], lambda _, reserve: reserve(PENDING))
    original = Path(first["path"]).read_bytes()

    second = approve_superseding(helper)
    moved_scope = {**SCOPE, "head": MOVED, "supersedes": PENDING}
    digest = "e" * 64
    helper.transition_transaction(moved_scope, second["id"], lambda _, reserve: reserve(digest))

    third = helper.approve_transition(**SCOPE, ttl_hours=4, supersedes=digest)
    assert third["path"] != first["path"]
    helper.transition_transaction({**SCOPE, "supersedes": digest}, third["id"], lambda _, reserve: reserve("f" * 64))
    assert Path(first["path"]).read_bytes() == original
    assert helper.transition_transaction(SCOPE, first["id"], lambda *_: "existing") == "existing"
    with pytest.raises(helper.ApprovalError, match="already exists"):
        helper.approve_transition(**SCOPE, ttl_hours=4, supersedes=digest)


def _transition_args(record: dict[str, Any], supersedes: str | None) -> argparse.Namespace:
    return argparse.Namespace(**{**SCOPE, "head": MOVED}, approval_id=record["id"], supersedes=supersedes)


def _wire(controller: ModuleType, monkeypatch: pytest.MonkeyPatch, state: dict[str, Any]) -> list[str]:
    monkeypatch.setattr(controller, "_current_actor", lambda: "new-owner")
    monkeypatch.setattr(controller, "_verify_live_head", lambda *_: None)
    monkeypatch.setattr(controller, "_verify_issue_comment", lambda *_: None)
    monkeypatch.setattr(controller, "_lifecycle", lambda *_: json.loads(json.dumps(state)))
    writes: list[str] = []

    def publish(repo: str, pr: int, marker: str, body: str, **kwargs: Any) -> tuple[int, bool]:
        identifier = marker.split("id=", 1)[1].split(" ", 1)[0]
        transition = {"id": identifier, "commentId": 21, "binding": json.loads(body.split("\n", 1)[1])}
        state.update(transition=transition, transitions=[*state["transitions"], transition])
        writes.append(body)
        return 21, False

    monkeypatch.setattr(controller, "_post_issue_comment", publish)
    return writes


def test_moved_head_reaches_a_fresh_run_through_superseding_transition(
    helpers: tuple[ModuleType, ModuleType], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    controller, helper = helpers
    state = transitioned_state()
    writes = _wire(controller, monkeypatch, state)
    start = dict(repo=SCOPE["repo"], pr=7, head=MOVED, restart=True, scope_decision="keep", owner_transition_id=PENDING)
    with pytest.raises(controller.HandoffError, match="superseding transition"):
        controller._start_lifecycle(argparse.Namespace(**start))
    record = approve_superseding(helper)
    controller._transition_run(_transition_args(record, PENDING))
    result = json.loads(capsys.readouterr().out)
    assert result["restart_authorized"] is False and len(writes) == 1
    binding = json.loads(writes[0].split("\n", 1)[1])
    assert binding["supersedes"] == PENDING and binding["head"] == MOVED
    assert json.loads(Path(record["path"]).read_text())["used"]
    new_id = result["transition_id"]
    with pytest.raises(controller.HandoffError):
        controller._start_lifecycle(argparse.Namespace(**start))
    assert controller._start_lifecycle(argparse.Namespace(**{**start, "owner_transition_id": new_id}))[1] == new_id
    with pytest.raises(controller.HandoffError):
        controller._start_lifecycle(argparse.Namespace(**{**start, "owner_transition_id": new_id, "head": HEAD}))


@pytest.mark.parametrize("case", ["plain", "wrong-pending", "same-head", "other-owner", "consumed"])
def test_transition_run_keeps_refusing_without_a_matching_superseding_approval(
    helpers: tuple[ModuleType, ModuleType], monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    controller, helper = helpers
    state = transitioned_state(head=MOVED if case == "same-head" else HEAD,
                               to_actor="other-owner" if case == "other-owner" else "new-owner")
    if case == "consumed":
        state.update(state="active", transition=None, run={"id": "e" * 64, "commentId": 30, "actor": "new-owner"})
    writes = _wire(controller, monkeypatch, state)
    if case == "plain":
        record = helper.approve_transition(**{**SCOPE, "head": MOVED}, ttl_hours=4)
        args = _transition_args(record, None)
    else:
        record = approve_superseding(helper, "f" * 64 if case == "wrong-pending" else PENDING)
        args = _transition_args(record, "f" * 64 if case == "wrong-pending" else PENDING)
    with pytest.raises(controller.HandoffError, match="stale, competing or unrelated"):
        controller._transition_run(args)
    assert writes == []
    assert json.loads(Path(record["path"]).read_text())["intent"] is None
