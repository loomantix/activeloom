"""Execution-level contract for the automatic Gemini (Antigravity) review launcher."""

from __future__ import annotations

import json
import os
import re
import signal
import shutil
import stat
import subprocess
import time
from pathlib import Path

import pytest
import yaml

from tests.agy_policy import (
    ALLOWED_POLICY,
    BLOCKED_CASES,
    BLOCKED_IDS,
    FAKE_API_KEY,
    Setup,
    allow,
    launch_context,
    with_policy,
    write_active_helper,
)


pytestmark = pytest.mark.regression


ROOT = Path(__file__).resolve().parent.parent
LAUNCHER = ROOT / ".claude/skills/critique/scripts/run-agy-review.sh"
SYNC_TARGETS = ROOT / "scripts/sync-targets.yml"
LEDGER_VERSION_FILE = ROOT / ".claude/skills/critique/scripts/review-ledger.version"
HEAD = "a" * 40
OTHER_HEAD = "b" * 40
AGY_SURFACE_FILE = ROOT / ".claude/skills/critique/scripts/agy-surface.sha"
AGY_SURFACE_SHA = AGY_SURFACE_FILE.read_text(encoding="utf-8").strip()
LEDGER_VERSION = LEDGER_VERSION_FILE.read_text(encoding="utf-8").strip()

# Continuation flags start a fresh one-shot only by their absence, so the
# launcher is asserted against the CLI's complete resume surface.
CONTINUATION_FLAGS = {"--continue", "-c", "--conversation", "--prompt-interactive", "-i"}
# Agy's print mode ends the session with its turn and discards background work.
FOREGROUND_INSTRUCTION = (
    "Do not spawn subagents or background review lanes in this Agy print-mode pass. Run each "
    "review lane sequentially in series within the primary session. In each lane pass, post "
    "verified findings inline, apply fixes, and validate before proceeding to the next lane so "
    "subsequent lanes review the updated code and prior findings. Run all commands and tests "
    "synchronously in the foreground; never leave background tasks running. Write the canonical "
    "result and end the turn only after all lanes and validation are complete."
)
AGY_REVIEW_LAUNCHERS = (
    ".claude/skills/critique/scripts/run-agy-review.sh",
    ".codex/skills/critique/scripts/run-agy-review.sh",
    ".agents/skills/agent-loop/scripts/run-agy-review.sh",
)


@pytest.mark.parametrize("launcher", AGY_REVIEW_LAUNCHERS)
def test_every_agy_review_launcher_defaults_to_sixty_minutes(launcher: str) -> None:
    source = (ROOT / launcher).read_text(encoding="utf-8")
    assert "LOCAL_REVIEW_PASS_TIMEOUT_SECONDS:-3600" in source


def _trusted_environment(
    tmp_path: Path,
    *,
    current_repo: str = "example/repository",
    local_head: str = HEAD,
    pr_head: str = HEAD,
    pr_head_repo: str = "example/repository",
    pr_author: str = "reviewer",
    actor: str = "reviewer",
    remote_head: str = HEAD,
    surface_remote: str = "https://github.com/loomantix/activeloom.git",
    surface_head: str = AGY_SURFACE_SHA,
) -> dict[str, str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    git_common = tmp_path / "git-common"
    git_common.mkdir(exist_ok=True)
    fake_git = bin_dir / "git"
    # These stdlib-only stand-ins do not need site or subprocess coverage setup.
    # The real review helpers still run with their normal instrumentation.
    fake_git.write_text(
        "#!/usr/bin/env -S python3 -S\n"
        "import json, os, pathlib, shutil, sys\n"
        "args = sys.argv[1:]\n"
        f"git_common = {str(git_common)!r}\n"
        f"local_head = {local_head!r}\n"
        f"remote_head = {remote_head!r}\n"
        f"surface_remote = {surface_remote!r}\n"
        f"surface_head = {surface_head!r}\n"
        # Strip leading global options so the launcher may harden its
        # surface calls without every dispatch below shifting position.
        "global_options = []\n"
        "while args and (args[0] == '-c' or args[0].startswith('--')):\n"
        "    if args[0] == '-c':\n"
        "        global_options.append(args[1]); args = args[2:]\n"
        "    else:\n"
        "        global_options.append(args[0]); args = args[1:]\n"
        "target = None\n"
        "if args[:1] == ['-C']:\n"
        "    target, args = args[1], args[2:]\n"
        "    options_file = os.environ.get('AGY_GIT_OPTIONS_FILE')\n"
        "    if options_file:\n"
        "        with open(options_file, 'a', encoding='utf-8') as handle:\n"
        "            handle.write(' '.join(global_options) + '\\n')\n"
        "def record_build(step):\n"
        "    log = os.environ.get('AGY_GIT_BUILD_LOG')\n"
        "    if log:\n"
        "        with open(log, 'a', encoding='utf-8') as handle:\n"
        "            handle.write(json.dumps([target, args, global_options]) + '\\n')\n"
        "    if os.environ.get('AGY_TEST_BUILD_FAILS') == step:\n"
        "        raise SystemExit('fatal: simulated ' + step + ' failure')\n"
        "if target is None:\n"
        "    if args == ['rev-parse', '--git-common-dir']:\n"
        "        print(git_common)\n"
        "    elif args == ['rev-parse', 'HEAD']:\n"
        "        print(local_head)\n"
        "    elif args == ['ls-remote', '--exit-code', 'origin', 'refs/heads/feature']:\n"
        "        print(remote_head + '\\trefs/heads/feature')\n"
        "    elif args == ['status', '--porcelain']:\n"
        "        if os.environ.get('AGY_TEST_WORKTREE_DIRTY') == '1':\n"
        "            print(' M README.md')\n"
        "    else:\n"
        "        raise SystemExit('unexpected git invocation: ' + ' '.join(args))\n"
        # The managed-surface build: a fresh repository, the canonical
        # remote, a shallow fetch of the pin, and a detached checkout that
        # lays down the fixture surface.
        "elif args == ['init', '-q']:\n"
        "    record_build('init')\n"
        "elif args[:3] == ['remote', 'add', 'origin']:\n"
        "    record_build('remote')\n"
        "elif args[:1] == ['fetch']:\n"
        "    record_build('fetch')\n"
        "elif args[:1] == ['checkout']:\n"
        "    record_build('checkout')\n"
        "    shutil.copytree(os.environ['AGY_TEST_SURFACE_SOURCE'], pathlib.Path(target) / '.agents')\n"
        "elif args == ['rev-parse', '--show-toplevel']:\n"
        "    print(pathlib.Path(target).parent)\n"
        "elif args == ['remote', 'get-url', 'origin']:\n"
        "    print(surface_remote)\n"
        "elif args == ['rev-parse', 'HEAD']:\n"
        "    print(surface_head)\n"
        "elif args == ['status', '--porcelain']:\n"
        "    if os.environ.get('AGY_TEST_SURFACE_DIRTY') == '1':\n"
        "        print(' M .agents/skills/critique/SKILL.md')\n"
        "    if os.environ.get('AGY_TEST_SURFACE_EXCLUDED') == '1':\n"
        "        if 'core.excludesFile=/dev/null' in global_options:\n"
        "            print('?? .agents/skills/critique/EXTRA.md')\n"
        "else:\n"
        "    raise SystemExit('unexpected git invocation: ' + ' '.join(args))\n",
        encoding="utf-8",
    )
    fake_git.chmod(0o755)
    fake_gh = bin_dir / "gh"
    fake_gh.write_text(
        "#!/usr/bin/env -S python3 -S\n"
        "import sys\n"
        "args = sys.argv[1:]\n"
        f"current_repo = {current_repo!r}\n"
        f"pr_head = {pr_head!r}\n"
        f"pr_head_repo = {pr_head_repo!r}\n"
        f"pr_author = {pr_author!r}\n"
        f"actor = {actor!r}\n"
        "if args[:2] == ['repo', 'view']:\n"
        "    print(current_repo)\n"
        "elif args[:2] == ['api', 'user']:\n"
        "    print(actor)\n"
        "elif args[:2] == ['pr', 'view']:\n"
        "    print('\\t'.join([pr_head, 'feature', pr_head_repo, pr_author]))\n"
        "else:\n"
        "    raise SystemExit('unexpected gh invocation: ' + ' '.join(args))\n",
        encoding="utf-8",
    )
    fake_gh.chmod(0o755)
    return {
        **{k: v for k, v in os.environ.items() if not k.startswith(("AGENT_LOOP_", "ACTIVELOOM_"))},
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        # The settings a review-chain run pins; profile-file resolution has its own tests.
        "ACTIVELOOM_REVIEW_MODEL": "gemini-3.7-flash-high",
        "ACTIVELOOM_REVIEW_EFFORT": "high",
        # The runner always nominates a surface; _fake_agy builds it here.
        # The managed-surface tests remove it to take the unnominated path.
        "ACTIVELOOM_REVIEW_SURFACE": str(tmp_path / "agy-surface" / ".agents"),
    }


def _surface_files(surface: Path, *, ledger_version: str = LEDGER_VERSION) -> dict[Path, str]:
    return {
        surface / "REVIEW_WORKFLOW.md": "workflow\n",
        surface / "references/local-review-ledger.md": "ledger\n",
        surface / "references/roles/code-reviewer.md": "role\n",
        surface / "references/roles/silent-failure-hunter.md": "role\n",
        surface / "references/roles/type-design-analyzer.md": "role\n",
        surface / "references/roles/comment-analyzer.md": "role\n",
        surface / "references/roles/pr-test-analyzer.md": "role\n",
        surface / "references/roles/security-reviewer.md": "role\n",
        surface / "skills/critique/SKILL.md": (
            "write-result .agents/references/local-review-ledger.md\n"
        ),
        surface / "skills/critique/scripts/package.json": '{"type":"module"}\n',
        surface / "skills/critique/scripts/review-ledger.js": "ledger\n",
        surface / "skills/critique/scripts/review-ledger.version": f"{ledger_version}\n",
        surface / "skills/critique/scripts/review-ledger.integrity": "sha512-test\n",
        surface / "skills/refactorpass/SKILL.md": "refactor\n",
    }


def _fake_agy(
    tmp_path: Path,
    *,
    review_status: str = "SUCCESS",
    review_payload: str | None = None,
    stale: bool = False,
    ledger_version: str = LEDGER_VERSION,
    deep_contract: str = (
        "AGENT_LOOP_REVIEW_ENGINE AGENT_LOOP_REVIEW_BASE_SHA write-result gemini antigravity\n"
    ),
) -> tuple[Path, Path]:
    surface = tmp_path / "agy-surface" / ".agents"
    skill_parent = "deepcritique.bak.20260817T164958Z" if stale else "deepcritique"
    deep_skill = surface / "skills" / skill_parent / "SKILL.md"
    deep_skill.parent.mkdir(parents=True)
    deep_skill.write_text(deep_contract, encoding="utf-8")
    if stale:
        canonical_skill_dir = surface / "skills/deepcritique"
        canonical_skill_dir.symlink_to(deep_skill.parent, target_is_directory=True)
    for path, content in _surface_files(surface, ledger_version=ledger_version).items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    if review_payload is None:
        review_payload = json.dumps({"status": review_status, "response": "review complete"})
    fake_agy = tmp_path / "agy"
    fake_agy.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        "args = sys.argv[1:]\n"
        "prompt = args[-1]\n"
        # Skill discovery would resolve the review worktree's own .agents
        # copy, so the launcher must never ask for it.
        "if prompt == '/skills':\n"
        "    raise SystemExit('the launcher must not use Agy skill discovery')\n"
        "else:\n"
        "    with open(os.environ['AGY_ARGV_FILE'], 'w', encoding='utf-8') as out:\n"
        "        json.dump({'argv': args, 'env': {\n"
        "            'base': os.environ.get('AGENT_LOOP_REVIEW_BASE_SHA'),\n"
        "            'round': os.environ.get('AGENT_LOOP_REVIEW_ROUND'),\n"
        "            'engine': os.environ.get('AGENT_LOOP_REVIEW_ENGINE'),\n"
        "            'usage_file': os.environ.get('ACTIVELOOM_AGY_USAGE_FILE'),\n"
        "            'attempt_id': os.environ.get('ACTIVELOOM_ATTEMPT_ID'),\n"
        "        }}, out)\n"
        f"    sys.stdout.write({review_payload!r})\n"
        f"    raise SystemExit(int(os.environ.get('AGY_TEST_EXIT_CODE', '0')))\n",
        encoding="utf-8",
    )
    fake_agy.chmod(0o755)
    return fake_agy, surface


def _command() -> list[str]:
    return [
        str(LAUNCHER),
        "--repo",
        "example/repository",
        "--pr",
        "123",
        "--base",
        HEAD,
        "--head",
        HEAD,
        "--round",
        "2",
    ]


def _run(environment: dict[str, str], *, check: bool = False) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        _command(),
        check=check,
        capture_output=True,
        text=True,
        cwd=ROOT,
        env=environment,
    )


# --------------------------------------------------------------------------
# argv, environment, and one-shot contract
# --------------------------------------------------------------------------


def test_launcher_executes_the_pinned_model_effort_and_permission_contract(tmp_path: Path) -> None:
    argv_file = tmp_path / "argv.json"
    fake_agy, surface = _fake_agy(tmp_path)
    environment = {
        **_trusted_environment(tmp_path),
        "AGY_ARGV_FILE": str(argv_file),
        "AGY_REVIEW_CLI": str(fake_agy),
    }

    result = _run(environment, check=True)

    invocation = json.loads(argv_file.read_text(encoding="utf-8"))
    argv = invocation["argv"]
    assert argv[:13] == [
        "--model",
        "gemini-3.7-flash-high",
        "--effort",
        "high",
        "--mode",
        "accept-edits",
        "--dangerously-skip-permissions",
        "--add-dir",
        str(surface),
        "--output-format",
        "json",
        "--print-timeout",
        "3600s",
    ]
    assert len(argv) == 15
    assert argv[13] == "--print"
    assert argv[14].startswith(f"Read {surface}/skills/deepcritique/SKILL.md and follow it")
    assert "Continue review on PR #123" in argv[14]
    assert "Use gemini as the active local-review engine identity" in argv[14]
    assert f"relay surface is {surface}" in argv[14]
    assert HEAD in argv[14]
    assert "round 2" in argv[14]
    assert not CONTINUATION_FLAGS.intersection(argv)
    assert invocation["env"] == {
        "base": HEAD, "engine": "gemini", "round": "2",
        "usage_file": None, "attempt_id": None,
    }
    assert result.stdout == "review complete\n"


def test_launcher_rejects_caller_supplied_overrides(tmp_path: Path) -> None:
    marker = tmp_path / "called"
    fake_agy = tmp_path / "agy"
    fake_agy.write_text(f"#!/usr/bin/env bash\ntouch {marker}\n", encoding="utf-8")
    fake_agy.chmod(0o755)

    for extra in (
        ("--model", "other"),
        ("--effort", "low"),
        ("--mode", "plan"),
        ("--continue",),
        ("--add-dir", str(tmp_path)),
    ):
        result = subprocess.run(
            [*_command(), *extra],
            check=False,
            cwd=ROOT,
            env={**os.environ, "AGY_REVIEW_CLI": str(fake_agy)},
        )
        assert result.returncode == 2, extra
    assert not marker.exists()


@pytest.mark.parametrize(
    "bad_arguments",
    [
        ["--repo", "not-a-repo", "--pr", "1", "--base", HEAD, "--head", HEAD, "--round", "1"],
        ["--repo", "o/r", "--pr", "0", "--base", HEAD, "--head", HEAD, "--round", "1"],
        ["--repo", "o/r", "--pr", "1", "--base", "short", "--head", HEAD, "--round", "1"],
        ["--repo", "o/r", "--pr", "1", "--base", HEAD, "--head", "HEAD", "--round", "1"],
        ["--repo", "o/r", "--pr", "1", "--base", HEAD, "--head", HEAD, "--round", "0"],
        ["--repo", "o/r", "--pr", "1", "--base", HEAD, "--head", HEAD],
    ],
)
def test_launcher_rejects_malformed_arguments(bad_arguments: list[str]) -> None:
    result = subprocess.run(
        [str(LAUNCHER), *bad_arguments], check=False, capture_output=True, text=True, cwd=ROOT
    )
    assert result.returncode == 2


# --------------------------------------------------------------------------
# exact-state preflight — every mismatch stops the launcher before it starts
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("overrides", "extra_environment", "expected"),
    [
        ({"local_head": OTHER_HEAD}, {}, "local HEAD does not match --head"),
        ({"pr_head": OTHER_HEAD}, {}, "PR head does not match --head"),
        ({"remote_head": OTHER_HEAD}, {}, "remote branch head does not match --head"),
        ({"current_repo": "other/repository"}, {}, "current repository does not match --repo"),
        (
            {"pr_head_repo": "fork/repository"},
            {},
            "PR head must be in the requested repository",
        ),
        (
            {"pr_author": "somebody-else"},
            {},
            "PR must be authored by the authenticated GitHub actor",
        ),
        ({}, {"AGY_TEST_WORKTREE_DIRTY": "1"}, "review worktree must be clean"),
    ],
)
def test_launcher_rejects_every_exact_state_mismatch_before_process_start(
    tmp_path: Path,
    overrides: dict[str, str],
    extra_environment: dict[str, str],
    expected: str,
) -> None:
    marker = tmp_path / "called"
    fake_agy = tmp_path / "agy"
    fake_agy.write_text(f"#!/usr/bin/env bash\ntouch {marker}\n", encoding="utf-8")
    fake_agy.chmod(0o755)
    environment = {
        **_trusted_environment(tmp_path, **overrides),
        "AGY_REVIEW_CLI": str(fake_agy),
        **extra_environment,
    }

    result = _run(environment)

    assert result.returncode == 1
    assert expected in result.stderr
    assert not marker.exists()


# --------------------------------------------------------------------------
# trusted-surface preflight
# --------------------------------------------------------------------------


def test_launcher_rejects_stale_backup_skill_before_review(tmp_path: Path) -> None:
    argv_file = tmp_path / "argv.json"
    fake_agy, _ = _fake_agy(tmp_path, stale=True)
    environment = {
        **_trusted_environment(tmp_path),
        "AGY_ARGV_FILE": str(argv_file),
        "AGY_REVIEW_CLI": str(fake_agy),
    }

    result = _run(environment)

    assert result.returncode == 1
    assert "stale or unexpected deepcritique skill" in result.stderr
    assert not argv_file.exists()


@pytest.mark.parametrize("missing", ["REVIEW_WORKFLOW.md", "references/roles/security-reviewer.md"])
def test_launcher_rejects_incomplete_relay_surface_before_review(
    tmp_path: Path, missing: str
) -> None:
    argv_file = tmp_path / "argv.json"
    fake_agy, surface = _fake_agy(tmp_path)
    (surface / missing).unlink()
    environment = {
        **_trusted_environment(tmp_path),
        "AGY_ARGV_FILE": str(argv_file),
        "AGY_REVIEW_CLI": str(fake_agy),
    }

    result = _run(environment)

    assert result.returncode == 1
    assert "relay surface is incomplete" in result.stderr
    assert missing in result.stderr
    assert not argv_file.exists()


def test_launcher_rejects_symlinked_surface_file(tmp_path: Path) -> None:
    # A regular-file boundary: a symlink in the surface can point anywhere,
    # so the pin over the checkout would no longer describe what gets read.
    argv_file = tmp_path / "argv.json"
    fake_agy, surface = _fake_agy(tmp_path)
    target = surface / "REVIEW_WORKFLOW.md"
    elsewhere = tmp_path / "elsewhere.md"
    elsewhere.write_text("substituted\n", encoding="utf-8")
    target.unlink()
    target.symlink_to(elsewhere)
    environment = {
        **_trusted_environment(tmp_path),
        "AGY_ARGV_FILE": str(argv_file),
        "AGY_REVIEW_CLI": str(fake_agy),
    }

    result = _run(environment)

    assert result.returncode == 1
    assert "relay surface is incomplete" in result.stderr
    assert not argv_file.exists()


def test_launcher_rejects_non_esm_ledger_package(tmp_path: Path) -> None:
    argv_file = tmp_path / "argv.json"
    fake_agy, surface = _fake_agy(tmp_path)
    (surface / "skills/critique/scripts/package.json").write_text(
        '{"type":"commonjs"}\n', encoding="utf-8"
    )
    environment = {
        **_trusted_environment(tmp_path),
        "AGY_ARGV_FILE": str(argv_file),
        "AGY_REVIEW_CLI": str(fake_agy),
    }

    result = _run(environment)

    assert result.returncode == 1
    assert "must declare type=module" in result.stderr
    assert not argv_file.exists()


@pytest.mark.parametrize("harness", [".claude", ".codex"])
def test_launcher_rejects_mismatched_ledger_protocol_version(tmp_path: Path, harness: str) -> None:
    argv_file = tmp_path / "argv.json"
    fake_agy, _ = _fake_agy(tmp_path, ledger_version="0.0.1-not-this-one")
    environment = {
        **_trusted_environment(tmp_path),
        "AGY_ARGV_FILE": str(argv_file),
        "AGY_REVIEW_CLI": str(fake_agy),
    }

    command = _command()
    command[0] = str(ROOT / harness / "skills/critique/scripts/run-agy-review.sh")
    result = subprocess.run(
        [*command, "--preflight-only"], env=environment, cwd=ROOT,
        capture_output=True, text=True,
    )

    assert result.returncode == 1
    assert "speaks review-ledger 0.0.1-not-this-one" in result.stderr
    assert f"this engine vendors {LEDGER_VERSION}" in result.stderr
    assert not argv_file.exists()


@pytest.mark.parametrize(
    "capability",
    ["AGENT_LOOP_REVIEW_ENGINE", "AGENT_LOOP_REVIEW_BASE_SHA", "write-result", "gemini", "antigravity"],
)
def test_launcher_rejects_surface_missing_a_v3_capability(tmp_path: Path, capability: str) -> None:
    argv_file = tmp_path / "argv.json"
    full = "AGENT_LOOP_REVIEW_ENGINE AGENT_LOOP_REVIEW_BASE_SHA write-result gemini antigravity\n"
    fake_agy, _ = _fake_agy(tmp_path, deep_contract=full.replace(capability, "REMOVED"))
    environment = {
        **_trusted_environment(tmp_path),
        "AGY_ARGV_FILE": str(argv_file),
        "AGY_REVIEW_CLI": str(fake_agy),
    }

    result = _run(environment)

    assert result.returncode == 1
    assert "lacks required capability" in result.stderr
    assert not argv_file.exists()


def test_launcher_rejects_untrusted_surface_remote(tmp_path: Path) -> None:
    argv_file = tmp_path / "argv.json"
    fake_agy, _ = _fake_agy(tmp_path)
    environment = {
        **_trusted_environment(
            tmp_path, surface_remote="https://github.com/attacker/activeloom.git"
        ),
        "AGY_ARGV_FILE": str(argv_file),
        "AGY_REVIEW_CLI": str(fake_agy),
    }

    result = _run(environment)

    assert result.returncode == 1
    assert "untrusted Git remote" in result.stderr
    assert not argv_file.exists()


@pytest.mark.parametrize("surface_head", ["c" * 40, "c4c7a1d3956b94f05b320f57b3218a596ea40c54"])
def test_launcher_rejects_unpinned_surface_commit(tmp_path: Path, surface_head: str) -> None:
    argv_file = tmp_path / "argv.json"
    fake_agy, _ = _fake_agy(tmp_path)
    environment = {
        **_trusted_environment(tmp_path, surface_head=surface_head),
        "AGY_ARGV_FILE": str(argv_file),
        "AGY_REVIEW_CLI": str(fake_agy),
    }

    result = _run(environment)

    assert result.returncode == 1
    assert f"not at the pinned activeloom commit {AGY_SURFACE_SHA}" in result.stderr
    assert not argv_file.exists()


def test_launcher_rejects_dirty_trusted_surface_before_review(tmp_path: Path) -> None:
    argv_file = tmp_path / "argv.json"
    fake_agy, _ = _fake_agy(tmp_path)
    environment = {
        **_trusted_environment(tmp_path),
        "AGY_ARGV_FILE": str(argv_file),
        "AGY_REVIEW_CLI": str(fake_agy),
        "AGY_TEST_SURFACE_DIRTY": "1",
    }

    result = _run(environment)

    assert result.returncode == 1
    assert "surface checkout must be clean" in result.stderr
    assert not argv_file.exists()


def test_launcher_neutralizes_config_execution_on_the_nominated_surface(tmp_path: Path) -> None:
    # The surface path is nominated by the reviewer CLI, and Git executes
    # programs named by a repository's own config, so every -C call must
    # disarm that config: the pin decides, not the candidate.
    options_file = tmp_path / "git-options.txt"
    fake_agy, _ = _fake_agy(tmp_path)
    environment = {
        **_trusted_environment(tmp_path),
        "AGY_ARGV_FILE": str(tmp_path / "argv.json"),
        "AGY_GIT_OPTIONS_FILE": str(options_file),
        "AGY_REVIEW_CLI": str(fake_agy),
    }

    _run(environment, check=True)

    invocations = options_file.read_text(encoding="utf-8").splitlines()
    assert len(invocations) == 4
    for options in invocations:
        assert "core.fsmonitor=" in options
        assert "core.hooksPath=/dev/null" in options
        assert "core.excludesFile=/dev/null" in options
        assert "--no-optional-locks" in options


def test_launcher_rejects_file_hidden_by_global_excludes(tmp_path: Path) -> None:
    argv_file = tmp_path / "argv.json"
    fake_agy, _ = _fake_agy(tmp_path)
    environment = {
        **_trusted_environment(tmp_path),
        "AGY_ARGV_FILE": str(argv_file),
        "AGY_REVIEW_CLI": str(fake_agy),
        "AGY_TEST_SURFACE_EXCLUDED": "1",
    }

    result = _run(environment)

    assert result.returncode == 1
    assert "surface checkout must be clean" in result.stderr
    assert not argv_file.exists()


@pytest.mark.parametrize("harness", [".claude", ".codex"])
def test_launcher_reads_the_pin_from_its_own_file(harness: str) -> None:
    # The pin is one derived file per harness, so a ledger upgrade moves no
    # launcher or test source.
    scripts = ROOT / harness / "skills/critique/scripts"
    assert (scripts / "agy-surface.sha").read_text(encoding="utf-8") == f"{AGY_SURFACE_SHA}\n"
    source = (scripts / "run-agy-review.sh").read_text(encoding="utf-8")
    assert 'agy_surface_file="$script_dir/agy-surface.sha"' in source
    assert not re.search(r'^agy_surface_sha="[0-9a-f]{40}"$', source, re.MULTILINE)


@pytest.mark.parametrize("content", ["", "not-a-sha\n", "a" * 40 + "\n" + "b" * 40 + "\n"])
def test_launcher_refuses_a_malformed_pin_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content: str
) -> None:
    scripts = tmp_path / "launcher"
    scripts.mkdir()
    copied_launcher = scripts / "run-agy-review.sh"
    copied_launcher.write_bytes(LAUNCHER.read_bytes())
    copied_launcher.chmod(0o755)
    for name in ("review-launch-state.py", "review-profile.py", "review-profile.defaults.json"):
        (scripts / name).write_bytes((LAUNCHER.parent / name).read_bytes())
    (scripts / "review-ledger.version").write_text(LEDGER_VERSION, encoding="utf-8")
    (scripts / "agy-surface.sha").write_text(content, encoding="utf-8")
    monkeypatch.setitem(globals(), "LAUNCHER", copied_launcher)
    fake_agy, _ = _fake_agy(tmp_path)
    environment = {**_trusted_environment(tmp_path), "AGY_REVIEW_CLI": str(fake_agy)}

    result = _run(environment)

    assert result.returncode == 1
    assert "agy-surface.sha must hold one full commit SHA" in result.stderr


@pytest.mark.parametrize("harness", [".claude", ".codex"])
def test_preflight_accepts_real_pinned_surface(tmp_path: Path, harness: str) -> None:
    real_git = shutil.which("git")
    assert real_git
    checkout = tmp_path / "real-surface"
    subprocess.run([real_git, "clone", "--shared", "--no-checkout", str(ROOT), str(checkout)], check=True)
    subprocess.run([real_git, "-C", str(checkout), "checkout", "--detach", AGY_SURFACE_SHA], check=True)
    subprocess.run([real_git, "-C", str(checkout), "remote", "set-url", "origin",
                    "https://github.com/loomantix/activeloom.git"], check=True)
    fake_agy, _ = _fake_agy(tmp_path)
    environment = _trusted_environment(tmp_path)
    # Only PR identity is synthetic. Every surface Git call uses the real
    # checkout, including remote, HEAD, and cleanliness validation.
    fake_git = tmp_path / "bin/git"
    source = fake_git.read_text().replace(
        "args = sys.argv[1:]\n",
        f"args = sys.argv[1:]\nif '-C' in args:\n    os.execv({real_git!r}, [{real_git!r}, *args])\n",
        1,
    )
    fake_git.write_text(source)
    argv_file = tmp_path / "argv.json"
    environment.update(
        AGY_REVIEW_CLI=str(fake_agy), AGY_ARGV_FILE=str(argv_file),
        ACTIVELOOM_REVIEW_SURFACE=str(checkout / ".agents"),
    )
    command = _command()
    command[0] = str(ROOT / harness / "skills/critique/scripts/run-agy-review.sh")
    result = subprocess.run([*command, "--preflight-only"], env=environment,
                            cwd=ROOT, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert not argv_file.exists()


# --------------------------------------------------------------------------
# managed relay surface: every caller outside the review-chain runner
# --------------------------------------------------------------------------


def _managed_checkout(tmp_path: Path) -> Path:
    return tmp_path / "git-common/activeloom-review/agy-surface" / AGY_SURFACE_SHA


def _managed_launch(
    tmp_path: Path, harness: str, **trusted: str
) -> tuple[list[str], dict[str, str], Path, Path]:
    fake_agy, fixture = _fake_agy(tmp_path)
    argv_file = tmp_path / "argv.json"
    build_log = tmp_path / "build.log"
    scripts = tmp_path / "launcher"
    scripts.mkdir()
    launcher = scripts / "run-agy-review.sh"
    launcher.write_bytes((ROOT / harness / "skills/critique/scripts/run-agy-review.sh").read_bytes())
    launcher.chmod(0o755)
    for name in ("review-launch-state.py", "review-profile.py", "review-profile.defaults.json"):
        (scripts / name).write_bytes((ROOT / ".codex/skills/critique/scripts" / name).read_bytes())
    (scripts / "review-ledger.version").write_text(LEDGER_VERSION, encoding="utf-8")
    (scripts / "agy-surface.sha").write_text(f"{AGY_SURFACE_SHA}\n", encoding="utf-8")
    (scripts / "local-review-handoff.py").write_text(
        '"""Run admission is outside these surface tests."""\n', encoding="utf-8"
    )
    command = _command()
    command[0] = str(launcher)
    environment = {
        **_trusted_environment(tmp_path, **trusted),
        "AGY_REVIEW_CLI": str(fake_agy),
        "AGY_ARGV_FILE": str(argv_file),
        "AGY_GIT_BUILD_LOG": str(build_log),
        "AGY_TEST_SURFACE_SOURCE": str(fixture),
    }
    del environment["ACTIVELOOM_REVIEW_SURFACE"]
    return command, environment, argv_file, build_log


def _launch(command: list[str], environment: dict[str, str], *extra: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [*command, *extra], env=environment, cwd=ROOT, capture_output=True, text=True
    )


def _build_steps(build_log: Path) -> list[list[str]]:
    if not build_log.exists():
        return []
    return [json.loads(line)[1] for line in build_log.read_text(encoding="utf-8").splitlines()]


@pytest.mark.parametrize("harness", [".claude", ".codex"])
def test_launcher_builds_and_nominates_the_managed_surface(tmp_path: Path, harness: str) -> None:
    # Nothing nominates a surface outside the runner. The launcher must build
    # the canonical checkout at the pin itself, never ask Agy's discovery
    # (which resolves the consumer's own .agents copy), and hand that
    # checkout to the reviewer.
    command, environment, argv_file, build_log = _managed_launch(tmp_path, harness)

    result = _launch(command, environment)

    assert result.returncode == 0, result.stderr
    surface = _managed_checkout(tmp_path) / ".agents"
    argv = json.loads(argv_file.read_text(encoding="utf-8"))["argv"]
    assert argv[argv.index("--add-dir") + 1] == str(surface)
    assert argv[-1].startswith(f"Read {surface}/skills/deepcritique/SKILL.md and follow it")
    assert _build_steps(build_log) == [
        ["init", "-q"],
        ["remote", "add", "origin", "https://github.com/loomantix/activeloom.git"],
        ["fetch", "-q", "--no-tags", "--depth=1", "origin", AGY_SURFACE_SHA],
        ["checkout", "-q", "--detach", AGY_SURFACE_SHA],
    ]
    for line in build_log.read_text(encoding="utf-8").splitlines():
        options = json.loads(line)[2]
        assert "core.hooksPath=/dev/null" in options
        assert "core.fsmonitor=" in options
    # The build is staged and renamed into place, so nothing else remains.
    assert [p.name for p in _managed_checkout(tmp_path).parent.iterdir()] == [AGY_SURFACE_SHA]


@pytest.mark.parametrize("harness", [".claude", ".codex"])
def test_launcher_reuses_the_managed_surface(tmp_path: Path, harness: str) -> None:
    command, environment, _, build_log = _managed_launch(tmp_path, harness)

    for _ in range(2):
        result = _launch(command, environment, "--preflight-only")
        assert result.returncode == 0, result.stderr

    assert _build_steps(build_log).count(["init", "-q"]) == 1


@pytest.mark.parametrize("harness", [".claude", ".codex"])
@pytest.mark.parametrize(
    ("trusted", "expected"),
    [
        ({"surface_remote": "https://github.com/example/consumer.git"}, "untrusted Git remote"),
        ({"surface_remote": "https://github.com/attacker/activeloom.git"}, "untrusted Git remote"),
        ({"surface_head": "c" * 40}, f"not at the pinned activeloom commit {AGY_SURFACE_SHA}"),
    ],
)
def test_managed_surface_still_faces_every_provenance_check(
    tmp_path: Path, harness: str, trusted: dict[str, str], expected: str
) -> None:
    # Building the checkout grants it no trust: a managed checkout whose
    # remote or commit differs from the pin is refused like any other.
    command, environment, argv_file, _ = _managed_launch(tmp_path, harness, **trusted)

    result = _launch(command, environment)

    assert result.returncode == 1
    assert expected in result.stderr
    assert str(_managed_checkout(tmp_path)) in result.stderr
    assert "--repair-surface" in result.stderr
    assert not argv_file.exists()


@pytest.mark.parametrize("harness", [".claude", ".codex"])
def test_launcher_refuses_a_dirty_managed_surface(tmp_path: Path, harness: str) -> None:
    command, environment, argv_file, _ = _managed_launch(tmp_path, harness)

    result = _launch(command, {**environment, "AGY_TEST_SURFACE_DIRTY": "1"})

    assert result.returncode == 1
    assert "surface checkout must be clean" in result.stderr
    assert "--repair-surface" in result.stderr
    assert not argv_file.exists()


@pytest.mark.parametrize("harness", [".claude", ".codex"])
def test_repair_surface_preserves_and_rebuilds_the_managed_checkout(
    tmp_path: Path, harness: str
) -> None:
    command, environment, _, build_log = _managed_launch(tmp_path, harness)
    assert _launch(command, environment, "--preflight-only").returncode == 0
    checkout = _managed_checkout(tmp_path)
    (checkout / "evidence.txt").write_text("left by a previous pass\n", encoding="utf-8")

    result = _launch(command, environment, "--preflight-only", "--repair-surface")

    assert result.returncode == 0, result.stderr
    assert not (checkout / "evidence.txt").exists()
    preserved = [p for p in checkout.parent.iterdir() if ".preserved." in p.name]
    assert len(preserved) == 1
    assert (preserved[0] / AGY_SURFACE_SHA / "evidence.txt").is_file()
    assert str(preserved[0]) in result.stderr
    assert _build_steps(build_log).count(["init", "-q"]) == 2


@pytest.mark.parametrize("harness", [".claude", ".codex"])
@pytest.mark.parametrize("step", ["fetch", "checkout"])
def test_failed_managed_build_leaves_nothing_behind(tmp_path: Path, harness: str, step: str) -> None:
    command, environment, argv_file, _ = _managed_launch(tmp_path, harness)

    result = _launch(command, {**environment, "AGY_TEST_BUILD_FAILS": step})

    assert result.returncode == 1
    assert "cannot build the managed relay surface" in result.stderr
    assert "network access" in result.stderr
    assert list(_managed_checkout(tmp_path).parent.iterdir()) == []
    assert not argv_file.exists()


@pytest.mark.parametrize("harness", [".claude", ".codex"])
def test_launcher_refuses_a_symlinked_managed_surface(tmp_path: Path, harness: str) -> None:
    command, environment, argv_file, build_log = _managed_launch(tmp_path, harness)
    checkout = _managed_checkout(tmp_path)
    checkout.parent.mkdir(parents=True)
    checkout.symlink_to(tmp_path / "agy-surface", target_is_directory=True)

    result = _launch(command, environment)

    assert result.returncode == 1
    assert "managed relay surface cannot be a symlink" in result.stderr
    assert _build_steps(build_log) == []
    assert not argv_file.exists()


@pytest.mark.parametrize("harness", [".claude", ".codex"])
@pytest.mark.parametrize(
    ("remote", "accepted"),
    [
        ("https://github.com/loomantix/activeloom.git", True),
        ("https://github.com/example/consumer.git", False),
    ],
)
def test_preflight_uses_a_real_managed_surface_without_nomination(
    tmp_path: Path, harness: str, remote: str, accepted: bool
) -> None:
    # The reported failure: a consumer worktree, no nominated surface and no
    # hand-made trusted worktree. Once the managed checkout exists, preflight
    # passes on real Git; a checkout with the consumer's remote is refused.
    real_git = shutil.which("git")
    assert real_git
    checkout = _managed_checkout(tmp_path)
    checkout.parent.mkdir(parents=True)
    subprocess.run([real_git, "clone", "-q", "--shared", "--no-checkout", str(ROOT), str(checkout)], check=True)
    subprocess.run([real_git, "-C", str(checkout), "checkout", "-q", "--detach", AGY_SURFACE_SHA], check=True)
    subprocess.run([real_git, "-C", str(checkout), "remote", "set-url", "origin", remote], check=True)
    command, environment, argv_file, build_log = _managed_launch(tmp_path, harness)
    fake_git = tmp_path / "bin/git"
    source = fake_git.read_text().replace(
        "args = sys.argv[1:]\n",
        f"args = sys.argv[1:]\nif '-C' in args:\n    os.execv({real_git!r}, [{real_git!r}, *args])\n",
        1,
    )
    fake_git.write_text(source)

    result = _launch(command, environment, "--preflight-only")

    assert (result.returncode == 0) is accepted, result.stderr
    if not accepted:
        assert "untrusted Git remote" in result.stderr
    assert not build_log.exists()
    assert not argv_file.exists()


@pytest.mark.parametrize("harness", [".claude", ".codex"])
@pytest.mark.parametrize(
    ("remote", "accepted"),
    [
        ("https://github.com/loomantix/activeloom.git", True),
        ("git@github.com:loomantix/activeloom.git", True),
        ("https://github.com/loomantix/gemini-platform.git", False),
        ("https://github.com/attacker/activeloom.git", False),
    ],
)
def test_both_launchers_require_the_canonical_activeloom_surface(
    tmp_path: Path, harness: str, remote: str, accepted: bool,
) -> None:
    """Exercise both real launchers with a stubbed run-admission boundary."""
    scripts = tmp_path / "launcher"
    scripts.mkdir()
    launcher = scripts / "run-agy-review.sh"
    launcher.write_bytes((ROOT / harness / "skills/critique/scripts/run-agy-review.sh").read_bytes())
    launcher.chmod(0o755)
    for name in ("review-launch-state.py", "review-profile.py", "review-profile.defaults.json"):
        (scripts / name).write_bytes((ROOT / ".codex/skills/critique/scripts" / name).read_bytes())
    (scripts / "review-ledger.version").write_text(LEDGER_VERSION, encoding="utf-8")
    (scripts / "agy-surface.sha").write_text(f"{AGY_SURFACE_SHA}\n", encoding="utf-8")
    (scripts / "local-review-handoff.py").write_text(
        '"""Run admission is outside this surface-provenance test."""\n', encoding="utf-8"
    )
    argv_file = tmp_path / "argv.json"
    fake_agy, _ = _fake_agy(tmp_path)
    command = _command()
    command[0] = str(launcher)
    result = subprocess.run(
        command,
        check=False,
        capture_output=True,
        text=True,
        cwd=ROOT,
        env={
            **_trusted_environment(tmp_path, surface_remote=remote),
            "AGY_ARGV_FILE": str(argv_file),
            "AGY_REVIEW_CLI": str(fake_agy),
            "ACTIVELOOM_VALIDATION_FAILURE_LOG": "/private/check-0.log",
        },
    )
    assert (result.returncode == 0) is accepted, result.stderr
    assert argv_file.exists() is accepted
    if accepted:
        prompt = json.loads(argv_file.read_text(encoding="utf-8"))["argv"][-1]
        assert FOREGROUND_INSTRUCTION in prompt
        if harness == ".codex":
            assert "one bounded repair attempt" in prompt
    if not accepted:
        assert "untrusted Git remote" in result.stderr


@pytest.mark.parametrize("launcher", AGY_REVIEW_LAUNCHERS)
def test_every_agy_review_prompt_keeps_background_work_in_the_turn(launcher: str) -> None:
    source = (ROOT / launcher).read_text(encoding="utf-8")
    prompt = source[source.index('prompt="') : source.index("# claude-cli-invocations:start")]
    assert FOREGROUND_INSTRUCTION in prompt


# The source assertion above spans both prompt assignments, so it passes on the
# base prompt alone. The runner always nominates a surface, which takes the
# second assignment's rebuild of the prompt -- assert that path at argv.
@pytest.mark.parametrize("harness", [".claude", ".codex"])
def test_nominated_surface_prompt_reaches_argv_with_the_turn_instruction(
    tmp_path: Path, harness: str
) -> None:
    scripts = tmp_path / "launcher"
    scripts.mkdir()
    launcher = scripts / "run-agy-review.sh"
    launcher.write_bytes((ROOT / harness / "skills/critique/scripts/run-agy-review.sh").read_bytes())
    launcher.chmod(0o755)
    for name in ("review-launch-state.py", "review-profile.py", "review-profile.defaults.json"):
        (scripts / name).write_bytes((ROOT / ".codex/skills/critique/scripts" / name).read_bytes())
    (scripts / "review-ledger.version").write_text(LEDGER_VERSION, encoding="utf-8")
    (scripts / "agy-surface.sha").write_text(f"{AGY_SURFACE_SHA}\n", encoding="utf-8")
    (scripts / "local-review-handoff.py").write_text(
        '"""Run admission is outside this prompt-delivery test."""\n', encoding="utf-8"
    )
    argv_file = tmp_path / "argv.json"
    fake_agy, surface = _fake_agy(tmp_path)
    command = _command()
    command[0] = str(launcher)
    result = subprocess.run(
        command,
        check=False,
        capture_output=True,
        text=True,
        cwd=ROOT,
        env={
            **_trusted_environment(tmp_path),
            "AGY_ARGV_FILE": str(argv_file),
            "AGY_REVIEW_CLI": str(fake_agy),
            "ACTIVELOOM_REVIEW_SURFACE": str(surface),
            "ACTIVELOOM_OWED_LENSES": "security-reviewer",
            "ACTIVELOOM_SUPPRESSED_LENSES": "comment-analyzer",
        },
    )
    assert result.returncode == 0, result.stderr
    prompt = json.loads(argv_file.read_text(encoding="utf-8"))["argv"][-1]
    assert prompt.startswith(f"Read {surface}/skills/deepcritique/SKILL.md and follow it")
    assert "rules still apply): security-reviewer." in prompt
    assert "re-request them): comment-analyzer." in prompt
    assert FOREGROUND_INSTRUCTION in prompt


# --------------------------------------------------------------------------
# structured-result validation
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("payload", "exit_code", "expected"),
    [
        (json.dumps({"status": "CANCELED", "response": "stopped"}), "0", "status 'CANCELED'"),
        (
            json.dumps({"status": "ERROR", "response": "", "error": "timeout waiting for response"}),
            "1",
            "timeout waiting for response",
        ),
        # The CLI reports a turn-level ERROR when a single tool call failed, so a
        # narrated success with exit 0 must still fail closed.
        (
            json.dumps({"status": "ERROR", "response": "round complete", "error": "tool call failed"}),
            "0",
            "status 'ERROR'",
        ),
        ("{not json", "0", "invalid JSON"),
        ("", "0", "invalid JSON"),
        (json.dumps({"status": "SUCCESS", "response": "   "}), "0", "without a text response"),
        (json.dumps({"status": "SUCCESS"}), "0", "without a text response"),
        (json.dumps({"status": "SUCCESS", "response": "done"}), "1", "exit 1"),
    ],
)
def test_launcher_requires_a_trustworthy_structured_result(
    tmp_path: Path, payload: str, exit_code: str, expected: str
) -> None:
    fake_agy, _ = _fake_agy(tmp_path, review_payload=payload)
    environment = {
        **_trusted_environment(tmp_path),
        "AGY_ARGV_FILE": str(tmp_path / "argv.json"),
        "AGY_REVIEW_CLI": str(fake_agy),
        "AGY_TEST_EXIT_CODE": exit_code,
    }

    result = _run(environment)

    assert result.returncode == 1
    assert expected in result.stderr
    assert result.stdout == ""


@pytest.mark.parametrize("launcher", AGY_REVIEW_LAUNCHERS[:2])
def test_launcher_failure_directs_the_caller_to_the_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, launcher: str
) -> None:
    scripts = tmp_path / "launcher"
    scripts.mkdir()
    copied_launcher = scripts / "run-agy-review.sh"
    copied_launcher.write_bytes((ROOT / launcher).read_bytes())
    copied_launcher.chmod(0o755)
    for name in ("review-launch-state.py", "review-profile.py", "review-profile.defaults.json"):
        (scripts / name).write_bytes((LAUNCHER.parent / name).read_bytes())
    (scripts / "review-ledger.version").write_text(LEDGER_VERSION, encoding="utf-8")
    (scripts / "agy-surface.sha").write_text(f"{AGY_SURFACE_SHA}\n", encoding="utf-8")
    (scripts / "local-review-handoff.py").write_text(
        '"""Run admission is outside this envelope-diagnostic test."""\n', encoding="utf-8"
    )
    monkeypatch.setitem(globals(), "LAUNCHER", copied_launcher)
    # A narrated success or an already-posted comment is not a passing result;
    # the operator has to read the ledger and re-run rather than relax the gate.
    fake_agy, _ = _fake_agy(
        tmp_path,
        review_payload=json.dumps(
            {"status": "ERROR", "response": "round complete", "error": "synthetic tool timeout"}
        ),
    )
    environment = {
        **_trusted_environment(tmp_path),
        "AGY_ARGV_FILE": str(tmp_path / "argv.json"),
        "AGY_REVIEW_CLI": str(fake_agy),
    }

    result = _run(environment)

    assert result.returncode == 1
    if launcher.startswith(".claude/"):
        assert "read the PR ledger directly" in result.stderr
    assert "synthetic tool timeout" in result.stderr
    assert "round complete" not in result.stderr
    assert result.stdout == ""


# --------------------------------------------------------------------------
# process-group management
# --------------------------------------------------------------------------


def _long_running_agy(tmp_path: Path) -> tuple[Path, Path]:
    fake_agy, surface = _fake_agy(tmp_path)
    source = fake_agy.read_text(encoding="utf-8")
    source = source.replace(
        "    with open(os.environ['AGY_ARGV_FILE'], 'w', encoding='utf-8') as out:\n",
        "    import time\n"
        "    with open(os.environ['AGY_CHILD_PID_FILE'], 'w', encoding='utf-8') as pid_out:\n"
        "        pid_out.write(str(os.getpid()))\n"
        "    time.sleep(30)\n"
        "    with open(os.environ['AGY_COMPLETED_MARKER'], 'w', encoding='utf-8') as marker:\n"
        "        marker.write('completed')\n"
        "    with open(os.environ['AGY_ARGV_FILE'], 'w', encoding='utf-8') as out:\n",
    )
    fake_agy.write_text(source, encoding="utf-8")
    return fake_agy, surface


def _await_child_pid(process: subprocess.Popen[str], child_pid_file: Path) -> int:
    # Instrumented fixture commands can take longer than ten seconds to finish
    # preflight on a busy host. Signal assertions begin once the child is ready.
    deadline = time.monotonic() + 30.0
    while time.monotonic() < deadline:
        try:
            pid_text = child_pid_file.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            pid_text = ""
        if pid_text:
            return int(pid_text)
        if process.poll() is not None:
            raise AssertionError(
                f"launcher exited before review child startup: {process.returncode}"
            )
        time.sleep(0.05)
    raise AssertionError("review child did not start within 30 seconds")


def _stop_launcher(process: subprocess.Popen[str]) -> None:
    if process.poll() is not None:
        return
    process.terminate()
    try:
        process.communicate(timeout=15)
    except subprocess.TimeoutExpired:
        process.kill()
        process.communicate(timeout=15)


@pytest.mark.parametrize(
    ("forwarded_signal", "expected_returncode"),
    [(signal.SIGTERM, 143), (signal.SIGINT, 130), (signal.SIGHUP, 129)],
)
def test_launcher_forwards_termination_to_the_running_review(
    tmp_path: Path, forwarded_signal: int, expected_returncode: int
) -> None:
    child_pid_file = tmp_path / "child.pid"
    completed_marker = tmp_path / "completed"
    fake_agy, _ = _long_running_agy(tmp_path)
    environment = {
        **_trusted_environment(tmp_path),
        "AGY_ARGV_FILE": str(tmp_path / "argv.json"),
        "AGY_CHILD_PID_FILE": str(child_pid_file),
        "AGY_COMPLETED_MARKER": str(completed_marker),
        "AGY_REVIEW_CLI": str(fake_agy),
    }

    process = subprocess.Popen(
        _command(),
        cwd=ROOT,
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        # Under POSIX a non-interactive bash cannot trap a signal that entered
        # as SIG_IGN, so the child is started with the default disposition to
        # keep the forwarding assertion deterministic across runners.
        preexec_fn=lambda: signal.signal(signal.SIGHUP, signal.SIG_DFL),
    )
    try:
        child_pid = _await_child_pid(process, child_pid_file)

        os.kill(process.pid, forwarded_signal)
        stdout, stderr = process.communicate(timeout=15)

        assert process.returncode == expected_returncode, (stdout, stderr)
        assert not completed_marker.exists()
        _await_reaped(child_pid)
    finally:
        _stop_launcher(process)


def test_launcher_escalates_to_sigkill_when_child_ignores_signal(tmp_path: Path) -> None:
    child_pid_file = tmp_path / "child.pid"
    completed_marker = tmp_path / "completed"
    fake_agy, _ = _fake_agy(tmp_path)
    source = fake_agy.read_text(encoding="utf-8")
    source = source.replace(
        "    with open(os.environ['AGY_ARGV_FILE'], 'w', encoding='utf-8') as out:\n",
        "    import time, signal\n"
        "    signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "    signal.signal(signal.SIGINT, signal.SIG_IGN)\n"
        "    with open(os.environ['AGY_CHILD_PID_FILE'], 'w', encoding='utf-8') as pid_out:\n"
        "        pid_out.write(str(os.getpid()))\n"
        "    time.sleep(30)\n"
        "    with open(os.environ['AGY_COMPLETED_MARKER'], 'w', encoding='utf-8') as marker:\n"
        "        marker.write('completed')\n"
        "    with open(os.environ['AGY_ARGV_FILE'], 'w', encoding='utf-8') as out:\n",
    )
    fake_agy.write_text(source, encoding="utf-8")
    environment = {
        **_trusted_environment(tmp_path),
        "AGY_ARGV_FILE": str(tmp_path / "argv.json"),
        "AGY_CHILD_PID_FILE": str(child_pid_file),
        "AGY_COMPLETED_MARKER": str(completed_marker),
        "AGY_REVIEW_CLI": str(fake_agy),
    }

    process = subprocess.Popen(
        _command(),
        cwd=ROOT,
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        child_pid = _await_child_pid(process, child_pid_file)

        os.kill(process.pid, signal.SIGTERM)
        stdout, stderr = process.communicate(timeout=15)

        assert process.returncode == 143, (stdout, stderr)
        assert not completed_marker.exists()
        _await_reaped(child_pid)
    finally:
        _stop_launcher(process)


def test_launcher_survives_an_inherited_ignored_sighup(tmp_path: Path) -> None:
    # When SIGHUP enters as SIG_IGN the launcher cannot trap it, so the honest
    # contract is that the hangup changes nothing: the review still completes.
    argv_file = tmp_path / "argv.json"
    fake_agy, _ = _fake_agy(tmp_path)
    fake_agy.write_text(
        fake_agy.read_text(encoding="utf-8").replace(
            "    with open(os.environ['AGY_ARGV_FILE'], 'w', encoding='utf-8') as out:\n",
            "    import time\n"
            "    time.sleep(2)\n"
            "    with open(os.environ['AGY_ARGV_FILE'], 'w', encoding='utf-8') as out:\n",
        ),
        encoding="utf-8",
    )
    environment = {
        **_trusted_environment(tmp_path),
        "AGY_ARGV_FILE": str(argv_file),
        "AGY_REVIEW_CLI": str(fake_agy),
    }

    process = subprocess.Popen(
        _command(),
        cwd=ROOT,
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        preexec_fn=lambda: signal.signal(signal.SIGHUP, signal.SIG_IGN),
    )
    time.sleep(0.5)
    os.kill(process.pid, signal.SIGHUP)
    stdout, stderr = process.communicate(timeout=30)

    assert process.returncode == 0, (stdout, stderr)
    assert stdout == "review complete\n"
    assert argv_file.exists()


def test_launcher_completes_under_inherited_job_control(tmp_path: Path) -> None:
    # Bash imports `monitor` from an exported SHELLOPTS. With job control on, a
    # forking setsid would detach the reviewer and hand back an empty result.
    argv_file = tmp_path / "argv.json"
    fake_agy, _ = _fake_agy(tmp_path)
    # Delay the payload so a launcher that stopped waiting is caught
    # deterministically rather than by whichever process wins a race.
    fake_agy.write_text(
        fake_agy.read_text(encoding="utf-8").replace(
            "    with open(os.environ['AGY_ARGV_FILE'], 'w', encoding='utf-8') as out:\n",
            "    import time\n"
            "    time.sleep(2)\n"
            "    with open(os.environ['AGY_ARGV_FILE'], 'w', encoding='utf-8') as out:\n",
        ),
        encoding="utf-8",
    )
    environment = {
        **_trusted_environment(tmp_path),
        "AGY_ARGV_FILE": str(argv_file),
        "AGY_REVIEW_CLI": str(fake_agy),
        "SHELLOPTS": "monitor",
    }

    result = _run(environment, check=True)

    assert result.stdout == "review complete\n"
    assert argv_file.exists()


# --------------------------------------------------------------------------
# the launch-to-$! assignment race, and the proof that the test can fail
# --------------------------------------------------------------------------


def _race_environment(tmp_path: Path, launcher: Path) -> tuple[dict[str, str], Path, Path, Path]:
    race_marker = tmp_path / "race-triggered"
    child_pid_file = tmp_path / "race-child.pid"
    completed_marker = tmp_path / "race-child-completed"
    bash_env = tmp_path / "bash-env"
    bash_env.write_text(
        "set -T\n"
        "trap 'if [[ $BASH_COMMAND == \"agy_pid=\\\"\\$!\\\"\" ]]; then "
        "trap - DEBUG; "
        "while [[ ! -s \"$AGY_CHILD_PID_FILE\" ]]; do sleep 0.01; done; "
        ": > \"$AGY_RACE_MARKER\"; kill -HUP \"$$\"; fi' DEBUG\n",
        encoding="utf-8",
    )
    fake_agy, _ = _fake_agy(tmp_path)
    fake_agy.write_text(
        "#!/usr/bin/env python3\n"
        "import os, time\n"
        "with open(os.environ['AGY_CHILD_PID_FILE'], 'w', encoding='utf-8') as out:\n"
        "    out.write(str(os.getpid()))\n"
        "time.sleep(30)\n"
        "with open(os.environ['AGY_COMPLETED_MARKER'], 'w', encoding='utf-8') as out:\n"
        "    out.write('completed')\n",
        encoding="utf-8",
    )
    environment = {
        **_trusted_environment(tmp_path),
        "AGY_CHILD_PID_FILE": str(child_pid_file),
        "AGY_COMPLETED_MARKER": str(completed_marker),
        "AGY_RACE_MARKER": str(race_marker),
        "AGY_REVIEW_CLI": str(fake_agy),
        "BASH_ENV": str(bash_env),
    }
    return environment, race_marker, child_pid_file, completed_marker


def _run_race(
    environment: dict[str, str], launcher: Path, child_pid_file: Path, log_dir: Path
) -> subprocess.Popen[bytes]:
    # Streams go to files rather than pipes: an orphaned review holds the
    # inherited pipe open, so `communicate` would block on the very outcome
    # the mutation proof needs to observe.
    command = _command()
    command[0] = str(launcher)
    with open(log_dir / "race.out", "wb") as out, open(log_dir / "race.err", "wb") as err:
        process = subprocess.Popen(
            command,
            cwd=ROOT,
            env=environment,
            stdout=out,
            stderr=err,
            preexec_fn=lambda: signal.signal(signal.SIGHUP, signal.SIG_DFL),
        )
    process.wait(timeout=15)
    return process


def _await_reaped(pid: int, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.05)
    raise AssertionError(f"process {pid} outlived the launcher")


def test_launcher_tracks_the_child_when_a_signal_precedes_pid_assignment(tmp_path: Path) -> None:
    environment, race_marker, child_pid_file, completed_marker = _race_environment(
        tmp_path, LAUNCHER
    )

    process = _run_race(environment, LAUNCHER, child_pid_file, tmp_path)

    assert race_marker.exists()
    assert child_pid_file.exists()
    assert process.returncode == 129
    assert not completed_marker.exists()
    _await_reaped(int(child_pid_file.read_text(encoding="utf-8")))


def test_race_coverage_fails_when_the_jobs_table_fallback_is_removed(tmp_path: Path) -> None:
    # Mutation proof: without the jobs-table fallback the launcher exits on the
    # signal while the unattended review keeps running, so the assertions above
    # are load-bearing rather than incidentally satisfied.
    # The launcher reads its ledger-version expectation from the file beside
    # it, so the mutant needs that sibling to reach the race at all.
    mutant_dir = tmp_path / "mutant-scripts"
    mutant_dir.mkdir()
    (mutant_dir / "review-ledger.version").write_text(
        LEDGER_VERSION_FILE.read_text(encoding="utf-8"), encoding="utf-8"
    )
    (mutant_dir / "agy-surface.sha").write_text(f"{AGY_SURFACE_SHA}\n", encoding="utf-8")
    for name in ("review-launch-state.py", "review-profile.py", "review-profile.defaults.json"):
        (mutant_dir / name).write_bytes((ROOT / ".claude/skills/critique/scripts" / name).read_bytes())
    mutated = mutant_dir / "run-agy-review.sh"
    source = LAUNCHER.read_text(encoding="utf-8")
    fallback = (
        '    if [ -z "$target_pid" ]; then\n'
        '        target_pid="$(jobs -pr | head -n 1)"\n'
        "    fi\n"
    )
    assert fallback in source
    mutated.write_text(source.replace(fallback, ""), encoding="utf-8")
    mutated.chmod(0o755)
    environment, race_marker, child_pid_file, completed_marker = _race_environment(
        tmp_path, mutated
    )

    process = _run_race(environment, mutated, child_pid_file, tmp_path)

    assert race_marker.exists()
    assert process.returncode == 129
    assert not completed_marker.exists()
    # The distinguishing observation: the unattended review survived the signal
    # the launcher was supposed to forward, and is still running unreachable.
    assert child_pid_file.exists()
    orphan_pid = int(child_pid_file.read_text(encoding="utf-8"))
    os.kill(orphan_pid, 0)
    os.kill(orphan_pid, signal.SIGKILL)


# --------------------------------------------------------------------------
# sync surface
# --------------------------------------------------------------------------


def test_launcher_is_executable_in_the_working_tree() -> None:
    assert LAUNCHER.stat().st_mode & stat.S_IXUSR


def test_launcher_is_a_synced_target_with_the_executable_mode() -> None:
    manifest = yaml.safe_load(SYNC_TARGETS.read_text(encoding="utf-8"))
    claude = manifest["harnesses"]["claude"]["targets"]
    entries = [
        target
        for target in claude
        if target.get("source") == ".claude/skills/critique/scripts/run-agy-review.sh"
    ]
    assert entries, "the launcher must ship to consumers through the sync manifest"
    (entry,) = entries
    assert entry["destination"] == ".claude/skills/critique/scripts/run-agy-review.sh"
    assert entry["substitutions"] == []
    assert entry["mode"] == "0755"


def test_launcher_locks_its_unattended_invocation_region() -> None:
    # The escalation literal lives inside a hashed region, so a flag edit is
    # reviewer-visible through the allowlist rather than silent.
    source = LAUNCHER.read_text(encoding="utf-8")
    start = source.index("# claude-cli-invocations:start")
    end = source.index("# claude-cli-invocations:end")
    assert start < end
    assert "--dangerously-skip-permissions" in source[start:end]
    assert source.count("--dangerously-skip-permissions") == 1
    allowlist = (ROOT / ".claude/claude-cli-invocations.allowlist").read_text(encoding="utf-8")
    assert ".claude/skills/critique/scripts/run-agy-review.sh" in allowlist


def test_review_workflow_documents_the_auto_relay_contract() -> None:
    workflow = (ROOT / ".claude/REVIEW_WORKFLOW.md").read_text(encoding="utf-8")
    deepcritique = (ROOT / ".claude/skills/deepcritique/SKILL.md").read_text(encoding="utf-8")
    assert "run-agy-review.sh" in workflow
    assert "gemini-3.7-flash-high" in workflow
    assert "takes its model and effort from the review profile" in workflow
    assert "verify-coverage" in workflow
    assert "run-agy-review.sh" in deepcritique
    assert "verify-coverage" in deepcritique


@pytest.mark.parametrize("dirty", [False, True])
def test_managed_installation_preflight_ignores_global_skill_links(
    tmp_path: Path, dirty: bool
) -> None:
    fake_agy, surface = _fake_agy(tmp_path)
    marker = tmp_path / "launch.json"
    argv_file = tmp_path / "argv.json"
    result = subprocess.run(
        [*_command(), "--preflight-only"],
        capture_output=True,
        text=True,
        cwd=ROOT,
        env={
            **_trusted_environment(tmp_path),
            "AGY_REVIEW_CLI": str(fake_agy),
            "AGY_ARGV_FILE": str(argv_file),
            "ACTIVELOOM_REVIEW_SURFACE": str(surface),
            "ACTIVELOOM_LAUNCH_STATE": str(marker),
            "ACTIVELOOM_ATTEMPT_ID": "test-attempt",
            "AGY_TEST_SURFACE_DIRTY": "1" if dirty else "0",
        },
    )
    evidence = json.loads(marker.read_text())
    assert evidence["review_started"] is False
    assert evidence["attempt_id"] == "test-attempt"
    assert evidence["phase"] == ("preflight" if dirty else "ready")
    assert result.returncode == (1 if dirty else 0)
    assert not argv_file.exists()
    if dirty:
        assert evidence["failure_reason"] == "dirty_surface"
        assert str(surface.parent) in result.stderr
        assert ".agents/skills/critique/SKILL.md" in result.stderr


def test_launcher_takes_model_and_effort_from_the_user_profile(tmp_path: Path) -> None:
    argv_file = tmp_path / "argv.json"
    fake_agy, _surface = _fake_agy(tmp_path)
    profile = tmp_path / "review-profile.json"
    defaults = json.loads(
        (ROOT / "prompts/skills/review-setup/scripts/review-profile.defaults.json").read_text()
    )
    engines = defaults["engines"]
    engines["gemini"] = {"model": "gemini-example", "effort": "medium"}
    profile.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "defaults_version": defaults["defaults_version"],
                "confirmed_at": "2026-01-01T00:00:00Z",
                "engines": engines,
                "order": defaults["order"],
            }
        )
    )
    environment = _trusted_environment(tmp_path)
    for name in ("ACTIVELOOM_REVIEW_MODEL", "ACTIVELOOM_REVIEW_EFFORT"):
        environment.pop(name)
    environment.update(
        AGY_ARGV_FILE=str(argv_file),
        AGY_REVIEW_CLI=str(fake_agy),
        ACTIVELOOM_REVIEW_PROFILE=str(profile),
    )

    _run(environment, check=True)

    argv = json.loads(argv_file.read_text(encoding="utf-8"))["argv"]
    assert argv[:4] == ["--model", "gemini-example", "--effort", "medium"]


def test_launcher_refuses_to_start_without_a_review_profile(tmp_path: Path) -> None:
    argv_file = tmp_path / "argv.json"
    fake_agy, _surface = _fake_agy(tmp_path)
    environment = _trusted_environment(tmp_path)
    for name in ("ACTIVELOOM_REVIEW_MODEL", "ACTIVELOOM_REVIEW_EFFORT"):
        environment.pop(name)
    environment.update(
        AGY_ARGV_FILE=str(argv_file),
        AGY_REVIEW_CLI=str(fake_agy),
        ACTIVELOOM_REVIEW_PROFILE=str(tmp_path / "absent.json"),
    )

    result = _run(environment)

    assert result.returncode != 0
    assert "review-setup" in result.stderr
    assert not argv_file.exists()


def test_launcher_captures_numeric_usage_after_success(tmp_path: Path) -> None:
    """The actual launcher keeps usage while discarding its private final envelope."""
    usage = {"input_tokens": 100, "output_tokens": 20, "cache_read_tokens": 40}
    fake_agy, _ = _fake_agy(tmp_path, review_payload=json.dumps({
        "status": "SUCCESS", "response": "review complete", "num_turns": 1, "usage": usage,
    }))
    destination = tmp_path / "usage.json"
    environment = {**_trusted_environment(tmp_path),
                   "AGY_ARGV_FILE": str(tmp_path / "argv.json"),
                   "AGY_REVIEW_CLI": str(fake_agy),
                   "ACTIVELOOM_ATTEMPT_ID": "test-attempt",
                   "ACTIVELOOM_AGY_USAGE_FILE": str(destination)}
    _run(environment, check=True)
    invocation = json.loads((tmp_path / "argv.json").read_text())
    assert invocation["env"]["usage_file"] is None
    assert invocation["env"]["attempt_id"] is None
    assert json.loads(destination.read_text()) == {
        "version": 1, "attempt_id": "test-attempt", "usage": usage,
    }


# --------------------------------------------------------------------------
# agy policy gate (policy turned on in a temporary helper copy)
# --------------------------------------------------------------------------


def _policy_launcher(
    tmp_path: Path, harness: str, agy: dict[str, object] | None, *, notice_version: int = 1
) -> tuple[list[str], dict[str, str], Path]:
    """A launcher beside an active-policy helper, a saved profile and a fake agy."""
    fake_agy, surface = _fake_agy(tmp_path)
    scripts = tmp_path / "launcher"
    scripts.mkdir()
    launcher = scripts / "run-agy-review.sh"
    launcher.write_bytes((ROOT / harness / "skills/critique/scripts/run-agy-review.sh").read_bytes())
    launcher.chmod(0o755)
    (scripts / "review-launch-state.py").write_bytes(
        (ROOT / harness / "skills/critique/scripts/review-launch-state.py").read_bytes()
    )
    (scripts / "review-ledger.version").write_text(LEDGER_VERSION, encoding="utf-8")
    (scripts / "agy-surface.sha").write_text(f"{AGY_SURFACE_SHA}\n", encoding="utf-8")
    (scripts / "local-review-handoff.py").write_text(
        '"""Run admission is outside these gate tests."""\n', encoding="utf-8"
    )
    write_active_helper(scripts, notice_version=notice_version)
    defaults = json.loads((scripts / "review-profile.defaults.json").read_text())
    profile = tmp_path / "review-profile.json"
    profile.write_text(json.dumps(with_policy({
        "schema_version": 6,
        "defaults_version": defaults["defaults_version"],
        "confirmed_at": "2026-01-01T00:00:00Z",
        "engines": defaults["engines"],
        "order": defaults["order"],
    }, agy)))
    environment = launch_context(tmp_path / "home", _trusted_environment(tmp_path))
    environment.update(
        AGY_REVIEW_CLI=str(fake_agy),
        AGY_ARGV_FILE=str(tmp_path / "argv.json"),
        ACTIVELOOM_REVIEW_SURFACE=str(surface),
        ACTIVELOOM_REVIEW_PROFILE=str(profile),
    )
    command = _command()
    command[0] = str(launcher)
    return command, environment, tmp_path / "argv.json"


@pytest.mark.parametrize("harness", [".claude", ".codex"])
@pytest.mark.parametrize("pinned", [False, True], ids=["profile", "run-pinned"])
@pytest.mark.parametrize(("case", "agy", "setup", "notice_version"), BLOCKED_CASES, ids=BLOCKED_IDS)
def test_policy_blocks_before_agy_starts(
    tmp_path: Path,
    harness: str,
    pinned: bool,
    case: str,
    agy: dict[str, object] | None,
    setup: Setup,
    notice_version: int,
) -> None:
    command, environment, argv_file = _policy_launcher(
        tmp_path, harness, agy, notice_version=notice_version
    )
    if not pinned:
        # Run pins fix the model and effort, never permission.
        environment.pop("ACTIVELOOM_REVIEW_MODEL")
        environment.pop("ACTIVELOOM_REVIEW_EFFORT")
    setup(tmp_path / "home", environment)
    state = tmp_path / "launch.json"
    environment.update(ACTIVELOOM_LAUNCH_STATE=str(state), ACTIVELOOM_ATTEMPT_ID="attempt")

    result = _launch(command, environment)

    assert result.returncode == 1, result.stderr
    assert not argv_file.exists(), case
    assert "agy launch blocked:" in result.stderr
    assert "agy was not started" in result.stderr
    assert FAKE_API_KEY not in result.stdout + result.stderr
    # A refusal is a proven preflight failure: no review started.
    evidence = json.loads(state.read_text())
    assert evidence["phase"] == "preflight"
    assert evidence["review_started"] is False
    assert evidence["failure_reason"] == "agy_policy"


@pytest.mark.parametrize("harness", [".claude", ".codex"])
def test_policy_allows_a_matching_route_with_the_final_arguments(
    tmp_path: Path, harness: str
) -> None:
    command, environment, argv_file = _policy_launcher(tmp_path, harness, ALLOWED_POLICY)
    allow(tmp_path / "home", environment)

    result = _launch(command, environment)

    assert result.returncode == 0, result.stderr
    argv = json.loads(argv_file.read_text(encoding="utf-8"))["argv"]
    assert argv[:2] == ["--model", "gemini-3.7-flash-high"]
    assert result.stdout == "review complete\n"


@pytest.mark.parametrize("harness", [".claude", ".codex"])
def test_policy_change_after_preflight_applies_at_the_launch(
    tmp_path: Path, harness: str
) -> None:
    command, environment, argv_file = _policy_launcher(tmp_path, harness, ALLOWED_POLICY)
    allow(tmp_path / "home", environment)
    assert _launch(command, environment, "--preflight-only").returncode == 0
    profile = Path(environment["ACTIVELOOM_REVIEW_PROFILE"])
    document = json.loads(profile.read_text())
    profile.write_text(json.dumps(with_policy(document, {"plan": "adc", "orchestration": "manual"})))

    result = _launch(command, environment)

    assert result.returncode == 1
    assert not argv_file.exists()
    assert "only you may start or operate agy" in result.stderr


@pytest.mark.parametrize("harness", [".claude", ".codex"])
@pytest.mark.parametrize("damage", ["missing", "symlink"])
def test_policy_gate_blocks_without_its_helper(
    tmp_path: Path, harness: str, damage: str
) -> None:
    command, environment, argv_file = _policy_launcher(tmp_path, harness, ALLOWED_POLICY)
    allow(tmp_path / "home", environment)
    helper = Path(command[0]).parent / "review-profile.py"
    moved = tmp_path / "elsewhere/review-profile.py"
    moved.parent.mkdir()
    helper.rename(moved)
    if damage == "symlink":
        helper.symlink_to(moved)

    for flags in (("--preflight-only",), ()):
        result = _launch(command, environment, *flags)
        assert result.returncode != 0
        assert not argv_file.exists()
        assert "the review profile helper is missing" in result.stderr


@pytest.mark.parametrize("harness", [".claude", ".codex"])
def test_policy_off_keeps_the_launch_unchanged(tmp_path: Path, harness: str) -> None:
    """The shipped helper reports policy-inactive, so the gate lets the launch through."""
    command, environment, argv_file = _policy_launcher(tmp_path, harness, None)
    scripts = Path(command[0]).parent
    for name in ("review-profile.py", "review-profile.defaults.json"):
        (scripts / name).write_bytes((ROOT / harness / "skills/critique/scripts" / name).read_bytes())

    result = _launch(command, environment)

    assert result.returncode == 0, result.stderr
    assert argv_file.exists()
    assert result.stderr == ""
