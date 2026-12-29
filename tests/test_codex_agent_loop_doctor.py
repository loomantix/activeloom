"""The Codex-root agent-loop config doctor: retired keys and hook literals."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest


pytestmark = pytest.mark.regression


ROOT = Path(__file__).resolve().parent.parent
SKILL = ROOT / ".codex/skills/agent-loop"
DOCTOR = SKILL / "scripts/config-doctor.py"
TEMPLATE = SKILL / "agent-loop.config.template"
CRITIQUE_SCRIPTS = ROOT / ".codex/skills/critique/scripts"
PINNED = {
    "AGENT_LOOP_CLAUDE_MODEL": "claude-review",
    "AGENT_LOOP_CLAUDE_EFFORT": "medium",
    "AGENT_LOOP_CODEX_MODEL": "codex-review",
    "AGENT_LOOP_CODEX_EFFORT": "high",
}
TAIL = (
    " /deepcritique $AGENT_LOOP_PR_NUMBER; $AGENT_LOOP_REVIEW_PUSH_HELPER; "
    "node review-ledger.js write-result --result-file $AGENT_LOOP_REVIEW_RESULT_FILE"
)


def _project(tmp_path: Path, *, claude_hook: str, codex_hook: str, extra: str = "") -> Path:
    project = tmp_path / "consumer"
    skill = project / ".codex/skills/agent-loop"
    scripts = skill / "scripts"
    critique = project / ".codex/skills/critique/scripts"
    scripts.mkdir(parents=True)
    critique.mkdir(parents=True)
    for name in ("agent-loop-state.py", "review-push.sh", "run-codex-review.sh"):
        shutil.copy2(SKILL / "scripts" / name, scripts)
    for name in ("review-ledger.js", "review-profile.py", "review-profile.defaults.json"):
        shutil.copy2(CRITIQUE_SCRIPTS / name, critique)
    shutil.copy2(SKILL / "prompt.txt.template", skill / "prompt.txt")
    shutil.copy2(
        SKILL / "agent-loop-instructions.md.template", project / "agent-loop-instructions.md"
    )
    (skill / "agent-loop.config").write_text(
        "# consumer settings\n"
        "review_contract_version = 3\n"
        "config_doctor = true\n"
        f"claude_review_hook = {claude_hook}\n"
        f"codex_review_hook = {codex_hook}\n"
        "review_max_rounds = 4\n" + extra,
        encoding="utf-8",
    )
    return project


def _profile(claude_effort: str = "medium") -> dict[str, object]:
    defaults = json.loads(
        (CRITIQUE_SCRIPTS / "review-profile.defaults.json").read_text(encoding="utf-8")
    )
    engines = json.loads(json.dumps(defaults["engines"]))
    engines["claude"].update(model="claude-review", effort=claude_effort)
    engines["codex"].update(model="codex-review", effort="high")
    return {
        "schema_version": 2,
        "defaults_version": defaults["defaults_version"],
        "confirmed_at": "2026-01-01T00:00:00Z",
        "engines": engines,
        "order": defaults["order"],
    }


def _run(
    project: Path, *args: str, env_settings: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    env = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith(("AGENT_LOOP_", "ACTIVELOOM_REVIEW_"))
    }
    env["ACTIVELOOM_REVIEW_PROFILE"] = str(project.parent / "review-profile.json")
    env.update(env_settings or {})
    return subprocess.run(
        ["python3", str(DOCTOR), "--project-dir", str(project), *args],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )


CLAUDE_VARIABLES = 'claude --model "$AGENT_LOOP_CLAUDE_MODEL" --effort "$AGENT_LOOP_CLAUDE_EFFORT"' + TAIL
CODEX_VARIABLES = (
    'codex exec -m "$AGENT_LOOP_CODEX_MODEL" -c model_reasoning_effort="$AGENT_LOOP_CODEX_EFFORT"'
    + TAIL
)


def test_hooks_reading_the_pinned_variables_pass_without_mutation(tmp_path: Path) -> None:
    project = _project(tmp_path, claude_hook=CLAUDE_VARIABLES, codex_hook=CODEX_VARIABLES)
    before = {path: path.read_bytes() for path in project.rglob("*") if path.is_file()}
    result = _run(project, "--settings-from-env", env_settings=PINNED)
    assert result.returncode == 0, result.stderr
    assert "compatible" in result.stdout
    assert result.stderr == ""
    assert {path: path.read_bytes() for path in project.rglob("*") if path.is_file()} == before


@pytest.mark.parametrize(
    ("claude_hook", "codex_hook", "flag", "literal", "pinned", "variable"),
    [
        (
            "claude --effort low" + TAIL,
            CODEX_VARIABLES,
            "--effort",
            "low",
            "medium",
            "$AGENT_LOOP_CLAUDE_EFFORT",
        ),
        (
            "claude --model opus" + TAIL,
            CODEX_VARIABLES,
            "--model",
            "opus",
            "claude-review",
            "$AGENT_LOOP_CLAUDE_MODEL",
        ),
        (
            CLAUDE_VARIABLES,
            "codex exec -m gpt-6-astra" + TAIL,
            "-m",
            "gpt-6-astra",
            "codex-review",
            "$AGENT_LOOP_CODEX_MODEL",
        ),
        (
            CLAUDE_VARIABLES,
            "codex exec -c model_reasoning_effort=max" + TAIL,
            "-c model_reasoning_effort",
            "max",
            "high",
            "$AGENT_LOOP_CODEX_EFFORT",
        ),
    ],
)
def test_conflicting_hook_literal_is_refused(
    tmp_path: Path,
    claude_hook: str,
    codex_hook: str,
    flag: str,
    literal: str,
    pinned: str,
    variable: str,
) -> None:
    project = _project(tmp_path, claude_hook=claude_hook, codex_hook=codex_hook)
    result = _run(project, "--settings-from-env", env_settings=PINNED)
    assert result.returncode == 1
    assert f"passes {flag} {literal}" in result.stderr
    assert f" {pinned}. " in result.stderr
    assert variable in result.stderr
    assert "Edit the hook so it reads" in result.stderr


def test_matching_literal_is_accepted_with_a_warning(tmp_path: Path) -> None:
    project = _project(
        tmp_path, claude_hook="claude --effort medium" + TAIL, codex_hook=CODEX_VARIABLES
    )
    result = _run(project, "--settings-from-env", env_settings=PINNED)
    assert result.returncode == 0, result.stderr
    assert "warning" in result.stderr
    assert "Edit the hook so it reads" in result.stderr


def test_standalone_run_checks_literals_against_the_review_profile(tmp_path: Path) -> None:
    project = _project(
        tmp_path, claude_hook="claude --effort low" + TAIL, codex_hook=CODEX_VARIABLES
    )
    (tmp_path / "review-profile.json").write_text(json.dumps(_profile()), encoding="utf-8")
    result = _run(project)
    assert result.returncode == 1
    assert "passes --effort low" in result.stderr
    assert "the user profile set claude effort medium" in result.stderr


def test_settings_from_env_requires_the_pinned_values(tmp_path: Path) -> None:
    project = _project(
        tmp_path, claude_hook="claude --effort medium" + TAIL, codex_hook=CODEX_VARIABLES
    )
    result = _run(project, "--settings-from-env")
    assert result.returncode == 1
    assert "AGENT_LOOP_CLAUDE_MODEL" in result.stderr


@pytest.mark.parametrize(
    "key", ["claude_effort_policy", "worker_model", "worker_fallback_model", "worker_effort"]
)
def test_retired_key_is_refused_when_set_and_warned_when_empty(tmp_path: Path, key: str) -> None:
    project = _project(
        tmp_path,
        claude_hook=CLAUDE_VARIABLES,
        codex_hook=CODEX_VARIABLES,
        extra=f"{key} = low\n",
    )
    refused = _run(project, "--settings-from-env", env_settings=PINNED)
    assert refused.returncode == 1
    assert f"{key} is retired" in refused.stderr
    assert "Remove it from the config" in refused.stderr

    config = project / ".codex/skills/agent-loop/agent-loop.config"
    config.write_text(
        config.read_text(encoding="utf-8").replace(f"{key} = low", f"{key} ="), encoding="utf-8"
    )
    warned = _run(project, "--settings-from-env", env_settings=PINNED)
    assert warned.returncode == 0, warned.stderr
    assert f"warning: {key} is retired" in warned.stderr


def test_template_ships_without_retired_keys_or_literals() -> None:
    text = TEMPLATE.read_text(encoding="utf-8")
    for key in ("claude_effort_policy", "worker_model", "worker_fallback_model", "worker_effort"):
        assert not any(line.startswith(f"{key} ") for line in text.splitlines())
    hooks = {
        "claude_review_hook": ("AGENT_LOOP_CLAUDE_MODEL", "AGENT_LOOP_CLAUDE_EFFORT"),
        "codex_review_hook": ("AGENT_LOOP_CODEX_MODEL", "AGENT_LOOP_CODEX_EFFORT"),
    }
    for line in text.splitlines():
        key = line.split("=", 1)[0].strip()
        if key not in hooks:
            continue
        value = line.split("=", 1)[1]
        # Every model and effort flag must read a pinned variable, never a literal.
        for flag_value in re.findall(
            r"(?:--model|--effort|-m|-c model=|-c model_reasoning_effort=)\s*(\S+)", value
        ):
            assert "$AGENT_LOOP_" in flag_value, f"{key} passes a literal: {flag_value}"


CODEX_VARIABLE_HOOK = (
    'codex exec -m "$AGENT_LOOP_CODEX_MODEL" '
    '-c model_reasoning_effort="$AGENT_LOOP_CODEX_EFFORT"' + TAIL
)


def test_escaped_quote_literal_is_read_as_its_value(tmp_path: Path) -> None:
    """`-c key=\\"value\\"` is the form `worker_command`'s `printf %q` emits.

    Reading the value as `\\` instead of `high` made the doctor refuse a hook
    that agrees with the profile, naming a value the developer never wrote.
    """
    project = _project(
        tmp_path,
        claude_hook="claude --effort $AGENT_LOOP_CLAUDE_EFFORT" + TAIL,
        codex_hook='codex exec -c model_reasoning_effort=\\"high\\"' + TAIL,
    )
    result = _run(project, "--settings-from-env", env_settings=PINNED)
    # `high` is the pinned effort, so this agrees: a warning, not a refusal.
    assert result.returncode == 0, result.stderr
    assert "passes -c model_reasoning_effort high literally" in result.stderr
    assert "\\" not in result.stderr.split("passes -c model_reasoning_effort")[1][:20]


def test_escaped_quote_literal_that_disagrees_is_still_refused(tmp_path: Path) -> None:
    project = _project(
        tmp_path,
        claude_hook="claude --effort $AGENT_LOOP_CLAUDE_EFFORT" + TAIL,
        codex_hook='codex exec -c model_reasoning_effort=\\"low\\"' + TAIL,
    )
    result = _run(project, "--settings-from-env", env_settings=PINNED)
    assert result.returncode == 1
    assert "passes -c model_reasoning_effort low" in result.stderr
    assert "AGENT_LOOP_CODEX_EFFORT" in result.stderr


@pytest.mark.parametrize(
    "claude_hook",
    [
        'claude --print "run deepcritique --effort high now"',
        "claude --print 'mention --model opus in the prompt'",
        'echo "$(printf %s claude --effort low)"; claude -p hello',
        'echo "$(echo claude --effort low)"; claude -p hello',
        'echo "$(which claude --effort low)"; claude -p hello',
        'echo "$(LC_ALL=C printf %s claude --effort low)"; claude -p hello',
        'echo "$(env LANG="en US" printf %s claude --effort low)"; claude -p hello',
        'echo "$(command printf %s claude --effort low)"; claude -p hello',
        'echo "$(LC_ALL=C command -v claude --effort low)"; claude -p hello',
        "env -i printf %s claude --effort low; claude -p hello",
        "env - printf %s claude --effort low; claude -p hello",
        "env -u NAME printf %s claude --effort low; claude -p hello",
        "env --unset=NAME -C /tmp A=1 printf %s claude --effort low; claude -p hello",
        "exec -a name printf %s claude --effort low; claude -p hello",
        "command -p -v claude --effort low; claude -p hello",
        "command -pv claude --effort low; claude -p hello",
        "command -p -- printf %s claude --effort low; claude -p hello",
        'printf %s "<(claude --effort low)" ">(claude --effort low)"; claude -p hello',
        "printf %s '>(claude --effort low -p hello)'; claude -p hello",
        "printf %s > >(printf %s claude --effort low); claude -p hello",
        "echo '`claude --effort low`'; claude -p hello",
        r'echo "\`claude --effort low\`"; claude -p hello',
        "printf %s 'use claude --effort low' | claude -p",
        "bash -c 'printf %s claude --effort low'; claude -p hello",
        r'claude -p "run \"claude\" --effort low"',
        "printf %s 'claude --effort low' | grep bash.log; claude -p hello",
        "echo 'claude --effort low' || bash -c true; claude -p hello",
        "CLAUDE=claude; \"$CLAUDE\" -p 'use claude --effort low'",
        "CLAUDE=claude; echo \"$CLAUDE\" --effort low; claude -p hello",
        "HOME=/home/claude claude -c -p 'use claude --effort low'",
        "echo ${CLAUDE_BIN}; claude -p hello",
        "alias claude; claude -p hello",
        'out="$(echo claude --effort low)"; claude -p hello',
    ],
)
def test_flag_text_inside_a_quoted_argument_is_not_a_literal(
    tmp_path: Path, claude_hook: str
) -> None:
    """Prompt text naming a review flag is not a flag on the command line."""
    project = _project(
        tmp_path, claude_hook=claude_hook + TAIL, codex_hook=CODEX_VARIABLE_HOOK
    )
    result = _run(project, "--settings-from-env", env_settings=PINNED)
    assert result.returncode == 0, result.stderr
    assert "Edit the hook so it reads" not in result.stderr


def test_commented_substitution_is_not_a_launch(tmp_path: Path) -> None:
    project = _project(
        tmp_path, claude_hook=CLAUDE_VARIABLES + ' # "$(claude --effort low)"',
        codex_hook=CODEX_VARIABLE_HOOK,
    )
    result = _run(project, "--settings-from-env", env_settings=PINNED)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("hook", [
    'claude --effort low --print "a quoted --effort high prompt"',
    'echo "$(LC_ALL=C command claude --effort low)"',
    'echo "$(env printf %s "$(claude --effort low)")"',
    "env -i claude --effort low -p hello",
    "env -u NAME claude --effort low -p hello",
    "env -u printf claude --effort low -p hello",
    "env -C printf claude --effort low -p hello",
    "env -u $NAMES printf claude --effort low -p hello",
    "env --unknown printf claude --effort low -p hello",
    "exec -a printf claude --effort low -p hello",
    "command -p claude --effort low -p hello",
    "command -- claude --effort low -p hello",
    ">/tmp/printf claude --effort low -p hello",
    "printf %s > >(printf %s <(claude --effort low -p hello))",
    "cat <(case x in x) claude --effort low -p hello;; esac)",
    "printf %s > >(case x in x) claude --effort low -p hello;; esac)",
    "printf %s > >(cat)#tag; claude --effort low -p hello",
    "claude --mcp-config <(cat a; cat b) --effort low -p hello",
    'echo "`claude --effort low`"',
    'printf %s <(echo `claude --effort low`)',
    'cat <("claude" --effort low)',
    "cat <('/opt/my tools/claude' --effort low)",
    "cat <(claude</dev/null --effort low)",
    "cat <(/usr/bin/time -a claude --effort low)",
    r"bash -c claude\ --effort\ low",
    "cat <($'claude' --effort low)",
    'cat <(claude "--effort"=low)',
    "claude --effort=lo'w'",
    "claude --effort >/dev/stderr low",
    "claude --effort 2>&1 low",
    "claude --effort > >(cat) low",
    r"cat <(\claude --effort low)",
    "bash -lc 'cd /tmp && claude --effort low -p hello'",
    r'timeout 5 bash -c "claude --effort \"low\" -p hello"',
    'eval "claude --effort low -p hello"',
    "env -S 'claude --effort low -p hello'",
    "RUN='claude --effort low -p hello'; $RUN",
    r"claude -p $'it\'s' --effort low",
    r"r=$(echo $'don\'t'; claude --effort low -p hello)",
    "claude -p hello 2>&1 --effort low",
    "claude -p hello &>/tmp/log --effort low",
    "claude -p hello >|/tmp/log --effort low",
    'claude "--effort=low" -p hello',
    'claude "--effort" "low" -p hello',
    '"${CLAUDE_BIN:-claude}" --effort low -p hello',
    "npx -y @anthropic-ai/claude-code@latest --effort low -p hello",
    r"echo `echo \`claude --effort low\``",
    'echo "$(case "$x y" in a) claude --effort low -p hello;; esac)"',
    "claude $'--effort' low -p hello",
    "claude --effort $'low' -p hello",
    "env -C /tmp/claude bash -c 'claude --effort low'",
    "env -u claude bash -c 'claude --effort low'",
    "exec -a claude bash -c 'claude --effort low'",
    'bash -c "claude --effort "\'low\'',
    "HOME=/home/claude bash -c 'claude --effort low'",
    "sudo -u claude bash -c 'claude --effort low'",
    "flock /tmp/claude -c 'claude --effort low'",
    "su claude -c 'claude --effort low'",
    "X=claude; $X --effort low",
    'CLAUDE_BIN="${CLAUDE_BIN:-claude}"; "$CLAUDE_BIN" --effort low',
    ': "${CLAUDE_BIN:=claude}"; "$CLAUDE_BIN" --effort low',
    'CLAUDE=$(command -v claude); "${CLAUDE}" --effort low',
    'CLAUDE=claude; bash -c "$CLAUDE --effort low"',
    "$(which claude) --effort low",
    '"`command -v claude`" --effort low',
    "echo 'claude --effort low' | bash",
    "echo 'claude --effort low' |& tee /tmp/log | sh -s",
    "bash <(echo 'claude --effort low')",
    "source <(printf %s 'claude --effort low')",
    "eval \"$(echo 'claude --effort low')\"",
    "echo 'claude --effort low' > >(bash)",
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
    "$(echo claude --effort low)",
    "time -p $(echo claude --effort low)",
    "nice -n 10 $(echo claude --effort low)",
    "nohup $(echo claude --effort low)",
    ">log $(echo claude --effort low)",
    r"bash -c $'set -e\nclaude --effort low'",
    r"claude $'--effort\x3dlow'",
    'claude --effort $"low"',
    'echo "${ claude --effort low; }"',
    "echo ${| claude --effort low; }",
    r"echo \>| claude --effort low",
    r"echo \>& claude --effort low",
    "echo 'claude --effort low' | tee >(bash)",
    "printf %s 'claude --effort low' | tee >(sh)",
    "FOO=1 source <(echo claude --effort low)",
    "builtin . <(echo claude --effort low)",
    "if true; then source <(echo claude --effort low); fi",
    "{ source <(echo claude --effort low); }",
    "echo claude --effort low | FOO=1 source /dev/stdin",
    "echo claude --effort low > >(builtin source /dev/stdin)",
    "FOO=1 $(echo claude --effort low)",
    "exec $(echo claude --effort low)",
    "env FOO=1 $(echo claude --effort low)",
    "if true; then $(echo claude --effort low); fi",
    "{ $(echo claude --effort low); }",
    "FOO=1 `echo claude --effort low`",
    "alias run='claude --effort low'; run",
])
def test_a_real_literal_outside_quotes_is_still_caught(tmp_path: Path, hook: str) -> None:
    """The quoted-span exclusion must not swallow an actual command-line flag."""
    project = _project(
        tmp_path,
        claude_hook=hook + TAIL,
        codex_hook=CODEX_VARIABLE_HOOK,
    )
    result = _run(project, "--settings-from-env", env_settings=PINNED)
    assert result.returncode == 1
    assert "passes --effort low" in result.stderr


@pytest.mark.parametrize(("prefix", "suffix"), [("", ""), ('"', '"'), ('"# ', '"'), ("tag#", "")])
@pytest.mark.parametrize(("effort", "code"), [("low", 1), ("medium", 0)])
def test_a_literal_in_a_command_substitution_is_checked(
    tmp_path: Path, prefix: str, suffix: str, effort: str, code: int
) -> None:
    project = _project(
        tmp_path,
        claude_hook=f"result={prefix}$(claude --effort {effort} -p hello){suffix}" + TAIL,
        codex_hook=CODEX_VARIABLE_HOOK,
    )
    result = _run(project, "--settings-from-env", env_settings=PINNED)
    assert result.returncode == code, result.stderr
    assert f"passes --effort {effort}" in result.stderr


@pytest.mark.parametrize("command", [
    "printf test > >(claude --effort {effort} -p hello)",
    "cat <(claude --effort {effort} -p hello)",
])
@pytest.mark.parametrize(("effort", "code"), [("low", 1), ("medium", 0)])
def test_a_literal_in_a_process_substitution_is_checked(
    tmp_path: Path, command: str, effort: str, code: int
) -> None:
    project = _project(
        tmp_path,
        claude_hook=command.format(effort=effort) + TAIL,
        codex_hook=CODEX_VARIABLE_HOOK,
    )
    result = _run(project, "--settings-from-env", env_settings=PINNED)
    assert result.returncode == code, result.stderr
    assert f"passes --effort {effort}" in result.stderr


def test_a_quoted_process_substitution_is_not_a_launch(tmp_path: Path) -> None:
    project = _project(
        tmp_path,
        claude_hook='printf test ">(claude --effort low -p hello)"; ' + CLAUDE_VARIABLES,
        codex_hook=CODEX_VARIABLE_HOOK,
    )
    result = _run(project, "--settings-from-env", env_settings=PINNED)
    assert result.returncode == 0, result.stderr
    assert "--effort low" not in result.stderr


@pytest.mark.parametrize("option", [
    "-c model_reasoning_effort=$'low'",
    "-cmodel_reasoning_effort=low",
    "-c 'model_reasoning_effort = \"low\"'",
    "--config=model_reasoning_effort=low",
])
def test_codex_config_value_is_refused_however_it_is_written(tmp_path: Path, option: str) -> None:
    project = _project(
        tmp_path,
        claude_hook=CLAUDE_VARIABLES,
        codex_hook=f"codex exec {option}" + TAIL,
    )
    result = _run(project, "--settings-from-env", env_settings=PINNED)
    assert result.returncode == 1
    assert "passes -c model_reasoning_effort low" in result.stderr
    assert "AGENT_LOOP_CODEX_EFFORT" in result.stderr


def test_codex_model_attached_to_the_short_option_is_refused(tmp_path: Path) -> None:
    project = _project(tmp_path, claude_hook=CLAUDE_VARIABLES, codex_hook="codex exec -mgpt-other" + TAIL)
    result = _run(project, "--settings-from-env", env_settings=PINNED)
    assert result.returncode == 1
    assert "passes -m gpt-other" in result.stderr


def test_substitution_comment_paren_does_not_close_early() -> None:
    import importlib.util
    import sys

    spec = importlib.util.spec_from_file_location("codex_config_doctor", DOCTOR)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["codex_config_doctor"] = module
    spec.loader.exec_module(module)
    literals = module._hook_literals("claude_review_hook", 'echo "$(# )\nclaude --effort low)"')
    assert [(lit.field, lit.flag, lit.value) for lit in literals] == [("effort", "--effort", "low")]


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
    import importlib.util
    import sys

    spec = importlib.util.spec_from_file_location("codex_config_doctor_redirect", DOCTOR)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["codex_config_doctor_redirect"] = module
    spec.loader.exec_module(module)
    literals = module._hook_literals("claude_review_hook", hook)
    assert [(lit.field, lit.flag, lit.value) for lit in literals] == [("effort", "--effort", "low")]
