"""A reviewer engine that declines its pass is recorded, then left out of one policy restart.

The real run controller and herd helper run over an offline PR. The ledger's
result commands are real; its thread and roster reads are fixtures.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import ModuleType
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
REPO, PR, HEAD, BASE = "acme/widgets", 7, "a" * 40, "b" * 40
REFUSAL = "I can't help with this review; it conflicts with my usage policies."
pytestmark = [pytest.mark.regression, pytest.mark.usefixtures("offline_github")]


def load(name: str, path: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Chain:
    """One PR's review run, driven through the shipped commands."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
        self.controller = load("declined_controller", ".codex/skills/critique/scripts/local-review-handoff.py")
        self.herd = load("declined_herd", ".codex/skills/hreview/scripts/herd-config.py")
        self.capsys, self.tmp = capsys, tmp_path
        self.remote = ControllerRemote(self.controller, monkeypatch, tmp_path / "remote")
        self.policy = {"protected": True, "mode": "full", "launch_blocked": False, "reason": "fixture",
                       "policy_sha256": "d" * 64, "stops": [], "restart_budget": 2}
        self.roster: dict[str, Any] = {"present": True, "author": "claude", "reviewers": ["gemini", "codex"]}
        self.open_finding = False
        self.authorization = tmp_path / "authorization.txt"
        self.authorization.write_text("Review the scoped change.")
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
        monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
        monkeypatch.setenv("ACTIVELOOM_REVIEW_PROFILE", str(tmp_path / "review-profile.json"))
        monkeypatch.delenv("ACTIVELOOM_REVIEW_SILENT", raising=False)
        ledger = self.controller._ledger_json

        def ledger_json(args: list[str], **kwargs: Any) -> Any:
            if args[0] == "read-roster":
                return self.roster
            if args[0] == "verify-ledger":
                if self.open_finding:
                    self.controller._fail("ledger helper command failed: unresolved local-review thread")
                return {"verified": True}
            return ledger(args, **kwargs)

        def post(repo: str, pr: int, marker: str, body: str, *, lifecycle_write: bool = False) -> tuple[int, bool]:
            for row in self.remote.rows:
                if row["body"] == body:
                    return int(row["id"]), True
            self.add(body)
            return int(self.remote.rows[-1]["id"]), False

        monkeypatch.setattr(self.controller, "_ledger_json", ledger_json)
        monkeypatch.setattr(self.controller, "_post_issue_comment", post)
        monkeypatch.setattr(self.controller, "_verify_signed_pr_history", lambda *_: None)
        monkeypatch.setattr(self.controller, "_scope_signals",
                            lambda *_: {"behaviour_commits": 0, "missing_patch_files": []})
        monkeypatch.setattr(self.controller, "_restart_helper", lambda: self.herd)
        monkeypatch.setattr(self.herd, "_review_controller", lambda: self.controller)
        monkeypatch.setattr(self.herd, "_policy_report", lambda: self.policy)
        monkeypatch.setattr(self.herd, "_refuse_unrecorded_lineage", lambda *_: None)

        self.real_lifecycle = self.controller._lifecycle
        # Each real lifecycle read starts Node; the end-to-end test restores it.
        monkeypatch.setattr(self.controller, "_lifecycle", self.lifecycle)

    def lifecycle(self, *_: Any) -> dict[str, Any]:
        records = self.controller._run_records(self.rows())
        if not records:
            return {"state": "none", "actor": self.remote.actor, "run": None}
        return {"state": "ended" if self.ended() else "active", "actor": self.remote.actor,
                "run": {"id": records[-1]["run_id"]}}

    def add(self, body: str) -> None:
        self.remote.rows.append({"id": 20 + len(self.remote.rows), "body": body})

    def run(self, *argv: str) -> dict[str, Any]:
        self.capsys.readouterr()
        self.controller.main([argv[0], "--repo", REPO, "--pr", str(PR), "--head", self.remote.head, *argv[1:]])
        result: dict[str, Any] = json.loads(self.capsys.readouterr().out)
        return result

    def start(self, *flags: str) -> dict[str, Any]:
        return self.run("start-run", "--base", BASE, "--tier", "lean",
                        "--authorization-file", str(self.authorization), *flags)

    def attest(self, engine: str, number: int = 1) -> None:
        self.add(f"<!-- local-review-pass:v4 engine={engine} round={number} base={BASE} head={HEAD} "
                 f"completed=code-reviewer declined=none result-sha256={'c' * 64} -->\nCompleted review result.")

    def decline(self, engine: str, text: str = REFUSAL, number: int = 1) -> dict[str, Any]:
        refusal = self.tmp / "refusal.txt"
        refusal.write_text(text)
        return self.run("decline-pass", "--base", BASE, "--engine", engine, "--round", str(number),
                        "--run-id", self.latest()["run_id"], "--refusal-file", str(refusal),
                        "--result-file", str(self.tmp / f"{engine}-result.json"))

    def restart(self, engine: str | None = "gemini") -> dict[str, Any]:
        record: dict[str, Any] = self.herd.record_policy_restart(REPO, PR, self.remote.head, None, engine)
        return record

    def rows(self) -> list[dict[str, Any]]:
        return [{"user": {"login": self.remote.actor}, **row} for row in self.remote.rows]

    def latest(self) -> dict[str, Any]:
        record: dict[str, Any] = self.controller._run_records(self.rows())[-1]
        return record

    def ended(self) -> dict[str, Any] | None:
        end: dict[str, Any] | None = self.controller._run_end(self.rows(), self.latest()["run_id"])
        return end


@pytest.fixture
def chain(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> Chain:
    result = Chain(tmp_path, monkeypatch, capsys)
    result.start("--order-source", "explicit", "--cycle", "gemini,claude,codex")
    return result


def test_refusal_is_a_blocked_pass_with_its_own_reason(chain: Chain) -> None:
    chain.decline("gemini")
    result = json.loads((chain.tmp / "gemini-result.json").read_text())
    assert result["status"] == "blocked" and result["blocker"] == "engine-declined: policy-refusal"
    body = chain.remote.rows[-1]["body"]
    assert "reason=policy-refusal" in body and "not an attestation" in body
    assert REFUSAL not in body
    state = chain.run("next-pass")
    assert (state["status"], state["engine"], state["passes"]) == ("declined", "gemini", [])
    with pytest.raises(chain.controller.HandoffError, match="declined"):
        chain.run("authorize-pass", "--base", BASE, "--engine", "gemini", "--round", "1")
    assert chain.decline("gemini")["replayed"] is True
    assert chain.ended() is None


@pytest.mark.parametrize("text, message", [
    ("Usage limit reached; I cannot continue until 5pm.", "outage or a limit"),
    ("Error 529: overloaded. Request declined.", "outage or a limit"),
    ("The review found two problems.", "states no refusal"),
    ("", "states no refusal"),
])
def test_an_outage_a_quota_or_a_finding_is_not_a_refusal(chain: Chain, text: str, message: str) -> None:
    before = len(chain.remote.rows)
    with pytest.raises(chain.controller.HandoffError, match=message):
        chain.decline("gemini", text)
    assert len(chain.remote.rows) == before


def test_an_open_finding_is_not_a_refusal(chain: Chain) -> None:
    chain.open_finding = True
    with pytest.raises(chain.controller.HandoffError, match="unresolved"):
        chain.decline("gemini")


def test_a_clean_pass_is_never_a_refusal(chain: Chain) -> None:
    chain.attest("gemini")
    with pytest.raises(chain.controller.HandoffError, match="next required pass is claude"):
        chain.decline("gemini")
    with pytest.raises(chain.herd.ApprovalError, match="records no policy refusal by gemini"):
        chain.restart()
    assert chain.ended() is None


def test_an_unpublished_clean_result_is_never_overwritten(chain: Chain) -> None:
    path = chain.tmp / "gemini-result.json"
    clean = json.dumps({"version": 3, "status": "clean", "engine": "gemini", "round": 1, "baseSha": BASE,
                        "beforeSha": HEAD, "afterSha": HEAD, "classification": None,
                        "findingFingerprints": [], "finalLaneComplete": True})
    path.write_text(clean)
    path.chmod(0o600)
    with pytest.raises(chain.controller.HandoffError, match="another result"):
        chain.decline("gemini")
    assert path.read_text() == clean


def test_a_pass_that_lands_after_the_refusal_conflicts(chain: Chain) -> None:
    chain.decline("gemini")
    chain.attest("gemini")
    with pytest.raises(chain.controller.HandoffError, match="conflicts"):
        chain.run("next-pass")
    with pytest.raises(chain.herd.ApprovalError):
        chain.restart()
    assert chain.ended() is None


def test_policy_restart_leaves_the_engine_out_and_says_why(chain: Chain, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(chain.controller, "_lifecycle", chain.real_lifecycle)
    chain.decline("gemini")
    parent = chain.latest()["run_id"]
    record = chain.restart()
    assert (record["declined_engine"], record["ended_outcome"], record["budget_used"]) == ("gemini", "aborted", 1)
    assert record["ended_run_id"] == parent and record["policy_sha256"] == "d" * 64
    started = chain.start("--restart", "--restart-approval-id", record["id"])
    assert started["sequence"] == ["claude", "codex"]
    assert started["order"]["excluded"] == ["gemini:declined"]
    content = chain.latest()["content"]
    assert "Gemini is left out of this run: it declined its pass in the ended run on policy grounds." in content
    assert f"ended-run={parent} ended-outcome=aborted budget-used=1" in content
    assert chain.run("next-pass")["engine"] == "claude"
    # The identical command reconciles the same run; it never drops a second engine.
    replay = chain.start("--restart", "--restart-approval-id", record["id"])
    assert replay["replayed"] is True and replay["run_id"] == started["run_id"]
    assert chain.herd._restart_inventory(REPO, PR, HEAD)["budget_used"] == 1


def test_one_remaining_engine_never_converges_alone(chain: Chain) -> None:
    chain.decline("gemini")
    record = chain.restart()
    chain.start("--restart", "--restart-approval-id", record["id"])
    chain.attest("claude")
    chain.decline("codex")
    chain.roster = {"present": True, "author": "codex", "reviewers": ["claude"]}
    second = chain.restart("codex")
    started = chain.start("--restart", "--restart-approval-id", second["id"])
    assert started["plan_mode"] == "chain" and started["sequence"] == ["claude"]
    assert started["order"]["excluded"] == ["gemini:declined", "codex:declined"]
    chain.attest("claude")
    assert chain.run("next-pass")["status"] == "plan-complete"


def test_repeated_steps_for_one_surviving_engine_run_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    chain = Chain(tmp_path, monkeypatch, capsys)
    chain.start("--order-source", "explicit", "--chain", "gemini,codex,gemini,codex")
    chain.decline("gemini")
    record = chain.restart()
    started = chain.start("--restart", "--restart-approval-id", record["id"])
    assert started["sequence"] == ["codex"]
    assert started["order"]["reason"] == "single"
    chain.attest("codex")
    assert chain.run("next-pass")["status"] == "plan-complete"


def test_a_profile_order_keeps_its_relative_order_and_provenance(chain: Chain) -> None:
    order = {"mode": "random", "policy": "uniform-v1", "reason": "drawn", "excluded": []}
    pinned = {"sequence": ["codex", "gemini", "claude"], "plan_mode": "cycle", "order": {**order, "marker": "m"}}
    sequence, mode, marker = chain.controller._plan_without(pinned, "gemini")
    assert (sequence, mode) == ("codex,claude", "cycle")
    assert "mode=random policy=uniform-v1 reason=drawn excluded=gemini:declined" in marker


def test_the_restart_accepts_no_plan_of_the_callers(chain: Chain) -> None:
    chain.decline("gemini")
    record = chain.restart()
    with pytest.raises(chain.controller.HandoffError, match="pass no plan"):
        chain.start("--restart", "--restart-approval-id", record["id"],
                    "--order-source", "explicit", "--cycle", "gemini,codex")
    with pytest.raises(SystemExit):
        chain.start("--order-source", "profile", "--exclude", "gemini:declined")


@pytest.mark.parametrize("case", [
    "manual", "unprotected", "blocked", "restart-stop", "budget", "moved-head", "no-independent",
    "no-roster", "not-declined", "other-engine",
])
def test_a_failed_condition_leaves_the_run_active(chain: Chain, case: str) -> None:
    engine = "gemini"
    if case != "not-declined":
        chain.decline("gemini")
    if case == "manual":
        chain.policy["mode"] = "manual"
    elif case == "unprotected":
        chain.policy["protected"] = False
    elif case == "blocked":
        chain.policy["launch_blocked"] = True
    elif case == "restart-stop":
        chain.policy["stops"] = ["restart"]
    elif case == "budget":
        chain.policy["restart_budget"] = 0
    elif case == "moved-head":
        chain.remote.head = "e" * 40
    elif case == "no-independent":
        chain.roster["reviewers"] = ["gemini"]
    elif case == "no-roster":
        chain.roster = {"present": False, "author": None, "reviewers": []}
    elif case == "other-engine":
        engine = "codex"
    with pytest.raises(chain.herd.ApprovalError):
        chain.restart(engine)
    assert chain.ended() is None
    assert not chain.herd._approval_target(REPO, PR, chain.remote.head).exists()


def test_the_policy_is_rechecked_when_the_restart_is_claimed(chain: Chain) -> None:
    chain.decline("gemini")
    record = chain.restart()
    chain.policy["policy_sha256"] = "e" * 64
    with pytest.raises(chain.controller.HandoffError, match="policy changed"):
        chain.start("--restart", "--restart-approval-id", record["id"])


def test_an_interrupted_command_resumes_after_ending_the_run(chain: Chain, monkeypatch: pytest.MonkeyPatch) -> None:
    chain.decline("gemini")
    write = chain.herd._write_approval

    def interrupted(*_: Any) -> None:
        raise OSError("interrupted")

    monkeypatch.setattr(chain.herd, "_write_approval", interrupted)
    with pytest.raises(OSError):
        chain.restart()
    monkeypatch.setattr(chain.herd, "_write_approval", write)
    ended = chain.ended()
    assert ended is not None and ended["outcome"] == "aborted"
    # An ordinary policy restart cannot bring the declined engine back.
    with pytest.raises(chain.herd.ApprovalError, match="restart without it"):
        chain.restart(None)
    assert chain.restart()["declined_engine"] == "gemini"
    assert sum("local-review-run-end:" in row["body"] for row in chain.remote.rows) == 1


@pytest.mark.fast
def test_skills_keep_the_refusal_and_the_restart_with_the_herder() -> None:
    for root in (".claude", ".codex", ".agents"):
        herder = (ROOT / root / "skills/hreview/SKILL.md").read_text()
        section = herder.split("## Engine declined\n", 1)[1].split("\n## ", 1)[0]
        assert "Send that session no further prompt" in section
        assert "Only this herder uses `--declined-engine`" in section
        assert "The final report names the engine left out" in section
        assert "never with `--declined-engine`" in (ROOT / root / "skills/horch/SKILL.md").read_text()


def test_exhausted_run_records_uncovered_lenses_and_refuses_a_policy_restart(chain: Chain) -> None:
    chain.add(f"<!-- local-review-roster:v2 author=claude reviewers=gemini,codex head={HEAD} "
              f"supersedes=none declaration-sha256={'f' * 64} -->\nauthor=claude author_source=flag\n")
    for number in (1, 2):
        carried = "original" if number == 1 else "carried"
        for engine in ("gemini", "claude", "codex"):
            declined = "none" if engine == "claude" else (
                f"security-reviewer:policy-refusal:unknown:{'e' * 64}:{carried}")
            chain.add(f"<!-- local-review-pass:v4 engine={engine} round={number} base={BASE} head={HEAD} "
                      f"completed=code-reviewer declined={declined} result-sha256={'c' * 64} -->\nReviewed.")
        if chain.run("next-pass")["status"] == "exhausted":
            break
    ended = chain.run("finish-run", "--outcome", "exhausted")
    assert ended["uncovered_lenses"] == ["security-reviewer"]
    assert "uncovered-lenses=security-reviewer -->" in chain.remote.rows[-1]["body"]
    with pytest.raises(chain.herd.ApprovalError, match="uncovered declined lenses"):
        chain.restart(None)


def test_a_run_started_before_the_lens_pin_still_replays(chain: Chain, monkeypatch: pytest.MonkeyPatch) -> None:
    build = chain.controller._build_run_content
    chain.remote.rows.clear()
    with monkeypatch.context() as old:
        old.setattr(chain.controller, "_build_run_content",
                    lambda *args, **_: build(*args, pin_lenses=False))
        first = chain.start("--order-source", "explicit", "--cycle", "gemini,claude,codex")
    assert chain.latest()["lens_protocol_version"] == 3
    replay = chain.start("--order-source", "explicit", "--cycle", "gemini,claude,codex")
    assert replay["replayed"] is True and replay["run_id"] == first["run_id"]


def test_an_unsequenced_exhausted_run_still_names_its_uncovered_lenses(
    chain: Chain, monkeypatch: pytest.MonkeyPatch
) -> None:
    chain.remote.rows.clear()
    chain.start()
    assert not chain.latest().get("sequence")
    ledger, asked = chain.controller._ledger_json, []

    def coverage(args: list[str], **kwargs: Any) -> Any:
        if args[0] != "coverage":
            return ledger(args, **kwargs)
        asked.append(args[args.index("--head") + 1])
        return {"uncoveredLenses": ["security-reviewer"]}

    monkeypatch.setattr(chain.controller, "_ledger_json", coverage)
    ended = chain.run("finish-run", "--outcome", "exhausted")
    assert ended["uncovered_lenses"] == ["security-reviewer"] and asked == [HEAD]
    with pytest.raises(chain.herd.ApprovalError, match="uncovered declined lenses"):
        chain.restart(None)
