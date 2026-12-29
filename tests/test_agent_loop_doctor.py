"""Failure fixtures for the agent-loop config doctor."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import ModuleType

import pytest


pytestmark = pytest.mark.regression


ROOT = Path(__file__).resolve().parent.parent
DOCTOR = ROOT / ".claude/skills/agent-loop/scripts/config-doctor.py"
TEMPLATE = ROOT / ".claude/skills/agent-loop/agent-loop.config.template"
CRITIQUE_SCRIPTS = ROOT / ".claude/skills/critique/scripts"
PINNED = {
    "AGENT_LOOP_CLAUDE_MODEL": "claude-review",
    "AGENT_LOOP_CLAUDE_EFFORT": "high",
    "AGENT_LOOP_CODEX_MODEL": "codex-review",
    "AGENT_LOOP_CODEX_EFFORT": "medium",
}
TAIL = " $AGENT_LOOP_PR_NUMBER; $AGENT_LOOP_REVIEW_PUSH_HELPER; review-ledger.js write-result --result-file $AGENT_LOOP_REVIEW_RESULT_FILE"


def _project(tmp_path: Path) -> Path:
    project = tmp_path / "consumer"
    skill = project / ".claude/skills/agent-loop"
    scripts = skill / "scripts"
    ledger_dir = project / ".claude/skills/critique/scripts"
    scripts.mkdir(parents=True)
    ledger_dir.mkdir(parents=True)
    shutil.copy2(ROOT / ".claude/skills/agent-loop/scripts/agent-loop-state.py", scripts)
    shutil.copy2(ROOT / ".claude/skills/agent-loop/scripts/review-push.sh", scripts)
    for name in ("review-ledger.js", "review-profile.py", "review-profile.defaults.json"):
        shutil.copy2(CRITIQUE_SCRIPTS / name, ledger_dir)
    # See tests/test_agent_loop.py: sync ships the sibling ESM manifest, and a
    # CommonJS consumer root is the context that needs it.
    shutil.copy2(ROOT / ".claude/skills/critique/scripts/package.json", ledger_dir)
    (project / "package.json").write_text(
        '{"name": "fixture-consumer", "private": true, "type": "commonjs"}\n',
        encoding="utf-8",
    )
    shutil.copy2(
        ROOT / ".claude/skills/agent-loop/prompt.txt.template",
        skill / "prompt.txt",
    )
    shutil.copy2(
        ROOT / ".claude/skills/agent-loop/agent-loop-instructions.md.template",
        project / "agent-loop-instructions.md",
    )
    (skill / "agent-loop.config").write_text(
        "review_contract_version = 3\n"
        "codex_review_hook = deepcritique $AGENT_LOOP_PR_NUMBER; $AGENT_LOOP_REVIEW_PUSH_HELPER; review-ledger.js write-result --result-file $AGENT_LOOP_REVIEW_RESULT_FILE\n"
        'claude_review_hook = claude --effort "$AGENT_LOOP_CLAUDE_EFFORT" /deepcritique $AGENT_LOOP_PR_NUMBER; $AGENT_LOOP_REVIEW_PUSH_HELPER; review-ledger.js write-result --result-file $AGENT_LOOP_REVIEW_RESULT_FILE\n',
        encoding="utf-8",
    )
    return project


def _load_doctor() -> ModuleType:
    spec = spec_from_file_location("agent_loop_config_doctor", DOCTOR)
    assert spec and spec.loader
    module = module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _run(
    project: Path,
    *,
    path_stubs: tuple[str, ...] = ("deepcritique", "claude"),
    args: tuple[str, ...] = (),
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    # The doctor resolves each review hook's program on PATH. Stub the fixture
    # hooks' programs outside the project tree so the no-mutation assertion and
    # the resolution check both hold on a machine without those CLIs.
    # PATH is exactly that directory: a developer box has the real CLIs
    # installed, and inheriting them would make the missing-CLI cases pass
    # for the wrong reason.
    bin_dir = project.parent / "bin"
    bin_dir.mkdir(exist_ok=True)
    for existing in bin_dir.iterdir():
        existing.unlink()
    for command in ("bash", "env", "node", "python3"):
        executable = shutil.which(command)
        assert executable is not None
        (bin_dir / command).symlink_to(executable)
    for name in path_stubs:
        stub = bin_dir / name
        stub.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
        stub.chmod(0o755)
    env = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith(("AGENT_LOOP_", "ACTIVELOOM_REVIEW_"))
    }
    env["PATH"] = str(bin_dir)
    env["ACTIVELOOM_REVIEW_PROFILE"] = str(project.parent / "review-profile.json")
    env.update(extra_env or {})
    return subprocess.run(
        ["python3", str(DOCTOR), "--project-dir", str(project), *args],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )


def test_doctor_accepts_current_contract_without_mutation(tmp_path: Path) -> None:
    project = _project(tmp_path)
    assert "config_doctor = true" in (
        ROOT / ".claude/skills/agent-loop/agent-loop.config.template"
    ).read_text(encoding="utf-8")
    assert "CONFIG_DOCTOR=true" in (
        ROOT / ".claude/skills/agent-loop/scripts/agent-loop.sh"
    ).read_text(encoding="utf-8")
    before = sorted(path.relative_to(project) for path in project.rglob("*"))
    result = _run(project)
    assert result.returncode == 0, result.stderr
    assert "compatible" in result.stdout
    assert sorted(path.relative_to(project) for path in project.rglob("*")) == before


@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        ("review_contract_version = 3", "review_contract_version = 2", "must be 3"),
        ("write-result", "AGENT_LOOP_REVIEW_OUTCOME_FILE", "obsolete review ownership"),
        ("/deepcritique", "/deepgrill", "must invoke deepcritique"),
        ("AGENT_LOOP_REVIEW_PUSH_HELPER", "git push", "review push helper"),
    ],
)
def test_doctor_failure_fixtures(
    tmp_path: Path, old: str, new: str, message: str
) -> None:
    project = _project(tmp_path)
    config = project / ".claude/skills/agent-loop/agent-loop.config"
    config.write_text(config.read_text(encoding="utf-8").replace(old, new), encoding="utf-8")
    result = _run(project)
    assert result.returncode != 0
    assert message in result.stderr


def test_doctor_rejects_worker_prompt_that_requires_masked_gh(tmp_path: Path) -> None:
    project = _project(tmp_path)
    prompt = project / ".claude/skills/agent-loop/prompt.txt"
    prompt.write_text(
        "Run gh issue view 7, then read AGENT_LOOP_ISSUE_TITLE and AGENT_LOOP_ISSUE_BODY. Create a local commit; do not push.\n",
        encoding="utf-8",
    )
    result = _run(project)
    assert result.returncode != 0
    assert "require masked gh" in result.stderr


def test_doctor_rejects_worker_instructions_that_require_masked_gh(
    tmp_path: Path,
) -> None:
    project = _project(tmp_path)
    instructions = project / "agent-loop-instructions.md"
    instructions.write_text(
        "Read AGENT_LOOP_ISSUE_TITLE and AGENT_LOOP_ISSUE_BODY, then run gh pr create.\n",
        encoding="utf-8",
    )
    result = _run(project)
    assert result.returncode != 0
    assert "require masked gh" in result.stderr


def test_doctor_warns_when_the_worker_is_not_told_where_to_write_its_handoff(
    tmp_path: Path,
) -> None:
    project = _project(tmp_path)
    result = _run(project)
    assert result.returncode == 0, result.stderr
    assert "AGENT_LOOP_HANDOFF_FILE" not in result.stderr

    for path in (
        project / ".claude/skills/agent-loop/prompt.txt",
        project / "agent-loop-instructions.md",
    ):
        path.write_text(
            path.read_text(encoding="utf-8").replace("AGENT_LOOP_HANDOFF_FILE", "a local file"),
            encoding="utf-8",
        )
    result = _run(project)
    assert result.returncode == 0, result.stderr
    assert "do not name AGENT_LOOP_HANDOFF_FILE" in result.stderr


def test_doctor_rejects_incompatible_review_push_protocol(tmp_path: Path) -> None:
    project = _project(tmp_path)
    review_push = project / ".claude/skills/agent-loop/scripts/review-push.sh"
    review_push.write_text("#!/usr/bin/env bash\nprintf '2\\n'\n", encoding="utf-8")
    review_push.chmod(0o755)
    result = _run(project)
    assert result.returncode != 0
    assert "review-push protocol is incompatible" in result.stderr


def test_doctor_fails_before_claim_when_a_reviewer_cli_is_missing(tmp_path: Path) -> None:
    # Without this check a run claimed the issue, ran the worker, pushed, and
    # opened the draft PR before discovering the missing CLI at its review leg.
    project = _project(tmp_path)
    result = _run(project, path_stubs=("deepcritique",))
    assert result.returncode != 0
    assert "claude_review_hook invokes 'claude', which is not installed on PATH" in result.stderr


@pytest.mark.parametrize(
    ("hook_prefix", "stubs", "expect_failure"),
    [
        # A leading environment assignment is skipped; the program after it is resolved.
        ("FOO=1 claude", ("deepcritique", "claude"), False),
        ("FOO=1 claude", ("deepcritique",), True),
        # Shell syntax cannot be resolved statically and is left alone.
        ("if true; then claude", ("deepcritique",), False),
        (": && claude", ("deepcritique",), False),
    ],
)
def test_doctor_resolves_the_first_program_word_only(
    tmp_path: Path, hook_prefix: str, stubs: tuple[str, ...], expect_failure: bool
) -> None:
    project = _project(tmp_path)
    config = project / ".claude/skills/agent-loop/agent-loop.config"
    text = config.read_text(encoding="utf-8").replace(
        "claude_review_hook = claude", f"claude_review_hook = {hook_prefix}"
    )
    config.write_text(text, encoding="utf-8")
    result = _run(project, path_stubs=stubs)
    assert (result.returncode != 0) == expect_failure, result.stderr


def test_doctor_warns_when_a_codex_exec_hook_leaves_stdin_open(tmp_path: Path) -> None:
    # The wrapper redirects stdin itself; the warning protects the same hook
    # string when it is pasted and run outside the wrapper.
    project = _project(tmp_path)
    config = project / ".claude/skills/agent-loop/agent-loop.config"
    open_stdin = config.read_text(encoding="utf-8").replace(
        "codex_review_hook = deepcritique", "codex_review_hook = codex exec deepcritique"
    )
    config.write_text(open_stdin, encoding="utf-8")
    result = _run(project, path_stubs=("codex", "claude"))
    assert result.returncode == 0, result.stderr
    assert "warning: codex_review_hook runs codex exec without '</dev/null'" in result.stderr

    closed = open_stdin.replace(
        "--result-file $AGENT_LOOP_REVIEW_RESULT_FILE\nclaude_review_hook",
        "--result-file $AGENT_LOOP_REVIEW_RESULT_FILE </dev/null\nclaude_review_hook",
    )
    assert closed != open_stdin
    config.write_text(closed, encoding="utf-8")
    result = _run(project, path_stubs=("codex", "claude"))
    assert result.returncode == 0, result.stderr
    assert "codex exec" not in result.stderr


@pytest.mark.parametrize(
    ("override", "warns"),
    [
        ("CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=0 claude", True),
        ("env -u CLAUDE_CODE_DISABLE_BACKGROUND_TASKS claude", True),
        (": && unset CLAUDE_CODE_DISABLE_BACKGROUND_TASKS && claude", True),
        ("CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1 claude", False),
    ],
)
def test_doctor_warns_when_a_hook_overrides_foreground_tasks(
    tmp_path: Path, override: str, warns: bool
) -> None:
    project = _project(tmp_path)
    config = project / ".claude/skills/agent-loop/agent-loop.config"
    config.write_text(
        config.read_text(encoding="utf-8").replace(
            "claude_review_hook = claude", f"claude_review_hook = {override}"
        ),
        encoding="utf-8",
    )
    result = _run(project)
    assert result.returncode == 0, result.stderr
    assert (
        "claude_review_hook overrides CLAUDE_CODE_DISABLE_BACKGROUND_TASKS" in result.stderr
    ) == warns


def _set_hooks(project: Path, *, claude: str | None = None, codex: str | None = None) -> Path:
    config = project / ".claude/skills/agent-loop/agent-loop.config"
    lines = []
    for line in config.read_text(encoding="utf-8").splitlines():
        if claude is not None and line.startswith("claude_review_hook ="):
            line = f"claude_review_hook = {claude}{TAIL}"
        if codex is not None and line.startswith("codex_review_hook ="):
            line = f"codex_review_hook = {codex}{TAIL}"
        lines.append(line)
    config.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return config


def _write_profile(project: Path, **overrides: str) -> None:
    engines: dict[str, dict[str, object]] = {
        "claude": {"model": "claude-review", "effort": "high"},
        "codex": {"model": "codex-review", "effort": "medium"},
    }
    for name, value in overrides.items():
        engine, field = name.split("_")
        engines[engine][field] = value
    for settings in engines.values():
        settings["worker"] = dict(settings)
    defaults = json.loads(
        (CRITIQUE_SCRIPTS / "review-profile.defaults.json").read_text(encoding="utf-8")
    )
    (project.parent / "review-profile.json").write_text(
        json.dumps(
            {
                "schema_version": 2,
                "defaults_version": defaults["defaults_version"],
                "confirmed_at": "2026-01-01T00:00:00Z",
                "engines": engines,
                "order": defaults["order"],
            }
        ),
        encoding="utf-8",
    )


# Realistic literal shapes: (hook key, hook command, flag the error names, literal value).
CONFLICTING_LITERALS = [
    ("claude", "claude --print --effort low /deepcritique", "--effort", "low"),
    ("claude", "claude --effort=low /deepcritique", "--effort", "low"),
    ("claude", "claude -p --model claude-other /deepcritique", "--model", "claude-other"),
    ("claude", "claude -p --model='claude-other' /deepcritique", "--model", "claude-other"),
    ("claude", 'timeout 3600 claude -p --model "claude-other" /deepcritique', "--model", "claude-other"),
    ("codex", "codex exec -m gpt-other /deepcritique", "-m", "gpt-other"),
    ("codex", "codex exec --model gpt-other /deepcritique", "--model", "gpt-other"),
    ("codex", "codex exec -c model=gpt-other /deepcritique", "-c model", "gpt-other"),
    (
        "codex",
        "codex exec -c model_reasoning_effort=high /deepcritique",
        "-c model_reasoning_effort",
        "high",
    ),
    (
        "codex",
        "codex exec -c 'model_reasoning_effort=\"xhigh\"' /deepcritique",
        "-c model_reasoning_effort",
        "xhigh",
    ),
    ("codex", 'codex exec -c "model=\\"gpt-other\\"" /deepcritique', "-c model", "gpt-other"),
    (
        "codex",
        'codex exec -c "model_reasoning_effort=\\"xhigh\\"" /deepcritique',
        "-c model_reasoning_effort",
        "xhigh",
    ),
]


@pytest.mark.parametrize(("engine", "command", "flag", "value"), CONFLICTING_LITERALS)
def test_doctor_refuses_a_hook_literal_that_conflicts_with_the_pinned_settings(
    tmp_path: Path, engine: str, command: str, flag: str, value: str
) -> None:
    project = _project(tmp_path)
    _set_hooks(project, **{engine: command})
    result = _run(
        project,
        path_stubs=("deepcritique", "claude", "codex", "timeout"),
        args=("--settings-from-env",),
        extra_env=PINNED,
    )
    assert result.returncode == 1
    field = "effort" if "effort" in flag else "model"
    expected = PINNED[f"AGENT_LOOP_{engine.upper()}_{field.upper()}"]
    assert f"{engine}_review_hook passes {flag} {value}" in result.stderr
    assert f"{engine} {field} {expected}" in result.stderr
    assert "Edit the hook so it reads" in result.stderr
    assert f"$AGENT_LOOP_{engine.upper()}_{field.upper()}" in result.stderr


@pytest.mark.parametrize(
    ("engine", "command", "flag", "value"),
    [
        ("claude", "result=$(claude --effort low -p hello) /deepcritique", "--effort", "low"),
        ("claude", 'result="$(claude --effort low -p hello)" /deepcritique', "--effort", "low"),
        ("claude", 'echo "# $(claude --effort low)" /deepcritique', "--effort", "low"),
        ("claude", "echo tag#$(claude --effort low) /deepcritique", "--effort", "low"),
        ("claude", 'echo "$(claude --effort low -p "a ) b")" /deepcritique', "--effort", "low"),
        ("claude", 'echo "$(printf "%s" "$(claude --effort low)")" /deepcritique', "--effort", "low"),
        ("claude", "result=$(date; claude --effort low) /deepcritique", "--effort", "low"),
        ("claude", 'claude -p "$(claude --effort low -p hello)" /deepcritique', "--effort", "low"),
        (
            "claude",
            'export CLAUDE_CODE_EFFORT_LEVEL=low; echo "$(claude -p hello)" /deepcritique',
            "CLAUDE_CODE_EFFORT_LEVEL",
            "low",
        ),
        # The outer assignment and command still read as they do without the substitution.
        (
            "claude",
            'ROOT="$(git -C "/a b" rev-parse HEAD)" ANTHROPIC_MODEL=other claude -p /deepcritique',
            "ANTHROPIC_MODEL",
            "other",
        ),
        ("claude", 'claude -p "$(date)" --effort low /deepcritique', "--effort", "low"),
        ("codex", 'echo "$(codex exec -c model_reasoning_effort=low)" /deepcritique', "-c model_reasoning_effort", "low"),
    ],
)
def test_doctor_refuses_a_conflicting_literal_in_a_command_substitution(
    tmp_path: Path, engine: str, command: str, flag: str, value: str
) -> None:
    project = _project(tmp_path)
    _set_hooks(project, **{engine: command})
    result = _run(
        project,
        path_stubs=("deepcritique", "claude", "codex", "echo"),
        args=("--settings-from-env",),
        extra_env=PINNED,
    )
    assert result.returncode == 1
    assert f"{engine}_review_hook passes {flag} {value}" in result.stderr


@pytest.mark.parametrize(
    "command",
    [
        # Process substitutions, redirect targets included.
        "printf test > >(claude --effort low -p hello)",
        "cat <(claude --effort low -p hello)",
        "printf %s > >(printf %s <(claude --effort low -p hello))",
        "cat <(case x in x) claude --effort low -p hello;; esac)",
        "case a in a|echo) claude --effort low ;; esac",
        "case echo in echo) claude --effort low ;; esac",
        "printf %s > >(case x in x) claude --effort low -p hello;; esac)",
        "printf %s > >(cat)#tag; claude --effort low -p hello",
        "claude --mcp-config <(cat a; cat b) --effort low -p hello",
        "cat <(# it's a note\nclaude --effort low -p hello)",
        # Text printed for a shell to run.
        "echo claude --effort low > s; bash s",
        "echo claude --effort low > s; . ./s",
        "echo claude --effort low > s; ./s",
        "echo claude --effort low | tee s; sh s",
        "{ :; echo claude --effort low; } | bash",
        "for i in 1; do echo claude --effort low; done | bash",
        "if true; then echo claude --effort low; fi | bash",
        "case a in a) echo claude --effort low;; esac | bash",
        "echo claude --effort low | if true; then bash; fi",
        "echo claude --effort low | { read -r c; $c; }",
        "while read -r c; do $c; done < <(echo claude --effort low)",
        'c=$(echo claude --effort low); eval "$c"',
        "c=$(echo claude --effort low); $c",
        "f() { echo claude --effort low; }; $(f)",
        "echo claude --effort low | xargs env",
        ">| echo claude --effort low",
        "<<< echo claude --effort low",
        "echo `env claude --effort low -p hello`",
        "$(echo claude --effort low)",
        "FOO=1 $(echo claude --effort low)",
        "env FOO=1 $(echo claude --effort low)",
        "nice -n 10 $(echo claude --effort low)",
        "time -p $(echo claude --effort low)",
        "nohup $(echo claude --effort low)",
        ">log $(echo claude --effort low)",
        "exec $(echo claude --effort low)",
        "if true; then $(echo claude --effort low); fi",
        "{ $(echo claude --effort low); }",
        "source <(echo claude --effort low)",
        "FOO=1 source <(echo claude --effort low)",
        "builtin . <(echo claude --effort low)",
        "bash <(echo claude --effort low)",
        "echo claude --effort low > >(builtin source /dev/stdin)",
        "echo claude --effort low | FOO=1 source /dev/stdin",
        "echo claude --effort low |& tee log | bash",
        "echo claude --effort low | $BASH",
        "X=bash; echo claude --effort low | $X",
        "echo claude --effort low | dd of=s; chmod 755 s; ./s",
        "echo claude --effort low | sort -o s; chmod 755 s; ./s",
        "echo claude --effort low | sed e",
        "echo claude --effort low | awk '{system($0)}'",
        "install -m755 <(echo claude --effort low) s; ./s",
        "C=$(echo claude --effort low); D=C; ${!D}",
        "C[0]=$(echo claude --effort low); $C",
        ": ${X:=$(echo claude --effort low)}; $X",
        ": $(echo claude --effort low); $_",
        "coproc echo claude --effort low; read -ru ${COPROC[0]} c; $c",
        r"\read c < <(echo claude --effort low); $c",
        "printf -v c '%s ' claude --effort low; $c",
        "function f { echo claude --effort low; }; $(f)",
        "c=`echo claude --effort low`; $c",
        "mapfile -t c < <(echo claude --effort low); ${c[0]}",
        "if [[ x ]] then $(echo claude --effort low); fi",
        "X=$(date) $(echo claude --effort low)",
        # Flags the launch takes from a substitution.
        "claude $(echo --effort low)",
        "claude `echo --effort low`",
        "claude $(printf '%s ' --effort low)",
        # Shell syntax ahead of the launch.
        "if [[ x ]] then claude --effort low; fi",
        ">& echo claude --effort low",
        "{fd}> echo claude --effort low",
        r"echo $'it\'s'; claude --effort low",
        r"r=$(echo $'don\'t'; claude --effort low -p hello)",
        r'''echo "$(echo $'it\'s'; eval "$(echo claude --effort low)")"''',
        r"echo \>| claude --effort low",
        # An option's operand named like a printing command.
        "exec -a printf claude --effort low -p hello",
        "env -a printf claude --effort low -p hello",
        "env --argv0 printf claude --effort low -p hello",
        "env --unknown printf claude --effort low -p hello",
        "env -u $NAMES printf claude --effort low -p hello",
        "env -iu $NAMES printf claude --effort low",
        "env -C $DIR printf claude --effort low",
        "exec -a $NAME printf claude --effort low",
        "sudo -u $NAME printf claude --effort low",
        'env -S "env -u" printf claude --effort low',
    ],
)
def test_doctor_refuses_a_literal_the_shell_runs_indirectly(tmp_path: Path, command: str) -> None:
    project = _project(tmp_path)
    module = _load_doctor()
    assert [(item.flag, item.value) for item in module._hook_literals("claude_review_hook", command)] == [("--effort", "low")]
    if "\n" not in command:  # A config value is one line.
        _set_hooks(project, claude=f"true; {command} /deepcritique")
        result = _run(project, path_stubs=("deepcritique", "true"), args=("--settings-from-env",), extra_env=PINNED)
        assert result.returncode == 1
        assert "claude_review_hook passes --effort low" in result.stderr


@pytest.mark.parametrize("quote", ["", '"'])
def test_doctor_accepts_a_matching_literal_in_a_command_substitution(tmp_path: Path, quote: str) -> None:
    project = _project(tmp_path)
    _set_hooks(project, claude=f"result={quote}$(claude --effort high -p hello){quote} /deepcritique")
    result = _run(project, path_stubs=("deepcritique", "claude"), args=("--settings-from-env",), extra_env=PINNED)
    assert result.returncode == 0, result.stderr
    assert "claude_review_hook passes --effort high literally" in result.stderr


@pytest.mark.parametrize(
    "hook",
    [
        "echo '$(claude --effort low)'; claude -p /deepcritique",
        'claude -p /deepcritique # "$(claude --effort low)"',
        'echo "$(printf %s claude --effort low)"; claude -p /deepcritique',
        'claude -p "review $(date) --effort low" /deepcritique',
        'claude -p "$(echo "--effort low")" /deepcritique',
        'echo "$(export CLAUDE_CODE_EFFORT_LEVEL=low)"; claude -p /deepcritique',
        'echo "<(claude --effort low)" ">(claude --effort low)"; claude -p /deepcritique',
        "echo '>(claude --effort low)'; claude -p /deepcritique",
        "echo hi > >(printf %s claude --effort low); claude -p /deepcritique",
        "echo $(echo claude --effort low); claude -p /deepcritique",
        "echo claude --effort low | cat; claude -p /deepcritique",
        'CLAUDE_CODE_EFFORT_LEVEL="$(cat level)" claude -p /deepcritique',
    ],
)
def test_doctor_keeps_text_around_a_command_substitution_inert(tmp_path: Path, hook: str) -> None:
    project = _project(tmp_path)
    _set_hooks(project, claude=hook)
    # No profile exists, so any literal the doctor found would fail resolution.
    result = _run(project, path_stubs=("deepcritique", "claude", "echo"))
    assert result.returncode == 0, result.stderr


def test_doctor_resolves_the_profile_when_run_standalone(tmp_path: Path) -> None:
    project = _project(tmp_path)
    _set_hooks(project, claude="claude -p --effort low /deepcritique")

    _write_profile(project, claude_effort="low")
    result = _run(project)
    assert result.returncode == 0, result.stderr
    assert "matches the user profile" in result.stderr

    _write_profile(project, claude_effort="high")
    result = _run(project)
    assert result.returncode == 1
    assert "passes --effort low, but the user profile set claude effort high" in result.stderr
    assert "Edit the hook so it reads" in result.stderr

    # A repository override is honoured for the repository named by --repo.
    subprocess.run(
        [
            "python3",
            str(project / ".claude/skills/critique/scripts/review-profile.py"),
            "set",
            "--repo",
            "fixture/consumer",
            "claude.effort=low",
        ],
        env={**os.environ, "ACTIVELOOM_REVIEW_PROFILE": str(tmp_path / "review-profile.json")},
        check=True,
        capture_output=True,
    )
    result = _run(project, args=("--repo", "fixture/consumer"))
    assert result.returncode == 0, result.stderr
    assert "matches the repository override" in result.stderr


def test_doctor_accepts_a_matching_literal_with_an_edit_warning(tmp_path: Path) -> None:
    project = _project(tmp_path)
    _set_hooks(project, claude="claude -p --model claude-review --effort high /deepcritique")
    result = _run(project, args=("--settings-from-env",), extra_env=PINNED)
    assert result.returncode == 0, result.stderr
    assert "claude_review_hook passes --model claude-review literally" in result.stderr
    assert "claude_review_hook passes --effort high literally" in result.stderr
    assert "Edit the hook so it reads" in result.stderr


def test_doctor_needs_no_profile_for_hooks_that_read_the_variables(tmp_path: Path) -> None:
    project = _project(tmp_path)
    _set_hooks(
        project,
        claude='claude -p --model "$AGENT_LOOP_CLAUDE_MODEL" --effort="${AGENT_LOOP_CLAUDE_EFFORT}" /deepcritique',
    )
    assert not (tmp_path / "review-profile.json").exists()
    result = _run(project)
    assert result.returncode == 0, result.stderr
    assert "literally" not in result.stderr


def test_doctor_names_review_setup_when_a_literal_cannot_be_checked(tmp_path: Path) -> None:
    project = _project(tmp_path)
    _set_hooks(project, claude="claude -p --effort low /deepcritique")
    result = _run(project)
    assert result.returncode == 1
    assert "cannot resolve claude reviewer settings" in result.stderr
    assert "review-setup" in result.stderr
    assert "edit the hooks so they" in result.stderr


def test_doctor_settings_from_env_requires_the_pinned_variables(tmp_path: Path) -> None:
    project = _project(tmp_path)
    _set_hooks(project, claude="claude -p --effort low /deepcritique")
    result = _run(project, args=("--settings-from-env",))
    assert result.returncode == 1
    assert "needs AGENT_LOOP_CLAUDE_MODEL and AGENT_LOOP_CLAUDE_EFFORT" in result.stderr


@pytest.mark.parametrize(
    ("engine", "hook"),
    [
        # Another program's -m, flags in a command before or after the
        # engine's, and prose.
        ("claude", "python3 -m deepcritique; claude -p /deepcritique"),
        ("claude", "echo --effort low; claude -p /deepcritique"),
        ("claude", "claude -p /deepcritique now; echo --effort low --model x"),
        ("claude", "claude -p /deepcritique && echo --model x | cat"),
        ("codex", "codex exec deepcritique now; python3 -m pytest -c model=x"),
        ("codex", "codex exec deepcritique || echo --model x"),
        ("claude", "claude -p '/deepcritique' && echo '--model x'"),
    ],
)
def test_doctor_reads_literals_only_from_the_engine_command(
    tmp_path: Path, engine: str, hook: str
) -> None:
    project = _project(tmp_path)
    _set_hooks(project, **{engine: hook})
    # No profile exists, so any literal the doctor found would fail resolution.
    result = _run(project, path_stubs=("deepcritique", "claude", "codex", "echo"))
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("key", ["claude_effort_policy", "worker_model", "worker_fallback_model", "worker_effort"])
def test_doctor_refuses_retired_keys_and_says_to_remove_them(tmp_path: Path, key: str) -> None:
    project = _project(tmp_path)
    config = project / ".claude/skills/agent-loop/agent-loop.config"
    base = config.read_text(encoding="utf-8")

    config.write_text(base + f"{key} = low\n", encoding="utf-8")
    result = _run(project)
    assert result.returncode == 1
    assert f"{key} is retired" in result.stderr
    assert "Remove it from the config" in result.stderr

    # An empty key has no effect, so it is reported rather than refused.
    config.write_text(base + f"{key} =\n", encoding="utf-8")
    result = _run(project)
    assert result.returncode == 0, result.stderr
    assert f"warning: {key} is retired and has no effect" in result.stderr


def test_doctor_no_longer_accepts_the_claude_effort_option(tmp_path: Path) -> None:
    project = _project(tmp_path)
    result = _run(project, args=("--claude-effort", "low"))
    assert result.returncode == 2
    assert "unrecognized arguments: --claude-effort" in result.stderr


def test_doctor_has_no_migrate_mode(tmp_path: Path) -> None:
    project = _project(tmp_path)
    result = _run(project, args=("--migrate",))
    assert result.returncode == 2
    assert "unrecognized arguments: --migrate" in result.stderr


def test_template_ships_in_the_variable_form(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    text = TEMPLATE.read_text(encoding="utf-8")
    keys = {
        line.split("=", 1)[0].strip()
        for line in text.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    }
    assert keys.isdisjoint(
        {"claude_effort_policy", "worker_model", "worker_fallback_model", "worker_effort"}
    )
    spec = spec_from_file_location("config_doctor", DOCTOR)
    assert spec is not None and spec.loader is not None
    module = module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    examples = re.findall(r"^#\s+((claude|codex)_review_hook)\s+=(.*)$", text, re.MULTILINE)
    assert [engine for _, engine, _ in examples] == ["claude", "codex"]
    for key, engine, hook in examples:
        flag = "--model" if engine == "claude" else "-m"
        model_variable = f"AGENT_LOOP_{engine.upper()}_MODEL"
        assert (
            f'$([ "${model_variable}" = inherit ] || '
            f"printf -- '{flag} %s' \"${model_variable}\")"
        ) in hook
        assert f'"$AGENT_LOOP_{engine.upper()}_EFFORT"' in hook
        assert module._hook_literals(key, hook) == []


# The Claude CLI's own model and effort variables, assigned before its launch
# word, defeat the pin exactly as a hard-coded flag does.
@pytest.mark.parametrize(
    ("command", "name", "value", "field"),
    [
        ("CLAUDE_CODE_EFFORT_LEVEL=low claude -p /deepcritique", "CLAUDE_CODE_EFFORT_LEVEL", "low", "effort"),
        ("ANTHROPIC_MODEL=claude-other claude -p /deepcritique", "ANTHROPIC_MODEL", "claude-other", "model"),
        (
            "ANTHROPIC_MODEL='claude-other' CLAUDE_CODE_EFFORT_LEVEL=high claude -p /deepcritique",
            "ANTHROPIC_MODEL",
            "claude-other",
            "model",
        ),
        ('env CLAUDE_CODE_EFFORT_LEVEL="low" claude -p /deepcritique', "CLAUDE_CODE_EFFORT_LEVEL", "low", "effort"),
        ('env "CLAUDE_CODE_EFFORT_LEVEL=low" claude -p /deepcritique', "CLAUDE_CODE_EFFORT_LEVEL", "low", "effort"),
        ('env "CLAUDE_CODE_EFFORT_LEVEL"=low claude -p /deepcritique', "CLAUDE_CODE_EFFORT_LEVEL", "low", "effort"),
        ("env 'ANTHROPIC_MODEL=claude-other' claude -p /deepcritique", "ANTHROPIC_MODEL", "claude-other", "model"),
        ('timeout 60 env CLAUDE_CODE_EFFORT_LEVEL=l"ow" claude -p /deepcritique', "CLAUDE_CODE_EFFORT_LEVEL", "low", "effort"),
        ("timeout --signal=TERM 60 env -u FOO CLAUDE_CODE_EFFORT_LEVEL=low claude -p /deepcritique", "CLAUDE_CODE_EFFORT_LEVEL", "low", "effort"),
        ("timeout -k 15 60 env CLAUDE_CODE_EFFORT_LEVEL=low claude -p /deepcritique", "CLAUDE_CODE_EFFORT_LEVEL", "low", "effort"),
        ("export CLAUDE_CODE_EFFORT_LEVEL=low; claude -p /deepcritique", "CLAUDE_CODE_EFFORT_LEVEL", "low", "effort"),
        ("export CLAUDE_CODE_EFFORT_LEVEL=low && claude -p /deepcritique", "CLAUDE_CODE_EFFORT_LEVEL", "low", "effort"),
        ("declare -x ANTHROPIC_MODEL=claude-other; claude -p /deepcritique", "ANTHROPIC_MODEL", "claude-other", "model"),
        ("(CLAUDE_CODE_EFFORT_LEVEL=low claude -p /deepcritique )", "CLAUDE_CODE_EFFORT_LEVEL", "low", "effort"),
        ("BIN=/opt/claude CLAUDE_CODE_EFFORT_LEVEL=low claude -p /deepcritique", "CLAUDE_CODE_EFFORT_LEVEL", "low", "effort"),
        ("env ROOT=$(pwd) CLAUDE_CODE_EFFORT_LEVEL=low claude -p /deepcritique", "CLAUDE_CODE_EFFORT_LEVEL", "low", "effort"),
        ("ROOT=$(git rev-parse --show-toplevel) ANTHROPIC_MODEL=other claude -p /deepcritique", "ANTHROPIC_MODEL", "other", "model"),
        ("export ANTHROPIC_MODEL=other; env -u ANTHROPIC_MODEL claude -v; claude -p /deepcritique", "ANTHROPIC_MODEL", "other", "model"),
        ("CLAUDE_CODE_EFFORT_LEVEL=low timeout 3600 claude -p /deepcritique", "CLAUDE_CODE_EFFORT_LEVEL", "low", "effort"),
        ("CLAUDE_CODE_EFFORT_LEVEL=low; export CLAUDE_CODE_EFFORT_LEVEL; claude -p /deepcritique", "CLAUDE_CODE_EFFORT_LEVEL", "low", "effort"),
        ("export CLAUDE_CODE_EFFORT_LEVEL; CLAUDE_CODE_EFFORT_LEVEL=low; claude -p /deepcritique", "CLAUDE_CODE_EFFORT_LEVEL", "low", "effort"),
        ("export CLAUDE_CODE_EFFORT_LEVEL=high; CLAUDE_CODE_EFFORT_LEVEL=low; claude -p /deepcritique", "CLAUDE_CODE_EFFORT_LEVEL", "low", "effort"),
        ("export CLAUDE_CODE_EFFORT_LEVEL=low; (unset CLAUDE_CODE_EFFORT_LEVEL); claude -p /deepcritique", "CLAUDE_CODE_EFFORT_LEVEL", "low", "effort"),
        ("env -C /tmp/claude CLAUDE_CODE_EFFORT_LEVEL=low claude -p /deepcritique", "CLAUDE_CODE_EFFORT_LEVEL", "low", "effort"),
        ("env -u claude CLAUDE_CODE_EFFORT_LEVEL=low claude -p /deepcritique", "CLAUDE_CODE_EFFORT_LEVEL", "low", "effort"),
        ("env -iu FOO CLAUDE_CODE_EFFORT_LEVEL=low claude -p /deepcritique", "CLAUDE_CODE_EFFORT_LEVEL", "low", "effort"),
        ("time -p CLAUDE_CODE_EFFORT_LEVEL=low claude -p /deepcritique", "CLAUDE_CODE_EFFORT_LEVEL", "low", "effort"),
        ("</dev/null CLAUDE_CODE_EFFORT_LEVEL=low claude -p /deepcritique", "CLAUDE_CODE_EFFORT_LEVEL", "low", "effort"),
    ],
)
def test_doctor_refuses_a_conflicting_cli_variable_assigned_before_the_launch(
    tmp_path: Path, command: str, name: str, value: str, field: str
) -> None:
    project = _project(tmp_path)
    _set_hooks(project, claude=command)
    result = _run(
        project,
        path_stubs=("deepcritique", "claude", "timeout"),
        args=("--settings-from-env",),
        extra_env=PINNED,
    )
    assert result.returncode == 1
    assert f"claude_review_hook passes {name} {value}" in result.stderr
    assert f"claude {field} {PINNED[f'AGENT_LOOP_CLAUDE_{field.upper()}']}" in result.stderr
    assert f"$AGENT_LOOP_CLAUDE_{field.upper()}" in result.stderr


def test_doctor_warns_on_a_matching_cli_variable_assigned_before_the_launch(tmp_path: Path) -> None:
    project = _project(tmp_path)
    _set_hooks(project, claude="CLAUDE_CODE_EFFORT_LEVEL=high claude -p /deepcritique")
    result = _run(project, args=("--settings-from-env",), extra_env=PINNED)
    assert result.returncode == 0, result.stderr
    assert "claude_review_hook passes CLAUDE_CODE_EFFORT_LEVEL high literally" in result.stderr


@pytest.mark.parametrize(
    "hook",
    [
        'CLAUDE_CODE_EFFORT_LEVEL="$AGENT_LOOP_CLAUDE_EFFORT" claude -p /deepcritique',
        "ANTHROPIC_MODEL=${AGENT_LOOP_CLAUDE_MODEL} claude -p /deepcritique",
        'ANTHROPIC_MODEL=claude-"$VERSION" claude -p /deepcritique',
        'ANTHROPIC_MODEL="claude-"${VERSION} claude -p /deepcritique',
        "echo CLAUDE_CODE_EFFORT_LEVEL=low claude; claude -p /deepcritique",
        # Another command's assignment, and the text in a quoted argument.
        "CLAUDE_CODE_EFFORT_LEVEL=low echo x; claude -p /deepcritique",
        'export CLAUDE_CODE_EFFORT_LEVEL="$AGENT_LOOP_CLAUDE_EFFORT"; claude -p /deepcritique',
        "declare CLAUDE_CODE_EFFORT_LEVEL=low; claude -p /deepcritique",
        "claude -p '/deepcritique'; export CLAUDE_CODE_EFFORT_LEVEL=low",
        "claude -p '/deepcritique CLAUDE_CODE_EFFORT_LEVEL=low'",
        "MY_ANTHROPIC_MODEL=x claude -p /deepcritique",
        "ANTHROPIC_MODEL=$(printf '%s' model) claude -p /deepcritique",
        "export CLAUDE_CODE_EFFORT_LEVEL=low; unset CLAUDE_CODE_EFFORT_LEVEL; claude -p /deepcritique",
        "export CLAUDE_CODE_EFFORT_LEVEL=low; env -u CLAUDE_CODE_EFFORT_LEVEL claude -p /deepcritique",
        "export ANTHROPIC_MODEL=other; env --unset=ANTHROPIC_MODEL claude -p /deepcritique",
        "export ANTHROPIC_MODEL=other; export ANTHROPIC_MODEL=$MODEL; claude -p /deepcritique",
        "export ANTHROPIC_MODEL=other; ANTHROPIC_MODEL=$MODEL claude -p /deepcritique",
        'export CLAUDE_CODE_EFFORT_LEVEL=low; CLAUDE_CODE_EFFORT_LEVEL="$AGENT_LOOP_CLAUDE_EFFORT"; claude -p /deepcritique',
        "export CLAUDE_CODE_EFFORT_LEVEL=low; export -n CLAUDE_CODE_EFFORT_LEVEL; claude -p /deepcritique",
        "export CLAUDE_CODE_EFFORT_LEVEL=low; declare +x CLAUDE_CODE_EFFORT_LEVEL; claude -p /deepcritique",
        "(export CLAUDE_CODE_EFFORT_LEVEL=low); claude -p /deepcritique",
        "echo ok | export CLAUDE_CODE_EFFORT_LEVEL=low; claude -p /deepcritique",
        "export CLAUDE_CODE_EFFORT_LEVEL=low; echo /tmp/claude /deepcritique",
    ],
)
def test_doctor_ignores_cli_variables_that_do_not_pin_the_launch(tmp_path: Path, hook: str) -> None:
    project = _project(tmp_path)
    _set_hooks(project, claude=hook)
    # No profile exists, so any literal the doctor found would fail resolution.
    result = _run(project, path_stubs=("deepcritique", "claude", "echo"))
    assert result.returncode == 0, result.stderr


# A scheduling wrapper before the launch word still carries the launch's literals.
@pytest.mark.parametrize(
    ("engine", "command", "flag", "value"),
    [
        ("claude", "nice claude --effort low -p /deepcritique", "--effort", "low"),
        ("claude", "nice -n 10 claude --effort low -p /deepcritique", "--effort", "low"),
        ("claude", "nice -n10 claude --effort low -p /deepcritique", "--effort", "low"),
        ("claude", "nice -n -5 claude --effort low -p /deepcritique", "--effort", "low"),
        ("claude", "nice -10 claude --effort low -p /deepcritique", "--effort", "low"),
        ("claude", "nice --adjustment=10 claude --effort low -p /deepcritique", "--effort", "low"),
        ("claude", "nice --adjustment 10 claude --effort low -p /deepcritique", "--effort", "low"),
        ("claude", "nice -n 10 -- claude --effort low -p /deepcritique", "--effort", "low"),
        ("claude", "nohup claude --effort low -p /deepcritique", "--effort", "low"),
        ("claude", "timeout 3600 nice -n 10 nohup claude --effort low -p /deepcritique", "--effort", "low"),
        ("claude", "nice -n 10 env CLAUDE_CODE_EFFORT_LEVEL=low claude -p /deepcritique", "CLAUDE_CODE_EFFORT_LEVEL", "low"),
        ("claude", "ANTHROPIC_MODEL=claude-other nice -n 10 claude -p /deepcritique", "ANTHROPIC_MODEL", "claude-other"),
        ("claude", "env ANTHROPIC_MODEL=claude-other nice claude -p /deepcritique", "ANTHROPIC_MODEL", "claude-other"),
        ("codex", "nice -n 10 codex exec -m gpt-other /deepcritique", "-m", "gpt-other"),
        ("codex", "nice -n10 codex exec -c model_reasoning_effort=high /deepcritique", "-c model_reasoning_effort", "high"),
        ("codex", "nohup codex exec --model gpt-other /deepcritique", "--model", "gpt-other"),
    ],
)
def test_doctor_refuses_a_conflicting_literal_behind_a_scheduling_wrapper(
    tmp_path: Path, engine: str, command: str, flag: str, value: str
) -> None:
    project = _project(tmp_path)
    _set_hooks(project, **{engine: command})
    result = _run(
        project,
        path_stubs=("deepcritique", "claude", "codex", "nice", "nohup", "timeout"),
        args=("--settings-from-env",),
        extra_env=PINNED,
    )
    assert result.returncode == 1
    field = "effort" if "effort" in flag.lower() else "model"
    assert f"{engine}_review_hook passes {flag} {value}" in result.stderr
    assert f"{engine} {field} {PINNED[f'AGENT_LOOP_{engine.upper()}_{field.upper()}']}" in result.stderr


@pytest.mark.parametrize(
    "hook",
    [
        "echo nice claude --effort low; claude -p /deepcritique",
        "nice echo claude --effort low; claude -p /deepcritique",
        "nice -n 10 claude -p '/deepcritique --effort low'",
    ],
)
def test_doctor_ignores_wrapper_text_that_is_not_a_launch(tmp_path: Path, hook: str) -> None:
    project = _project(tmp_path)
    _set_hooks(project, claude=hook)
    # No profile exists, so any literal the doctor found would fail resolution.
    result = _run(project, path_stubs=("deepcritique", "claude", "echo", "nice"))
    assert result.returncode == 0, result.stderr


WRAPPER_STUBS = (
    "deepcritique", "claude", "codex", "echo", "printf", "grep", "nice", "nohup", "timeout",
    "sudo", "runuser", "doas", "xargs", "flock", "setsid", "stdbuf", "ionice", "taskset", "chrt", "mkdir", "git",
)


# A wrapper the prefix parser does not know, spelled in any way, still carries
# the launch's literals: the scan skips it and finds the later engine word.
@pytest.mark.parametrize(
    ("engine", "command", "flag", "value"),
    [
        ("claude", "nohup -- claude --effort low -p /deepcritique", "--effort", "low"),
        ("claude", "nice 2>/dev/null -n 10 claude --effort low -p /deepcritique", "--effort", "low"),
        ("claude", "nice --adj 10 claude --effort low -p /deepcritique", "--effort", "low"),
        ("claude", '"nice" -n 10 claude --effort low -p /deepcritique', "--effort", "low"),
        ("claude", 'nice "-n" 10 claude --effort low -p /deepcritique', "--effort", "low"),
        ("claude", "sudo -u reviewer claude --model claude-other -p /deepcritique", "--model", "claude-other"),
        ("claude", "sudo -u test claude --effort low -p /deepcritique", "--effort", "low"),
        ("claude", "sudo -Eu test claude --effort low -p /deepcritique", "--effort", "low"),
        ("claude", "sudo -Eutest claude --effort low -p /deepcritique", "--effort", "low"),
        ("claude", "sudo --user test claude --effort low -p /deepcritique", "--effort", "low"),
        ("claude", 'sudo "ANTHROPIC_MODEL=claude-other" claude -p /deepcritique', "ANTHROPIC_MODEL", "claude-other"),
        ("claude", "sudo -u reviewer 'CLAUDE_CODE_EFFORT_LEVEL=low' claude -p /deepcritique", "CLAUDE_CODE_EFFORT_LEVEL", "low"),
        ("claude", "runuser -u test -- claude --effort low -p /deepcritique", "--effort", "low"),
        ("claude", "runuser -u claude -- env ANTHROPIC_MODEL=claude-other claude -p /deepcritique", "ANTHROPIC_MODEL", "claude-other"),
        ("claude", "doas -u test claude --effort low -p /deepcritique", "--effort", "low"),
        ("claude", "nice -n 10 command -p claude --effort low -p /deepcritique", "--effort", "low"),
        ("claude", "2> >(tee /tmp/log) claude --effort low -p /deepcritique", "--effort", "low"),
        # A command that never launches ends the scan only as the segment's own command.
        ("claude", "chrt --batch 0 systemd-run --uid git claude --effort low -p /deepcritique", "--effort", "low"),
        ("claude", "flock --timeout 5 /tmp/test claude --effort low -p /deepcritique", "--effort", "low"),
        ("claude", "flock /tmp/test claude --effort low -p /deepcritique", "--effort", "low"),
        ("codex", "flock -w 5 -- /tmp/timeout codex exec -m gpt-other /deepcritique", "-m", "gpt-other"),
        ("claude", 'nice "env" \'CLAUDE_CODE_EFFORT_LEVEL=low\' claude -p /deepcritique', "CLAUDE_CODE_EFFORT_LEVEL", "low"),
        ("claude", "stdbuf -oL setsid claude --effort low -p /deepcritique", "--effort", "low"),
        ("claude", "ionice -c 3 taskset -c 0,1 /usr/local/bin/claude --effort=low -p /deepcritique", "--effort", "low"),
        ("codex", "xargs -0 codex exec -m gpt-other /deepcritique", "-m", "gpt-other"),
        ("codex", "flock -w 5 /tmp/review.lock codex exec -c model_reasoning_effort=high /deepcritique", "-c model_reasoning_effort", "high"),
        ("codex", "sudo -E nice -n 5 codex exec --model gpt-other /deepcritique", "--model", "gpt-other"),
        # The Claude CLI variables stay in force across a wrapper, before it or after its options.
        ("claude", "CLAUDE_CODE_EFFORT_LEVEL=low sudo -E claude -p /deepcritique", "CLAUDE_CODE_EFFORT_LEVEL", "low"),
        ("claude", "sudo -u reviewer ANTHROPIC_MODEL=claude-other claude -p /deepcritique", "ANTHROPIC_MODEL", "claude-other"),
        ("claude", "export CLAUDE_CODE_EFFORT_LEVEL=low; flock /tmp/review.lock claude -p /deepcritique", "CLAUDE_CODE_EFFORT_LEVEL", "low"),
        ("claude", "nohup -- env ANTHROPIC_MODEL=claude-other claude -p /deepcritique", "ANTHROPIC_MODEL", "claude-other"),
        # The scan cannot tell this mention from a launch, so it refuses the
        # conflicting literal, as the scanner before the prefix parser did.
        ("claude", "grep -q claude --model claude-other notes.txt; claude -p /deepcritique", "--model", "claude-other"),
    ],
)
def test_doctor_refuses_a_conflicting_literal_behind_any_wrapper(
    tmp_path: Path, engine: str, command: str, flag: str, value: str
) -> None:
    project = _project(tmp_path)
    _set_hooks(project, **{engine: command})
    result = _run(project, path_stubs=WRAPPER_STUBS, args=("--settings-from-env",), extra_env=PINNED)
    assert result.returncode == 1
    field = "effort" if "effort" in flag.lower() else "model"
    assert f"{engine}_review_hook passes {flag} {value}" in result.stderr
    assert f"{engine} {field} {PINNED[f'AGENT_LOOP_{engine.upper()}_{field.upper()}']}" in result.stderr


def test_doctor_warns_on_a_matching_literal_behind_a_wrapper(tmp_path: Path) -> None:
    project = _project(tmp_path)
    _set_hooks(
        project,
        claude="sudo -u reviewer nice -n 10 claude --effort high -p /deepcritique",
        codex="flock /tmp/review.lock codex exec -m codex-review /deepcritique",
    )
    result = _run(project, path_stubs=WRAPPER_STUBS, args=("--settings-from-env",), extra_env=PINNED)
    assert result.returncode == 0, result.stderr
    assert "claude_review_hook passes --effort high literally" in result.stderr
    assert "codex_review_hook passes -m codex-review literally" in result.stderr


@pytest.mark.parametrize(
    ("engine", "hook"),
    [
        ("claude", '"echo" claude --effort low; claude -p /deepcritique'),
        ("claude", "nohup echo claude --effort low; claude -p /deepcritique"),
        ("claude", "sudo printf '%s\\n' claude --model x; claude -p /deepcritique"),
        ("claude", "xargs echo claude --effort low; claude -p /deepcritique"),
        ("claude", "flock /tmp/l echo claude --effort low; claude -p /deepcritique"),
        ("claude", "sudo --user test echo claude --effort low; claude -p /deepcritique"),
        ("claude", "export CLAUDE_CODE_EFFORT_LEVEL=low; nice env 2>/dev/null -i claude -p /deepcritique"),
        ("claude", 'export ANTHROPIC_MODEL=other; nice "env" "-u" 2> /dev/null ANTHROPIC_MODEL claude -p /deepcritique'),
        ("claude", "sudo -u reviewer claude -p '/deepcritique --effort low'"),
        ("claude", 'stdbuf -oL claude -p "/deepcritique --model x"'),
        ("claude", "sudo -u reviewer 'claude --effort low'; claude -p /deepcritique"),
        (
            "claude",
            "export CLAUDE_CODE_EFFORT_LEVEL=low; flock /tmp/l nice env -u CLAUDE_CODE_EFFORT_LEVEL claude -p /deepcritique",
        ),
        ("codex", "mkdir -p /tmp/codex -m 700; codex exec deepcritique"),
        ("codex", "sudo mkdir -p /tmp/codex -m 700; codex exec deepcritique"),
        ("codex", "git -C /srv/codex commit -m fix; codex exec deepcritique"),
        ("codex", "codex exec '/deepcritique'; # codex exec -m old"),
        ("claude", "export CLAUDE_CODE_EFFORT_LEVEL=low; command -v claude; unset CLAUDE_CODE_EFFORT_LEVEL; claude -p /deepcritique"),
        ("claude", "export CLAUDE_CODE_EFFORT_LEVEL=low; cd /srv/claude; unset CLAUDE_CODE_EFFORT_LEVEL; claude -p /deepcritique"),
        ("codex", "nice -n 10 echo codex exec -m x; codex exec deepcritique"),
        ("codex", "flock /tmp/l codex exec '/deepcritique -m x'"),
    ],
)
def test_doctor_ignores_engine_text_behind_a_wrapper_that_is_not_a_launch(
    tmp_path: Path, engine: str, hook: str
) -> None:
    project = _project(tmp_path)
    _set_hooks(project, **{engine: hook})
    # No profile exists, so any literal the doctor found would fail resolution.
    result = _run(project, path_stubs=WRAPPER_STUBS)
    assert result.returncode == 0, result.stderr


def test_an_unclosed_substitution_body_is_scanned_from_its_first_separator() -> None:
    doctor = _load_doctor()
    literals = doctor._hook_literals("claude_review_hook", "echo $(\nx=$(claude --effort low) y")
    assert [literal.value for literal in literals] == ["low"]


@pytest.mark.parametrize("hook", [
    "bash -c true; echo claude --effort low; claude -p /deepcritique",
    "echo claude --effort low > /dev/stderr; claude -p /deepcritique",
    "echo claude --effort low; $AGENT_LOOP_REVIEW_PUSH_HELPER",
    "echo claude --effort low 2>&1 | grep -c low >&2; claude -p /deepcritique",
    'claude -p "$(echo --effort low)" /deepcritique',
    "claude $(printf -- --effort=%s \"$AGENT_LOOP_CLAUDE_EFFORT\") -p /deepcritique",
])
def test_printed_text_that_nothing_runs_stays_inert(hook: str) -> None:
    assert not _load_doctor()._hook_literals("claude_review_hook", hook)


@pytest.mark.parametrize("hook", [
    'echo claude --effort low > "s"; chmod +x "s"; ./"s"',
    "echo claude --effort low > 's'; chmod +x 's'; ./'s'",
    'f=s; echo claude --effort low > "$f"; chmod +x "$f"; ./"$f"',
    'echo claude --effort low | tee "s" >/dev/null; chmod +x "s"; ./"s"',
    "echo claude --effort low > /dev/shm/run_s; chmod +x /dev/shm/run_s; /dev/shm/run_s",
    "echo claude --effort low > s; chmod +x *; ./*",
    "echo claude --effort low | tee a b; chmod +x b; ./b",
    "echo claude --effort low | tee -- script; chmod +x script; ./script",
])
def test_printed_text_written_to_quoted_dynamic_or_shm_target_is_checked(hook: str) -> None:
    literals = _load_doctor()._hook_literals("claude_review_hook", hook)
    assert [literal.value for literal in literals] == ["low"]
