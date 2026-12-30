"""Session mode: the run controller renders the handoff for a pass the user launches."""

from __future__ import annotations

import importlib.util
import json
import os
import shlex
import subprocess
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

HEAD = "a" * 40
BASE = "b" * 40
RUN_ID = "d" * 64
ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.usefixtures("offline_github")


@pytest.fixture
def controller(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    path = ROOT / ".claude/skills/critique/scripts/local-review-handoff.py"
    spec = importlib.util.spec_from_file_location("user_handoff_controller", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "SILENT_SCOPE", None)
    return module


def run_record(tier: str = "deep", sequence: list[str] | None = None) -> dict[str, Any]:
    return {
        "comment_id": 20,
        "run_id": RUN_ID,
        "base": BASE,
        "start_head": HEAD,
        "tier": tier,
        "max_rounds": 4 if tier == "deep" else 2,
        "sequence": sequence or ["claude", "codex", "gemini"],
        "plan_mode": "cycle",
    }


def clean_pass(index: int, engine: str, number: int = 1) -> dict[str, Any]:
    marker = (
        f"<!-- local-review-pass:v3 engine={engine} round={number} base={BASE} "
        f"head={HEAD} result-sha256={'c' * 64} -->"
    )
    return {"id": 21 + index, "body": marker + "\nCompleted review result."}


@pytest.fixture
def worktree(tmp_path: Path) -> Path:
    for root in (".claude", ".codex", ".agents"):
        pin = tmp_path / root / "skills/critique/scripts/review-ledger.version"
        pin.parent.mkdir(parents=True)
        pin.write_text("1.18.0\n")
    return tmp_path


def wire(
    controller: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    rows: list[dict[str, Any]],
    *,
    record: dict[str, Any] | None = None,
    ended: bool = False,
) -> None:
    monkeypatch.setattr(controller, "_issue_comments", lambda *_: rows)
    monkeypatch.setattr(
        controller, "_run_records", lambda _: [record or run_record()]
    )
    monkeypatch.setattr(
        controller, "_run_end", lambda *_: {"outcome": "exhausted"} if ended else None
    )
    monkeypatch.setattr(controller, "_verify_head", lambda *_: None)


def args(path: Path, **fields: Any) -> SimpleNamespace:
    values: dict[str, Any] = {
        "repo": "example/repo",
        "pr": 7,
        "head": HEAD,
        "engine": None,
        "worktree": str(path),
        "model": "example-model",
        "effort": "high",
        "launch_arg": None,
        "env": None,
        "context_file": None,
        "bound_entry_file": None,
    }
    values.update(fields)
    return SimpleNamespace(**values)


def render(
    controller: ModuleType, capsys: pytest.CaptureFixture[str], namespace: SimpleNamespace
) -> str:
    controller._user_handoff(namespace)
    return capsys.readouterr().out


def launch_line(block: str) -> list[str]:
    line = next(item.strip() for item in block.splitlines() if " && " in item)
    cd, _, command = line.partition(" && ")
    return [*shlex.split(cd), "&&", *shlex.split(command)]


@pytest.mark.parametrize(
    ("rows", "engine", "expected"),
    [
        (
            [],
            "claude",
            [
                "env", "ANTHROPIC_MODEL=example-model", "CLAUDE_CODE_EFFORT_LEVEL=high",
                "claude", "--model", "example-model", "--effort", "high",
            ],
        ),
        (
            [clean_pass(0, "claude")],
            "codex",
            ["codex", "-m", "example-model", "-c", 'model_reasoning_effort="high"'],
        ),
        (
            [clean_pass(0, "claude"), clean_pass(1, "codex")],
            "gemini",
            ["agy", "--model", "example-model", "--effort", "high"],
        ),
    ],
)
def test_handoff_renders_each_engines_launch_preflight_and_skill(
    controller: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    worktree: Path,
    rows: list[dict[str, Any]],
    engine: str,
    expected: list[str],
) -> None:
    wire(controller, monkeypatch, rows)
    block = render(
        controller,
        capsys,
        args(worktree, launch_arg=["--dangerously-skip-permissions"]),
    )
    assert launch_line(block) == [
        "cd", str(worktree), "&&", *expected, "--dangerously-skip-permissions",
    ]
    root = {"claude": ".claude", "codex": ".codex", "gemini": ".agents"}[engine]
    assert f'test "$(git rev-parse HEAD)" = {HEAD}' in block
    assert (
        f'test "$(node {root}/skills/critique/scripts/review-ledger.js --version)" = 1.18.0'
        in block
    )
    invocation = (
        "Use .codex/skills/deepcritique/SKILL.md for 7"
        if engine == "codex"
        else "/deepcritique 7"
    )
    assert invocation in block
    assert f"run {RUN_ID}, round 1, pinned base {BASE}, exact head {HEAD}" in block
    assert f"USER PASS: example/repo#7 {engine} r1" in block
    assert "refactorpass" not in block


@pytest.mark.parametrize("launch_args", [[], ["--no-alt-screen"]])
def test_codex_user_pass_from_user_args_runs_inline_once(
    controller: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    worktree: Path,
    tmp_path: Path,
    launch_args: list[str],
) -> None:
    spec = importlib.util.spec_from_file_location(
        "user_handoff_herd_config", ROOT / "prompts/skills/hreview/scripts/herd-config.py"
    )
    assert spec and spec.loader
    herd = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(herd)
    config = tmp_path / "herd.json"
    config.write_text(json.dumps({"schema_version": 1, "engines": {"codex": {"launch_args": launch_args}}}))
    assert herd.main(["user-args", "--engine", "codex", "--for-user", "--path", str(config)]) == 0
    user_args = json.loads(capsys.readouterr().out)
    wire(controller, monkeypatch, [], record=run_record("lean", ["codex", "claude"]))
    line = launch_line(render(controller, capsys, args(worktree, launch_arg=user_args)))
    assert line[3:] == ["codex", "-m", "example-model", "-c", 'model_reasoning_effort="high"', "--no-alt-screen"]


def test_lean_first_pass_names_refactorpass_and_inherit_omits_the_model(
    controller: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    worktree: Path,
) -> None:
    wire(controller, monkeypatch, [], record=run_record("lean", ["codex", "claude"]))
    block = render(controller, capsys, args(worktree, model="inherit", effort="medium"))
    assert launch_line(block)[3:] == ["codex", "-c", 'model_reasoning_effort="medium"']
    assert "Use .codex/skills/refactorpass/SKILL.md for 7" in block
    assert "Use .codex/skills/critique/SKILL.md for 7" in block


def test_bound_handoff_supplies_only_the_assigned_entry_instructions(
    controller: ModuleType, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], tmp_path: Path,
) -> None:
    wire(controller, monkeypatch, [], record=run_record("lean", ["codex", "claude"]))
    monkeypatch.setattr(controller, "SILENT_SCOPE", ("example/repo", 7))
    entry_file = tmp_path / "entry"
    entry = "\n".join(f"python3 -IB /tools/entry.py enter --skill {s}" for s in ("refactorpass", "critique"))
    entry_file.write_text(entry)
    block = render(controller, capsys, args(tmp_path, bound_entry_file=str(entry_file)))
    assert entry in block and block.index(entry) < block.index("Review pass for")
    assert ".codex/skills" not in block
    assert "pass `silent` to the skill" not in block
    assert "This PR is silent: keep the ledger local per the protocol's Silent mode." in block
    assert f"run {RUN_ID}, round 1, pinned base {BASE}, exact head {HEAD}" in block


def test_pane_env_entries_reach_the_launch_line(
    controller: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    worktree: Path,
) -> None:
    wire(controller, monkeypatch, [])
    block = render(
        controller,
        capsys,
        args(worktree, env=["LOOM_REVIEW_TELEMETRY_STORE=issue", "EXTRA=a b"]),
    )
    assert launch_line(block)[3:] == [
        "env", "LOOM_REVIEW_TELEMETRY_STORE=issue", "EXTRA=a b",
        "ANTHROPIC_MODEL=example-model", "CLAUDE_CODE_EFFORT_LEVEL=high",
        "claude", "--model", "example-model", "--effort", "high",
    ]


def test_claude_pins_effort_in_the_environment_even_with_an_inherited_model(
    controller: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    worktree: Path,
) -> None:
    # Claude gives CLAUDE_CODE_EFFORT_LEVEL precedence over --effort, so a value
    # inherited from the user's terminal must not survive the launch line.
    wire(controller, monkeypatch, [])
    block = render(controller, capsys, args(worktree, model="inherit", effort="medium"))
    assert launch_line(block)[3:] == [
        "env", "CLAUDE_CODE_EFFORT_LEVEL=medium", "claude", "--effort", "medium",
    ]


@pytest.mark.parametrize("entry", ["NOEQUALS", "1BAD=x", "KEY=line\nbreak", "-x=y"])
def test_malformed_pane_env_entry_is_refused(
    controller: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    worktree: Path,
    entry: str,
) -> None:
    wire(controller, monkeypatch, [])
    with pytest.raises(controller.HandoffError, match="not KEY=VALUE"):
        controller._user_handoff(args(worktree, env=[entry]))
    assert not capsys.readouterr().out


def test_gemini_requires_an_explicit_model(
    controller: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    worktree: Path,
) -> None:
    wire(controller, monkeypatch, [], record=run_record(sequence=["gemini", "claude"]))
    with pytest.raises(controller.HandoffError, match="explicit pinned model"):
        controller._user_handoff(args(worktree, model="inherit"))
    assert not capsys.readouterr().out


def test_owed_and_suppressed_lenses_reach_the_prompt(
    controller: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    worktree: Path,
) -> None:
    wire(controller, monkeypatch, [])
    decision = {"status": "next", "engine": "claude", "round": 1}
    monkeypatch.setattr(controller, "_sequence_decision", lambda *_: decision)
    assert "lenses for this pass" not in render(controller, capsys, args(worktree))
    decision.update(owed_lenses=["security-reviewer"], suppressed_lenses=["comment-analyzer"])
    block = render(controller, capsys, args(worktree))
    assert "Owed lenses for this pass" in block and "rules still apply): security-reviewer." in block
    assert "Suppressed lenses for this pass" in block and "re-request them): comment-analyzer." in block


def test_silent_pr_and_context_reach_the_prompt(
    controller: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    worktree: Path,
    tmp_path: Path,
) -> None:
    wire(controller, monkeypatch, [])
    monkeypatch.setattr(controller, "SILENT_SCOPE", ("example/repo", 7))
    context = tmp_path / "context.txt"
    context.write_text("Carried findings: https://example.invalid/thread/1\n")
    block = render(controller, capsys, args(worktree, context_file=str(context)))
    assert "/deepcritique 7 silent" in block
    assert "This PR is silent" in block
    assert "Carried findings: https://example.invalid/thread/1" in block

    wire(controller, monkeypatch, [], record=run_record("lean", ["codex", "claude"]))
    lean_block = render(controller, capsys, args(worktree))
    assert "Use .codex/skills/refactorpass/SKILL.md for 7 silent" in lean_block
    assert "Use .codex/skills/critique/SKILL.md for 7 silent" in lean_block


@pytest.mark.parametrize(
    ("setup", "message"),
    [
        ("no-run", "no authenticated local-review run"),
        ("ended", "run has ended"),
        ("converged", "no pass is due: the run reports converged"),
        ("exhausted", "no pass is due: the run reports exhausted"),
        ("wrong-engine", "belongs to claude, not gemini"),
        ("head-moved", "head moved"),
        ("relative", "absolute path"),
        ("no-pin", "no ledger version pin"),
    ],
)
def test_handoff_refuses_when_no_pass_is_due_or_the_run_is_not_active(
    controller: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    worktree: Path,
    tmp_path: Path,
    setup: str,
    message: str,
) -> None:
    rows: list[dict[str, Any]] = []
    record = run_record()
    fields: dict[str, Any] = {}
    if setup == "converged":
        rows = [
            clean_pass(0, "claude"), clean_pass(1, "codex"), clean_pass(2, "gemini"),
        ]
    if setup == "exhausted":
        record = run_record("lean", ["claude", "codex"])
        rows = [
            {"id": 21 + index, "body": body}
            for index, body in enumerate(
                f"<!-- local-review-complete:v3 engine={engine} round={number} "
                f"base={BASE} before={HEAD} head={HEAD} classification=material "
                f"fingerprints=x result-sha256={'c' * 64} -->\nResult."
                for number in (1, 2)
                for engine in ("claude", "codex")
            )
        ]
    wire(controller, monkeypatch, rows, record=record, ended=setup == "ended")
    if setup == "no-run":
        monkeypatch.setattr(controller, "_run_records", lambda _: [])
    if setup == "wrong-engine":
        fields["engine"] = "gemini"
    if setup == "head-moved":
        monkeypatch.setattr(
            controller, "_verify_head", lambda *_: controller._fail("head moved")
        )
    if setup == "relative":
        fields["worktree"] = "relative/path"
    if setup == "no-pin":
        fields["worktree"] = str(tmp_path / "empty")
    with pytest.raises(controller.HandoffError, match=message):
        controller._user_handoff(args(worktree, **fields))
    assert not capsys.readouterr().out


def test_handoff_is_read_only(
    controller: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    worktree: Path,
) -> None:
    wire(controller, monkeypatch, [])

    def refuse(*_: Any, **__: Any) -> None:
        raise AssertionError("user-handoff must not write")

    monkeypatch.setattr(controller, "_post_issue_comment", refuse)
    render(controller, capsys, args(worktree))


def test_cli_parses_flag_shaped_launch_arguments(
    controller: ModuleType,
) -> None:
    namespace = controller._parser().parse_args(
        [
            "user-handoff", "--repo", "example/repo", "--pr", "7", "--head", HEAD,
            "--worktree", "/tmp/x", "--model", "m", "--effort", "high",
            "--launch-arg=--settings", "--launch-arg=/tmp/settings.json",
            "--env=LOOM_REVIEW_TELEMETRY_STORE=issue",
        ]
    )
    assert namespace.handler is controller._user_handoff
    assert namespace.launch_arg == ["--settings", "/tmp/settings.json"]
    assert namespace.env == ["LOOM_REVIEW_TELEMETRY_STORE=issue"]


def test_manual_agy_policy_routes_a_pane_placed_gemini_pass_to_the_user(
    controller: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """Under manual, a per-repository launch=pane still becomes a user pass."""
    from tests.test_herd_config import AgyHerd

    agy = AgyHerd(tmp_path, monkeypatch, capsys)
    settings = tmp_path / "agy-settings.json"
    settings.write_text('{"enableTerminalSandbox": false}')
    agy.user.write_text(json.dumps({"schema_version": 1, "engines": {"gemini": {
        "launch_args": ["--settings", str(settings)],
        "permission_off_args": ["--dangerously-skip-permissions"]}}}))
    repo = ("--repo", "example/repo")

    def placement() -> dict[str, Any]:
        result = agy.helper("resolve", "--engine", "gemini", *repo)
        assert result.returncode == 0, result.stderr
        return dict(json.loads(result.stdout))

    agy.store("business-sign-in", "automated")
    assert agy.helper("set", *repo, "gemini.reviewer.launch=pane").returncode == 0
    assert placement()["launch"] == "pane"
    assert agy.run("user-args", "--engine", "gemini", "--path", str(agy.user))[0] == 0

    agy.store("business-sign-in", "manual")
    assert agy.helper("set", *repo, "gemini.reviewer.launch=pane").returncode == 0
    resolved = placement()
    assert resolved["launch"] == "user"
    assert "manual" in resolved["launch_reason"]
    status, _, err = agy.run("user-args", "--engine", "gemini", "--path", str(agy.user))
    assert status == 6 and "[manual]" in err
    # Pins keep the model and effort; placement still follows the live policy.
    monkeypatch.setenv("ACTIVELOOM_REVIEW_MODEL", "pinned-model")
    monkeypatch.setenv("ACTIVELOOM_REVIEW_EFFORT", "low")
    pinned = placement()
    assert (pinned["model"], pinned["effort"], pinned["launch"]) == ("pinned-model", "low", "user")

    status, out, _ = agy.run("user-args", "--engine", "gemini", "--for-user", "--path", str(agy.user))
    assert status == 0
    wire(controller, monkeypatch, [clean_pass(0, "claude"), clean_pass(1, "codex")])
    worktree = tmp_path / "worktree"
    pin = worktree / ".agents/skills/critique/scripts/review-ledger.version"
    pin.parent.mkdir(parents=True)
    pin.write_text("1.18.0\n")
    block = render(controller, capsys, args(
        worktree, model=pinned["model"], effort=pinned["effort"],
        launch_arg=json.loads(out)))
    assert launch_line(block) == [
        "cd", str(worktree), "&&", "agy", "--model", "pinned-model", "--effort", "low",
        "--settings", str(settings), "--dangerously-skip-permissions",
    ]
    assert "USER PASS: example/repo#7 gemini r1" in block


def _owner_only_dir(base: Path, name: str = "attempt-1") -> Path:
    directory = base / name
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory.chmod(0o700)
    return directory


def _blocked_payload(
    *,
    engine: str = "claude",
    round_number: int = 1,
    base_sha: str = BASE,
    before_sha: str = HEAD,
    after_sha: str = HEAD,
    blocker: str = "preflight refused: ledger helper unavailable",
    **overrides: Any,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "version": 3,
        "status": "blocked",
        "engine": engine,
        "round": round_number,
        "baseSha": base_sha,
        "beforeSha": before_sha,
        "afterSha": after_sha,
        "classification": None,
        "findingFingerprints": [],
        "finalLaneComplete": False,
        "blocker": blocker,
    }
    payload.update(overrides)
    return payload


def _write_blocked_file(path: Path, payload: dict[str, Any], mode: int = 0o600) -> Path:
    path.write_text(json.dumps(payload, sort_keys=True) + "\n", encoding="utf-8")
    path.chmod(mode)
    return path


def _status_args(
    *,
    head: str = HEAD,
    before: str = HEAD,
    engine: str = "claude",
    round_number: int = 1,
    result_file: str | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        repo="example/repo",
        pr=7,
        head=head,
        before=before,
        engine=engine,
        round=round_number,
        result_file=result_file,
    )


def _poll(
    controller: ModuleType,
    capsys: pytest.CaptureFixture[str],
    namespace: SimpleNamespace,
) -> dict[str, Any]:
    controller._user_pass_status(namespace)
    return dict(json.loads(capsys.readouterr().out))


@pytest.mark.parametrize(
    ("rows", "engine"),
    [
        ([], "claude"),
        ([clean_pass(0, "claude")], "codex"),
        ([clean_pass(0, "claude"), clean_pass(1, "codex")], "gemini"),
    ],
)
@pytest.mark.parametrize("bound", [False, True])
def test_handoff_with_result_file_instructs_blocked_write_and_stays_read_only(
    controller: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    worktree: Path,
    tmp_path: Path,
    rows: list[dict[str, Any]],
    engine: str,
    bound: bool,
) -> None:
    wire(controller, monkeypatch, rows)
    monkeypatch.setattr(
        controller,
        "_post_issue_comment",
        lambda *_, **__: (_ for _ in ()).throw(AssertionError("user-handoff must not write")),
    )
    scratch_root = tmp_path.parent / f"{tmp_path.name}-scratch"
    attempt_dir = _owner_only_dir(scratch_root, f"{RUN_ID[:12]}-{engine}-r1-a1")
    result_file = attempt_dir / "result.json"
    fields: dict[str, Any] = {"result_file": str(result_file)}
    if bound:
        entry_file = _owner_only_dir(scratch_root, "bound-entry") / "entry.txt"
        entry_file.write_text("python3 -IB /tools/reviewer-entry.py enter --skill deepcritique\n")
        fields["bound_entry_file"] = str(entry_file)

    block = render(controller, capsys, args(worktree, **fields))
    assert not result_file.exists()
    assert str(result_file) in block
    assert "write-blocked-result" in block
    assert "post nothing new to the PR" in block
    assert f"base {BASE}, before {HEAD}, current head as afterSha, engine {engine}, round 1" in block
    assert "valid blocked result" in block

    # The printed JSON alone must satisfy the reader when no helper can run.
    start = block.index('{"version": 3')
    template, _ = json.JSONDecoder().raw_decode(block[start:])
    template.update(afterSha=HEAD, blocker="entry command refused")
    _write_blocked_file(result_file, template)
    status = _poll(controller, capsys, _status_args(engine=engine, result_file=str(result_file)))
    assert status["status"] == "blocked"
    assert status["reason"] == "entry command refused"


@pytest.mark.parametrize(
    ("rows", "engine"),
    [
        ([], "claude"),
        ([clean_pass(0, "claude")], "codex"),
        ([clean_pass(0, "claude"), clean_pass(1, "codex")], "gemini"),
    ],
)
def test_user_pass_status_reads_the_real_helpers_blocked_result(
    controller: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    rows: list[dict[str, Any]],
    engine: str,
) -> None:
    wire(controller, monkeypatch, rows)
    attempt_dir = _owner_only_dir(tmp_path)
    result_file = attempt_dir / "result.json"
    blocker = attempt_dir / "blocker.txt"
    blocker.write_text("ledger helper refused\n", encoding="utf-8")
    blocker.chmod(0o600)
    pushed_head = "e" * 40
    subprocess.run(
        [
            "node", str(ROOT / ".claude/skills/critique/scripts/review-ledger.js"),
            "write-blocked-result", "--head", pushed_head, "--engine", engine,
            "--round", "1", "--base", BASE, "--before", HEAD,
            "--result-file", str(result_file), "--blocker-file", str(blocker),
        ],
        check=True, capture_output=True, text=True, timeout=30,
    )
    status = _poll(
        controller, capsys,
        _status_args(head=pushed_head, engine=engine, result_file=str(result_file)),
    )
    assert status["status"] == "blocked"
    assert status["after_sha"] == pushed_head
    assert status["reason"] == "ledger helper refused"


@pytest.mark.parametrize(
    ("case", "message"),
    [
        ("relative", "absolute path"),
        ("inside-worktree", "outside the review worktree"),
        ("symlink-into-worktree", "outside the review worktree"),
        ("missing-parent", "parent directory must exist"),
        ("symlink-parent", "real directory"),
        ("wide-parent", "owner-only"),
        ("existing-file", "fresh, unused path"),
        ("existing-symlink", "fresh, unused path"),
        ("newline", "control characters"),
    ],
)
def test_handoff_refuses_unsafe_or_reused_result_file(
    controller: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    worktree: Path,
    tmp_path: Path,
    case: str,
    message: str,
) -> None:
    wire(controller, monkeypatch, [])
    outside = tmp_path.parent / f"{tmp_path.name}-outside"
    outside.mkdir(mode=0o700, exist_ok=True)
    outside.chmod(0o700)

    if case == "relative":
        target = "relative/result.json"
    elif case == "inside-worktree":
        inside_dir = _owner_only_dir(worktree, "inside")
        target = str(inside_dir / "result.json")
    elif case == "symlink-into-worktree":
        link_dir = outside / "link-to-wt"
        link_dir.symlink_to(worktree)
        target = str(link_dir / "result.json")
    elif case == "missing-parent":
        target = str(outside / "does-not-exist" / "result.json")
    elif case == "symlink-parent":
        real_dir = _owner_only_dir(outside, "real")
        link_dir = outside / "link-dir"
        link_dir.symlink_to(real_dir)
        target = str(link_dir / "result.json")
    elif case == "wide-parent":
        wide_dir = outside / "wide"
        wide_dir.mkdir(mode=0o755)
        wide_dir.chmod(0o755)
        target = str(wide_dir / "result.json")
    elif case == "existing-file":
        attempt_dir = _owner_only_dir(outside, "existing")
        existing = attempt_dir / "result.json"
        existing.write_text("{}\n")
        target = str(existing)
    elif case == "existing-symlink":
        attempt_dir = _owner_only_dir(outside, "existing-sym")
        existing = attempt_dir / "result.json"
        existing.symlink_to(outside / "nowhere.json")
        target = str(existing)
    else:
        attempt_dir = _owner_only_dir(outside, "nl")
        target = str(attempt_dir / "bad\nresult.json")

    with pytest.raises(controller.HandoffError, match=message):
        controller._user_handoff(args(worktree, result_file=target))
    assert not capsys.readouterr().out


@pytest.mark.parametrize(
    ("prior_rows", "engine", "landed_row"),
    [
        ([], "claude", clean_pass(0, "claude")),
        ([clean_pass(0, "claude")], "codex", clean_pass(1, "codex")),
        ([clean_pass(0, "claude"), clean_pass(1, "codex")], "gemini", clean_pass(2, "gemini")),
    ],
)
def test_user_pass_status_waiting_blocked_and_landed_wins_over_stale_block(
    controller: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    prior_rows: list[dict[str, Any]],
    engine: str,
    landed_row: dict[str, Any],
) -> None:
    attempt_dir = _owner_only_dir(tmp_path, f"attempt-{engine}")
    result_file = attempt_dir / "result.json"

    # Waiting before any result file appears.
    wire(controller, monkeypatch, prior_rows)
    waiting = _poll(
        controller, capsys, _status_args(engine=engine, result_file=str(result_file))
    )
    assert waiting["status"] == "waiting"
    assert waiting["head_moved"] is False

    # Valid blocked result is reported promptly with a sanitized local reason.
    _write_blocked_file(
        result_file,
        _blocked_payload(
            engine=engine,
            blocker="\x1b[31mpreflight refused\x1b[0m:\nledger helper exited 2",
        ),
    )
    blocked = _poll(
        controller, capsys, _status_args(engine=engine, result_file=str(result_file))
    )
    assert blocked["status"] == "blocked"
    assert blocked["engine"] == engine
    assert blocked["round"] == 1
    assert blocked["after_sha"] == HEAD
    assert blocked["reason"] == "preflight refused : ledger helper exited 2"
    assert "\x1b" not in blocked["reason"]
    assert "\n" not in blocked["reason"]

    # Once the pass lands in authoritative run state, landed wins over the stale block.
    wire(controller, monkeypatch, [*prior_rows, landed_row])
    landed = _poll(
        controller, capsys, _status_args(engine=engine, result_file=str(result_file))
    )
    assert landed["status"] == "landed"
    assert landed["pass"]["engine"] == engine
    assert landed["pass"]["round"] == 1


def test_user_pass_status_recognizes_blocked_result_across_head_movement(
    controller: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    pushed_head = "e" * 40
    later_head = "f" * 40
    attempt_dir = _owner_only_dir(tmp_path, "moved-head")
    result_file = attempt_dir / "result.json"

    wire(controller, monkeypatch, [])
    # Head moved with no blocked file yet -> stay on same attempt, waiting.
    waiting = _poll(
        controller,
        capsys,
        _status_args(head=pushed_head, before=HEAD, engine="claude", result_file=str(result_file)),
    )
    assert waiting["status"] == "waiting"
    assert waiting["head_moved"] is True
    assert waiting["before"] == HEAD
    assert waiting["head"] == pushed_head

    # Blocked result after a pushed fix: beforeSha == starting head, afterSha == pushed_head,
    # even if current head moved again to later_head.
    _write_blocked_file(
        result_file,
        _blocked_payload(
            engine="claude",
            before_sha=HEAD,
            after_sha=pushed_head,
            blocker="helper refused after fix push",
        ),
    )
    blocked = _poll(
        controller,
        capsys,
        _status_args(head=later_head, before=HEAD, engine="claude", result_file=str(result_file)),
    )
    assert blocked["status"] == "blocked"
    assert blocked["before"] == HEAD
    assert blocked["after_sha"] == pushed_head
    assert blocked["head"] == later_head
    assert blocked["reason"] == "helper refused after fix push"


@pytest.mark.parametrize(
    "case",
    [
        "malformed-json",
        "deep-json",
        "long-integer",
        "non-utf8",
        "not-an-object",
        "unknown-field",
        "missing-field",
        "wrong-version",
        "bool-version",
        "wrong-status",
        "final-lane-true",
        "non-null-classification",
        "empty-blocker",
        "control-only-blocker",
        "marker-in-blocker",
        "nul-in-blocker",
        "wrong-engine",
        "wrong-round",
        "bool-round",
        "wrong-base",
        "earlier-attempt-before",
        "invalid-after-sha",
        "duplicate-fingerprints",
        "invalid-fingerprint",
        "symlink-file",
        "world-writable",
        "wide-parent",
        "earlier-attempt-path",
    ],
)
def test_user_pass_status_ignores_malformed_mismatched_and_earlier_attempt_files(
    controller: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    case: str,
) -> None:
    wire(controller, monkeypatch, [])
    attempt_dir = _owner_only_dir(tmp_path, f"case-{case}")
    result_file = attempt_dir / "result.json"

    if case == "malformed-json":
        result_file.write_text("{not json", encoding="utf-8")
    elif case == "deep-json":
        result_file.write_text("[" * 100_000 + "]" * 100_000, encoding="utf-8")
    elif case == "long-integer":
        result_file.write_text("9" * 5000, encoding="utf-8")
    elif case == "non-utf8":
        result_file.write_bytes(b"\xff\xfe\xfd")
    elif case == "not-an-object":
        result_file.write_text("[]\n", encoding="utf-8")
    elif case == "unknown-field":
        _write_blocked_file(result_file, _blocked_payload(attemptId="a1"))
    elif case == "missing-field":
        payload = _blocked_payload()
        del payload["blocker"]
        _write_blocked_file(result_file, payload)
    elif case == "wrong-version":
        _write_blocked_file(result_file, _blocked_payload(version=5))
    elif case == "bool-version":
        _write_blocked_file(result_file, _blocked_payload(version=True))
    elif case == "wrong-status":
        _write_blocked_file(result_file, _blocked_payload(status="clean"))
    elif case == "final-lane-true":
        _write_blocked_file(result_file, _blocked_payload(finalLaneComplete=True))
    elif case == "non-null-classification":
        _write_blocked_file(result_file, _blocked_payload(classification="minor"))
    elif case == "empty-blocker":
        _write_blocked_file(result_file, _blocked_payload(blocker="   \n  "))
    elif case == "control-only-blocker":
        _write_blocked_file(result_file, _blocked_payload(blocker="\x1b[31m\x1b[0m\n\t"))
    elif case == "marker-in-blocker":
        _write_blocked_file(
            result_file,
            _blocked_payload(blocker="failed <!-- local-review-pass:v3 -->"),
        )
    elif case == "nul-in-blocker":
        _write_blocked_file(result_file, _blocked_payload(blocker="bad\x00text"))
    elif case == "wrong-engine":
        _write_blocked_file(result_file, _blocked_payload(engine="codex"))
    elif case == "wrong-round":
        _write_blocked_file(result_file, _blocked_payload(round_number=2))
    elif case == "bool-round":
        _write_blocked_file(result_file, _blocked_payload(round=True))
    elif case == "wrong-base":
        _write_blocked_file(result_file, _blocked_payload(base_sha="1" * 40))
    elif case == "earlier-attempt-before":
        _write_blocked_file(result_file, _blocked_payload(before_sha="2" * 40))
    elif case == "invalid-after-sha":
        _write_blocked_file(result_file, _blocked_payload(after_sha="not-a-sha"))
    elif case == "duplicate-fingerprints":
        _write_blocked_file(
            result_file, _blocked_payload(findingFingerprints=["fp-1", "fp-1"])
        )
    elif case == "invalid-fingerprint":
        _write_blocked_file(
            result_file, _blocked_payload(findingFingerprints=["bad token"])
        )
    elif case == "symlink-file":
        target = _owner_only_dir(tmp_path, "sym-target") / "real.json"
        _write_blocked_file(target, _blocked_payload())
        result_file.symlink_to(target)
    elif case == "world-writable":
        _write_blocked_file(result_file, _blocked_payload(), mode=0o666)
    elif case == "wide-parent":
        _write_blocked_file(result_file, _blocked_payload())
        attempt_dir.chmod(0o755)
    elif case == "earlier-attempt-path":
        earlier_dir = _owner_only_dir(tmp_path, "attempt-old")
        _write_blocked_file(earlier_dir / "result.json", _blocked_payload())

    out = _poll(
        controller, capsys, _status_args(engine="claude", result_file=str(result_file))
    )
    assert out["status"] == "waiting"


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="requires POSIX FIFOs")
def test_user_pass_status_ignores_fifo_without_waiting_for_writer(
    controller: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    wire(controller, monkeypatch, [])
    path = _owner_only_dir(tmp_path) / "result.json"
    os.mkfifo(path)
    real_open = os.open

    def guarded_open(file: Path, flags: int) -> int:
        # Fail before the system call if a regression would hang the test.
        assert flags & os.O_NONBLOCK
        return real_open(file, flags)

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", guarded_open)
        out = _poll(controller, capsys, _status_args(result_file=str(path)))
    assert out["status"] == "waiting"


@pytest.mark.parametrize("case", ["ended", "no-run", "unreadable", "head-error", "wrong-engine"])
def test_user_pass_status_preserves_ended_run_and_unreadable_evidence_errors(
    controller: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    case: str,
) -> None:
    attempt_dir = _owner_only_dir(tmp_path, f"err-{case}")
    result_file = _write_blocked_file(attempt_dir / "result.json", _blocked_payload())
    wire(controller, monkeypatch, [], ended=case == "ended")
    if case == "no-run":
        monkeypatch.setattr(controller, "_run_records", lambda _: [])
    elif case == "unreadable":
        monkeypatch.setattr(
            controller,
            "_issue_comments",
            lambda *_: controller._fail("unreadable review ledger"),
        )
    elif case == "head-error":
        monkeypatch.setattr(
            controller,
            "_verify_head",
            lambda *_: controller._fail("head verification failed"),
        )
    engine = "codex" if case == "wrong-engine" else "claude"
    with pytest.raises(controller.HandoffError):
        controller._user_pass_status(
            _status_args(engine=engine, result_file=str(result_file))
        )
    assert not capsys.readouterr().out


def test_user_pass_status_without_result_file_supports_reused_wait_paths(
    controller: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Paths like Agy input stopped reuse the user-pass wait without a blocked file."""
    prior = [clean_pass(0, "claude"), clean_pass(1, "codex")]
    wire(controller, monkeypatch, prior)

    waiting = _poll(
        controller, capsys, _status_args(engine="gemini", result_file=None)
    )
    assert waiting["status"] == "waiting"
    assert waiting["head_moved"] is False

    moved = _poll(
        controller,
        capsys,
        _status_args(head="e" * 40, before=HEAD, engine="gemini", result_file=None),
    )
    assert moved["status"] == "waiting"
    assert moved["head_moved"] is True

    wire(controller, monkeypatch, [*prior, clean_pass(2, "gemini")])
    landed = _poll(
        controller, capsys, _status_args(engine="gemini", result_file=None)
    )
    assert landed["status"] == "landed"
    assert landed["pass"]["engine"] == "gemini"


def test_cli_parses_result_file_and_user_pass_status(
    controller: ModuleType,
) -> None:
    handoff_ns = controller._parser().parse_args(
        [
            "user-handoff", "--repo", "example/repo", "--pr", "7", "--head", HEAD,
            "--worktree", "/tmp/x", "--model", "m", "--effort", "high",
            "--result-file", "/tmp/attempt/result.json",
        ]
    )
    assert handoff_ns.handler is controller._user_handoff
    assert handoff_ns.result_file == "/tmp/attempt/result.json"

    status_ns = controller._parser().parse_args(
        [
            "user-pass-status", "--repo", "example/repo", "--pr", "7",
            "--head", HEAD, "--before", HEAD, "--engine", "gemini", "--round", "1",
            "--result-file", "/tmp/attempt/result.json",
        ]
    )
    assert status_ns.handler is controller._user_pass_status
    assert status_ns.result_file == "/tmp/attempt/result.json"

    reused_ns = controller._parser().parse_args(
        [
            "user-pass-status", "--repo", "example/repo", "--pr", "7",
            "--head", HEAD, "--before", HEAD, "--engine", "gemini", "--round", "1",
        ]
    )
    assert reused_ns.handler is controller._user_pass_status
    assert reused_ns.result_file is None


def test_hreview_and_herdr_docs_wire_blocked_user_pass_wait() -> None:
    hreview = (ROOT / "prompts/skills/hreview/SKILL.md").read_text(encoding="utf-8")
    herdr = (ROOT / "prompts/references/herdr.md").read_text(encoding="utf-8")
    assert "--result-file <attempt result path>" in hreview
    assert "user-pass-status" in hreview
    assert "calling `user-pass-status` without `--result-file`" in hreview
    assert "4-hour timeout" in hreview
    assert "user pass blocked (reason in the herder tab)" in hreview
    assert "start the same wait again without `--result-file`" in hreview
    assert "user-pass-status" in herdr
    assert "--result-file" in herdr
