"""Shared fixtures + an `importlib` loader that lets the test modules
import the hyphenated script files (`sync-engine.py`,
`lint-collapse-sites.py`, `create-signed-commit.py`, `render-prompts.py`,
`lint-prompt-parity.py`)
as Python modules without renaming them on disk.

The scripts are designed to be run from CI as `python3 scripts/foo.py`,
so they don't need to be importable from the source tree. The tests use
`importlib.util.spec_from_file_location` via `_load_script` below to
load them as pseudo-modules under the bare names `sync_engine`,
`lint_collapse_sites`, `create_signed_commit`, and `render_prompts` —
cleaner than spawning subprocesses for every function-level unit test.
"""
from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
ISSUES_SCRIPTS_DIR = REPO_ROOT / ".claude" / "skills" / "issues" / "scripts"


@pytest.fixture(autouse=True)
def _no_conditional_read_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep review helpers out of the user's conditional-request cache.

    Tests of the cache opt back in with a temporary directory.
    """
    monkeypatch.setenv("ACTIVELOOM_GH_CACHE", "off")


@pytest.fixture
def offline_github(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Reject unmocked gh calls; individual fake transports may shadow this guard."""
    directory = tmp_path / "reject-unmocked-github"
    directory.mkdir()
    executable = directory / "gh"
    executable.write_text(f"#!{sys.executable}\nimport sys\nsys.stderr.write('Unmocked GitHub operation rejected\\n')\nsys.exit(97)\n")
    executable.chmod(0o700)
    monkeypatch.setenv("PATH", str(directory) + os.pathsep + os.environ.get("PATH", ""))


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--test-lane", choices=("fast", "focused", "regression"), default="fast",
        help="fast (default), explicitly selected integration files, or the full regression suite",
    )


def pytest_configure(config: pytest.Config) -> None:
    if config.getoption("--test-lane") == "focused":
        if not config.args or any(
            not Path(arg.split("::", 1)[0]).is_file() for arg in config.args
        ):
            raise pytest.UsageError("the focused lane requires explicit test files or node IDs")


def pytest_report_header(config: pytest.Config) -> str:
    return f"test lane: {config.getoption('--test-lane')}"


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if config.getoption("--test-lane") != "fast":
        return
    deselected = [
        item for item in items
        if item.get_closest_marker("regression") and not item.get_closest_marker("fast")
    ]
    if deselected:
        excluded = set(deselected)
        items[:] = [item for item in items if item not in excluded]
        config.hook.pytest_deselected(items=deselected)


def _load_script(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"could not load {path}")
    # `module_from_spec` rather than a bare `ModuleType`: it populates
    # `__file__`, which a script needs to resolve repo-relative paths.
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="session")
def sync_engine() -> ModuleType:
    return _load_script("sync_engine", SCRIPTS_DIR / "sync-engine.py")


@pytest.fixture(scope="session")
def render_prompts() -> ModuleType:
    """The prompt renderer (scripts/render-prompts.py)."""
    return _load_script("render_prompts", SCRIPTS_DIR / "render-prompts.py")


@pytest.fixture(scope="session")
def lint_prompt_parity() -> ModuleType:
    """The cross-root parity lint (scripts/lint-prompt-parity.py)."""
    return _load_script("lint_prompt_parity", SCRIPTS_DIR / "lint-prompt-parity.py")


@pytest.fixture(scope="session")
def lint_collapse_sites() -> ModuleType:
    return _load_script("lint_collapse_sites", SCRIPTS_DIR / "lint-collapse-sites.py")


@pytest.fixture(scope="session")
def create_signed_commit() -> ModuleType:
    return _load_script("create_signed_commit", SCRIPTS_DIR / "create-signed-commit.py")


@pytest.fixture(scope="session")
def ready_mod() -> ModuleType:
    """The `/issues ready` query script (.claude/skills/issues/scripts/ready.py)."""
    return _load_script("ready", ISSUES_SCRIPTS_DIR / "ready.py")


@pytest.fixture
def upstream_repo(tmp_path: Path) -> Path:
    """A skeleton upstream checkout: scripts/sync-engine.py + scripts/sync-targets.yml.

    Tests write their own sync-targets.yml + source files; the engine is
    invoked against this fixture as `--upstream-repo`.
    """
    upstream = tmp_path / "upstream"
    (upstream / "scripts").mkdir(parents=True)
    return upstream


@pytest.fixture
def consumer_dir(tmp_path: Path) -> Path:
    """A consumer working tree with a minimal `.activeloom-config.yml`.

    It declares the one harness the fixture manifests file their targets
    under and nothing else. Tests that need substitutions or skip_targets
    overwrite the file in place, so most tests can omit the boilerplate.
    """
    consumer = tmp_path / "consumer"
    consumer.mkdir()
    (consumer / ".activeloom-config.yml").write_text("harnesses: [claude]\n")
    return consumer
