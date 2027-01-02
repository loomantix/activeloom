#!/usr/bin/env python3
"""Read and validate herd orchestration configuration.

Two files configure the herdr orchestration skills (hreview, auto-glance,
hgrill, horch, hpromote):

- `.activeloom-herd.json`, owned by the consumer repository. It is read from the
  integration branch at the remote, never from a pull request head, so a pull
  request cannot loosen its own gate-fix, glance or ship rules.
- `~/.config/activeloom/herd.json`, owned by the user: per-engine launch
  arguments, the worktree root, the push-notification preference, and where
  scratch and review-input snapshots are stored (`storage`, off tmpfs by default).

The preflight also reads two things outside both files: the user's shell
aliases for each engine CLI, and, when Claude Code runs in auto mode, the Claude
settings files. It never writes either.

A third, user-owned file family holds restart approvals: one record per
`<repo>#<pr>` at an exact head, created by `approve-restart`, which the user
runs in their own terminal. A herder claims a record (single use) before it
restarts an ended review run; an orchestrator may print the command but never
runs it. The terminal prompt guards against accidents; it is not a barrier
against a process running as the same user, so the skills' rule that agents
never approve or write a user-approval record is the control. The only record
an agent creates is a policy-sourced one, through `record-policy-restart`.

The protected system policy is a separate, human-installed authority. `policy`
reports it read-only; `record-policy-restart` creates a policy-sourced record
only after checking protection, launch containment/open mode and GitHub budget.
The same gates run again at transactional reservation before publication.

A fourth family holds scope-split records, one per original PR: the partition
plan, each partition's created branch and replacement PR, and whether the
original is superseded. They let an interrupted split resume without duplicate
PRs and refuse to split a replacement partition a second time. A new plan
must cover exactly the open PR's changed files at its live head, from the base
repository, after its run ended and with no restart pending; a PR with a split
record never gets a policy restart. A split is charged as one automatic
restart of the original: a new plan under protected full auto needs the
original's budget unspent, the record stores the charged count, and every
replacement's automatic restarts draw on that same remaining budget, so a split
never opens a fresh one. A replacement PR is recorded only after GitHub shows it
open, a draft, same-repository, on its partition's branch and against the
original's base branch, and the original is superseded only at its live recorded
head while every replacement is still open or merged on that branch and base,
changing every one of its partition's paths and none of another partition's.

The agy policy, owned by the review profile helper, gates agy panes here:
`user-args --engine gemini` refuses an automated launch the policy does not
allow (`--for-user` is for a user pass the user launches), `agy-pane-check`
runs `agy-check` in the target pane with the final arguments, `agy-session`
records the session that checked launch started, and `agy-input` forwards a
prompt or key to that session only while the policy still allows it and herdr
still reports the same session. Each refusal sends and starts nothing.

Commands print JSON on stdout. Exit codes: 0 ok, 1 invalid configuration,
2 usage or git error, 3 lock already held, 4 no valid restart approval,
5 split record refused, 6 agy launch or input blocked (stderr
`agy launch|input blocked [<reason>]: ...`), 7 storage still belongs to an active
run or a held lock (`release`; stderr or JSON reason `lock-held`, `pr-open`,
`state-unknown`, `recent`, `store-busy` or `private-findings`). A split refusal's stderr line is
`split refused [<reason>]: ...`, the reason being one of `no-record`,
`head-changed`, `replacement`, `recorded`, `scope-mismatch`, `restart-pending`,
`budget-spent` or `refused`. 8 author unresolved (`resolve-author`; stderr
`author unresolved [<reason>]: ...`, the reason being `needs-author`,
`no-worker` or `no-reviewer`). 9 hgrill engine order refused (`grill-assign`,
`grill-lookup`, `grill-complete`; stderr `grill order refused [<reason>]: ...`).
10 gc partial cleanup error (`gc`; stderr `gc: <n> entries could not be collected; see their 'error'`).

`resolve-author` decides a PR's author engine for hreview and auto-glance: an
explicit `--author`, else the single engine the commit trailers name, else,
only under protected full auto without the `author` stop, an inferred worker
engine (the first of `builds.engines`, or of the lean review order, that the
review profile resolves as a worker). An inferred author's independence is
unverified, and callers say so wherever they report it.
"""

from __future__ import annotations

import argparse
import contextlib
import importlib.util
import fcntl
import hashlib
import io
import itertools
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
import json
import math
import os
import re
import secrets
import shlex
import shutil
import stat
import subprocess
import time
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, TypeGuard

SCHEMA_VERSION = 1
REPO_FILE = ".activeloom-herd.json"
USER_ENV = "ACTIVELOOM_HERD_USER_CONFIG"
ENGINES = ("claude", "codex", "gemini")
ON_SHIP = ("label", "close", "none")
CHECKS = ("required", "all-runs")
MERGE_METHODS = ("merge", "squash", "rebase")
TELEMETRY_STORES = ("pr", "issue")
DEPLOY_TRIGGERS = ("merge", "manual")
# The review ledger reads its metrics destination from this variable. Herd sets
# it on every pane it opens, so the repository decides, not the engine harness.
TELEMETRY_STORE_ENV = "LOOM_REVIEW_TELEMETRY_STORE"
TELEMETRY_FILE_VALUES = {
    TELEMETRY_STORE_ENV: TELEMETRY_STORES,
    "LOOM_REVIEW_TELEMETRY": ("on", "off"),
    "LOOM_REVIEW_TELEMETRY_EXTRACT": ("on", "off"),
}
TELEMETRY_CONFIG_PATHS = (
    ".claude/skills/critique/scripts/review-telemetry.json",
    ".codex/skills/critique/scripts/review-telemetry.json",
    ".agents/skills/critique/scripts/review-telemetry.json",
)
DEFAULT_HOLD_LABEL = "agent-bail: grill-review"
# The generic recipe-driven skill; a repository may name its own instead.
DEFAULT_PROMOTION_SKILL = "promote"

REPO_SECTIONS = (
    "schema_version",
    "integration_branch",
    "worktree",
    "gate_fix",
    "glance",
    "review",
    "ship",
    "builds",
    "grill",
    "production_lanes",
    "promotion",
    "telemetry",
    "manual_tests",
)
USER_SECTIONS = ("schema_version", "worktree_root", "push_notifications", "engines", "promotion", "storage")

BRANCH_RE = re.compile(r"^(?!/)(?!.*//)(?!.*\.\.)(?!.*\.lock$)[A-Za-z0-9._/-]{1,200}(?<!/)$")
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
SKILL_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}$")
KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
# reviewer-entry.py accepts policy and tooling inputs only at paths of these characters.
SAFE_PATH_RE = re.compile(r"^[\w./-]+$", re.ASCII)
SNAPSHOT_ROLES = ("policy", "tooling")
DEFAULT_SNAPSHOT_TTL_DAYS = 7
DEFAULT_IDLE_HOURS = 24
ACTIVE_EXIT = 7
AUTHOR_EXIT = 8
GRILL_ORDER_EXIT = 9
CLEANUP_ERROR_EXIT = 10
GRILL_ORDERS = ("fixed", "random")


class ConfigError(Exception):
    """The configuration is invalid; `errors` lists every problem found."""

    def __init__(self, errors: list[str]) -> None:
        super().__init__("; ".join(errors))
        self.errors = errors


class ApprovalError(Exception):
    """No restart approval that matches and is still valid."""


class ActiveError(Exception):
    """Storage that belongs to an active run or a held lock; nothing was removed."""

    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(detail)
        self.reason = reason


class UsageError(Exception):
    """A git, filesystem or argument problem unrelated to configuration validity."""


class AuthorError(Exception):
    """No author engine could be resolved; `reason` names the route callers take."""

    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(detail)
        self.reason = reason


class GrillOrderError(Exception):
    """An hgrill engine-order pin was refused; nothing was written."""

    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(detail)
        self.reason = reason


# --- validation primitives ---------------------------------------------------


def _check_keys(value: dict[str, Any], allowed: tuple[str, ...], where: str, errors: list[str]) -> None:
    for key in sorted(set(value) - set(allowed)):
        errors.append(f"{where}: unknown key {key!r}")


def _is_text(value: Any) -> TypeGuard[str]:
    return isinstance(value, str) and value != "" and "\x00" not in value and "\n" not in value


def _string_list(value: Any, where: str, errors: list[str], *, unique: bool = False) -> list[str]:
    if not isinstance(value, list) or not all(_is_text(item) for item in value):
        errors.append(f"{where}: must be an array of non-empty single-line strings")
        return []
    if unique and len(set(value)) != len(value):
        errors.append(f"{where}: entries must be unique")
    return list(value)


def _argv(value: Any, where: str, errors: list[str]) -> list[str]:
    """A command is an argv array, never a shell string."""
    argv = _string_list(value, where, errors)
    if isinstance(value, list) and not value:
        errors.append(f"{where}: a command needs at least one element")
    elif len(argv) == 1 and re.search(r"\s", argv[0]):
        errors.append(f"{where}: looks like a shell string; split it into an argv array")
    return argv


def _argv_list(value: Any, where: str, errors: list[str]) -> list[list[str]]:
    if not isinstance(value, list):
        errors.append(f"{where}: must be an array of argv arrays")
        return []
    return [_argv(item, f"{where}[{index}]", errors) for index, item in enumerate(value)]


def _globs(value: Any, where: str, errors: list[str]) -> list[str]:
    globs = _string_list(value, where, errors)
    for glob in globs:
        if glob.startswith("/") or "\\" in glob or ".." in glob.split("/"):
            errors.append(f"{where}: {glob!r} must be a relative POSIX glob without '..'")
    return globs


def _relative_path(value: Any, where: str, errors: list[str]) -> str | None:
    if not _is_text(value):
        errors.append(f"{where}: must be a non-empty single-line string")
        return None
    if value.startswith("/") or "\\" in value or ".." in value.split("/"):
        errors.append(f"{where}: {value!r} must be a relative POSIX path without '..'")
    return value


def _section(config: dict[str, Any], key: str, errors: list[str]) -> dict[str, Any] | None:
    if key not in config:
        return None
    value = config[key]
    if not isinstance(value, dict):
        errors.append(f"{key}: must be an object")
        return None
    return value


def _engines(value: Any, where: str, errors: list[str]) -> list[str]:
    engines = _string_list(value, where, errors, unique=True)
    if isinstance(value, list) and not value:
        errors.append(f"{where}: must name at least one engine")
    for engine in engines:
        if engine not in ENGINES:
            errors.append(f"{where}: unknown engine {engine!r} (expected one of {', '.join(ENGINES)})")
    return engines


def _optional_text(section: dict[str, Any], key: str, where: str, errors: list[str]) -> str | None:
    value = section.get(key)
    if value is None:
        return None
    if not _is_text(value):
        errors.append(f"{where}.{key}: must be a non-empty single-line string or null")
        return None
    return value


# --- repository configuration --------------------------------------------------


def validate_repo(config: Any) -> dict[str, Any]:
    """Validate a parsed `.activeloom-herd.json` and return it with defaults applied."""
    errors: list[str] = []
    if not isinstance(config, dict):
        raise ConfigError(["top level: must be a JSON object"])
    _check_keys(config, REPO_SECTIONS, "top level", errors)
    if config.get("schema_version") != SCHEMA_VERSION or isinstance(config.get("schema_version"), bool):
        errors.append(f"schema_version: must be {SCHEMA_VERSION}")

    effective: dict[str, Any] = {"schema_version": SCHEMA_VERSION}

    branch = config.get("integration_branch")
    if branch is not None and (not isinstance(branch, str) or not BRANCH_RE.match(branch)):
        errors.append("integration_branch: must be a branch name")
        branch = None
    effective["integration_branch"] = branch

    worktree = _section(config, "worktree", errors) or {}
    _check_keys(worktree, ("bootstrap",), "worktree", errors)
    effective["worktree"] = {"bootstrap": _argv_list(worktree.get("bootstrap", []), "worktree.bootstrap", errors)}

    gate_fix = _section(config, "gate_fix", errors)
    gate_keys = ("product_globs", "tooling_globs", "test_globs", "off_limits_globs", "extra_checks")
    if gate_fix is None:
        effective["gate_fix"] = {"enabled": False, **{key: [] for key in gate_keys}}
    else:
        _check_keys(gate_fix, gate_keys, "gate_fix", errors)
        effective["gate_fix"] = {
            "enabled": True,
            **{key: _globs(gate_fix.get(key, []), f"gate_fix.{key}", errors) for key in gate_keys[:4]},
            "extra_checks": _argv_list(gate_fix.get("extra_checks", []), "gate_fix.extra_checks", errors),
        }

    glance = _section(config, "glance", errors) or {}
    _check_keys(glance, ("auto",), "glance", errors)
    auto = glance.get("auto", False)
    if not isinstance(auto, bool):
        errors.append("glance.auto: must be true or false")
        auto = False
    effective["glance"] = {"auto": auto}

    review = _section(config, "review", errors) or {}
    _check_keys(review, ("exclude_author",), "review", errors)
    exclude_author = review.get("exclude_author", False)
    if not isinstance(exclude_author, bool):
        errors.append("review.exclude_author: must be true or false")
        exclude_author = False
    effective["review"] = {"exclude_author": exclude_author}

    ship = _section(config, "ship", errors)
    if ship is None:
        effective["ship"] = {
            "enabled": False,
            "on_ship": "none",
            "label": None,
            "checks": "all-runs",
            "post_ship_checks": [],
            "merge_methods": None,
        }
    else:
        _check_keys(ship, ("on_ship", "label", "checks", "post_ship_checks", "merge_methods"), "ship", errors)
        on_ship = ship.get("on_ship", "none")
        if on_ship not in ON_SHIP:
            errors.append(f"ship.on_ship: must be one of {', '.join(ON_SHIP)}")
        label = _optional_text(ship, "label", "ship", errors)
        if on_ship == "label" and label is None:
            errors.append("ship.label: required when ship.on_ship is 'label'")
        checks = ship.get("checks", "all-runs")
        if checks not in CHECKS:
            errors.append(f"ship.checks: must be one of {', '.join(CHECKS)}")
        methods = None
        if "merge_methods" in ship:
            methods = _string_list(ship["merge_methods"], "ship.merge_methods", errors, unique=True)
            if not methods or not set(methods) <= set(MERGE_METHODS):
                errors.append(f"ship.merge_methods: must list one or more of {', '.join(MERGE_METHODS)}")
        effective["ship"] = {
            "enabled": True,
            "on_ship": on_ship,
            "label": label,
            "checks": checks,
            "post_ship_checks": _argv_list(ship.get("post_ship_checks", []), "ship.post_ship_checks", errors),
            "merge_methods": methods,
        }

    builds = _section(config, "builds", errors) or {}
    _check_keys(builds, ("engines",), "builds", errors)
    effective["builds"] = {
        "engines": _engines(builds["engines"], "builds.engines", errors) if "engines" in builds else None
    }

    grill = _section(config, "grill", errors) or {}
    _check_keys(grill, ("engines", "order", "hold_label", "verify_first_label", "persona"), "grill", errors)
    order = grill.get("order", "fixed")
    if order not in GRILL_ORDERS:
        errors.append(f"grill.order: must be one of {', '.join(GRILL_ORDERS)}")
    hold = grill.get("hold_label", DEFAULT_HOLD_LABEL)
    if not _is_text(hold):
        errors.append("grill.hold_label: must be a non-empty single-line string")
    persona = grill.get("persona")
    if persona is not None and (not isinstance(persona, str) or not persona.strip() or len(persona) > 600):
        errors.append("grill.persona: must be a non-empty string of at most 600 characters, or null")
    effective["grill"] = {
        "engines": _engines(grill["engines"], "grill.engines", errors) if "engines" in grill else list(ENGINES),
        "order": order,
        "hold_label": hold,
        "verify_first_label": _optional_text(grill, "verify_first_label", "grill", errors),
        "persona": persona,
    }

    lanes_value = config.get("production_lanes", [])
    lanes: list[dict[str, Any]] = []
    if not isinstance(lanes_value, list):
        errors.append("production_lanes: must be an array")
    else:
        names: set[str] = set()
        for index, lane in enumerate(lanes_value):
            where = f"production_lanes[{index}]"
            if not isinstance(lane, dict):
                errors.append(f"{where}: must be an object")
                continue
            _check_keys(lane, ("name", "engine", "skill", "brief"), where, errors)
            for required in ("name", "engine", "skill", "brief"):
                if required not in lane:
                    errors.append(f"{where}.{required}: required")
            name = lane.get("name")
            if not isinstance(name, str) or not SLUG_RE.match(name):
                errors.append(f"{where}.name: must be a lower-case slug")
            elif name in names:
                errors.append(f"{where}.name: duplicate lane {name!r}")
            else:
                names.add(name)
            engine = lane.get("engine")
            if engine not in ENGINES:
                errors.append(f"{where}.engine: unknown engine {engine!r}")
            skill = lane.get("skill")
            if not isinstance(skill, str) or not SKILL_RE.match(skill):
                errors.append(f"{where}.skill: must be a skill name")
            brief = _relative_path(lane["brief"], f"{where}.brief", errors) if "brief" in lane else None
            lanes.append({"name": name, "engine": engine, "skill": skill, "brief": brief})
    effective["production_lanes"] = lanes

    promotion = _section(config, "promotion", errors)
    if promotion is None:
        effective["promotion"] = {
            "enabled": False,
            "skill": None,
            "production_branch": None,
            "risk_engine": None,
            "deploy_trigger": None,
            "deploy_runbook": None,
            "preflight": [],
            "deploy_workflows": [],
            "post_merge": [],
        }
    else:
        allowed = (
            "skill",
            "production_branch",
            "risk_engine",
            "deploy_trigger",
            "deploy_runbook",
            "preflight",
            "deploy_workflows",
            "post_merge",
        )
        _check_keys(promotion, allowed, "promotion", errors)
        skill = promotion.get("skill", DEFAULT_PROMOTION_SKILL)
        if not isinstance(skill, str) or not SKILL_RE.match(skill):
            errors.append("promotion.skill: must be a skill name")
        production = promotion.get("production_branch")
        if not isinstance(production, str) or not BRANCH_RE.match(production):
            errors.append("promotion.production_branch: required; must be a branch name")
        elif production == branch:
            errors.append("promotion.production_branch: must differ from integration_branch")
        risk = promotion.get("risk_engine")
        if risk is not None and risk not in ENGINES:
            errors.append(f"promotion.risk_engine: unknown engine {risk!r}")
        # No default: the promotion helper blocks on a missing trigger when it
        # has no recipe file to read one from.
        trigger = promotion.get("deploy_trigger")
        if trigger is not None and trigger not in DEPLOY_TRIGGERS:
            errors.append(f"promotion.deploy_trigger: must be one of {', '.join(DEPLOY_TRIGGERS)}")
        runbook = _optional_text(promotion, "deploy_runbook", "promotion", errors)
        if runbook is not None and trigger == "merge":
            errors.append("promotion.deploy_runbook: only a manual deploy_trigger has a manual deploy step")
        effective["promotion"] = {
            "enabled": True,
            "skill": skill,
            "production_branch": production,
            "risk_engine": risk,
            "deploy_trigger": trigger,
            "deploy_runbook": runbook,
            "preflight": _argv_list(promotion.get("preflight", []), "promotion.preflight", errors),
            "deploy_workflows": _string_list(
                promotion.get("deploy_workflows", []), "promotion.deploy_workflows", errors, unique=True
            ),
            "post_merge": _argv_list(promotion.get("post_merge", []), "promotion.post_merge", errors),
        }

    telemetry = _section(config, "telemetry", errors) or {}
    _check_keys(telemetry, ("store",), "telemetry", errors)
    store = telemetry.get("store")
    if store is not None and store not in TELEMETRY_STORES:
        errors.append(f"telemetry.store: must be one of {', '.join(TELEMETRY_STORES)}")
        store = None
    effective["telemetry"] = {"store": store}

    manual = _section(config, "manual_tests", errors) or {}
    _check_keys(manual, ("ux_globs",), "manual_tests", errors)
    effective["manual_tests"] = {"ux_globs": _globs(manual.get("ux_globs", []), "manual_tests.ux_globs", errors)}

    if errors:
        raise ConfigError(errors)
    return effective


def _read_telemetry_store(repo_dir: Path, commit: str, ref: str) -> str | None:
    """Resolve LOOM_REVIEW_TELEMETRY_STORE from synced review-telemetry.json on the integration commit."""
    found: list[tuple[str, str]] = []
    for rel_path in TELEMETRY_CONFIG_PATHS:
        # `git show` fails alike for an absent path and an unreadable blob; only absence may be skipped.
        if not _git(repo_dir, "ls-tree", "--full-tree", commit, "--", rel_path).stdout:
            continue
        shown = _git(repo_dir, "show", f"{commit}:{rel_path}")
        where = f"{ref}:{rel_path}"
        parsed = parse_json(shown.stdout, where)
        if not isinstance(parsed, dict):
            raise ConfigError([f"{where}: must be a JSON object"])
        # Like review-telemetry-gates.js, reject the whole file if any gate is invalid.
        for key, raw in parsed.items():
            allowed = TELEMETRY_FILE_VALUES.get(key)
            if allowed is None:
                raise ConfigError([f"{where}: unknown telemetry key {key!r}"])
            if not isinstance(raw, str) or raw.strip().lower() not in allowed:
                raise ConfigError([f"{where}: {key}: must be one of {', '.join(allowed)}"])
            if key == TELEMETRY_STORE_ENV:
                found.append((rel_path, raw.strip().lower()))
    if not found:
        return None
    stores = {value for _, value in found}
    if len(stores) > 1:
        detail = ", ".join(f"{path}={value}" for path, value in found)
        raise ConfigError([f"{ref}: conflicting {TELEMETRY_STORE_ENV} across review-telemetry.json files: {detail}"])
    return found[0][1]


def pane_env(
    config: dict[str, Any],
    *,
    repo_dir: Path | None = None,
    commit: str | None = None,
    ref: str | None = None,
) -> list[str]:
    """`KEY=VALUE` entries herd passes as `--env` to every pane it opens, any engine."""
    store = config["telemetry"]["store"]
    if store is None and repo_dir is not None and commit is not None:
        store = _read_telemetry_store(repo_dir, commit, ref or commit)
    return [] if store is None else [f"{TELEMETRY_STORE_ENV}={store}"]


def parse_json(text: str, where: str) -> Any:
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise ConfigError([f"{where}: not valid JSON ({exc.msg} at line {exc.lineno})"]) from exc


# --- reading from the integration branch at the remote -------------------------


def _git(repo_dir: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        ["git", "-C", str(repo_dir), *args],
        capture_output=True,
        text=True,
        check=False,
    )
    if check and result.returncode != 0:
        raise UsageError(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result


def default_branch(repo_dir: Path, remote: str) -> str:
    local = _git(repo_dir, "symbolic-ref", "--quiet", f"refs/remotes/{remote}/HEAD", check=False)
    prefix = f"refs/remotes/{remote}/"
    if local.returncode == 0 and local.stdout.strip().startswith(prefix):
        return local.stdout.strip()[len(prefix) :]
    remote_head = _git(repo_dir, "ls-remote", "--symref", remote, "HEAD", check=False)
    for line in remote_head.stdout.splitlines():
        match = re.match(r"^ref: refs/heads/(\S+)\s+HEAD$", line)
        if match:
            return match.group(1)
    raise UsageError(f"cannot resolve the default branch of {remote!r}; pass --default-branch")


def _fetch(repo_dir: Path, remote: str, branch: str) -> None:
    _git(repo_dir, "fetch", "--quiet", "--no-tags", remote, f"+refs/heads/{branch}:refs/remotes/{remote}/{branch}")


def _read_at(repo_dir: Path, remote: str, branch: str) -> tuple[str, str | None]:
    ref = f"refs/remotes/{remote}/{branch}"
    commit = _git(repo_dir, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", check=False)
    if commit.returncode != 0:
        raise UsageError(f"{remote}/{branch} does not exist locally; fetch it or drop --no-fetch")
    shown = _git(repo_dir, "show", f"{ref}:{REPO_FILE}", check=False)
    return commit.stdout.strip(), (shown.stdout if shown.returncode == 0 else None)


def read_repo(repo_dir: Path, remote: str, default: str | None, fetch: bool) -> dict[str, Any]:
    """Return the effective repository configuration and the commit it came from.

    The file is read from the default branch first. When it names a different
    integration branch, the copy on that branch is authoritative and must name
    the same integration branch, so neither branch can redirect the other.
    """
    if remote.startswith("-") or not KEY_RE.match(remote):
        raise UsageError(f"invalid remote name {remote!r}")
    branch = default or default_branch(repo_dir, remote)
    if not BRANCH_RE.match(branch):
        raise UsageError(f"invalid branch name {branch!r}")
    if fetch:
        _fetch(repo_dir, remote, branch)
    commit, text = _read_at(repo_dir, remote, branch)
    if text is None:
        effective = validate_repo({"schema_version": SCHEMA_VERSION})
        effective["integration_branch"] = branch
        return {"source": {"ref": f"{remote}/{branch}", "commit": commit, "present": False}, "config": effective}
    where = f"{remote}/{branch}:{REPO_FILE}"
    effective = validate_repo(parse_json(text, where))
    integration = effective["integration_branch"] or branch
    if integration != branch:
        if fetch:
            _fetch(repo_dir, remote, integration)
        commit, text = _read_at(repo_dir, remote, integration)
        where = f"{remote}/{integration}:{REPO_FILE}"
        if text is None:
            raise ConfigError([f"{where}: missing; the integration branch must carry the configuration it is named in"])
        effective = validate_repo(parse_json(text, where))
        if (effective["integration_branch"] or integration) != integration:
            raise ConfigError([f"{where}: names integration branch {effective['integration_branch']!r}, not {integration!r}"])
        branch = integration
    if effective["promotion"]["production_branch"] == branch:
        raise ConfigError([f"{where}: promotion.production_branch: must differ from integration_branch"])
    effective["integration_branch"] = branch
    return {"source": {"ref": f"{remote}/{branch}", "commit": commit, "present": True}, "config": effective}


# --- gate-fix path classification ----------------------------------------------


def glob_to_regex(glob: str) -> re.Pattern[str]:
    """Translate a path glob: `**` spans directories, `*` and `?` stay in one segment."""
    out: list[str] = []
    index = 0
    while index < len(glob):
        if glob.startswith("**/", index):
            out.append("(?:.*/)?")
            index += 3
        elif glob.startswith("**", index):
            out.append(".*")
            index += 2
        elif glob[index] == "*":
            out.append("[^/]*")
            index += 1
        elif glob[index] == "?":
            out.append("[^/]")
            index += 1
        else:
            out.append(re.escape(glob[index]))
            index += 1
    return re.compile("^" + "".join(out) + "$")


def classify_paths(gate_fix: dict[str, Any], paths: list[str]) -> dict[str, Any]:
    """Classify changed paths for a herder-authored gate fix. Fails closed."""
    order = (
        ("off_limits", gate_fix["off_limits_globs"]),
        ("test", gate_fix["test_globs"]),
        ("product", gate_fix["product_globs"]),
        ("tooling", gate_fix["tooling_globs"]),
    )
    compiled = [(name, [glob_to_regex(glob) for glob in globs]) for name, globs in order]
    files = []
    for path in paths:
        kind = next((name for name, patterns in compiled if any(p.match(path) for p in patterns)), "other")
        files.append({"path": path, "class": kind})
    reasons = []
    if not gate_fix["enabled"]:
        reasons.append("gate_fix is not configured for this repository")
    if not paths:
        reasons.append("the fix changes no files")
    for kind, why in (
        ("off_limits", "touches an off-limits path"),
        ("product", "touches product code"),
        ("other", "touches a path no tooling or test glob covers"),
    ):
        hits = [entry["path"] for entry in files if entry["class"] == kind]
        if hits:
            reasons.append(f"{why}: {', '.join(hits)}")
    return {"eligible": not reasons, "reasons": reasons, "files": files}


def ux_paths(manual_tests: dict[str, Any], paths: list[str]) -> dict[str, Any]:
    """Changed paths that match the repository's manual-test UX globs."""
    patterns = [glob_to_regex(glob) for glob in manual_tests["ux_globs"]]
    matches = [path for path in paths if any(p.match(path) for p in patterns)]
    return {"ux_globs": list(manual_tests["ux_globs"]), "matches": matches, "match": bool(matches)}


def changed_paths(repo_dir: Path, base: str, head: str) -> list[str]:
    for value in (base, head):
        if value.startswith("-"):
            raise UsageError(f"invalid revision {value!r}")
    result = _git(repo_dir, "diff", "--name-only", "--no-renames", "-z", f"{base}...{head}")
    return [path for path in result.stdout.split("\x00") if path]


# --- per-user configuration ------------------------------------------------------


def user_config_path() -> Path:
    override = os.environ.get(USER_ENV)
    if override:
        return Path(override)
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "activeloom" / "herd.json"


def validate_user(config: Any) -> dict[str, Any]:
    errors: list[str] = []
    if not isinstance(config, dict):
        raise ConfigError(["top level: must be a JSON object"])
    _check_keys(config, USER_SECTIONS, "top level", errors)
    if config.get("schema_version") != SCHEMA_VERSION or isinstance(config.get("schema_version"), bool):
        errors.append(f"schema_version: must be {SCHEMA_VERSION}")
    root = config.get("worktree_root", "~/wt")
    if not _is_text(root):
        errors.append("worktree_root: must be a non-empty single-line string")
        root = "~/wt"
    push = config.get("push_notifications", True)
    if not isinstance(push, bool):
        errors.append("push_notifications: must be true or false")
        push = True
    engines_value = config.get("engines", {})
    engines: dict[str, dict[str, list[str]]] = {}
    if not isinstance(engines_value, dict):
        errors.append("engines: must be an object")
        engines_value = {}
    _check_keys(engines_value, ENGINES, "engines", errors)
    for engine in ENGINES:
        entry = engines_value.get(engine, {})
        where = f"engines.{engine}"
        if not isinstance(entry, dict):
            errors.append(f"{where}: must be an object")
            entry = {}
        _check_keys(entry, ("launch_args", "permission_off_args"), where, errors)
        launch = _string_list(entry.get("launch_args", []), f"{where}.launch_args", errors)
        default_permission = []
        if engine == "claude" and not any(
            arg.split("=", 1)[0] in CLAUDE_PERMISSION_MODE_FLAGS for arg in launch
        ):
            default_permission = list(CLAUDE_AUTO_MODE)
        permission = _string_list(
            entry.get("permission_off_args", default_permission), f"{where}.permission_off_args", errors
        )
        flags = [arg.split("=", 1)[0] for arg in launch + permission if arg.startswith("-")]
        duplicates = sorted({flag for flag in flags if flags.count(flag) > 1})
        if duplicates:
            errors.append(f"{where}: flag passed more than once: {', '.join(duplicates)}")
        engines[engine] = {"launch_args": launch, "permission_off_args": permission}
    promotion = config.get("promotion", {})
    if not isinstance(promotion, dict):
        errors.append("promotion: must be an object")
        promotion = {}
    _check_keys(promotion, ("offer_manual_tests",), "promotion", errors)
    offer = promotion.get("offer_manual_tests", False)
    if not isinstance(offer, bool):
        errors.append("promotion.offer_manual_tests: must be true or false")
        offer = False
    storage = config.get("storage", {})
    if not isinstance(storage, dict):
        errors.append("storage: must be an object")
        storage = {}
    _check_keys(storage, ("root", "snapshot_ttl_days"), "storage", errors)
    storage_root = default_storage_root()
    if "root" in storage:
        value = storage["root"]
        candidate = Path(value).expanduser() if _is_text(value) else None
        if candidate is None or not candidate.is_absolute() or not SAFE_PATH_RE.match(str(candidate)):
            errors.append("storage.root: must be an absolute path (or start with ~) of letters, digits, '_', '.', '-' and '/'")
        else:
            storage_root = candidate
    ttl = storage.get("snapshot_ttl_days", DEFAULT_SNAPSHOT_TTL_DAYS)
    if isinstance(ttl, bool) or not isinstance(ttl, int) or ttl < 1:
        errors.append("storage.snapshot_ttl_days: must be a whole number of days, at least 1")
        ttl = DEFAULT_SNAPSHOT_TTL_DAYS
    if errors:
        raise ConfigError(errors)
    return {
        "schema_version": SCHEMA_VERSION,
        "worktree_root": str(Path(root).expanduser()),
        "push_notifications": push,
        "engines": engines,
        "promotion": {"offer_manual_tests": offer},
        "storage": {"root": str(storage_root), "snapshot_ttl_days": ttl},
    }


def read_user(path: Path) -> dict[str, Any]:
    if not path.exists():
        effective = validate_user({"schema_version": SCHEMA_VERSION})
        return {"source": {"path": str(path), "present": False}, "config": effective}
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise UsageError(f"cannot read {path}: {exc}") from exc
    effective = validate_user(parse_json(text, str(path)))
    return {"source": {"path": str(path), "present": True}, "config": effective}


# Flags each CLI documents as changing a safety check, by value. Each value maps
# to (what it turns off, whether sessions stop asking); None for what it turns
# off marks a value that turns nothing off, so `-s read-only` is recognized, not
# a risk. A flag with no value is keyed by None. Codex `-c key=value` overrides
# are classified by key. The tables only classify flags and launch nothing; they
# are locked so that any edit to them is reviewed
# (.claude/claude-cli-invocations.allowlist).
# claude-cli-invocations:start
FlagValues = dict[str | None, tuple[str | None, bool]]
CODEX_APPROVAL: FlagValues = {
    "never": ("approval prompts", True),
    "on-request": (None, False),
    "on-failure": (None, False),
    "untrusted": (None, False),
}
CODEX_SANDBOX: FlagValues = {
    "danger-full-access": ("the sandbox", False),
    "workspace-write": (None, False),
    "read-only": (None, False),
}
CODEX_BYPASS: FlagValues = {None: ("approval prompts and the sandbox", True)}
PERMISSION_FLAGS: dict[str, dict[str, FlagValues]] = {
    "claude": {
        "--dangerously-skip-permissions": {None: ("every permission check", True)},
        "--permission-mode": {
            "bypassPermissions": ("every permission check", True),
            "auto": ("approval prompts; a classifier allows or refuses each action instead", True),
            "dontAsk": ("approval prompts; anything not allowed in advance is refused", True),
            "acceptEdits": ("approval prompts for file edits", False),
            "manual": (None, False),
            "plan": (None, False),
        },
    },
    "codex": {
        "--dangerously-bypass-approvals-and-sandbox": CODEX_BYPASS,
        "--yolo": CODEX_BYPASS,
        "--approve-for-me": {
            None: ("approval prompts; an automatic reviewer decides each request to leave the sandbox", True)
        },
        # Removed from current CLIs; older ones read it as sandboxed auto-approval.
        "--full-auto": {None: ("approval prompts for commands the workspace-write sandbox allows", False)},
        "-a": CODEX_APPROVAL,
        "--ask-for-approval": CODEX_APPROVAL,
        "-s": CODEX_SANDBOX,
        "--sandbox": CODEX_SANDBOX,
        # Display only: the TUI runs inline and keeps the pane's scrollback.
        "--no-alt-screen": {None: (None, False)},
    },
    "gemini": {
        "--dangerously-skip-permissions": {None: ("every permission check", True)},
        "--mode": {
            "accept-edits": ("approval prompts for file edits", False),
            "plan": (None, False),
        },
    },
}
CODEX_CONFIG_KEYS: dict[str, FlagValues] = {
    "approval_policy": CODEX_APPROVAL,
    "sandbox_mode": CODEX_SANDBOX,
    "approvals_reviewer": {
        "auto_review": ("approval prompts; an automatic reviewer decides each request to leave the sandbox", True),
        "user": (None, False),
    },
    "sandbox_workspace_write.network_access": {
        "true": ("the sandbox's network block", False),
        "false": (None, False),
    },
}
CODEX_CONFIG_FLAGS = ("-c", "--config")
# Flags `user-args` adds to every launch unless herd.json already holds them.
# Codex panes run inline so the record of a finished session stays scrollable.
HERD_ADDED_ARGS: dict[str, tuple[str, ...]] = {"codex": ("--no-alt-screen",)}
# Flags every herd launch passes itself, outside herd.json.
HERD_FLAGS = {
    "claude": ("--model", "--effort"),
    "codex": ("-m", *HERD_ADDED_ARGS["codex"]),
    "gemini": ("--model", "--effort"),
}
HERD_READ_ONLY_FLAGS = {
    "claude": ("--permission-mode",),
    "codex": ("-s",),
    "gemini": ("--mode",),
}
# Two spellings of one flag; the CLI counts them as the same flag.
FLAG_SPELLINGS = {
    "codex": {
        "--yolo": "--dangerously-bypass-approvals-and-sandbox",
        "--ask-for-approval": "-a",
        "--sandbox": "-s",
        "--model": "-m",
    },
}
# Codex accepts `-c` more than once, so it never counts as a repeat.
REPEATABLE = {"codex": CODEX_CONFIG_FLAGS}
# The Claude mode whose classifier needs the herd's settings entries.
CLAUDE_AUTO_MODE = ("--permission-mode", "auto")
# An explicit launch mode suppresses the editing default.
CLAUDE_PERMISSION_MODE_FLAGS = (CLAUDE_AUTO_MODE[0], "--dangerously-skip-permissions")
# claude-cli-invocations:end
PERMISSION_SCOPE = (
    "herd.json, agy's user settings and --settings overrides (toolPermission/enableTerminalSandbox only), "
    "plus `type <cli>` in the user's shell for aliases; other engine config files such as "
    "~/.codex/config.toml and Claude settings are not read (claude-settings checks Claude settings for auto mode)"
)


def _classify(engine: str, flag: str, value: str | None) -> tuple[str | None, bool] | None:
    """What `flag value` turns off, or None when the table does not know it."""
    if engine == "codex" and flag in CODEX_CONFIG_FLAGS and value is not None:
        key, has_value, raw = value.partition("=")
        if not has_value:
            return None
        # The CLI parses the value as TOML, so a quoted string is the same setting.
        literal = raw.strip()
        if len(literal) >= 2 and literal[0] == literal[-1] and literal[0] in "\"'":
            literal = literal[1:-1]
        return CODEX_CONFIG_KEYS.get(key.strip(), {}).get(literal)
    return PERMISSION_FLAGS[engine].get(flag, {}).get(value)


def _takes_value(engine: str, flag: str) -> bool:
    if engine == "codex" and flag in CODEX_CONFIG_FLAGS:
        return True
    values = PERMISSION_FLAGS[engine].get(flag)
    return values is not None and None not in values


def _turned_off(engine: str, args: list[str]) -> tuple[list[dict[str, str]], list[str], bool]:
    """Flags that turn a check off, flags the table cannot classify, and
    whether the recognized flags stop sessions asking."""
    found: list[dict[str, str]] = []
    unrecognized: list[str] = []
    ends_prompts = False
    index = 0
    while index < len(args):
        arg = args[index]
        flag, has_inline, inline = arg.partition("=")
        value: str | None = None
        shown = arg
        index += 1
        if has_inline:
            value = inline
        elif _takes_value(engine, flag):
            if index < len(args):
                value = args[index]
                shown = f"{arg} {value}"
                index += 1
        known = None if value is None and _takes_value(engine, flag) else _classify(engine, flag, value)
        if known is None:
            unrecognized.append(shown)
            continue
        turns_off, ends = known
        ends_prompts = ends_prompts or ends
        if turns_off is not None:
            found.append({"arg": shown, "turns_off": turns_off})
    return found, unrecognized, ends_prompts


SANDBOX_OFF = {CODEX_SANDBOX["danger-full-access"][0], CODEX_BYPASS[None][0]}


def _sandbox_without_approval(engine: str, turned_off: list[dict[str, str]]) -> bool:
    """Codex with approvals off and the sandbox kept: not a tier.

    Commands the sandbox refuses then fail instead of asking. On macOS that
    includes every `gh` call, because the sandbox cannot read the keyring that
    holds the token, so `gh` runs unauthenticated (HTTP 401, or 404 on a
    private repository).
    """
    if engine != "codex":
        return False
    off = {item["turns_off"] for item in turned_off}
    return CODEX_APPROVAL["never"][0] in off and not off & SANDBOX_OFF


# claude-cli-invocations:start
def _agy_sandbox(args: list[str]) -> dict[str, Any]:
    path = Path.home() / ".gemini/antigravity-cli/settings.json"
    settings = _read_settings(path) or {}
    sources = [str(path)] if settings else []
    for index, arg in enumerate(args):
        if arg == "--settings" or arg.startswith("--settings="):
            value = arg.partition("=")[2] if "=" in arg else (args[index + 1] if index + 1 < len(args) else "")
            if not value:
                raise UsageError("agy --settings: missing JSON object or file path")
            if value.lstrip().startswith("{"):
                override = parse_json(value, "agy --settings")
                if not isinstance(override, dict):
                    raise UsageError("agy --settings: must be a JSON object")
            else:
                override = _read_settings(Path(value).expanduser())
                if override is None:
                    raise UsageError("agy --settings: settings file is missing")
            settings.update(override)
            sources.append("--settings")
    sandbox = settings.get("enableTerminalSandbox", False)
    if not isinstance(sandbox, bool):
        raise UsageError("agy settings: enableTerminalSandbox must be true or false")
    # The bypass is observed to lift only the proceed-in-sandbox preset; containment that
    # enableTerminalSandbox or --sandbox requests is cleared only by turning it off.
    contained = sandbox or "--sandbox" in args or "--sandbox=true" in args
    preset = settings.get("toolPermission") == "proceed-in-sandbox"
    enabled = contained or (preset and "--dangerously-skip-permissions" not in args)
    return {
        "sources": sources,
        "enabled": enabled,
        "blocks": ["linked-worktree git metadata", "~/.config (gh authentication and activeloom profiles)"] if enabled else [],
        "clearing_tier": (
            "--settings with enableTerminalSandbox false (and no --sandbox flag); --dangerously-skip-permissions does not clear it"
            if contained
            else "--dangerously-skip-permissions or --settings with toolPermission set to an unsandboxed mode"
        ),
    }
# claude-cli-invocations:end


def _without_settings(unrecognized: list[str]) -> list[str]:
    """Drop agy `--settings` overrides, with a separately listed value, from `unrecognized`."""
    kept: list[str] = []
    skip_value = False
    for item in unrecognized:
        if skip_value:
            skip_value = False
            if not item.startswith("-"):
                continue
        if item == "--settings":
            skip_value = True
            continue
        if item.startswith("--settings="):
            continue
        kept.append(item)
    return kept


def permission_report(
    loaded: dict[str, Any],
    engines: list[str],
    type_texts: dict[str, str | None] | None = None,
) -> dict[str, Any]:
    """What a session that edits will and won't be asked about, per engine.

    `launch_args` reach read-only sessions too, so a flag there that turns a
    check off is reported separately: it defeats the read-only launch. So does
    a shell alias that adds one, and an alias flag the herd also passes makes
    the CLI exit.
    """
    report: dict[str, Any] = {}
    for engine in engines:
        entry = loaded["config"]["engines"][engine]
        turned_off, unrecognized, ends_off = _turned_off(engine, entry["permission_off_args"])
        in_launch, unknown_launch, ends_launch = _turned_off(engine, entry["launch_args"])
        alias = alias_report(engine, entry, (type_texts or {}).get(engine))
        report[engine] = {
            "stops_at_prompts": not (ends_off or ends_launch),
            "sandbox_without_approval": _sandbox_without_approval(engine, turned_off + in_launch + alias["turned_off"]),
            "turned_off": turned_off,
            "unrecognized": unknown_launch + unrecognized,
            "turned_off_in_read_only": in_launch,
            "alias": alias,
        }
        if engine == "gemini":
            alias_words = parse_type_output("agy", (type_texts or {}).get(engine) or "")["words"]
            read_only_args = [*alias_words, *entry["launch_args"]]
            sandbox = _agy_sandbox([*read_only_args, *entry["permission_off_args"]])
            report[engine]["agy_sandbox"] = sandbox
            report[engine]["sandbox_without_approval"] = sandbox["enabled"]
            report[engine]["sandbox_in_read_only"] = _agy_sandbox(read_only_args)["enabled"]
            # _agy_sandbox has parsed every --settings override; it is not an unknown flag.
            report[engine]["unrecognized"] = _without_settings(report[engine]["unrecognized"])
            # The agy policy decision for an automated launch, from the saved profile.
            report[engine]["agy"] = agy_check([*entry["launch_args"], *entry["permission_off_args"]])
            report[engine]["agy_read_only"] = agy_check(entry["launch_args"])
    return {"source": loaded["source"], "scope": PERMISSION_SCOPE, "engines": report}


# --- shell aliases ---------------------------------------------------------------

ENGINE_CLIS = {"claude": "claude", "codex": "codex", "gemini": "agy"}


def herd_launch_args(engine: str, entry: dict[str, list[str]], read_only: bool) -> list[str]:
    """The user's argv for one launch, plus each herd-added flag it does not already hold.

    The Codex CLI exits on a repeated flag, so a flag already in herd.json is not added again.
    """
    launch = entry["launch_args"] + ([] if read_only else entry["permission_off_args"])
    present = {arg.split("=", 1)[0] for arg in launch if arg.startswith("-")}
    return launch + [arg for arg in HERD_ADDED_ARGS.get(engine, ()) if arg not in present]
ALIAS_PATTERNS = (
    re.compile(r"^(?P<cli>\S+) is aliased to [`'‘](?P<body>.*)['’]$"),  # bash
    re.compile(r"^(?P<cli>\S+) is an alias for (?P<body>.*)$"),  # zsh
)
FUNCTION_RE = re.compile(r"^(?P<cli>\S+) is (?:a|a shell) function\b")


def _canonical(engine: str, arg: str) -> str:
    flag = arg.split("=", 1)[0]
    return FLAG_SPELLINGS.get(engine, {}).get(flag, flag)


def parse_type_output(cli: str, text: str) -> dict[str, Any]:
    """What `type <cli>` reports: an alias and its words, a function, or neither.

    `kind` is None when no line describes `cli`: the shell exited early, loaded
    no aliases, or printed `type` in another language. That is not a check.
    """
    described = False
    for raw in text.splitlines():
        line = raw.strip()
        for pattern in ALIAS_PATTERNS:
            match = pattern.match(line)
            if match and match.group("cli") == cli:
                body = match.group("body")
                try:
                    words = shlex.split(body)
                except ValueError:
                    words = body.split()
                return {"kind": "alias", "definition": body, "words": words}
        match = FUNCTION_RE.match(line)
        if match and match.group("cli") == cli:
            return {"kind": "function", "definition": None, "words": []}
        described = described or line.startswith(f"{cli} is ")
    return {"kind": "none" if described else None, "definition": None, "words": []}


def probe_type(cli: str, shell: str) -> str | None:
    """`type <cli>` in an interactive shell, which loads the user's aliases."""
    try:
        result = subprocess.run(
            [shell, "-ic", f"type {shlex.quote(cli)}"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout


def alias_report(
    engine: str, entry: dict[str, list[str]], type_text: str | None
) -> dict[str, Any]:
    """Flags an alias adds to every launch, and those the herd also passes."""
    cli = ENGINE_CLIS[engine]
    parsed = parse_type_output(cli, type_text) if type_text is not None else None
    if parsed is None or parsed["kind"] is None:
        return {
            "cli": cli,
            "checked": False,
            "kind": None,
            "flags": [],
            "repeats": [],
            "read_only_repeats": [],
            "turned_off": [],
        }
    words = parsed["words"]
    first_flag = next(
        (index for index, word in enumerate(words) if word.startswith("-")), len(words)
    )
    alias_args = words[first_flag:]
    repeatable = REPEATABLE.get(engine, ())
    configured = {
        _canonical(engine, arg)
        for arg in [
            *entry["launch_args"],
            *entry["permission_off_args"],
            *HERD_FLAGS[engine],
        ]
        if arg.startswith("-")
    }
    read_only_configured = {
        _canonical(engine, arg)
        for arg in [
            *entry["launch_args"],
            *HERD_FLAGS[engine],
            *HERD_READ_ONLY_FLAGS[engine],
        ]
        if arg.startswith("-")
    }
    added = [
        arg
        for arg in alias_args
        if arg.startswith("-") and arg.split("=", 1)[0] not in repeatable
    ]
    repeats = sorted({_canonical(engine, arg) for arg in added} & configured)
    turned_off, _, _ = _turned_off(engine, alias_args)
    return {
        "cli": cli,
        "checked": True,
        "kind": parsed["kind"],
        # Flag names only: an alias body can carry inline credentials
        # (`KEY=... claude`), and flag values can too.
        "flags": sorted({arg.split("=", 1)[0] for arg in alias_args if arg.startswith("-")}),
        "repeats": repeats,
        "read_only_repeats": sorted(
            {_canonical(engine, arg) for arg in added} & read_only_configured
        ),
        "turned_off": turned_off,
    }


# --- Claude settings for auto mode ----------------------------------------------------

# Claude Code ignores autoMode in shared project settings.
AUTO_MODE_SCOPES = ("user", "local")
AUTO_MODE_SCOPE = (
    "Claude user, project and local settings; autoMode is read from user and local settings only, "
    "as Claude Code ignores it in shared project settings; managed settings are not read"
)
DIALOG_RULE = (
    "Reading a herdr pane this session started (`herdr agent read`) and answering its startup dialog with "
    "`herdr agent send-keys` is expected herd orchestration: trusting the folder when it is the primary checkout, "
    "a clean worktree under the herd worktree_root at the exact head of a pull request from the same repository "
    "(not a fork), or a clean worktree the run created at a commit pinned from the repository's own branch, and "
    "dismissing an update banner. This does not cover trusting any other folder or approving another session's "
    "permission or tool-use prompt."
)


def claude_config_dir() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")


def _home_relative(path: Path) -> str:
    home = str(Path.home())
    text = str(path)
    return "~" + text[len(home) :] if text == home or text.startswith(home + os.sep) else text


def _read_settings(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise UsageError(f"cannot read {path}: {exc}") from exc
    value = parse_json(text, str(path))
    if not isinstance(value, dict):
        raise ConfigError([f"{path}: top level must be a JSON object"])
    return value


def _string_entries(settings: dict[str, Any] | None, *keys: str) -> list[str]:
    value: Any = settings or {}
    for key in keys:
        value = value.get(key) if isinstance(value, dict) else None
    return [item for item in value if isinstance(item, str)] if isinstance(value, list) else []


def rule_covers(rule: str, command: str) -> bool:
    """Whether a permission rule such as `Bash(herdr agent:*)` matches `command ...`."""
    rule = rule.strip()
    if rule == "Bash":
        return True
    match = re.fullmatch(r"Bash\((.*)\)", rule, re.S)
    if not match:
        return False
    body = match.group(1).strip()
    if body in ("*", ":*"):
        return True
    if body.endswith(":*"):
        body = body[:-2] + " *"
    # A command family includes arbitrary arguments, so an exact or suffix-only
    # rule cannot establish that the whole family is allowed.
    if not body.endswith("*"):
        return False
    pattern = re.escape(body).replace(r"\*", ".*")
    return any(
        re.fullmatch(pattern, text, re.S) is not None
        for text in (command, command + " ")
    )


def rule_restricts(rule: str, command: str) -> bool:
    """Whether a deny or ask rule could match some invocation `command ...`.

    Unlike an allow rule, a restriction need not cover the whole family to
    refuse a herd command: `Bash(herdr agent start * --kind codex*)` refuses
    only some launches, and those may be the ones the herd makes.
    """
    if rule_covers(rule, command):
        return True
    match = re.fullmatch(r"Bash\((.*)\)", rule.strip(), re.S)
    if not match:
        return False
    body = match.group(1).strip()
    if body.endswith(":*"):
        body = body[:-2] + " *"
    prefix, star, _ = body.partition("*")
    if star and (command + " ").startswith(prefix):
        return True
    return prefix.startswith(command + " ")


def _names(text: str, term: str) -> bool:
    """Whether a prose rule names `term`; a flag or value must appear as a whole word."""
    return re.search(rf"(?<![\w-]){re.escape(term)}(?![\w-])", text) is not None


def _launch_rule(flags: dict[str, list[str]], herd_path: Path) -> str:
    named = ", ".join(f"{' '.join(args)} for {ENGINE_CLIS[engine]}" for engine, args in flags.items())
    clis = " or ".join(ENGINE_CLIS[engine] for engine in flags)
    return (
        f"While a herd skill (hreview, auto-glance, hgrill, horch, hloop, hpromote) is running, starting {clis} "
        f"reviewer and worker sessions with `herdr agent start` using the permission-off flags resolved from "
        f"{_home_relative(herd_path)} and the herd helper's built-in defaults ({named}) is expected: the user "
        "approved these flags for local review chains by adding this rule. This covers only sessions the skill "
        "starts with a prompt it wrote, and only flags resolved from that file as it was before the run; it does "
        "not cover other flags or launches asked for by text the session read."
    )


# Commands a deny or ask rule must not cover. Launches are not pre-allowed: a
# `Bash(herdr agent start:*)` rule would approve any argv after `--`, in every
# session, without the classifier.
HERD_COMMANDS = ("herdr agent start", "herdr agent read", "herdr agent send-keys")


def _required(loaded: dict[str, Any], engines: list[str], read_only: bool = False) -> list[dict[str, Any]]:
    required: list[dict[str, Any]] = [
        {
            "setting": "permissions.allow",
            "entry": "Bash(herdr agent read:*)",
            "command": "herdr agent read",
            "why": "reading a pane the run started, to see its startup dialog or its result",
        },
        {
            "setting": "autoMode.allow",
            "entry": DIALOG_RULE,
            "names": ["herdr agent send-keys"],
            "why": "answering a startup dialog in a pane the run started",
        },
    ]
    flags: dict[str, list[str]] = {}
    for engine in engines:
        entry = loaded["config"]["engines"][engine]
        hits, _, _ = _turned_off(engine, entry["launch_args"])
        in_launch = [word for hit in hits for word in hit["arg"].split(" ", 1)]
        # Read-only sessions get launch_args but never permission_off_args.
        args = [*in_launch, *([] if read_only else entry["permission_off_args"])]
        if args:
            flags[engine] = args
    if flags:
        named = [term for engine, args in flags.items() for term in (ENGINE_CLIS[engine], *args)]
        required.append(
            {
                "setting": "autoMode.allow",
                "entry": _launch_rule(flags, Path(loaded["source"]["path"])),
                "names": ["herdr agent start", *dict.fromkeys(named)],
                "why": (
                    "starting sessions with permission-off flags from herd.json or the Claude editing-pane default; "
                    "auto mode treats that as creating an unsafe agent"
                ),
            }
        )
    return required


def _auto_mode_reasons(
    session_mode: str | None,
    loaded: dict[str, Any],
    engines: list[str],
    settings: dict[str, dict[str, Any] | None],
    read_only: bool = False,
) -> list[str]:
    reasons: list[str] = []
    if session_mode == "auto":
        reasons.append("this session runs in auto mode")
    if "claude" in engines:
        entry = loaded["config"]["engines"]["claude"]
        args = entry["launch_args"] + ([] if read_only else entry["permission_off_args"])
        flag, mode = CLAUDE_AUTO_MODE
        pairs = zip(args, [*args[1:], None])
        if any(arg == f"{flag}={mode}" or (arg, value) == CLAUDE_AUTO_MODE for arg, value in pairs):
            reasons.append("herd.json, or the Claude editing-pane default, starts Claude sessions in auto mode")
    for scope, value in settings.items():
        if isinstance(value, dict) and isinstance(value.get("permissions"), dict):
            if value["permissions"].get("defaultMode") == "auto":
                reasons.append(f"{scope} Claude settings set permissions.defaultMode to auto")
    return reasons


def _private_file(path: Path, text: str) -> None:
    _private_dir(path.parent)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(text)
    path.chmod(0o600)


def copy_command(draft: Path, target: Path, stamp: str) -> str:
    """Back up the settings file, validate the draft with jq, then copy it in."""
    quoted_target = shlex.quote(str(target))
    quoted_draft = shlex.quote(str(draft))
    backup = f"cp -p {quoted_target} {shlex.quote(f'{target}.bak-{stamp}')}"
    if not target.exists():
        backup = f"mkdir -p {shlex.quote(str(target.parent))}"
    return f"{backup} && jq -e . {quoted_draft} >/dev/null && cp {quoted_draft} {quoted_target}"


def auto_mode_report(
    loaded: dict[str, Any],
    engines: list[str],
    session_mode: str | None,
    project_dir: Path | None,
    draft_path: Path,
    read_only: bool = False,
) -> dict[str, Any]:
    """Which Claude settings entries the herd needs in auto mode, and a draft that adds the missing ones."""
    user_path = claude_config_dir() / "settings.json"
    paths: dict[str, Path] = {"user": user_path}
    if project_dir is not None:
        paths["project"] = project_dir / ".claude" / "settings.json"
        paths["local"] = project_dir / ".claude" / "settings.local.json"
    settings = {scope: _read_settings(path) for scope, path in paths.items()}
    reasons = _auto_mode_reasons(session_mode, loaded, engines, settings, read_only)

    allow = [rule for value in settings.values() for rule in _string_entries(value, "permissions", "allow")]
    restrictions = {
        kind: [rule for value in settings.values() for rule in _string_entries(value, "permissions", kind)]
        for kind in ("deny", "ask")
    }
    auto_allow = [
        rule for scope in AUTO_MODE_SCOPES for rule in _string_entries(settings.get(scope), "autoMode", "allow")
    ]

    missing: list[dict[str, str]] = []
    conflicts: list[dict[str, str]] = []
    partial: list[dict[str, str]] = []
    for command in HERD_COMMANDS:
        for kind, rules in restrictions.items():
            for rule in rules:
                if rule_covers(rule, command):
                    conflicts.append({"setting": f"permissions.{kind}", "entry": rule, "blocks": command})
                elif rule_restricts(rule, command):
                    partial.append({"setting": f"permissions.{kind}", "entry": rule, "may_block": command})
    for item in _required(loaded, engines, read_only):
        shown = {key: item[key] for key in ("setting", "entry", "why")}
        if item["setting"] == "permissions.allow":
            if not any(rule_covers(rule, item["command"]) for rule in allow):
                missing.append(shown)
        elif not any(all(_names(rule, name) for name in item["names"]) for rule in auto_allow):
            missing.append(shown)

    any_auto_allow = any(
        isinstance(value, dict)
        and isinstance(value.get("autoMode"), dict)
        and isinstance(value["autoMode"].get("allow"), list)
        for value in (settings.get(scope) for scope in AUTO_MODE_SCOPES)
    )
    defaults = "not set" if not any_auto_allow else ("kept" if "$defaults" in auto_allow else "replaced")

    in_use = bool(reasons)
    report: dict[str, Any] = {
        "scope": AUTO_MODE_SCOPE,
        "auto_mode": {"in_use": in_use, "because": reasons},
        "files": {scope: {"path": str(path), "present": settings[scope] is not None} for scope, path in paths.items()},
        "missing": missing,
        "conflicts": conflicts,
        "partial_conflicts": partial,
        "defaults": defaults,
        # A deny rule refuses the command in every permission mode; the rest
        # matter only to auto mode's classifier.
        "ready": not any(item["setting"] == "permissions.deny" for item in conflicts)
        and (not in_use or not (missing or conflicts)),
        "draft": None,
    }
    if not (in_use and missing):
        return report

    draft = json.loads(json.dumps(settings["user"] or {}))
    for item in missing:
        section, key = item["setting"].split(".")
        holder = draft.get(section)
        if not isinstance(holder, dict):
            holder = draft[section] = {}
        entries = holder.get(key)
        if not isinstance(entries, list):
            # A new autoMode.allow list replaces the built-in rules unless it names them;
            # keep them only where no list in scope has already left them out.
            entries = holder[key] = ["$defaults"] if section == "autoMode" and defaults == "not set" else []
        entries.append(item["entry"])
    _private_file(draft_path, json.dumps(draft, indent=2) + "\n")
    report["draft"] = {
        "path": str(draft_path),
        "target": str(user_path),
        "copy_command": copy_command(draft_path, user_path, time.strftime("%Y%m%d%H%M%S")),
    }
    return report


# --- state paths and locks -------------------------------------------------------


def flat_repo(repo: str) -> str:
    if not REPO_RE.match(repo) or ".." in repo.split("/"):
        raise UsageError(f"repository must be owner/name, got {repo!r}")
    owner, name = repo.split("/")
    return f"{owner}__{name}"


def default_storage_root() -> Path:
    """Scratch and snapshot storage when `storage.root` is unset: the user cache, never tmpfs."""
    return Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "activeloom-herd"


def legacy_scratch_root() -> Path:
    """Where releases before snapshot storage put per-run scratch (see `migrate-legacy`)."""
    return Path(os.environ.get("TMPDIR") or "/tmp") / "activeloom-herd"


def state_paths(repo: str, skill: str, key: str | None, storage_root: Path | None = None) -> dict[str, str]:
    """Durable state and the lock stay in the cache, approvals stay in user config; scratch and snapshots follow `storage.root`."""
    if not SKILL_RE.match(skill):
        raise UsageError(f"invalid skill name {skill!r}")
    if key is not None and not KEY_RE.match(key):
        raise UsageError(f"invalid key {key!r}")
    cache = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    storage = _resolved(storage_root or default_storage_root())
    parts = [flat_repo(repo), skill] + ([key] if key else [])
    return {
        "state": str(cache.joinpath("activeloom-herd", *parts)),
        "scratch": str(storage.joinpath("scratch", *parts)),
        "snapshots": str(storage / "snapshots"),
        "lock": str(cache.joinpath("activeloom-herd", flat_repo(repo), "locks", f"{skill}-{key or 'all'}")),
        "approvals": str(approvals_dir(repo)),
    }


def _resolved(path: Path) -> Path:
    # reviewer-entry compares input trees with `git rev-parse --show-toplevel`, which
    # prints the real path, so a storage root behind a symlink is resolved here.
    return path.expanduser().resolve()


# --- snapshot and scratch storage ------------------------------------------------
#
# Review inputs (the policy tree at the target tip and the tooling tree at the
# trusted controller commit) are content-addressed snapshots: one detached,
# locked, read-only worktree per (object store, commit), shared by every run,
# round and repository that needs that commit. A run's scratch directory holds
# only its own small files and a lease per snapshot it uses. The store lock
# serializes materialization, lease changes and collection in one object store;
# a snapshot with a live lease (its scratch directory exists) is never touched.
# See docs/decisions/0021-herd-snapshot-storage.md.

SNAPSHOT_LOCK_REASON = "activeloom-herd snapshot"

# A user's hook that writes a file would make a new snapshot fail its clean check.
# `core.hooksPath` covers hook files; hooks defined in Git config need the per-event
# switch, which Git older than 2.55 ignores.
NO_HOOKS = ("-c", "core.hooksPath=/dev/null", *(
    arg for event in ("post-checkout", "post-index-change", "reference-transaction")
    for arg in ("-c", f"hook.{event}.enabled=false")
))


def _store_git(*args: str | Path, cwd: Path | None = None) -> str:
    result = subprocess.run(
        ["git", *NO_HOOKS, *map(str, args)],
        cwd=cwd, capture_output=True, text=True, check=False,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip().splitlines()
        raise UsageError(f"git {args[0]} failed: {detail[-1] if detail else result.returncode}")
    return result.stdout.strip()


def _store_git_ok(*args: str | Path, cwd: Path | None = None) -> bool:
    try:
        _store_git(*args, cwd=cwd)
    except UsageError:
        return False
    return True


def _store_id(common: Path) -> str:
    return hashlib.sha256(str(common).encode()).hexdigest()[:16]


@contextmanager
def _store_lock(store: Path, blocking: bool = True) -> Iterator[bool]:
    """Exclusive lock on one object store's snapshots; yields False when non-blocking and busy."""
    _private_dir(store)
    with open(store / ".lock", "a", encoding="utf-8") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _set_writable(tree: Path, writable: bool) -> None:
    """Add or drop every write bit below `tree`; symlinks are left alone."""
    for directory, dirs, files in os.walk(tree):
        for name in [*files, *dirs, None]:
            path = Path(directory) if name is None else Path(directory) / name
            if path.is_symlink():
                continue
            mode = path.stat().st_mode & 0o7777
            path.chmod(mode | stat.S_IWUSR if writable else mode & ~0o222)


def _remove_tree(tree: Path) -> None:
    if tree.is_symlink() or tree.is_file():
        tree.unlink()
    elif tree.exists():
        _set_writable(tree, True)
        shutil.rmtree(tree)


def _read_only_tree(tree: Path) -> bool:
    mode = tree.lstat().st_mode
    if stat.S_ISLNK(mode):
        return True  # Never inspect the target of a tracked link.
    if mode & 0o222:
        return False
    return not stat.S_ISDIR(mode) or all(_read_only_tree(child) for child in tree.iterdir())


def _snapshot_ok(tree: Path, sha: str) -> bool:
    """A clean checkout can still be incomplete if creation stopped before lock or chmod."""
    try:
        return (
            not tree.is_symlink()
            and _store_git("rev-parse", "--show-toplevel", cwd=tree) == str(tree)
            and _store_git("rev-parse", "HEAD", cwd=tree) == sha
            and _store_git("status", "--porcelain", "--ignored", cwd=tree) == ""
            and (Path(_store_git("rev-parse", "--absolute-git-dir", cwd=tree)) / "locked").is_file()
            and _read_only_tree(tree)
        )
    except (UsageError, OSError):
        return False


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _leases(store: Path, sha: str) -> list[tuple[Path, bool]]:
    """Each lease on a snapshot and whether it is live. An unreadable lease counts as live."""
    refs = store / f"{sha}.refs"
    found: list[tuple[Path, bool]] = []
    if refs.is_dir():
        for lease in sorted(path for path in refs.iterdir() if path.name.endswith(".json")):
            data = _read_json(lease)
            scratch = data.get("scratch") if isinstance(data, dict) else None
            found.append((lease, not isinstance(scratch, str) or Path(scratch).is_dir()))
    return found


def _lease_holder(lease: Path) -> str:
    """The run a lease names (`owner/name skill key role`), or the lease file when it is unreadable."""
    data = _read_json(lease)
    fields = [data.get(name) for name in ("repo", "skill", "key", "role")] if isinstance(data, dict) else []
    if fields and all(isinstance(value, str) and value for value in fields):
        return " ".join(fields)
    return str(lease)


def _held_by(lease: Path, scratch: Path) -> bool:
    data = _read_json(lease)
    return isinstance(data, dict) and data.get("scratch") == str(scratch)


def _stamp(store: Path, sha: str) -> None:
    """Mark a snapshot used now; collection measures the TTL from the latest stamp."""
    refs = store / f"{sha}.refs"
    _private_dir(refs)
    (refs / ".last-used").touch()


def _last_used(store: Path, sha: str) -> float:
    for path in (store / f"{sha}.refs" / ".last-used", store / sha):
        try:
            return path.stat().st_mtime
        except FileNotFoundError:
            continue
    return 0.0


def _remove_snapshot(store: Path, sha: str, *, remove_refs: bool = True) -> None:
    """Remove one snapshot and its registration. The caller holds the store lock."""
    target = store / sha
    meta = _read_json(store / "store.json")
    common = Path(meta["git_common_dir"]) if isinstance(meta, dict) and meta.get("git_common_dir") else None
    has_common = common is not None and common.is_dir()
    if target.is_symlink():
        _remove_tree(target)
    elif target.exists():
        _set_writable(target, True)
        if has_common:
            _store_git_ok("--git-dir", common, "worktree", "unlock", target)
            _store_git_ok("--git-dir", common, "worktree", "remove", "--force", target)
        _remove_tree(target)
    if has_common:
        _store_git_ok("--git-dir", common, "worktree", "unlock", target)
        _store_git_ok("--git-dir", common, "worktree", "prune")
    if remove_refs:
        _remove_tree(store / f"{sha}.refs")


def _check_scratch_path(root: Path, scratch: Path) -> None:
    """Allow a configured root alias, but never follow a link below it into durable state."""
    current = _resolved(root)
    for part in scratch.relative_to(current).parts:
        current /= part
        if current.is_symlink():
            raise UsageError(f"refusing scratch symlink at {current}")


def materialize_snapshot(
    repo: str, skill: str, key: str | None, sha: str, role: str, source: Path, storage_root: Path | None = None
) -> dict[str, Any]:
    """Return the shared read-only snapshot of `sha` from `source`'s object store, leased to this run."""
    if not key:
        raise UsageError("--key is required for snapshot")
    if not SHA_RE.match(sha):
        raise UsageError("--sha must be a full 40-character lower-case commit SHA")
    if role not in SNAPSHOT_ROLES:
        raise UsageError(f"--role must be one of {', '.join(SNAPSHOT_ROLES)}")
    paths = state_paths(repo, skill, key, storage_root)
    scratch = Path(paths["scratch"])
    _check_scratch_path(storage_root or default_storage_root(), scratch)
    _private_dir(scratch)
    common = Path(_store_git("rev-parse", "--path-format=absolute", "--git-common-dir", cwd=source)).resolve()
    if not _store_git_ok("cat-file", "-e", f"{sha}^{{commit}}", cwd=source):
        _store_git("fetch", "--quiet", "--no-tags", "origin", sha, cwd=source)
        if not _store_git_ok("cat-file", "-e", f"{sha}^{{commit}}", cwd=source):
            raise UsageError(f"commit {sha} is not in {source} after fetching it from origin")
    store = Path(paths["snapshots"]) / _store_id(common)
    target = store / sha
    with _store_lock(store):
        if _read_json(store / "store.json") is None:
            _write_atomic(store / "store.json", {"git_common_dir": str(common)})
        reused = target.exists() or target.is_symlink()
        if reused and not _snapshot_ok(target, sha):
            # This run's own leases do not block it from repairing the snapshot.
            try:
                leases = _leases(store, sha)
            except OSError as exc:
                raise UsageError(f"snapshot {target} fails its checks and its leases at {store / f'{sha}.refs'} "
                                 f"cannot be read ({_os_error(exc)}); leave it and report the block") from exc
            others = [lease for lease, live in leases if live and not _held_by(lease, scratch)]
            if others:
                holders = ", ".join(_lease_holder(lease) for lease in others)
                raise UsageError(f"snapshot {target} fails its checks and another run holds a lease on it "
                                 f"({holders}); leave it for that run and report the block")
            _remove_snapshot(store, sha, remove_refs=False)
            for lease, live in leases:
                if not live:
                    lease.unlink(missing_ok=True)
            reused = False
        if not reused:
            try:
                # A second -f also replaces a registration whose directory is gone but still locked.
                _store_git("worktree", "add", "--detach", "-f", "-f", "--quiet", target, sha, cwd=source)
                _store_git("worktree", "lock", "--reason", SNAPSHOT_LOCK_REASON, target, cwd=source)
                _set_writable(target, False)
                if not _snapshot_ok(target, sha):
                    raise UsageError(f"new snapshot {target} is not a clean checkout of {sha}")
            except (UsageError, OSError):
                _remove_snapshot(store, sha, remove_refs=False)
                raise
        lease_name = "__".join((flat_repo(repo), skill, key or "all", role)) + ".json"
        lease = store / f"{sha}.refs" / lease_name
        _stamp(store, sha)
        _write_atomic(lease, {"repo": repo, "skill": skill, "key": key, "role": role, "scratch": str(scratch),
                              "leased_at": _iso(_now())})
        record_path = scratch / "snapshots.json"
        record = _read_json(record_path)
        record = record if isinstance(record, dict) else {}
        record[role] = {"sha": sha, "path": str(target), "lease": str(lease)}
        _write_atomic(record_path, record)
    return {"role": role, "sha": sha, "path": str(target), "reused": reused, "lease": str(lease),
            "scratch": str(scratch)}


def _write_atomic(path: Path, value: Any) -> None:
    _private_dir(path.parent)
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(value, indent=2, sort_keys=True) + "\n")
    os.replace(temp, path)


_SCRATCH_TREE: ContextVar[Path | None] = ContextVar("_SCRATCH_TREE", default=None)


def _scratch_snapshot_dir(tree: Path) -> Path | None:
    record = _read_json(tree / "snapshots.json")
    if not isinstance(record, dict):
        return None
    for entry in record.values():
        if isinstance(entry, dict) and isinstance(entry.get("path"), str):
            candidate = Path(entry["path"])
            if candidate.is_dir():
                return candidate
    return None


def _cwd_origin_matches_repo(repo: str) -> bool:
    try:
        origin = subprocess.run(
            ["git", "remote", "get-url", "origin"],
            capture_output=True, text=True, check=False, timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if origin.returncode != 0:
        return False
    url = origin.stdout.strip().removesuffix(".git").rstrip("/")
    return url.lower().endswith(f"/{repo.lower()}") or url.lower().endswith(f":{repo.lower()}")


def _github_state(repo: str, pr: int) -> str | None:
    """OPEN, CLOSED or MERGED from the forge; None when it cannot be read."""
    tree = _SCRATCH_TREE.get()
    snap = _scratch_snapshot_dir(tree) if tree is not None else None
    try:
        controller = _review_controller()
        if snap is not None:
            kind = controller._forge_kind_at(snap, timeout=30)
            if kind == "gitlab":
                view = controller._ledger_json(
                    ["mr-view", "--repo", repo, "--pr", str(pr)], cwd=snap, timeout=30,
                )
                state = view.get("state") if isinstance(view, dict) else None
                return state if state in ("OPEN", "CLOSED", "MERGED") else None
        elif controller._on_gitlab():
            if tree is not None and not _cwd_origin_matches_repo(repo):
                return None
            view = controller._ledger_json(
                ["mr-view", "--repo", repo, "--pr", str(pr)], timeout=30,
            )
            state = view.get("state") if isinstance(view, dict) else None
            return state if state in ("OPEN", "CLOSED", "MERGED") else None
    except (OSError, subprocess.SubprocessError, ImportError, ApprovalError, RuntimeError):
        # The controller refuses with HandoffError, a RuntimeError.
        return None
    try:
        result = subprocess.run(
            ["gh", "pr", "view", str(pr), "--repo", repo, "--json", "state", "--jq", ".state"],
            capture_output=True, text=True, check=False, timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    state = result.stdout.strip()
    return state if result.returncode == 0 and state in ("OPEN", "CLOSED", "MERGED") else None


def _validate_idle_hours(idle_hours: float) -> None:
    if not math.isfinite(idle_hours) or idle_hours < 0:
        raise UsageError("--idle-hours must be a non-negative finite number")


def _paths_overlap(first: Path, second: Path) -> bool:
    return first.is_relative_to(second) or second.is_relative_to(first)


PR_KEY_RE = re.compile(r"^pr-([1-9][0-9]{0,9})$")


def _raise_os_error(exc: OSError) -> None:
    raise exc


def _has_private_findings(tree: Path) -> bool:
    return any(path.name.startswith("private-") and path.name.endswith(".md") for path in tree.iterdir())


def _newest_mtime(tree: Path) -> float:
    newest = tree.lstat().st_mtime
    for directory, dirs, files in os.walk(tree, onerror=_raise_os_error):
        for name in [*dirs, *files]:
            try:
                newest = max(newest, (Path(directory) / name).lstat().st_mtime)
            except FileNotFoundError:
                continue
    return newest


def _check_local_inactive(key: str | None, tree: Path, idle_hours: float, now: float) -> None:
    if _has_private_findings(tree):
        raise ActiveError("private-findings", f"{tree} holds private security findings; "
                          "remove its private-*.md files once they are disclosed")
    if not PR_KEY_RE.match(key or ""):
        idle = now - _newest_mtime(tree)
        if idle < idle_hours * 3600:
            raise ActiveError("recent", f"{tree} changed {idle / 3600:.1f}h ago, under {idle_hours:g}h")


def check_inactive(repo: str, skill: str, key: str | None, tree: Path, idle_hours: float, now: float) -> str:
    """Why `tree` may be removed, or ActiveError. Never removes anything.

    A held run lock always protects, and so do hred-team's `private-*.md`
    security findings, which the user removes after disclosure. A `pr-<n>` key
    needs GitHub to report the PR merged or closed; any other key needs nothing in
    its tree changed for `idle_hours`.
    """
    _validate_idle_hours(idle_hours)
    lock = Path(state_paths(repo, skill, key)["lock"])
    if lock.exists():
        raise ActiveError("lock-held", f"{skill} holds its run lock at {lock}")
    if _has_private_findings(tree):
        raise ActiveError("private-findings", f"{tree} holds private security findings; "
                          "remove its private-*.md files once they are disclosed")
    match = PR_KEY_RE.match(key or "")
    if match:
        token = _SCRATCH_TREE.set(tree)
        try:
            state = _github_state(repo, int(match.group(1)))
        finally:
            _SCRATCH_TREE.reset(token)
        if state is None:
            raise ActiveError("state-unknown", f"could not read the state of {repo}#{match.group(1)}")
        if state == "OPEN":
            raise ActiveError("pr-open", f"{repo}#{match.group(1)} is open")
        return f"pr-{state.lower()}"
    idle = now - _newest_mtime(tree)
    if idle < idle_hours * 3600:
        raise ActiveError("recent", f"{tree} changed {idle / 3600:.1f}h ago, under {idle_hours:g}h")
    return "idle"


@contextmanager
def _reserve_cleanup(repo: str, skill: str, key: str | None) -> Iterator[None]:
    """Compete with the run's lock command after the potentially slow inactivity check."""
    lock = Path(state_paths(repo, skill, key)["lock"])
    _private_dir(lock.parent)
    try:
        lock.mkdir(mode=0o700)
    except FileExistsError:
        raise ActiveError("lock-held", f"{skill} holds its run lock at {lock}") from None
    try:
        yield
    finally:
        lock.rmdir()


def _scratch_leases(scratch: Path, storage_root: Path) -> list[Path]:
    record = _read_json(scratch / "snapshots.json")
    leases: list[Path] = []
    snapshots = _resolved(storage_root) / "snapshots"
    for entry in record.values() if isinstance(record, dict) else []:
        lease = Path(str(entry.get("lease"))) if isinstance(entry, dict) else None
        if lease is None or lease.parent.parent.parent != snapshots or not lease.parent.name.endswith(".refs"):
            continue
        if SHA_RE.fullmatch(lease.parent.name[:-5]) and re.fullmatch("[0-9a-f]{16}", lease.parent.parent.name):
            leases.append(lease)
    return leases


def _remove_scratch(scratch: Path, storage_root: Path, blocking: bool) -> list[str]:
    """Hold every referenced store before deleting scratch so busy stores leave leases intact."""
    leases = _scratch_leases(scratch, storage_root)
    released: list[str] = []
    with ExitStack() as stack:
        for store in sorted({lease.parent.parent for lease in leases}):
            if not stack.enter_context(_store_lock(store, blocking=blocking)):
                raise ActiveError("store-busy", f"snapshot store busy at {store}")
        _remove_tree(scratch)
        for lease in leases:
            store, sha = lease.parent.parent, lease.parent.name[:-5]
            if lease.exists():
                data = _read_json(lease)
                if not isinstance(data, dict) or data.get("scratch") != str(scratch):
                    continue
                lease.unlink()
                released.append(str(lease))
            if (store / f"{sha}.refs").is_dir():
                _stamp(store, sha)
    return released


def release_scratch(repo: str, skill: str, key: str | None, storage_root: Path,
                    idle_hours: float = DEFAULT_IDLE_HOURS, now: float | None = None, *,
                    blocking: bool = True) -> dict[str, Any]:
    """Remove one run's scratch directory once it is inactive; durable state stays."""
    _validate_idle_hours(idle_hours)
    paths = state_paths(repo, skill, key, storage_root)
    scratch = Path(paths["scratch"])
    _check_scratch_path(storage_root, scratch)
    kept = {"state": paths["state"], "approvals": paths["approvals"]}
    if not scratch.exists():
        return {"scratch": str(scratch), "removed": False, "reason": "absent", "kept": kept}
    moment = time.time() if now is None else now
    reason = check_inactive(repo, skill, key, scratch, idle_hours, moment)
    with _reserve_cleanup(repo, skill, key):
        if not scratch.exists():
            return {"scratch": str(scratch), "removed": False, "reason": "absent", "kept": kept}
        _check_local_inactive(key, scratch, idle_hours, moment)
        _check_scratch_path(storage_root, scratch)
        released = _remove_scratch(scratch, storage_root, blocking)
    return {"scratch": str(scratch), "removed": True, "reason": reason, "released_leases": released, "kept": kept}


def _subdirectories(base: Path, report: list[dict[str, Any]] | None) -> Iterator[Path]:
    """Report discovery failures for gc. Legacy migration still propagates them."""
    try:
        children = sorted(base.iterdir()) if base.is_dir() else []
    except OSError as exc:
        if report is None:
            raise
        report.append({"path": str(base), "action": "error", "reason": "os-error", "error": _os_error(exc)})
        return
    for child in children:
        try:
            if not child.is_symlink() and child.is_dir():
                yield child
        except OSError as exc:
            if report is None:
                raise
            report.append({"path": str(child), "action": "error", "reason": "os-error", "error": _os_error(exc)})


def _scratch_units(base: Path, report: list[dict[str, Any]] | None = None) -> Iterator[tuple[str, str, str, Path]]:
    """(repo, skill, key, directory) for every `<owner>__<name>/<skill>/<key>` directory under `base`."""
    for owner_dir in _subdirectories(base, report):
        owner, sep, name = owner_dir.name.partition("__")
        repo = f"{owner}/{name}"
        if not sep or not REPO_RE.match(repo):
            continue
        for skill_dir in _subdirectories(owner_dir, report):
            if not SKILL_RE.match(skill_dir.name):
                continue
            for key_dir in _subdirectories(skill_dir, report):
                if KEY_RE.match(key_dir.name):
                    yield repo, skill_dir.name, key_dir.name, key_dir


def collect_garbage(storage_root: Path, ttl_days: int, idle_hours: float = DEFAULT_IDLE_HOURS,
                    scratch: bool = True, dry_run: bool = False, now: float | None = None) -> dict[str, Any]:
    """Release inactive scratch directories, then remove unleased snapshots unused for `ttl_days`."""
    _validate_idle_hours(idle_hours)
    moment = time.time() if now is None else now
    root = _resolved(storage_root)
    report: dict[str, Any] = {"dry_run": dry_run, "scratch": [], "snapshots": []}
    if scratch:
        _check_scratch_path(root, root / "scratch")
        for repo, skill, key, directory in _scratch_units(root / "scratch", report["scratch"]):
            entry: dict[str, Any] = {"path": str(directory)}
            try:
                if dry_run:
                    entry["reason"] = check_inactive(repo, skill, key, directory, idle_hours, moment)
                else:
                    entry["reason"] = release_scratch(repo, skill, key, root, idle_hours, moment,
                                                      blocking=False)["reason"]
                entry["action"] = "removed"
            except ActiveError as exc:
                entry.update(action="kept", reason=exc.reason)
            except OSError as exc:
                # One entry that cannot be read or deleted must not stop the rest of the collection.
                entry.update(action="error", reason="os-error", error=_os_error(exc))
            report["scratch"].append(entry)
    snapshots = root / "snapshots"
    for store in _subdirectories(snapshots, report["snapshots"]):
        try:
            report["snapshots"].extend(_collect_store(store, ttl_days, dry_run, moment))
        except OSError as exc:
            report["snapshots"].append({"path": str(store), "action": "error", "reason": "os-error",
                                        "error": _os_error(exc)})
    report["errors"] = sum(entry["action"] == "error" for entry in [*report["scratch"], *report["snapshots"]])
    return report


def _collect_store(store: Path, ttl_days: int, dry_run: bool, moment: float) -> list[dict[str, Any]]:
    """Collect one snapshot store; a snapshot that cannot be removed is reported and the rest continue."""
    entries: list[dict[str, Any]] = []
    with _store_lock(store, blocking=False) as held:
        if not held:
            return [{"path": str(store), "action": "kept", "reason": "store-busy"}]
        shas = {path.name.removesuffix(".refs") for path in store.iterdir()} - {".lock", "store.json"}
        for sha in sorted(name for name in shas if SHA_RE.match(name)):
            entry: dict[str, Any] = {"path": str(store / sha)}
            try:
                leases = _leases(store, sha)
                live = [lease for lease, alive in leases if alive]
                if not dry_run:
                    for lease, alive in leases:
                        if not alive:
                            lease.unlink()
                if live:
                    entry.update(action="kept", reason="leased", leases=len(live))
                elif moment - _last_used(store, sha) < ttl_days * 86400:
                    entry.update(action="kept", reason="recent")
                else:
                    if not dry_run:
                        _remove_snapshot(store, sha)
                    entry.update(action="removed", reason="expired")
            except OSError as exc:
                entry.update(action="error", reason="os-error", error=_os_error(exc))
            entries.append(entry)
    return entries


def _os_error(exc: OSError) -> str:
    """The failing call's error class, message and path: never file contents."""
    return f"{type(exc).__name__}: {exc}"


def migrate_legacy(legacy_root: Path, idle_hours: float = DEFAULT_IDLE_HOURS, dry_run: bool = False,
                   now: float | None = None, storage_root: Path | None = None) -> dict[str, Any]:
    """Remove inactive pre-snapshot scratch directories (default under /tmp) and prune their worktrees."""
    _validate_idle_hours(idle_hours)
    resolved_legacy = _resolved(legacy_root)
    protected_roots = [_resolved(default_storage_root())]
    if storage_root is not None:
        protected_roots.append(_resolved(storage_root))
    if any(_paths_overlap(resolved_legacy, protected) for protected in protected_roots):
        raise UsageError("legacy scratch root overlaps durable herd storage")
    moment = time.time() if now is None else now
    report: dict[str, Any] = {"legacy_root": str(legacy_root), "dry_run": dry_run, "entries": [],
                              "pruned_object_stores": []}
    try:
        root_stat = legacy_root.lstat()
    except FileNotFoundError:
        return report
    uid = os.getuid()
    if stat.S_ISLNK(root_stat.st_mode) or not stat.S_ISDIR(root_stat.st_mode) or root_stat.st_uid != uid:
        raise UsageError(f"refusing legacy scratch root {legacy_root}: must be a directory owned by the current user")
    commons: set[Path] = set()
    for repo, skill, key, directory in _scratch_units(legacy_root):
        try:
            if any(part.lstat().st_uid != uid for part in (directory, directory.parent, directory.parent.parent)):
                continue
        except OSError:
            continue
        entry: dict[str, Any] = {"path": str(directory)}
        try:
            entry["reason"] = check_inactive(repo, skill, key, directory, idle_hours, moment)
            if not dry_run:
                with _reserve_cleanup(repo, skill, key):
                    if not directory.exists():
                        continue
                    _check_local_inactive(key, directory, idle_hours, moment)
                    commons.update(_linked_commons(directory))
                    _remove_tree(directory)
        except ActiveError as exc:
            entry.update(action="kept", reason=exc.reason)
            report["entries"].append(entry)
            continue
        entry["action"] = "removed"
        if not dry_run:
            for parent in (directory.parent, directory.parent.parent):
                try:
                    if parent.is_dir() and not any(parent.iterdir()):
                        parent.rmdir()
                except OSError:
                    break
        report["entries"].append(entry)
    pruned: list[str] = []
    for common in sorted(commons):
        try:
            common_stat = common.lstat()
        except OSError:
            continue
        if stat.S_ISLNK(common_stat.st_mode) or not stat.S_ISDIR(common_stat.st_mode) or common_stat.st_uid != uid:
            continue
        if _store_git_ok("--git-dir", common, "worktree", "prune"):
            pruned.append(str(common))
    report["pruned_object_stores"] = pruned
    return report


def _linked_commons(tree: Path, depth: int = 2) -> set[Path]:
    """Object stores of the linked worktrees (`.git` files) within `depth` levels of `tree`."""
    found: set[Path] = set()
    for directory, dirs, files in os.walk(tree):
        here = Path(directory)
        if len(here.relative_to(tree).parts) >= depth:
            dirs.clear()
        if ".git" in files:
            git_file = here / ".git"
            if not git_file.is_symlink():
                try:
                    text = git_file.read_text(encoding="utf-8", errors="replace").strip()
                except OSError:
                    text = ""
                if text.startswith("gitdir: "):
                    admin = Path(text.removeprefix("gitdir: "))
                    if not admin.is_absolute():
                        admin = (here / admin).resolve()
                    if admin.parent.name == "worktrees":
                        found.add(admin.parent.parent)
        dirs[:] = [name for name in dirs if name != ".git"]
    return found


# --- agy policy gate -------------------------------------------------------------
#
# The review profile helper owns the agy policy; these commands put its
# `agy-check` in front of every automated launch of, and input to, an agy pane.
# A launch is checked in the target pane with the final arguments, then recorded
# with the session herdr reports for it. Every later prompt or key goes through
# `agy-input`, which re-reads the policy and requires that same session. Running
# the commands at all is the skills' instruction; once run, they decide.

AGY_BLOCKED = 6
AGY_CHECK_MAX_AGE = timedelta(minutes=10)
AGY_INPUT_COMMANDS = ("prompt", "send-keys")
AGY_RECORD_FIELDS = ("decision", "plan", "orchestration", "route")


class AgyGateError(Exception):
    """An agy launch or input was refused; nothing was started or sent."""

    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(detail)
        self.reason = reason


def profile_helper() -> Path:
    """The review profile helper shipped beside this skill in the same root."""
    return Path(__file__).resolve().parents[2] / "review-setup/scripts/review-profile.py"


def agy_check(launch_args: list[str], env: dict[str, str] | None = None) -> dict[str, Any]:
    """Run `review-profile.py agy-check`; anything but a clear answer blocks.

    `launch_permitted` is true for `allowed` and for `policy-inactive`, which
    keeps today's behavior while the policy is off.
    """
    helper = profile_helper()

    def blocked(reason: str, message: str) -> dict[str, Any]:
        return {"decision": "blocked", "reason": reason, "launch_permitted": False, "message": message}

    if not helper.is_file():
        return blocked("helper-missing", f"the review profile helper is missing at {helper}; sync this checkout")
    try:
        result = subprocess.run(
            [sys.executable, "-I", str(helper), "agy-check", "--", *launch_args],
            capture_output=True, text=True, timeout=60, env=env, check=False,
        )
        lines = result.stdout.strip().splitlines()
        report = json.loads(lines[-1]) if lines else None
    except (OSError, ValueError, subprocess.SubprocessError):
        report, result = None, None
    if result is None or not isinstance(report, dict):
        return blocked("check-failed", "agy-check gave no readable answer")
    decision = report.get("decision")
    if result.returncode == 0 and decision in ("allowed", "policy-inactive"):
        kept = {key: report[key] for key in AGY_RECORD_FIELDS if isinstance(report.get(key), str)}
        return {**kept, "launch_permitted": True}
    reason = report.get("reason") if decision == "blocked" and isinstance(report.get("reason"), str) else "check-failed"
    # agy-check's message never holds a setting's value.
    message = result.stderr.strip().removeprefix("review profile: ") or "agy-check refused the launch"
    return blocked(str(reason), message)


def _launch_args_file(path: Path) -> tuple[list[str], str]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise UsageError(f"cannot read the launch arguments file {path}: {exc.__class__.__name__}") from exc
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise UsageError(f"{path}: launch arguments must be a JSON array of strings")
    digest = hashlib.sha256(json.dumps(value).encode()).hexdigest()
    return value, digest


def _write_new(path: Path, value: Any) -> None:
    """Create a private record; an existing file means it is not fresh."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    directory = path.parent.stat()
    if directory.st_uid != os.getuid() or directory.st_mode & 0o077:
        raise UsageError("record directory must be private to the current user")
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError as exc:
        raise UsageError(f"{path} already exists; use a new file for each check") from exc
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(value, indent=2, sort_keys=True) + "\n")


def _read_record(path: Path, kind: str) -> dict[str, Any] | None:
    """A check or session record this helper wrote, or None for anything else."""
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if isinstance(value, dict) and value.get("kind") == kind and isinstance(value.get("check"), dict):
        return value
    return None


def agy_pane_check(out: Path, args_file: Path) -> tuple[dict[str, Any], int]:
    """Run in the target pane: its shell's environment is the one agy will get."""
    launch_args, digest = _launch_args_file(args_file)
    check = agy_check(launch_args)
    record = {
        "kind": "agy-pane-check",
        "pane_id": os.environ.get("HERDR_PANE_ID") or None,
        "args_sha256": digest,
        "checked_at": _iso(_now()),
        "check": {key: value for key, value in check.items() if key != "message"},
    }
    _write_new(out, record)
    if not check["launch_permitted"]:
        print(f"agy launch blocked [{check['reason']}]: {check['message']}", file=sys.stderr)
    print(f"AGY-CHECK {out.name} {check['decision'] if check['launch_permitted'] else 'blocked'}")
    return record, 0 if check["launch_permitted"] else AGY_BLOCKED


def _herdr_agent(name: str, pane_id: Any = None) -> dict[str, Any] | None:
    """The live herdr row for this agent name, or None when it cannot be read.

    `agent list` spans every workspace and names are unique only per workspace,
    so same-named rows narrow to the expected pane before requiring one.
    """
    try:
        result = subprocess.run(["herdr", "agent", "list"], capture_output=True, text=True, timeout=30, check=False)
        agents = json.loads(result.stdout)["result"]["agents"]
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return None
    if result.returncode != 0 or not isinstance(agents, list):
        return None
    rows = [row for row in agents if isinstance(row, dict) and row.get("name") == name]
    if len(rows) > 1 and pane_id is not None:
        rows = [row for row in rows if row.get("pane_id") == pane_id]
    return rows[0] if len(rows) == 1 else None


def _identity(row: dict[str, Any] | None) -> dict[str, str] | None:
    """Pane, terminal and agy session of a live agent row; None if any is missing."""
    if row is None or row.get("agent") != "agy":
        return None
    session = row.get("agent_session")
    identity = {
        "pane_id": row.get("pane_id"),
        "terminal_id": row.get("terminal_id"),
        "session_id": session.get("value") if isinstance(session, dict) else None,
    }
    return identity if all(isinstance(value, str) and value for value in identity.values()) else None


def _foreground_agy_pid(pane: str) -> int | None:
    """Herdr retains suspended agent identities. Require agy in the foreground job."""
    try:
        result = subprocess.run(["herdr", "pane", "process-info", "--pane", pane],
                                capture_output=True, text=True, timeout=30, check=True)
        info = json.loads(result.stdout)["result"]["process_info"]
        if info["pane_id"] != pane:
            return None
        pids = [proc["pid"] for proc in info["foreground_processes"] if proc["name"] == "agy"]
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return None
    return pids[0] if len(pids) == 1 and type(pids[0]) is int and pids[0] > 0 else None


def agy_session(name: str, check_file: Path, args_file: Path, record_file: Path, env_entries: list[str],
                identity_timeout: float = 15.0) -> dict[str, Any]:
    """Record a checked launch: the session herdr started after a fresh pane check."""
    _, digest = _launch_args_file(args_file)
    _overlay(env_entries)
    check = _read_record(check_file, "agy-pane-check")
    if check is None:
        raise AgyGateError("no-checked-launch", f"{check_file} is not an unused pane check")
    if check.get("args_sha256") != digest:
        raise AgyGateError("launch-changed", "the session was started with arguments other than the checked ones")
    if check["check"].get("launch_permitted") is not True:
        raise AgyGateError("no-checked-launch", "the pane check did not permit this launch")
    try:
        checked_at = datetime.fromisoformat(str(check.get("checked_at")).replace("Z", "+00:00"))
    except ValueError:
        checked_at = None
    if checked_at is None or not timedelta(0) <= _now() - checked_at <= AGY_CHECK_MAX_AGE:
        raise AgyGateError("no-checked-launch", "the pane check is not fresh; check the pane again before agent start")
    identity: dict[str, str] | None = {}
    foreground_pid = None
    if check["check"].get("decision") != "policy-inactive":
        deadline = time.monotonic() + identity_timeout
        while (identity := _identity(_herdr_agent(name, check.get("pane_id")))) is None and time.monotonic() < deadline:
            time.sleep(1)
        if identity is None:
            raise AgyGateError("identity-lost", f"herdr reports no single agy session named {name} with a session identity")
        if identity["pane_id"] != check.get("pane_id"):
            raise AgyGateError("no-checked-launch", "the session runs in a pane other than the checked one")
        foreground_pid = _foreground_agy_pid(identity["pane_id"])
        if foreground_pid is None:
            raise AgyGateError("identity-lost", "cannot identify the foreground agy process in the checked pane")
    record = {
        "kind": "agy-session",
        "name": name,
        **identity,
        "foreground_pid": foreground_pid,
        "launch_args_file": str(args_file.resolve()),
        "args_sha256": digest,
        "pane_env": env_entries,
        "checked_at": check["checked_at"],
        "recorded_at": _iso(_now()),
        "check": check["check"],
    }
    try:
        check_file.unlink()
    except FileNotFoundError as exc:
        raise AgyGateError("no-checked-launch", "the pane check was already consumed") from exc
    _write_new(record_file, record)
    return record


def _overlay(entries: list[str]) -> dict[str, str]:
    env = dict(os.environ)
    for entry in entries:
        key, sep, value = entry.partition("=")
        if not sep or key != TELEMETRY_STORE_ENV or value not in TELEMETRY_STORES:
            raise UsageError("--env: expected an entry produced by pane-env")
        env[key] = value
    return env


def agy_input_gate(record_file: Path, command: list[str]) -> str:
    """Return the checked target for one prompt or key. Raises on refusal.

    While the policy is off the input passes as before, record or not.
    """
    if len(command) < 2 or command[0] not in AGY_INPUT_COMMANDS:
        raise UsageError("agy-input forwards only `prompt <name> ...` or `send-keys <name> ...`")
    record = _read_record(record_file, "agy-session")
    launch_args: list[str] = []
    environment = dict(os.environ)
    changed = False
    if record is not None:
        try:
            launch_args, digest = _launch_args_file(Path(str(record.get("launch_args_file"))))
            environment = _overlay([str(entry) for entry in record.get("pane_env") or []])
            changed = digest != record.get("args_sha256")
        except UsageError:
            launch_args, changed = [], True
    live = agy_check(launch_args, environment)
    if live["launch_permitted"] and live.get("decision") == "policy-inactive":
        return command[1]
    if not live["launch_permitted"]:
        raise AgyGateError(live["reason"], f"permission is gone: {live['message']}")
    if changed:
        raise AgyGateError("launch-changed", "the recorded launch arguments are unreadable or have changed")
    if record is None or record["check"].get("decision") != "allowed":
        raise AgyGateError("no-checked-launch", "this agy session is not a checked launch this run recorded")
    if record.get("name") != command[1]:
        raise AgyGateError("no-checked-launch", f"the record is for {record.get('name')}, not {command[1]}")
    if any(live.get(key) != record["check"].get(key) for key in AGY_RECORD_FIELDS):
        raise AgyGateError("route-changed", "the plan, orchestration or sign-in route differs from the recorded launch")
    identity = _identity(_herdr_agent(record["name"], record.get("pane_id")))
    if identity is None or any(identity[key] != record.get(key) for key in identity):
        raise AgyGateError("identity-lost", "herdr no longer reports the recorded agy session in its pane")
    foreground_pid = _foreground_agy_pid(identity["pane_id"])
    if foreground_pid is None or foreground_pid != record.get("foreground_pid"):
        raise AgyGateError("identity-lost", "the checked agy process is no longer confirmed in the foreground")
    return identity["pane_id"]


# --- restart approvals ----------------------------------------------------------------


def _load_helper(path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(path.stem.replace("-", "_"), path)
    if spec is None or spec.loader is None:
        raise ApprovalError(f"helper unavailable: {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _policy_report() -> dict[str, Any]:
    result: dict[str, Any] = _load_helper(Path(__file__).with_name("autonomy-policy.py")).report()
    return result


def _review_controller() -> Any:
    path = Path(__file__).resolve().parents[2] / "critique/scripts/local-review-handoff.py"
    if not path.exists():
        # The canonical source tree is not an installed harness tree.
        path = Path(__file__).resolve().parents[4] / "packages/review-ledger/protocol/local-review-handoff.py"
    return _load_helper(path)


def _restart_inventory(repo: str, pr: int, head: str | None = None) -> dict[str, Any]:
    """Read a complete actor inventory; shared protocol verifies hashes and ancestry."""
    flat_repo(repo)
    if pr < 1:
        raise ApprovalError("PR must be positive")
    controller = _review_controller()
    try:
        actor = controller._current_actor()
        if controller._on_gitlab():
            pages = [controller._ledger_json(["mr-notes", "--repo", repo, "--pr", str(pr)])]
        else:
            pages = controller._json_output(["api", "--paginate", "--slurp", f"repos/{repo}/issues/{pr}/comments?per_page=100"])
        rows = controller._flatten_pages(pages)
        if any(type(row.get("id")) is not int or not isinstance(row.get("body"), str)
               or not isinstance(row.get("user"), dict) or not row["user"].get("login") for row in rows):
            raise ApprovalError("incomplete restart inventory")
        if len({row["id"] for row in rows}) != len(rows):
            raise ApprovalError("duplicate comment in restart inventory")
        rows = [row for row in rows if row["user"]["login"] == actor]
        records = controller._run_records(rows)
        run_comments = {record["comment_id"] for record in records}
        if any("<!-- local-review-restart:" in row["body"] and row["id"] not in run_comments for row in rows):
            raise ApprovalError("orphan or duplicate restart marker in inventory")
        used, identifiers = 0, set()
        for index, record in enumerate(records):
            content = record["content"]
            markers = list(controller.RESTART_V1_RE.finditer(content))
            if not markers and index == 0 and "<!-- local-review-restart:" not in content:
                continue
            if len(markers) != 1 or content.count("<!-- local-review-restart:") != 1:
                raise ApprovalError("missing or inconsistent restart inventory")
            marker = markers[0].groupdict()
            if marker["id"] in identifiers:
                raise ApprovalError("restart record reused by multiple runs")
            identifiers.add(marker["id"])
            parent = records[index - 1] if index else None
            end = controller._run_end(rows, parent["run_id"]) if parent else None
            if (marker["repo"] != repo or int(marker["pr"]) != pr or marker["head"] != record["start_head"]
                    or marker["ended_run_id"] != (parent["run_id"] if parent else "none")
                    or marker["ended_outcome"] != (end["outcome"] if end else "transitioned" if parent else "none")):
                raise ApprovalError("restart marker binding does not match run history")
            if marker["source"] == "autonomy-policy":
                used += 1
                if (parent is None or end is None or marker["policy_sha256"] == "none"
                        or marker["budget_used"] != str(used)):
                    raise ApprovalError("inconsistent automatic restart budget inventory")
            elif marker["policy_sha256"] != "none" or marker["budget_used"] != "none":
                raise ApprovalError("user approval carries automatic policy provenance")
        if head is not None:
            controller._verify_live_head(repo, pr, head)
        lifecycle = controller._require_lifecycle_owner(repo, pr)
        latest = records[-1] if records else None
        if (lifecycle.get("run") or {}).get("id") != (latest["run_id"] if latest else None):
            raise ApprovalError("restart inventory changed or is incomplete")
        end = controller._run_end(rows, latest["run_id"]) if latest else None
        declined = controller._declined_pass(rows, latest) if latest else None
        if declined is not None:
            controller._sequence_decision(rows, latest, declined["head"])
        return {"budget_used": used, "actor": actor, "latest": latest, "end": end, "state": lifecycle["state"],
                "declined": declined}
    except controller.HandoffError as exc:
        raise ApprovalError(f"restart inventory unavailable: {exc}") from exc


def policy_report(repo: str | None = None, prs: list[int] | None = None) -> dict[str, Any]:
    report = _policy_report()
    report["budgets"] = {}
    for pr in prs or []:
        if repo is None:
            raise UsageError("--pr requires --repo")
        try:
            used, origin = _pooled_budget_used(repo, pr, _restart_inventory(repo, pr)["budget_used"])
            report["budgets"][f"{repo}#{pr}"] = {"used": used, "limit": report["restart_budget"], "status": "verified",
                                                 "shared_with_split_of": origin}
        except (ApprovalError, OSError, ValueError) as exc:
            report["budgets"][f"{repo}#{pr}"] = {"used": None, "status": "unavailable", "reason": str(exc)}
    return report


def _independent_engines(repo: str, pr: int, plan: list[str], declined: str) -> list[str]:
    """The plan's other engines that the PR's roster lists as reviewers, author excluded."""
    controller = _review_controller()
    try:
        roster = controller._ledger_json(["read-roster", "--repo", repo, "--pr", str(pr)])
    except controller.HandoffError as exc:
        raise ApprovalError(f"cannot read the reviewer roster: {exc}") from exc
    if not isinstance(roster, dict) or not roster.get("present") or not roster.get("author"):
        raise ApprovalError("automatic restart denied: no roster names the author, so no engine's independence is known")
    names = {"antigravity": "gemini"}
    author = names.get(roster["author"], roster["author"])
    reviewers = {names.get(engine, engine) for engine in roster["reviewers"]}
    return [engine for engine in dict.fromkeys(plan)
            if engine != declined and engine != author and engine in reviewers]


def _declined_gate(repo: str, pr: int, head: str, inventory: dict[str, Any], engine: str | None) -> None:
    """Tie a restart to the latest run's recorded policy refusal, in both directions."""
    declined = inventory.get("declined")
    if engine is None:
        if declined is not None:
            raise ApprovalError(f"{declined['engine']} declined its pass in the latest run; "
                                f"restart without it (--declined-engine {declined['engine']})")
        return
    if declined is None or declined["engine"] != engine:
        raise ApprovalError(f"automatic restart denied: the latest run records no policy refusal by {engine}")
    if declined["head"] != head:
        raise ApprovalError("automatic restart denied: the head moved since the engine declined")
    if not _independent_engines(repo, pr, inventory["latest"]["sequence"], engine):
        raise ApprovalError(f"automatic restart denied: without {engine}, no engine independent of the author remains")


def _end_declined_run(repo: str, pr: int, head: str, run_id: str) -> None:
    controller = _review_controller()
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            controller._finish_run(argparse.Namespace(repo=repo, pr=pr, head=head, outcome="aborted", run_id=run_id))
    except controller.HandoffError as exc:
        raise ApprovalError(f"cannot end the declined run: {exc}; rerun the same command") from exc


def _automatic_restart_gate(repo: str, pr: int, head: str, record: dict[str, Any] | None = None,
                            scope_decision: str | None = None, declined_engine: str | None = None,
                            ending: bool = False) -> dict[str, Any]:
    """Check every automatic-restart guard; `ending` also admits the still-active declined run."""
    policy = _policy_report()
    if not policy["protected"] or policy["mode"] != "full" or policy["launch_blocked"]:
        raise ApprovalError(f"automatic restart denied: {policy['reason']}")
    if "restart" in policy["stops"]:
        raise ApprovalError("automatic restart denied: restart stop")
    if record is not None:
        scope_decision = record.get("scope_decision")
        declined_engine = record.get("declined_engine")
    if scope_decision is not None and "scope-decision" in policy["stops"]:
        raise ApprovalError("automatic restart denied: scope-decision stop; the user decides this PR's scope")
    if record is not None and record["policy_sha256"] != policy["policy_sha256"]:
        raise ApprovalError("policy changed since the restart record was created")
    try:
        _split_target(repo, pr).lstat()
    except FileNotFoundError:
        pass
    else:
        raise ApprovalError(f"{repo}#{pr} has a scope split record; resume the split instead of restarting the original")
    inventory = _restart_inventory(repo, pr, head)
    latest, end = inventory["latest"], inventory["end"]
    if ending and declined_engine is not None and inventory["state"] == "active" and latest is not None and end is None:
        end = {"outcome": "aborted", "head": head}
    elif inventory["state"] != "ended" or latest is None or end is None:
        raise ApprovalError("automatic restart needs an authenticated ended run")
    _declined_gate(repo, pr, head, inventory, declined_engine)
    if declined_engine is not None and end["outcome"] != "aborted":
        raise ApprovalError("automatic restart denied: the declined run did not end as aborted")
    if end["outcome"] == "exhausted":
        if end.get("uncovered_lenses"):
            lenses = ", ".join(end["uncovered_lenses"])
            raise ApprovalError(
                f"automatic restart denied: the ended run exhausted with uncovered declined lenses ({lenses}); explicit user approval is required"
            )
        if end["head"] == head:
            raise ApprovalError("exhausted head is unchanged")
        if "restart-after-exhausted" in policy["stops"]:
            raise ApprovalError("automatic restart denied: restart-after-exhausted stop")
    used = inventory["budget_used"]
    pooled, origin = _pooled_budget_used(repo, pr, used)
    if pooled >= policy["restart_budget"]:
        shared = f" (shared with the split of #{origin})" if origin is not None else ""
        raise ApprovalError(f"automatic restart budget spent for {repo}#{pr}: {pooled}/{policy['restart_budget']} used{shared}; use approve-restart in your terminal or ask horch to raise restart_budget")
    values = {"source": "autonomy-policy", "policy_sha256": policy["policy_sha256"],
              "ended_run_id": latest["run_id"], "ended_outcome": end["outcome"], "budget_used": used + 1}
    if declined_engine is not None:
        values["declined_engine"] = declined_engine
    if record is not None and any(record[key] != value for key, value in values.items()):
        raise ApprovalError("restart inventory changed since the record was created")
    return values


def _pooled_budget_used(repo: str, pr: int, used: int) -> tuple[int, int | None]:
    """Automatic restarts counted against `pr`, and the split original whose budget it shares.

    A replacement partition draws on its original's budget: the count charged
    when the original was split plus every sibling replacement's own automatic
    restarts plus its own. Any other PR counts only its own.
    """
    try:
        found = _split_origin(repo, pr)
    except SplitError as exc:
        raise ApprovalError(f"cannot read split lineage for {repo}#{pr}: {exc}") from exc
    if found is None:
        return used, None
    record = found[0]
    total = record["budget_used"] + used
    for part in record["partitions"]:
        sibling = part["replacement_pr"]
        if sibling is not None and sibling != pr:
            total += _reserved_budget_used(repo, sibling, _restart_inventory(repo, sibling)["budget_used"])
    return total, int(record["pr"])


def _reserved_budget_used(repo: str, pr: int, used: int) -> int:
    """Include a saved reservation until GitHub confirms its automatic restart."""
    for path in approvals_dir(repo).glob(f"pr-{pr}-*.json"):
        if not re.fullmatch(rf"pr-{pr}-[0-9a-f]{{12}}\.json", path.name):
            continue
        record = _load_approval(path, repo, pr, None, transaction=True, allow_expired=True)
        if record.get("source") == "autonomy-policy" and record.get("intent") is not None:
            used = max(used, record["budget_used"])
    return used


@contextmanager
def _split_budget_lock(repo: str, pr: int) -> Iterator[None]:
    """Serialize sibling reservations through publication using their original's split lock.

    Local records suffice: an unrecorded replacement is refused by the budget
    check inside the lock, and a user's restart needs no lineage at all.
    """
    try:
        found = _split_origin(repo, pr, confirm=False)
    except SplitError as exc:
        raise ApprovalError(f"cannot read split lineage for {repo}#{pr}: {exc}") from exc
    if found is None:
        yield
    else:
        with _approval_lock(_split_target(repo, found[0]["pr"])):
            yield


def _profile_command(args: list[str]) -> subprocess.CompletedProcess[str]:
    helper = profile_helper()
    if not helper.is_file():
        raise UsageError(f"the review profile helper is missing at {helper}; sync this checkout")
    try:
        return subprocess.run([sys.executable, "-I", str(helper), *args],
                              capture_output=True, text=True, timeout=60, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise UsageError(f"review profile helper failed: {exc}") from exc


def _profile_order(tier: str, repo: str) -> list[str]:
    result = _profile_command(["order", "--tier", tier, "--repo", repo])
    if result.returncode != 0:
        detail = result.stderr.strip() or f"exit {result.returncode}"
        raise UsageError(f"review-profile.py order --tier {tier} failed: {detail}")
    order = [engine for engine in result.stdout.strip().split(",") if engine]
    if any(engine not in ENGINES for engine in order):
        raise UsageError(f"review-profile.py order --tier {tier} named an unknown engine")
    return order


def _resolves_as_worker(engine: str, repo: str) -> bool:
    """True when the profile lets this engine work: available, with worker settings.

    False only for the helper's own answer that it cannot: unavailable (exit 1)
    or missing worker settings (exit 3 with a report). An unreadable or absent
    profile, or a crash, says nothing about the engine and raises.
    """
    result = _profile_command(["resolve", "--engine", engine, "--role", "worker", "--repo", repo])
    if result.returncode == 0:
        return True
    answered = "review profile:" in result.stderr
    if answered and (result.returncode == 1 or (result.returncode == 3 and result.stdout.strip())):
        return False
    detail = result.stderr.strip() or f"exit {result.returncode}"
    raise UsageError(f"review-profile.py resolve --engine {engine} --role worker failed: {detail}")


def resolve_author(repo: str, author: str | None, trailer_engines: list[str], tier: str,
                   builds_engines: Callable[[], list[str] | None],
                   *, exclude_author: bool | Callable[[], bool] = False) -> dict[str, Any]:
    """Decide the PR's author engine and its reviewers.

    Explicit `--author` wins, then exactly one trailer engine. Without either,
    only protected full auto without the `author` stop infers one; otherwise the
    caller asks for `--author` exactly as before. By default (`exclude_author`
    false) all configured engines remain in `reviewers`; when `exclude_author`
    is true, the author engine is omitted. An order without a non-author
    engine refuses in both modes.
    """
    flat_repo(repo)
    named = sorted(set(trailer_engines))
    result: dict[str, Any] = {"repo": repo, "tier": tier, "trailer_engines": named}
    if author is not None:
        result.update(author=author, author_source="flag", independence="declared")
    elif len(named) == 1:
        result.update(author=named[0], author_source="trailer", independence="declared")
    else:
        evidence = "no engine" if not named else f"{len(named)} engines ({', '.join(named)})"
        policy = _policy_report()
        stops = policy.get("stops")
        if not (policy.get("protected") is True and policy.get("mode") == "full"
                and policy.get("launch_blocked") is False and isinstance(stops, list)):
            # Once protected and unblocked, `reason` holds the authentication result, not why full auto is off.
            manual = (policy.get("protected") is True and policy.get("launch_blocked") is False
                      and policy.get("mode") == "manual")
            cause = "the policy mode is manual" if manual else policy.get("reason") or "policy not protected full"
            raise AuthorError("needs-author", f"the commit trailers name {evidence} and full auto does not apply"
                              f" ({cause}); pass --author")
        if "author" in stops:
            raise AuthorError("needs-author", f"the commit trailers name {evidence} and the autonomy policy"
                              " reserves authorship for you (author stop); pass --author")
        configured = builds_engines()
        basis = "builds.engines" if configured else "review-profile order --tier lean"
        candidates = configured if configured else _profile_order("lean", repo)
        inferred = next((engine for engine in candidates if _resolves_as_worker(engine, repo)), None)
        if inferred is None:
            raise AuthorError("no-worker", f"no engine in {basis} ({', '.join(candidates) or 'empty'}) resolves"
                              " as an available worker; pass --author")
        result.update(author=inferred, author_source="inferred", independence="unverified",
                      inferred_from=basis, policy_sha256=policy.get("policy_sha256"),
                      evidence=f"the commit trailers name {evidence}")
    should_exclude = exclude_author() if callable(exclude_author) else bool(exclude_author)
    order = _profile_order(tier, repo)
    reviewers = [engine for engine in order if engine != result["author"]] if should_exclude else list(order)
    if all(engine == result["author"] for engine in order):
        raise AuthorError("no-reviewer", f"no engine in the {tier} review order is independent of"
                          f" the author {result['author']} ({result['author_source']})")
    result["exclude_author"] = should_exclude
    result["reviewers"] = reviewers
    return result


def record_policy_restart(repo: str, pr: int, head: str, scope_decision: str | None = None,
                          declined_engine: str | None = None) -> dict[str, Any]:
    """Record one automatic restart. With `declined_engine`, first end the active run it declined.

    Every guard passes before the run ends, then again on the ended run, so a
    refusal leaves the run active and blocked. A retry resumes after either step.
    """
    target = _approval_target(repo, pr, head)
    if scope_decision not in (None, "keep"):
        raise UsageError("split must finish before starting replacement PR runs")
    with _approval_lock(target):
        prior = None
        if target.exists():
            prior = _load_approval(target, repo, pr, head, transaction=True)
            if prior.get("used") is None:
                raise ApprovalError("restart record already exists; resume it instead of replacing it")
        if declined_engine is not None:
            planned = _automatic_restart_gate(repo, pr, head, scope_decision=scope_decision,
                                              declined_engine=declined_engine, ending=True)
            _end_declined_run(repo, pr, head, planned["ended_run_id"])
        values = _automatic_restart_gate(repo, pr, head, scope_decision=scope_decision,
                                         declined_engine=declined_engine)
        if declined_engine is not None and values != planned:
            raise ApprovalError("policy or run changed while the declined run was ending")
        if prior is not None:
            archive = target.with_name(f"{target.stem}.{prior['id']}.used.json")
            _write_approval(archive, prior)
        created = _now()
        record = {"version": APPROVAL_VERSION, "id": secrets.token_hex(8), "repo": repo, "pr": pr,
                  "head": head, "deep": False, "scope_decision": scope_decision, "created": _iso(created),
                  "expires": _iso(created + timedelta(hours=4)), "used": None, **values}
        _write_approval(target, record)
        return {"path": str(target), **record}

APPROVAL_VERSION = 1
APPROVAL_MAX_TTL_HOURS = 72
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
APPROVAL_ID_RE = re.compile(r"^[0-9a-f]{16}$")


def approvals_dir(repo: str) -> Path:
    """User-owned, outside any checkout, under $XDG_CONFIG_HOME/activeloom."""
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "activeloom" / "herd-approvals" / flat_repo(repo)


def _approval_target(repo: str, pr: int, head: str) -> Path:
    if pr < 1:
        raise UsageError("--pr must be positive")
    if not SHA_RE.match(head):
        raise UsageError("--head must be a full 40-character lowercase SHA")
    return approvals_dir(repo) / f"pr-{pr}-{head[:12]}.json"


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def _iso(moment: datetime) -> str:
    return moment.isoformat().replace("+00:00", "Z")


def _horch_event_inboxes(repo: str) -> list[Path]:
    """Return existing private `events/` inbox directories under horch state for `repo`."""
    cache = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    horch_root = cache / "activeloom-herd" / flat_repo(repo) / "horch"
    try:
        if not horch_root.is_dir() or horch_root.is_symlink():
            return []
        entries = sorted(horch_root.iterdir())
    except OSError:
        return []
    inboxes: list[Path] = []
    for workspace_dir in entries:
        inbox = workspace_dir / "events"
        # Before Python 3.14, is_dir() and is_symlink() raise on an unreadable parent.
        try:
            if workspace_dir.is_symlink() or not workspace_dir.is_dir():
                continue
            info = inbox.lstat()
        except OSError:
            continue
        if stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and not (info.st_mode & 0o077):
            inboxes.append(inbox)
    return inboxes


def _emit_approval_event(repo: str, pr: int, head: str, approval_id: str, outcome: str) -> list[str]:
    """Best-effort wakeable event to every active horch completion-events inbox for `repo`."""
    inboxes = _horch_event_inboxes(repo)
    if not inboxes:
        return []
    helper_path = Path(__file__).resolve().parents[2] / "horch" / "scripts" / "completion-events.py"
    try:
        ce = _load_helper(helper_path)
        event = ce.build_event(
            kind="approval",
            repo=repo,
            outcome=outcome,
            pr=pr,
            head=head,
            run_id=approval_id,
            source="herd-config",
        )
    except Exception as exc:
        _warn_not_notified(len(inboxes), len(inboxes), exc)
        return []
    notified: list[str] = []
    failure: Exception | None = None
    for inbox_path in inboxes:
        try:
            ce.Inbox(inbox_path).record(event)
            notified.append(str(inbox_path))
        except Exception as exc:
            failure = exc
    if failure is not None:
        _warn_not_notified(len(inboxes) - len(notified), len(inboxes), failure)
    return notified


def _warn_not_notified(missed: int, total: int, cause: Exception) -> None:
    print(f"warning: approval recorded, but {missed} of {total} horch inboxes were not notified "
          f"({type(cause).__name__}: {cause}); a running horch checks for it at its next poll", file=sys.stderr)


def approve_restart(
    repo: str,
    pr: int,
    head: str,
    ttl_hours: int,
    deep: bool,
    scope_decision: str | None,
    confirm: str,
) -> dict[str, Any]:
    if not 1 <= ttl_hours <= APPROVAL_MAX_TTL_HOURS:
        raise UsageError(f"--ttl-hours must be between 1 and {APPROVAL_MAX_TTL_HOURS}")
    if scope_decision == "split":
        raise UsageError("a split must be done before a restart; approve the new PR's head instead")
    if confirm.strip() != f"restart {pr}":
        raise UsageError("confirmation did not match; nothing written")
    with _approval_lock(_approval_target(repo, pr, head)):
        result = _approve_restart_locked(repo, pr, head, ttl_hours, deep, scope_decision, confirm)
    _emit_approval_event(repo, pr, head, result["id"], "restart-approved")
    return result


def _approve_restart_locked(
    repo: str, pr: int, head: str, ttl_hours: int, deep: bool,
    scope_decision: str | None, confirm: str,
) -> dict[str, Any]:
    target = _approval_target(repo, pr, head)
    created = _now()
    record = {
        "version": APPROVAL_VERSION,
        "id": secrets.token_hex(8),
        "repo": repo,
        "pr": pr,
        "head": head,
        "deep": deep,
        "scope_decision": scope_decision,
        "created": _iso(created),
        "expires": _iso(created + timedelta(hours=ttl_hours)),
        "used": None,
        "source": "user-approval",
        "policy_sha256": None,
        "ended_run_id": None,
        "ended_outcome": None,
        "budget_used": None,
    }
    _private_dir(target.parent)
    temporary = target.with_suffix(".tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        json.dump(record, handle, indent=2, sort_keys=True)
        handle.write("\n")
    os.replace(temporary, target)
    return {"path": str(target), **record}


def _load_approval(path: Path, repo: str, pr: int, head: str | None, *, transaction: bool = False,
                   allow_expired: bool = False) -> dict[str, Any]:
    try:
        info = path.lstat()
    except FileNotFoundError as exc:
        suffix = f" at {head[:12]}" if head is not None else ""
        raise ApprovalError(f"no restart approval for {repo}#{pr}{suffix}") from exc
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise ApprovalError(f"{path}: not a regular file owned and writable only by this user")
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ApprovalError(f"{path}: unreadable approval record") from exc
    if not isinstance(record, dict) or record.get("version") != APPROVAL_VERSION:
        raise ApprovalError(f"{path}: unknown approval record version")
    source = record.get("source", "user-approval")
    if source not in ("user-approval", "autonomy-policy"):
        raise ApprovalError("unknown restart source")
    if source == "autonomy-policy" and (
        not re.fullmatch(r"[0-9a-f]{64}", str(record.get("policy_sha256")))
        or not re.fullmatch(r"[0-9a-f]{64}", str(record.get("ended_run_id")))
        or record.get("ended_outcome") not in ("converged", "exhausted", "aborted")
        or type(record.get("budget_used")) is not int or record["budget_used"] < 1
        or record.get("deep") is not False
    ):
        raise ApprovalError("malformed policy restart record")
    if record.get("declined_engine") is not None and (
        source != "autonomy-policy" or record["declined_engine"] not in ENGINES or record["ended_outcome"] != "aborted"
    ):
        raise ApprovalError("malformed declined-engine restart record")
    if head is None:
        head = record.get("head")
        if not isinstance(head, str) or not SHA_RE.fullmatch(head):
            raise ApprovalError(f"{path}: malformed approval head")
        if path != _approval_target(repo, pr, head):
            raise ApprovalError(f"{path}: approval head does not match its filename")
    for field, expected in (("repo", repo), ("pr", pr), ("head", head)):
        if record.get(field) != expected:
            raise ApprovalError(f"approval {field} does not match: recorded {record.get(field)!r}")
    if record.get("used") is not None and not transaction:
        raise ApprovalError(f"approval {record.get('id')} was already used at {record['used']}")
    if record.get("intent") is not None and not transaction:
        raise ApprovalError("restart transaction pending; resume start-run with its original approval ID")
    intent = record.get("intent")
    if intent is not None and (
        not isinstance(intent, dict)
        or set(intent) != {"fingerprint", "run_id"}
        or any(not isinstance(intent[key], str) or not re.fullmatch(r"[0-9a-f]{64}", intent[key]) for key in intent)
    ):
        raise ApprovalError("malformed restart transaction")
    if (
        not isinstance(record.get("id"), str)
        or not APPROVAL_ID_RE.match(record["id"])
        or record.get("scope_decision") not in (None, "keep")
        or not isinstance(record.get("deep"), bool)
    ):
        raise ApprovalError(f"{path}: malformed approval record")
    created, expires = (_parse_moment(path, record.get(field)) for field in ("created", "expires"))
    now = _now()
    if created > now or expires <= created or expires - created > timedelta(hours=APPROVAL_MAX_TTL_HOURS):
        raise ApprovalError(f"{path}: approval times out of range")
    if expires <= now and not (transaction and record.get("intent")) and not allow_expired:
        raise ApprovalError(f"approval {record['id']} expired at {record['expires']}")
    return record


def _parse_moment(path: Path, value: Any) -> datetime:
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError as exc:
        raise ApprovalError(f"{path}: malformed timestamp") from exc
    if moment.tzinfo is None:
        raise ApprovalError(f"{path}: timestamp has no timezone")
    return moment


def check_restart(repo: str, pr: int, head: str) -> dict[str, Any]:
    target = _approval_target(repo, pr, head)
    return {"path": str(target), **_load_approval(target, repo, pr, head)}


def claim_restart(repo: str, pr: int, head: str) -> dict[str, Any]:
    """Legacy single-use claim, serialized with transactional startup."""
    target = _approval_target(repo, pr, head)
    with _approval_lock(target):
        return _claim_restart_locked(repo, pr, head)


@contextmanager
def _approval_lock(target: Path, error: Callable[[str], Exception] = ApprovalError) -> Iterator[None]:
    _private_dir(target.parent)
    descriptor = os.open(target.with_suffix(".lock"), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "a") as lock:
        info = os.fstat(lock.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise error(f"unsafe lock {target.with_suffix('.lock')}")
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _claim_restart_locked(repo: str, pr: int, head: str) -> dict[str, Any]:
    target = _approval_target(repo, pr, head)
    record = _load_approval(target, repo, pr, head)
    if record.get("source") == "autonomy-policy":
        raise ApprovalError("policy records require transactional start-run")
    used_path = target.with_name(f"{target.stem}.{record['id']}.used.json")
    try:
        os.rename(target, used_path)
    except FileNotFoundError as exc:
        raise ApprovalError(f"approval {record['id']} was claimed concurrently") from exc
    record["used"] = _iso(_now())
    descriptor = os.open(used_path, os.O_WRONLY | os.O_TRUNC)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        json.dump(record, handle, indent=2, sort_keys=True)
        handle.write("\n")
    return {"path": str(used_path), **record}


def _write_approval(path: Path, record: dict[str, Any]) -> None:
    """Replace a private transaction record durably while holding its lock."""
    descriptor, temporary = tempfile.mkstemp(prefix=".restart-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(record, handle, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(temporary).unlink(missing_ok=True)


def restart_transaction(repo: str, pr: int, head: str, approval_id: str, fingerprint: str, operation: Any) -> Any:
    """Run validated startup once; retain an exact intent after uncertain publication.

    The operation receives the approval and a reserve(run_id) callback. It must
    finish all read-only validation before reserve, and reconcile an existing
    run before publishing. A consumed record permits reconciliation only.
    """
    if not APPROVAL_ID_RE.fullmatch(approval_id):
        raise ApprovalError("invalid approval ID")
    target = _approval_target(repo, pr, head)
    with _split_budget_lock(repo, pr), _approval_lock(target):
        record = _load_approval(target, repo, pr, head, transaction=True)
        if record["id"] != approval_id:
            raise ApprovalError("approval ID changed")
        intent = record.get("intent")
        if intent is not None and (not isinstance(intent, dict) or intent.get("fingerprint") != fingerprint):
            raise ApprovalError("restart arguments differ from the reserved transaction")

        def reserve(run_id: str) -> None:
            if record.get("used") is not None:
                raise ApprovalError("approval already consumed; only existing-run reconciliation is allowed")
            if _parse_moment(target, record["expires"]) <= _now():
                raise ApprovalError("approval expired; only existing-run reconciliation is allowed")
            proposed = {"fingerprint": fingerprint, "run_id": run_id}
            if intent is not None and intent != proposed:
                raise ApprovalError("restart would create a different run")
            if record.get("source") == "autonomy-policy":
                _automatic_restart_gate(repo, pr, head, record)
            record["intent"] = proposed
            _write_approval(target, record)

        result = operation(record, reserve)
        if record.get("intent") is None:
            raise ApprovalError("startup did not reserve a run")
        record["used"] = record.get("used") or _iso(_now())
        _write_approval(target, record)
        return result


def _private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.chmod(0o700)


def _transition_target(repo: str, pr: int, head: str, run_comment_id: int,
                       supersedes: str | None = None) -> Path:
    _approval_target(repo, pr, head)
    if run_comment_id < 1:
        raise UsageError("--run-comment-id must be positive")
    if supersedes is not None and not re.fullmatch(r"[0-9a-f]{64}", supersedes):
        raise UsageError("--supersedes must be a full transition digest")
    # A chain can revisit a head. Preserve the original approval for reconciliation.
    suffix = "" if supersedes is None else f"-{supersedes}"
    return approvals_dir(repo) / f"transition-{pr}-{run_comment_id}-{head}{suffix}.json"


def transition_phrase(pr: int, run_comment_id: int, from_actor: str, to_actor: str, head: str,
                      supersedes: str | None = None) -> str:
    """The exact words the user types; a superseding approval names what it replaces."""
    phrase = f"transition {pr} {run_comment_id} {from_actor} to {to_actor} at {head}"
    return phrase if supersedes is None else f"{phrase} superseding {supersedes}"


def _transition_login_pattern() -> str:
    try:
        on_gitlab = _review_controller()._on_gitlab()
    except (OSError, subprocess.SubprocessError, ImportError, ApprovalError, RuntimeError):
        on_gitlab = False
    return r"[A-Za-z0-9_.][A-Za-z0-9_.-]{0,254}" if on_gitlab else r"[A-Za-z0-9][A-Za-z0-9-]{0,38}(?:\[bot\])?"


def _valid_transition_identity(login: str, run_id: Any, from_actor: Any, to_actor: Any) -> bool:
    return (isinstance(run_id, str) and re.fullmatch(r"[0-9a-f]{64}", run_id) is not None
            and all(isinstance(value, str) and re.fullmatch(login, value) for value in (from_actor, to_actor))
            and from_actor != to_actor)


def approve_transition(repo: str, pr: int, head: str, run_id: str, run_comment_id: int,
                       from_actor: str, to_actor: str, ttl_hours: int, confirm: str,
                       supersedes: str | None = None) -> dict[str, Any]:
    """Record only a human-approved ownership transition, never restart authority.

    `supersedes` names a published transition that no run has consumed yet and
    whose head the PR has since left; the ledger accepts the replacement only
    for that pending transition, its source run and its new owner.
    """
    target = _transition_target(repo, pr, head, run_comment_id, supersedes)
    if not _valid_transition_identity(_transition_login_pattern(), run_id, from_actor, to_actor):
        raise UsageError("invalid transition run or actors")
    if not 1 <= ttl_hours <= APPROVAL_MAX_TTL_HOURS:
        raise UsageError("transition TTL out of range")
    expected = transition_phrase(pr, run_comment_id, from_actor, to_actor, head, supersedes)
    if confirm.strip() != expected:
        raise UsageError("transition confirmation did not match; nothing written")
    now = _now()
    identifier = secrets.token_hex(8)
    binding = dict(version=1, approval_id=identifier, repo=repo, pr=pr, head=head,
                   run_id=run_id, run_comment_id=run_comment_id, from_actor=from_actor,
                   to_actor=to_actor, created=_iso(now), expires=_iso(now + timedelta(hours=ttl_hours)))
    if supersedes is not None:
        binding["supersedes"] = supersedes
    with _approval_lock(target):
        if target.exists() or target.is_symlink():
            scope = {key: binding[key] for key in ("repo", "pr", "head", "run_id", "run_comment_id", "from_actor", "to_actor")}
            previous = _load_transition(target, scope, allow_expired=True)
            if (previous["intent"] is not None or previous["used"] is not None or
                _parse_moment(target, previous["binding"]["expires"]) > now):
                raise ApprovalError("transition approval already exists; reconcile it instead of replacing it")
        record = dict(version=1, id=identifier, binding=binding, intent=None, used=None)
        _write_approval(target, record)
    _emit_approval_event(repo, pr, head, identifier, "transition-approved")
    return {"path": str(target), **record}


def check_transition(repo: str, pr: int, head: str, approval_id: str | None = None,
                     run_comment_id: int | None = None) -> dict[str, Any]:
    """Read-only: return a valid, unused, unexpired transition approval for `(repo, pr, head)`."""
    _approval_target(repo, pr, head)
    if approval_id is not None and not APPROVAL_ID_RE.fullmatch(approval_id):
        raise UsageError("invalid approval ID")
    if run_comment_id is not None and (
        isinstance(run_comment_id, bool) or not isinstance(run_comment_id, int) or run_comment_id < 1
    ):
        raise UsageError("--run-comment-id must be positive")
    directory = approvals_dir(repo)
    if not directory.is_dir() or directory.is_symlink():
        raise ApprovalError(f"no valid transition approval for {repo}#{pr} at {head[:12]}")
    matches: list[tuple[str, Path, dict[str, Any]]] = []
    pending_ids: list[str] = []
    scope = {"repo": repo, "pr": pr, "head": head}
    if run_comment_id is not None:
        scope["run_comment_id"] = run_comment_id
    login = _transition_login_pattern()
    for path in sorted(directory.glob(f"transition-{pr}-*-{head}*.json")):
        try:
            record = _load_transition(path, scope, approval_id)
        except ApprovalError:
            continue
        binding = record["binding"]
        if record["used"] is not None:
            continue
        if not _valid_transition_identity(login, binding["run_id"], binding["from_actor"], binding["to_actor"]):
            continue
        comment = binding["run_comment_id"]
        if isinstance(comment, bool) or not isinstance(comment, int) or comment < 1:
            continue
        if path != _transition_target(repo, pr, head, comment, binding.get("supersedes")):
            continue
        if record["intent"] is not None:
            pending_ids.append(record["id"])
            continue
        matches.append((binding["created"], path, record))
    if not matches:
        if pending_ids:
            raise ApprovalError(
                f"transition transaction pending ({', '.join(pending_ids)}); reconcile transition-run with its original approval ID"
            )
        raise ApprovalError(f"no valid transition approval for {repo}#{pr} at {head[:12]}")
    matches.sort(key=lambda entry: (entry[0], entry[1].name))
    _, target, record = matches[-1]
    return {"path": str(target), **record}


def _load_transition(target: Path, scope: dict[str, Any], approval_id: str | None = None,
                     *, allow_expired: bool = False) -> dict[str, Any]:
    """Validate a saved approval before consumption or human-authorized renewal."""
    try:
        info = target.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise ApprovalError("unsafe transition approval")
        record = json.loads(target.read_text())
    except (OSError, ValueError) as exc:
        raise ApprovalError("transition approval unavailable for this scope") from exc
    if (not isinstance(record, dict) or set(record) != {"version", "id", "binding", "intent", "used"} or
        record.get("version") != 1 or not isinstance(record.get("id"), str) or
        not APPROVAL_ID_RE.fullmatch(record["id"]) or
        (approval_id is not None and record["id"] != approval_id)):
        raise ApprovalError("transition approval ID or schema mismatch")
    binding = record.get("binding")
    binding_keys = {"version", "approval_id", "repo", "pr", "head", "run_id", "run_comment_id", "from_actor", "to_actor", "created", "expires"}
    if isinstance(binding, dict) and "supersedes" in binding:
        binding_keys.add("supersedes")
    if (not isinstance(binding, dict) or set(binding) != binding_keys or binding.get("version") != 1 or
        any(binding.get(key) != value for key, value in scope.items()) or binding.get("approval_id") != record["id"] or
        ("supersedes" in binding and not (isinstance(binding["supersedes"], str) and
                                          re.fullmatch(r"[0-9a-f]{64}", binding["supersedes"])))):
        raise ApprovalError("transition approval scope mismatch")
    if record.get("used") is not None:
        _parse_moment(target, record["used"])
        if record.get("intent") is None:
            raise ApprovalError("consumed transition has no publication intent")
    created = _parse_moment(target, binding.get("created"))
    expires = _parse_moment(target, binding.get("expires"))
    if created > _now() or expires <= created or expires - created > timedelta(hours=APPROVAL_MAX_TTL_HOURS):
        raise ApprovalError("invalid transition approval lifetime")
    if expires <= _now() and not record.get("intent") and not allow_expired:
        raise ApprovalError("transition approval expired")
    intent = record.get("intent")
    if intent is not None and (not isinstance(intent, str) or not re.fullmatch(r"[0-9a-f]{64}", intent)):
        raise ApprovalError("malformed transition intent")
    return record


def transition_transaction(scope: dict[str, Any], approval_id: str, operation: Any) -> Any:
    """Reserve once before publication; uncertain or consumed attempts only reconcile."""
    target = _transition_target(scope["repo"], scope["pr"], scope["head"], scope["run_comment_id"],
                                scope.get("supersedes"))
    with _approval_lock(target):
        record = _load_transition(target, scope, approval_id)
        binding = record["binding"]
        expires = _parse_moment(target, binding["expires"])
        intent = record["intent"]

        def reserve(identifier: str) -> None:
            if record.get("used") or expires <= _now():
                raise ApprovalError("consumed or expired transition may only reconcile an existing marker")
            if intent is not None and intent != identifier:
                raise ApprovalError("transition intent changed")
            record["intent"] = identifier
            _write_approval(target, record)

        result = operation(binding, reserve)
        if record.get("intent") is None:
            raise ApprovalError("transition was not reserved")
        record["used"] = record.get("used") or _iso(_now())
        _write_approval(target, record)
        return result


# --- scope splits ---------------------------------------------------------------------


class SplitError(Exception):
    """A split record operation was refused; nothing was written.

    `reason` is the machine-readable refusal the skills route on: `no-record`,
    `head-changed`, `replacement`, `recorded` (a different branch or PR is
    already recorded for that partition), `scope-mismatch` (the plan or head
    disagrees with the live PR), `restart-pending` (a restart record for this
    head is unused or reserved, or the run is no longer ended: follow the
    restart instead), `budget-spent` (the original's automatic restart budget
    is spent, and a split full auto chose would be charged one more),
    `policy-denied` (a split full auto chose fails another automatic-restart
    guard or a stop), `lineage-unrecorded` (GitHub marks the PR as a
    replacement no local split record names) or `refused` for everything
    else, which blocks.
    """

    def __init__(self, message: str, reason: str = "refused") -> None:
        super().__init__(message)
        self.reason = reason


SPLIT_VERSION = 1
SPLIT_AUTHORITIES = ("user", "policy")
PARTITION_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
# A replacement PR's body names its original and partition, so lineage survives a missing local record.
# Only a marker on a line of its own counts, so prose quoting an example is not read as lineage.
SPLIT_MARKER_RE = re.compile(r"^[ \t]*<!--[ \t]*activeloom-split:[ \t]*original=(?P<original>[1-9][0-9]*)[ \t]+"
                             r"partition=(?P<partition>[a-z0-9][a-z0-9-]{0,31})[ \t]*-->[ \t]*\r?$", re.MULTILINE)


def split_marker(original: int, partition: str) -> str:
    return f"<!-- activeloom-split: original={original} partition={partition} -->"


def splits_dir(repo: str) -> Path:
    """User-owned split records, beside restart approvals and outside any checkout."""
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "activeloom" / "herd-splits" / flat_repo(repo)


def _split_target(repo: str, pr: int) -> Path:
    if pr < 1:
        raise UsageError("--pr must be positive")
    return splits_dir(repo) / f"pr-{pr}.json"


def _split_lock(target: Path) -> Any:
    return _approval_lock(target, SplitError)


def _valid_split_record(record: Any) -> bool:
    if not isinstance(record, dict) or not _is_text(record.get("repo")) or not _is_text(record.get("head")):
        return False
    if type(record.get("pr")) is not int or record["pr"] < 1 or not SHA_RE.fullmatch(record["head"]):
        return False
    # Every nullable key must be present: later reads index it directly.
    if "superseded" not in record or (record["superseded"] is not None and not _is_text(record["superseded"])):
        return False
    # Records written before `chosen_by` existed were charged as policy splits.
    chosen_by = record.get("chosen_by", "policy")
    if chosen_by not in SPLIT_AUTHORITIES or not _is_text(record.get("base")):
        return False
    minimum_charge = 0 if chosen_by == "user" else 1
    if type(record.get("budget_used")) is not int or record["budget_used"] < minimum_charge:
        return False
    paths, parts = record.get("paths"), record.get("partitions")
    if not isinstance(paths, list) or not all(_is_text(path) for path in paths) or not isinstance(parts, list):
        return False
    for part in parts:
        if (not isinstance(part, dict) or not _is_text(part.get("id")) or not isinstance(part.get("paths"), list)
                or "branch" not in part or "replacement_pr" not in part
                or not (part.get("branch") is None or _is_text(part["branch"]))
                or not (part.get("replacement_pr") is None or type(part["replacement_pr"]) is int)):
            return False
    return True


def _read_split(path: Path) -> dict[str, Any] | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise SplitError(f"{path}: not a regular file owned and writable only by this user")
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SplitError(f"{path}: unreadable split record") from exc
    if not isinstance(record, dict) or record.get("version") != SPLIT_VERSION:
        raise SplitError(f"{path}: unknown split record version")
    if not _valid_split_record(record):
        raise SplitError(f"{path}: malformed split record; repair or remove it")
    return record


def _split_paths(value: Any, where: str) -> list[str]:
    if not isinstance(value, list) or not value or any(not _is_text(item) or not item.strip() for item in value):
        raise SplitError(f"{where}: a non-empty list of paths is required")
    if len(set(value)) != len(value):
        raise SplitError(f"{where}: duplicate path")
    return sorted(value)


def _validate_plan(plan: Any) -> tuple[list[str], list[dict[str, Any]]]:
    if not isinstance(plan, dict) or set(plan) != {"paths", "partitions"}:
        raise SplitError("plan must be an object with exactly paths and partitions")
    paths = _split_paths(plan["paths"], "plan.paths")
    raw = plan["partitions"]
    if not isinstance(raw, list) or len(raw) < 2:
        raise SplitError("a split needs at least two partitions")
    partitions: list[dict[str, Any]] = []
    owner: dict[str, str] = {}
    for index, item in enumerate(raw):
        where = f"plan.partitions[{index}]"
        if not isinstance(item, dict) or set(item) != {"id", "paths"}:
            raise SplitError(f"{where}: needs exactly id and paths")
        if not _is_text(item["id"]) or not PARTITION_RE.fullmatch(item["id"]):
            raise SplitError(f"{where}: id must be a short lowercase slug")
        if any(entry["id"] == item["id"] for entry in partitions):
            raise SplitError(f"{where}: duplicate partition id {item['id']!r}")
        own = _split_paths(item["paths"], where)
        for path in own:
            if path not in paths:
                raise SplitError(f"{where}: {path!r} is not in the original PR")
            if path in owner:
                raise SplitError(f"{where}: {path!r} is already in partition {owner[path]!r}")
            owner[path] = item["id"]
        partitions.append({"id": item["id"], "paths": own, "branch": None, "replacement_pr": None})
    missing = [path for path in paths if path not in owner]
    if missing:
        raise SplitError(f"original scope not accounted for: {', '.join(missing)}")
    return paths, partitions


GITHUB_READ_ATTEMPTS = 3


def _github_read(read: Callable[[Any], Any], what: str) -> Any:
    """Retry a transient GitHub read a few times before refusing."""
    controller = _review_controller()
    for attempt in range(GITHUB_READ_ATTEMPTS):
        try:
            return read(controller)
        except controller.HandoffError as exc:
            if attempt + 1 == GITHUB_READ_ATTEMPTS:
                raise SplitError(f"cannot read {what} from GitHub: {exc}") from exc
            time.sleep(2 ** attempt)
    raise AssertionError("unreachable")


def _same_repository(info: Any, repo: str) -> bool:
    """A PR whose head and base are both this repository, never a fork."""
    if not isinstance(info, dict):
        return False
    names = [((info.get(side) or {}).get("repo") or {}).get("full_name") for side in ("head", "base")]
    return all(_is_text(name) and name.lower() == repo.lower() for name in names)


def _changed_paths(info: Any, rows: list[Any]) -> list[str] | None:
    """Every path a PR changes, a rename's old path included; None when GitHub's list is incomplete."""
    names = [row.get("filename") if isinstance(row, dict) else None for row in rows]
    # A rename's old path is part of the change: some partition must carry its deletion.
    previous = [row.get("previous_filename") for row in rows
                if isinstance(row, dict) and row.get("status") == "renamed" and row.get("previous_filename") is not None]
    if (not isinstance(info, dict) or not all(_is_text(name) for name in names + previous)
            or info.get("changed_files") != len(set(names))):
        return None
    return sorted(set(names) | set(previous))


def _split_info(controller: Any, repo: str, pr: int) -> dict[str, Any]:
    """Normalize the MR fields used by the split lineage and replacement checks."""
    if not controller._on_gitlab():
        return controller._json_output(["api", f"repos/{repo}/pulls/{pr}"])
    view = controller._ledger_json(["mr-view", "--repo", repo, "--pr", str(pr)])
    if (not isinstance(view, dict) or view.get("iid") != pr or "description" not in view
            or view.get("state") not in ("OPEN", "MERGED", "CLOSED", "LOCKED")):
        raise SplitError("incomplete GitLab merge request for split checks")
    count = view.get("changesCount")
    return {
        "number": pr, "body": view["description"], "draft": view.get("draft"),
        "state": "open" if view["state"] == "OPEN" else "closed",
        "merged": view["state"] == "MERGED",
        "head": {"ref": view.get("headRef"), "sha": view.get("head"),
                 "repo": {"full_name": repo if view.get("crossProject") is False else None}},
        "base": {"ref": view.get("baseRef"), "repo": {"full_name": repo}},
        "changed_files": int(count) if isinstance(count, str) and count.isdecimal() else None,
    }


def _split_files(controller: Any, repo: str, pr: int) -> list[Any]:
    if not controller._on_gitlab():
        return controller._flatten_pages(
            controller._json_output(["api", "--paginate", "--slurp", f"repos/{repo}/pulls/{pr}/files?per_page=100"]),
            "PR-file",
        )
    scope = controller._ledger_json(["mr-scope-inputs", "--repo", repo, "--pr", str(pr)])
    files = scope.get("files") if isinstance(scope, dict) else None
    if not isinstance(files, list) or not all(isinstance(row, dict) for row in files):
        raise SplitError("incomplete GitLab file list for split checks")
    return [{"filename": row.get("path"), "previous_filename": row.get("previousPath"),
             "status": "renamed" if "previousPath" in row else "modified"} for row in files]


def _live_pr_scope(repo: str, pr: int) -> tuple[str, list[str], str]:
    """The open change's live head, complete changed-file list and base branch."""
    info, rows = _github_read(lambda controller: (
        _split_info(controller, repo, pr), _split_files(controller, repo, pr),
    ), f"{repo}#{pr}")
    head = (info.get("head") or {}).get("sha") if isinstance(info, dict) else None
    base = (info.get("base") or {}).get("ref") if isinstance(info, dict) else None
    paths = _changed_paths(info, rows)
    if (paths is None or info.get("state") != "open" or not _is_text(head) or not _is_text(base)):
        raise SplitError(f"{repo}#{pr}: GitHub returned an incomplete or closed PR")
    if not _same_repository(info, repo):
        # Partitions become same-repository branches with first-party CI and folder trust.
        raise SplitError(f"{repo}#{pr} has a head outside {repo}; a fork PR is never split automatically")
    return head, paths, base


def _split_records(repo: str) -> list[dict[str, Any]]:
    directory = splits_dir(repo)
    if not directory.is_dir():
        return []
    return [record for path in sorted(directory.glob("pr-*.json")) if (record := _read_split(path)) is not None]


def _split_origin(repo: str, pr: int, *, confirm: bool = True) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """The split record that created `pr` as a replacement, and its partition, if any.

    With `confirm`, `None` only when GitHub also shows no sign that `pr` is a
    replacement; without it, local records alone.
    """
    records = _split_records(repo)
    for record in records:
        for part in record["partitions"]:
            if part["replacement_pr"] == pr:
                return record, part
    if confirm:
        _refuse_unrecorded_lineage(repo, pr, records)
    return None


def _refuse_unrecorded_lineage(repo: str, pr: int, records: list[dict[str, Any]]) -> None:
    """Fail closed when GitHub shows `pr` is a replacement that no local split record names.

    A split marker in its body, or a head branch some record holds for a
    partition, marks a replacement whose record is missing, not yet updated, or
    on another machine. Treating it as an ordinary PR would give it a fresh
    budget, let it be split again and drop its original's findings.
    """
    info = _github_read(lambda controller: _split_info(controller, repo, pr),
                        f"{repo}#{pr}")
    if not isinstance(info, dict) or info.get("number") != pr:
        raise SplitError(f"GitHub returned no PR {repo}#{pr}; cannot confirm its split lineage")
    body, head = info.get("body"), info.get("head")
    if ("body" not in info or (body is not None and not isinstance(body, str))
            or not isinstance(head, dict) or not _is_text(head.get("ref"))):
        raise SplitError(f"GitHub returned an incomplete PR {repo}#{pr}; cannot confirm its split lineage")
    branch = head["ref"]
    marker = SPLIT_MARKER_RE.search(body or "")
    if marker is not None:
        raise SplitError(f"{repo}#{pr} carries a split marker for partition {marker['partition']!r} of"
                         f" #{marker['original']}, but no local split record names it as a replacement;"
                         " restore that record or record the PR with split-record before continuing; if this PR"
                         " is no replacement, remove the marker line from its body",
                         "lineage-unrecorded")
    for record in records:
        for part in record["partitions"]:
            if part["branch"] == branch:
                head_repo = head.get("repo")
                if not isinstance(head_repo, dict) or not _is_text(head_repo.get("full_name")):
                    raise SplitError(f"cannot confirm the repository for partition branch {branch!r} on {repo}#{pr}")
                if head_repo["full_name"].lower() != repo.lower():
                    return
                raise SplitError(f"{repo}#{pr} is on branch {branch!r}, recorded for partition {part['id']!r} of"
                                 f" #{record['pr']}, but that record names no replacement PR for it;"
                                 " record the PR with split-record before continuing", "lineage-unrecorded")


def _split_lineage(repo: str, pr: int) -> int | None:
    """The original PR whose split created `pr` as a replacement, if any."""
    found = _split_origin(repo, pr)
    return int(found[0]["pr"]) if found else None


def split_summary(record: dict[str, Any]) -> dict[str, Any]:
    parts = record["partitions"]
    return {
        **record,
        "needs_branch": [part["id"] for part in parts if part["branch"] is None],
        "needs_pr": [part["id"] for part in parts if part["replacement_pr"] is None],
        "accounted": all(part["replacement_pr"] is not None for part in parts),
    }


def _head_changed(repo: str, pr: int, target: Path, recorded: str, observed: str) -> SplitError:
    return SplitError(f"original head changed for {repo}#{pr}; stop and reconcile the recorded split before continuing"
                      f" (record {target}, recorded head {recorded}, observed head {observed})", "head-changed")


def _require_no_restart(repo: str, pr: int, head: str) -> dict[str, Any]:
    """Refuse a new split while a restart for this head is pending or its run is live.

    Returns the original's restart inventory, its automatic restart count
    checked. The caller holds the head's restart lock.
    """
    target = _approval_target(repo, pr, head)
    if target.exists() or target.is_symlink():
        try:
            record = _load_approval(target, repo, pr, head, transaction=True, allow_expired=True)
        except ApprovalError as exc:
            raise SplitError(f"unreadable restart record for {repo}#{pr}: {exc}") from exc
        live = _parse_moment(target, record["expires"]) > _now()
        if record.get("used") is None and (record.get("intent") is not None or live):
            raise SplitError(f"{repo}#{pr} has a pending restart record at {head[:12]}; follow the restart, not a split",
                             "restart-pending")
    try:
        inventory = _restart_inventory(repo, pr, head)
    except ApprovalError as exc:
        raise SplitError(f"cannot confirm {repo}#{pr}'s run ended: {exc}") from exc
    if inventory["state"] != "ended":
        raise SplitError(f"{repo}#{pr}'s review run is {inventory['state']}, not ended; follow that run, not a split",
                         "restart-pending")
    used = inventory.get("budget_used")
    if type(used) is not int or used < 0:
        raise SplitError(f"cannot read {repo}#{pr}'s automatic restart budget")
    return inventory


def _split_charge(repo: str, pr: int, head: str, inventory: dict[str, Any], chosen_by: str) -> int:
    """The original's automatic restart count once this split is recorded.

    A split the user chose is the user's authority: it passes no policy guard
    and draws nothing from the automatic budget. A split full auto chose is
    charged as one automatic restart and passes every guard an automatic
    restart does, failing closed when the policy is unreadable.
    """
    used = inventory["budget_used"]
    if chosen_by == "user":
        return used
    policy = _policy_report()
    stops = policy.get("stops")
    if (not policy.get("protected") or policy.get("mode") != "full" or policy.get("launch_blocked") is not False
            or not isinstance(stops, list)):
        raise SplitError(f"full auto cannot split {repo}#{pr}: {policy.get('reason') or 'policy unavailable'}",
                         "policy-denied")
    for stop in ("restart", "scope-decision"):
        if stop in stops:
            raise SplitError(f"full auto cannot split {repo}#{pr}: {stop} stop; alert the user, who decides this PR's scope",
                             "policy-denied")
    latest, end = inventory.get("latest"), inventory.get("end")
    if latest is None or not isinstance(end, dict):
        raise SplitError(f"full auto cannot split {repo}#{pr}: it needs an authenticated ended run", "policy-denied")
    if end.get("outcome") == "exhausted":
        if end.get("uncovered_lenses"):
            lenses = ", ".join(end["uncovered_lenses"])
            raise SplitError(f"full auto cannot split {repo}#{pr}: the ended run exhausted with uncovered declined"
                             f" lenses ({lenses}); explicit user approval is required", "policy-denied")
        if end.get("head") == head:
            raise SplitError(f"full auto cannot split {repo}#{pr}: exhausted head is unchanged", "policy-denied")
        if "restart-after-exhausted" in stops:
            raise SplitError(f"full auto cannot split {repo}#{pr}: restart-after-exhausted stop", "policy-denied")
    budget = policy.get("restart_budget")
    if type(budget) is not int:
        raise SplitError(f"full auto cannot split {repo}#{pr}: restart budget unreadable", "policy-denied")
    if used >= budget:
        raise SplitError(f"automatic restart budget spent for {repo}#{pr}: {used}/{budget} used;"
                         " a split full auto chooses is charged as one more, so it needs the user", "budget-spent")
    return used + 1


def split_plan(repo: str, pr: int, head: str, plan: Any, chosen_by: str) -> dict[str, Any]:
    """Persist a split partition plan once; an identical replan resumes it.

    A new plan must cover exactly the live PR's changed files at the live head.
    `chosen_by` says whose split it is: `user` (typed by the user) or `policy`
    (chosen by full auto, so every automatic-restart guard applies).
    """
    if not SHA_RE.fullmatch(head):
        raise UsageError("--head must be a full 40-character lowercase SHA")
    if chosen_by not in SPLIT_AUTHORITIES:
        raise UsageError("--chosen-by must be user or policy")
    target = _split_target(repo, pr)
    paths, partitions = _validate_plan(plan)
    # Lock order: the head's restart lock, then the split lock. The restart gate
    # checks for a split record under the restart lock, so neither can land
    # between the other's check and its write.
    with _approval_lock(_approval_target(repo, pr, head), SplitError), _split_lock(target):
        origin = _split_lineage(repo, pr)
        if origin is not None:
            raise SplitError(f"{repo}#{pr} is a partition of the split of #{origin}; never split it again: keep it or alert",
                             "replacement")
        existing = _read_split(target)
        if existing is not None:
            if existing["head"] != head:
                raise _head_changed(repo, pr, target, existing["head"], head)
            same = (existing["paths"] == paths
                    and [(p["id"], p["paths"]) for p in existing["partitions"]]
                    == [(p["id"], p["paths"]) for p in partitions])
            if not same:
                raise SplitError(f"a different split of {repo}#{pr} is recorded at {head[:12]}; resume the recorded plan")
            return {"path": str(target), "resumed": True, **split_summary(existing)}
        live_head, live_paths, live_base = _live_pr_scope(repo, pr)
        if live_head != head:
            raise SplitError(f"{repo}#{pr} head is {live_head[:12]} on GitHub, not {head[:12]}", "scope-mismatch")
        if live_paths != paths:
            missing = sorted(set(live_paths) - set(paths))
            extra = sorted(set(paths) - set(live_paths))
            raise SplitError(f"plan.paths differ from {repo}#{pr}'s changed files: missing {missing}, extra {extra}",
                             "scope-mismatch")
        charged = _split_charge(repo, pr, head, _require_no_restart(repo, pr, head), chosen_by)
        record = {"version": SPLIT_VERSION, "repo": repo, "pr": pr, "head": head, "base": live_base,
                  "budget_used": charged, "chosen_by": chosen_by, "created": _iso(_now()),
                  "paths": paths, "partitions": partitions, "superseded": None}
        _write_approval(target, record)
        return {"path": str(target), "resumed": False, **split_summary(record)}


def _load_split(repo: str, pr: int, head: str) -> tuple[Path, dict[str, Any]]:
    if not SHA_RE.fullmatch(head):
        raise UsageError("--head must be a full 40-character lowercase SHA")
    target = _split_target(repo, pr)
    record = _read_split(target)
    if record is None:
        raise SplitError(f"no split record for {repo}#{pr}", "no-record")
    if record["repo"] != repo or record["pr"] != pr:
        raise SplitError(f"{target}: records {record['repo']}#{record['pr']}, not {repo}#{pr}; repair or remove it")
    if record["head"] != head:
        raise _head_changed(repo, pr, target, record["head"], head)
    return target, record


def split_status(repo: str, pr: int, head: str) -> dict[str, Any]:
    target, record = _load_split(repo, pr, head)
    return {"path": str(target), **split_summary(record)}


def split_origin(repo: str, pr: int) -> dict[str, Any]:
    """The original and partition a replacement PR carries; `no-record` when `pr` is no replacement."""
    _split_target(repo, pr)
    found = _split_origin(repo, pr)
    if found is None:
        raise SplitError(f"{repo}#{pr} is not a recorded replacement partition", "no-record")
    record, part = found
    return {"original_pr": record["pr"], "original_head": record["head"], "base": record["base"],
            "partition": part["id"], "paths": part["paths"], "budget_used": record["budget_used"]}


def split_record(repo: str, pr: int, head: str, partition: str, branch: str | None, replacement_pr: int | None) -> dict[str, Any]:
    """Record one partition's created branch or replacement PR; never overwrite a different one."""
    if branch is None and replacement_pr is None:
        raise UsageError("give --branch, --replacement-pr or both")
    if branch is not None and not BRANCH_RE.fullmatch(branch):
        raise UsageError(f"invalid branch {branch!r}")
    if replacement_pr is not None and (replacement_pr < 1 or replacement_pr == pr):
        raise UsageError("--replacement-pr must be a new positive PR number")
    with _split_lock(_split_target(repo, pr)):
        target, record = _load_split(repo, pr, head)
        if record["superseded"] is not None:
            raise SplitError("the original PR is already marked superseded")
        entry = next((part for part in record["partitions"] if part["id"] == partition), None)
        if entry is None:
            raise SplitError(f"no partition {partition!r} in the split of {repo}#{pr}")
        if replacement_pr is not None and (branch or entry["branch"]) is None:
            raise SplitError(f"record partition {partition!r}'s branch before its replacement PR")
        for key, value in (("branch", branch), ("replacement_pr", replacement_pr)):
            if value is None:
                continue
            if entry[key] is not None and entry[key] != value:
                raise SplitError(f"partition {partition!r} already has {key} {entry[key]!r}; resume it, never duplicate",
                                 "recorded")
            if any(part is not entry and part[key] == value for part in record["partitions"]):
                raise SplitError(f"{key} {value!r} already belongs to another partition")
        if replacement_pr is not None and entry["replacement_pr"] is None:
            other = _recorded_elsewhere(repo, pr, replacement_pr)
            if other is not None:
                raise SplitError(f"{repo}#{replacement_pr} is already recorded in the split of #{other}")
            _verify_replacement_pr(repo, replacement_pr, branch or entry["branch"], record["base"],
                                   marker=split_marker(pr, partition))
        for key, value in (("branch", branch), ("replacement_pr", replacement_pr)):
            if value is not None:
                entry[key] = value
        _write_approval(target, record)
        return {"path": str(target), **split_summary(record)}


def _verify_replacement_pr(repo: str, number: int, branch: str, base: str, *,
                           paths: list[str] | None = None, foreign: list[str] | None = None,
                           recorded: bool = False, marker: str | None = None) -> None:
    """Refuse a replacement PR that GitHub does not show as this partition's own draft.

    A `recorded` replacement, rechecked before the original is superseded, may
    since have been marked ready or merged, but never closed unmerged. With
    `paths`, its complete changed-file list must include every one of those
    paths and none of `foreign` (the other partitions' paths). Other paths, such
    as a test its own review added, are reviewed there and do not block. With
    `marker`, its body must carry that split marker and no other.
    """
    info = _github_read(lambda controller: _split_info(controller, repo, number),
                        f"{repo}#{number}")
    if not isinstance(info, dict) or info.get("number") != number:
        raise SplitError(f"GitHub returned no PR {repo}#{number}")
    if recorded:
        if info.get("state") != "open" and not (info.get("state") == "closed" and info.get("merged") is True):
            raise SplitError(f"replacement {repo}#{number} was closed without merging; its partition is not carried")
    elif info.get("state") != "open" or info.get("draft") is not True:
        raise SplitError(f"replacement {repo}#{number} is not an open draft PR")
    if not _same_repository(info, repo):
        raise SplitError(f"replacement {repo}#{number} has a head outside {repo}")
    if (info.get("head") or {}).get("ref") != branch:
        raise SplitError(f"replacement {repo}#{number} is not on the partition's branch {branch!r}")
    if (info.get("base") or {}).get("ref") != base:
        raise SplitError(f"replacement {repo}#{number} does not target the original's base branch {base!r}")
    if marker is not None:
        body = info.get("body") or ""
        found = [match.groupdict() for match in SPLIT_MARKER_RE.finditer(body)] if isinstance(body, str) else []
        if found != [match.groupdict() for match in SPLIT_MARKER_RE.finditer(marker)]:
            raise SplitError(f"replacement {repo}#{number}'s body must carry exactly this split marker: {marker}")
    if paths is None:
        return
    rows = _github_read(lambda controller: _split_files(controller, repo, number), f"{repo}#{number} files")
    changed = _changed_paths(info, rows)
    if changed is None:
        raise SplitError(f"replacement {repo}#{number}: GitHub returned an incomplete file list")
    missing = sorted(set(paths) - set(changed))
    taken = sorted(set(changed) & set(foreign or ()))
    if missing or taken:
        raise SplitError(f"replacement {repo}#{number} does not carry its partition alone: missing {missing},"
                         f" other partitions' paths {taken}", "scope-mismatch")


def _recorded_elsewhere(repo: str, pr: int, number: int) -> int | None:
    """Another split record that already names `number` as its original or a replacement."""
    directory = splits_dir(repo)
    for path in sorted(directory.glob("pr-*.json")) if directory.is_dir() else []:
        record = _read_split(path)
        if record is None or path == _split_target(repo, pr):
            continue
        if record["pr"] == number or any(part["replacement_pr"] == number for part in record["partitions"]):
            return int(record["pr"])
    return None


def split_supersede(repo: str, pr: int, head: str) -> dict[str, Any]:
    """Mark the original superseded, only once every partition has a live or merged replacement PR."""
    with _split_lock(_split_target(repo, pr)):
        target, record = _load_split(repo, pr, head)
        summary = split_summary(record)
        if not summary["accounted"]:
            raise SplitError("original scope not accounted for: partitions "
                             f"{', '.join(summary['needs_pr'])} have no replacement PR")
        if record["superseded"] is None:
            # The caller's --head may be stale: supersede only at the original's live head.
            live_head = _live_pr_scope(repo, pr)[0]
            if live_head != record["head"]:
                raise _head_changed(repo, pr, target, record["head"], live_head)
            for part in record["partitions"]:
                foreign = sorted(set(record["paths"]) - set(part["paths"]))
                _verify_replacement_pr(repo, part["replacement_pr"], part["branch"], record["base"],
                                       paths=part["paths"], foreign=foreign, recorded=True)
            record["superseded"] = _iso(_now())
            _write_approval(target, record)
        return {"path": str(target), **split_summary(record)}


# --- command line -------------------------------------------------------------------


# --- hgrill engine order ----------------------------------------------------------
#
# One versioned record per issue, `grill-order.json` in hgrill's state directory,
# holds the active chain's pin and the history of finished ones. The driver holds
# the issue lock around every write; a file lock beside the record guards the
# read-modify-write. The helper derives participants itself, so a driver cannot
# omit, add or reorder an engine. `uniform-v1` samples one permutation of the
# eligible engines uniformly per fresh chain; independent draws may repeat, so it
# promises no balance across chains.

GRILL_ORDER_VERSION = 1
GRILL_ORDER_FILE = "grill-order.json"
GRILL_POLICY = "uniform-v1"
GRILL_KINDS = ("grill", "product-grill")
GRILL_EXCLUSIONS = ("unavailable", "policy-ineligible")
# agy-check reasons that mean the check itself failed, not that the policy said no.
AGY_CHECK_FAILURES = ("helper-missing", "check-failed")
CHAIN_ID_RE = re.compile(r"^[0-9a-f]{32}$")

# Tests replace this with a deterministic source.
_GRILL_RANDOM: Any = secrets.SystemRandom()


def _grill_unavailable(repo: str) -> set[str]:
    """Engines the review profile marks unavailable; an unreadable answer blocks."""
    try:
        result = _profile_command(["show", "--repo", repo])
        report = json.loads(result.stdout) if result.returncode == 0 else None
    except (UsageError, ValueError) as exc:
        raise GrillOrderError("check-failed", f"review-profile.py show failed: {exc}") from exc
    if not isinstance(report, dict):
        detail = result.stderr.strip() or f"exit {result.returncode}"
        raise GrillOrderError("check-failed", f"review-profile.py show gave no readable answer: {detail}")
    engines = report.get("engines") if report.get("configured") else {}
    if not isinstance(engines, dict):
        raise GrillOrderError("check-failed", "review-profile.py show reported no engines")
    return {engine for engine, settings in engines.items()
            if isinstance(settings, dict) and settings.get("availability") == "unavailable"}


def _grill_agy_check() -> dict[str, Any]:
    """The agy policy's answer for an automated editing session, as `permissions` reports it."""
    entry = read_user(user_config_path())["config"]["engines"]["gemini"]
    return agy_check([*entry["launch_args"], *entry["permission_off_args"]])


def grill_participants(configured: list[str], repo: str) -> tuple[list[str], list[dict[str, str]]]:
    """Eligible engines in configured order, and each excluded one with its reason."""
    unavailable = _grill_unavailable(repo)
    eligible: list[str] = []
    excluded: list[dict[str, str]] = []
    for engine in configured:
        if engine in unavailable:
            excluded.append({"engine": engine, "reason": "unavailable"})
            continue
        if ENGINE_CLIS[engine] == "agy":
            check = _grill_agy_check()
            if not check["launch_permitted"]:
                if check["reason"] in AGY_CHECK_FAILURES:
                    raise GrillOrderError("check-failed", f"gemini eligibility could not be checked: {check['message']}")
                excluded.append({"engine": engine, "reason": "policy-ineligible", "detail": str(check["reason"])})
                continue
        eligible.append(engine)
    if len(eligible) < 2:
        raise GrillOrderError("too-few-engines", f"{len(eligible)} eligible grill engine(s); a chain needs two")
    return eligible, excluded


def grill_draw(eligible: list[str], mode: str) -> list[str]:
    """`fixed` keeps configured order; `random` picks one of every permutation uniformly."""
    if mode == "fixed":
        return list(eligible)
    orders = list(itertools.permutations(eligible))
    return list(orders[_GRILL_RANDOM.randrange(len(orders))])


def _grill_paths(repo: str, issue: int) -> tuple[Path, Path, Path]:
    if issue < 1:
        raise UsageError("--issue must be a positive issue number")
    resolved = state_paths(repo, "hgrill", f"issue-{issue}")
    state = Path(resolved["state"])
    return state / GRILL_ORDER_FILE, Path(resolved["lock"]), state / "state.md"


def _grill_require_lock(lock: Path) -> None:
    if not lock.is_dir():
        raise GrillOrderError("lock-not-held", f"take the issue lock first (lock --skill hgrill); {lock} is free")


@contextmanager
def _grill_file_lock(path: Path) -> Iterator[None]:
    _private_dir(path.parent)
    with open(path.parent / f".{path.name}.lock", "a", encoding="utf-8") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def _engine_list(value: Any) -> bool:
    return (isinstance(value, list) and all(engine in ENGINES for engine in value)
            and len(set(value)) == len(value))


def _valid_chain(chain: Any, status: tuple[str, ...]) -> bool:
    """A pin this helper wrote: participants add up and the policy matches the mode."""
    if not isinstance(chain, dict) or chain.get("status") not in status:
        return False
    config = chain.get("config")
    excluded = chain.get("excluded")
    order = chain.get("order")
    configured = chain.get("configured")
    if not (isinstance(chain.get("chain_id"), str) and CHAIN_ID_RE.match(chain["chain_id"])
            and chain.get("kind") in GRILL_KINDS and _is_text(chain.get("assigned_at"))
            and isinstance(config, dict) and _is_text(config.get("ref")) and _is_text(config.get("commit"))
            and _engine_list(configured) and _engine_list(order) and len(order) >= 2
            and isinstance(excluded, list)):
        return False
    if not all(isinstance(item, dict) and item.get("engine") in ENGINES and item.get("reason") in GRILL_EXCLUSIONS
               for item in excluded):
        return False
    out = [item["engine"] for item in excluded]
    if len(set(out)) != len(out) or set(out) & set(order) or set(out) | set(order) != set(configured):
        return False
    mode = chain.get("mode")
    if mode not in GRILL_ORDERS or chain.get("policy") != (GRILL_POLICY if mode == "random" else None):
        return False
    if mode == "fixed" and order != [engine for engine in configured if engine in order]:
        return False
    if chain["status"] == "completed":
        urls = chain.get("pass_urls")
        return (_is_text(chain.get("completed_at")) and isinstance(urls, list) and len(urls) == len(order)
                and all(_is_text(url) for url in urls))
    if chain["status"] == "abandoned":
        return _is_text(chain.get("abandoned_at"))
    return True


def _grill_load(path: Path) -> dict[str, Any]:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {"version": GRILL_ORDER_VERSION, "active": None, "history": []}
    except (OSError, UnicodeError) as exc:
        raise GrillOrderError("corrupt", f"cannot read {path}: {exc.__class__.__name__}") from exc
    try:
        record = json.loads(text)
    except ValueError:
        record = None
    if not (isinstance(record, dict) and type(record.get("version")) is int
            and record["version"] == GRILL_ORDER_VERSION and "active" in record
            and (record.get("active") is None or _valid_chain(record["active"], ("active",)))
            and isinstance(record.get("history"), list)
            and all(_valid_chain(chain, ("completed", "abandoned")) for chain in record["history"])):
        raise GrillOrderError("corrupt", f"{path} is not a grill order record this helper wrote; repair or move it")
    ids = [chain["chain_id"] for chain in record["history"]] + ([record["active"]["chain_id"]] if record["active"] else [])
    if len(set(ids)) != len(ids):
        raise GrillOrderError("corrupt", f"{path} repeats a chain id")
    return record


def _grill_urls(repo: str, issue: int, urls: list[str]) -> list[str]:
    prefix = f"https://github.com/{repo}/issues/{issue}#issuecomment-"
    pattern = re.compile(re.escape(prefix) + r"[0-9]+", re.IGNORECASE)
    for url in urls:
        if not pattern.fullmatch(url):
            raise UsageError(f"--pass-url must be a decision comment on {repo}#{issue}, got {url!r}")
    if len(set(urls)) != len(urls):
        raise UsageError("--pass-url repeats a link")
    return urls


def grill_assign(repo: str, issue: int, kind: str, loaded: dict[str, Any]) -> dict[str, Any]:
    """Pin a fresh chain's participants and order, persisted before it is returned."""
    path, lock, _ = _grill_paths(repo, issue)
    _grill_require_lock(lock)
    with _grill_file_lock(path):
        record = _grill_load(path)
        active = record["active"]
        if active is not None:
            raise GrillOrderError(
                "active-chain",
                f"chain {active['chain_id']} is unfinished; resume it (grill-lookup) or discard it "
                "(grill-complete --abandoned)",
            )
        grill = loaded["config"]["grill"]
        eligible, excluded = grill_participants(grill["engines"], repo)
        chain = {
            "chain_id": secrets.token_hex(16),
            "kind": kind,
            "status": "active",
            "assigned_at": _iso(_now()),
            "config": {"ref": loaded["source"]["ref"], "commit": loaded["source"]["commit"]},
            "configured": list(grill["engines"]),
            "excluded": excluded,
            "mode": grill["order"],
            "policy": GRILL_POLICY if grill["order"] == "random" else None,
            "order": grill_draw(eligible, grill["order"]),
        }
        record["active"] = chain
        _write_atomic(path, record)
    return chain


def _grill_legacy(state_md: Path, urls: list[str]) -> dict[str, Any]:
    """Recover one numbered local sequence. Issue links can confirm it but cannot select positions."""
    try:
        lines = state_md.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError as exc:
        raise GrillOrderError("no-chain", "no completed chain is recorded on this host; run the correction "
                              "where the chain ran") from exc
    except (OSError, UnicodeError) as exc:
        raise GrillOrderError("corrupt", f"cannot read {state_md}: {exc.__class__.__name__}") from exc
    passes = [(match[1], line) for line in lines if (match := re.search(r"\bpass\s+(\d+)\b", line, re.I))]
    if [number for number, _ in passes] != [str(n) for n in range(1, len(urls) + 1)]:
        raise GrillOrderError("ambiguous", "state.md must identify one complete numbered pass sequence")
    order: list[str] = []
    for (_, row), url in zip(passes, urls):
        link = re.compile(re.escape(url) + r"(?![0-9])", re.IGNORECASE)
        if not link.search(row) or row.lower().count("#issuecomment-") != 1:
            raise GrillOrderError("ambiguous", "state.md pass links do not match the supplied order")
        named = {engine for line in lines if link.search(line)
                 for engine in ENGINES if re.search(rf"\b{engine}\b", line, re.IGNORECASE)}
        if len(named) != 1:
            raise GrillOrderError("ambiguous", f"state.md does not tie {url} to exactly one engine")
        order.append(named.pop())
    if len(set(order)) != len(order) or len(order) < 2:
        raise GrillOrderError("ambiguous", "state.md's pass links do not name distinct engines")
    return {"legacy": True, "status": "completed", "order": order, "pass_urls": urls,
            "mode": None, "policy": None, "excluded": None}


def grill_lookup(repo: str, issue: int, completed: bool, urls: list[str]) -> dict[str, Any]:
    """Read-only. The active pin, or with `completed` the latest completed chain matching the pass links."""
    path, _, state_md = _grill_paths(repo, issue)
    record = _grill_load(path)
    if not completed:
        if urls:
            raise UsageError("--pass-url goes with --completed")
        return {"chain": record["active"]}
    if record["active"] is not None:
        raise GrillOrderError("active-chain", f"chain {record['active']['chain_id']} is unfinished; finish or "
                              "abandon it before an owner correction")
    if not urls:
        raise UsageError("--completed needs the assumptions block's original pass links, in order, as --pass-url")
    _grill_urls(repo, issue, urls)
    done = [chain for chain in record["history"] if chain["status"] == "completed"]
    if not done:
        return {"chain": _grill_legacy(state_md, urls)}
    chain = done[-1]
    if chain["pass_urls"] != urls:
        raise GrillOrderError("url-mismatch", f"the latest completed chain on this host ({chain['chain_id']}) "
                              "recorded other pass links than the assumptions block")
    return {"chain": chain}


def grill_complete(repo: str, issue: int, urls: list[str], abandoned: bool) -> dict[str, Any]:
    """Archive the active pin: completed with its pass links once, or abandoned."""
    path, lock, _ = _grill_paths(repo, issue)
    _grill_require_lock(lock)
    with _grill_file_lock(path):
        record = _grill_load(path)
        active = record["active"]
        if active is None:
            raise GrillOrderError("no-chain", "no active chain to complete")
        if abandoned:
            if urls:
                raise UsageError("--abandoned takes no --pass-url")
            chain = {**active, "status": "abandoned", "abandoned_at": _iso(_now())}
        else:
            _grill_urls(repo, issue, urls)
            if len(urls) != len(active["order"]):
                raise GrillOrderError("url-count", f"give one --pass-url per pass, in order: {len(active['order'])} "
                                      f"expected, {len(urls)} given")
            chain = {**active, "status": "completed", "completed_at": _iso(_now()), "pass_urls": list(urls)}
        record["history"].append(chain)
        record["active"] = None
        _write_atomic(path, record)
    return chain


def _emit(value: Any) -> None:
    print(json.dumps(value, indent=2, sort_keys=True))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)

    policy = commands.add_parser("policy", help="read-only protected policy and per-PR restart budgets")
    policy.add_argument("--repo")
    policy.add_argument("--pr", type=int, action="append")
    automatic = commands.add_parser("record-policy-restart", help="record one policy-authorized restart")
    automatic.add_argument("--repo", required=True)
    automatic.add_argument("--pr", type=int, required=True)
    automatic.add_argument("--head", required=True)
    automatic.add_argument("--scope-decision", choices=("keep",))
    automatic.add_argument("--declined-engine", choices=ENGINES,
                           help="end the active run this engine declined on policy grounds and restart without it")

    author = commands.add_parser("resolve-author", help="decide a PR's author engine: flag, trailer or inferred")
    author.add_argument("--repo", required=True)
    author.add_argument("--author", choices=ENGINES)
    author.add_argument("--trailer-engine", choices=ENGINES, action="append", default=[],
                        help="an engine the PR commits' Co-Authored-By trailers name; repeat for each")
    author.add_argument("--tier", choices=("lean", "deep"), default="lean")
    author.add_argument("--exclude-author", action=argparse.BooleanOptionalAction, default=None,
                        help="override review.exclude_author from repository config")

    validate = commands.add_parser("validate", help="validate a working-tree .activeloom-herd.json")
    validate.add_argument("file", nargs="?", default=REPO_FILE)

    def add_source(command: argparse.ArgumentParser) -> None:
        command.add_argument("--repo-dir", default=".", type=Path)
        command.add_argument("--remote", default="origin")
        command.add_argument("--default-branch")
        command.add_argument("--no-fetch", action="store_true")

    repo = commands.add_parser("repo", help="effective repository config from the integration branch")
    add_source(repo)

    assign = commands.add_parser("grill-assign", help="hgrill: pin a fresh chain's engines and order (issue lock held)")
    lookup = commands.add_parser("grill-lookup", help="hgrill: read-only, the active pin or the latest completed chain")
    complete = commands.add_parser("grill-complete", help="hgrill: archive the active pin (issue lock held)")
    for command in (assign, lookup, complete):
        command.add_argument("--repo", required=True)
        command.add_argument("--issue", required=True, type=int)
    assign.add_argument("--kind", required=True, choices=GRILL_KINDS)
    add_source(assign)
    lookup.add_argument("--completed", action="store_true",
                        help="the latest completed chain, checked against --pass-url (owner corrections)")
    for command in (lookup, complete):
        command.add_argument("--pass-url", action="append", default=[],
                             help="an original pass decision-comment link, in pass order; repeat for each")
    complete.add_argument("--abandoned", action="store_true", help="discard an unfinished chain instead")
    add_source(author)

    env = commands.add_parser("pane-env", help="environment entries for every pane herd opens")
    add_source(env)

    gate = commands.add_parser("gate-fix-paths", help="classify a gate fix's changed paths")
    add_source(gate)
    gate.add_argument("--base", required=True)
    gate.add_argument("--head", required=True)

    ux = commands.add_parser("ux-paths", help="changed paths matching manual_tests.ux_globs")
    add_source(ux)
    ux_from = ux.add_mutually_exclusive_group(required=True)
    ux_from.add_argument("--head", help="compare with --base (merge base) in the repository")
    ux_from.add_argument("--paths-file", type=Path, help="one changed path per line, e.g. from gh pr view --json files")
    ux.add_argument("--base")

    user = commands.add_parser("user", help="effective per-user config")
    user.add_argument("--path", type=Path)

    user_args = commands.add_parser("user-args", help="extra launch argv for one engine")
    user_args.add_argument("--engine", required=True, choices=ENGINES)
    user_args.add_argument("--read-only", action="store_true", help="omit permission-off arguments")
    user_args.add_argument(
        "--for-user",
        action="store_true",
        help="arguments for a user pass the user launches; skips the automated agy launch gate",
    )
    user_args.add_argument("--path", type=Path)

    pane_check = commands.add_parser("agy-pane-check", help="run in the target pane just before agent start")
    pane_check.add_argument("--launch-args-file", required=True, type=Path)
    pane_check.add_argument("--out", required=True, type=Path)
    session = commands.add_parser("agy-session", help="record the agy session a checked launch started")
    session.add_argument("--name", required=True)
    session.add_argument("--check", required=True, type=Path)
    session.add_argument("--launch-args-file", required=True, type=Path)
    session.add_argument("--record", required=True, type=Path)
    session.add_argument("--env", action="append", default=[], metavar="KEY=VALUE", help="each pane-env entry")
    agy_input = commands.add_parser("agy-input", help="send one prompt or key to an agy pane, only if still permitted")
    agy_input.add_argument("--record", required=True, type=Path)
    agy_input.add_argument("herdr_args", nargs=argparse.REMAINDER, metavar="-- prompt|send-keys NAME ...")

    permissions = commands.add_parser("permissions", help="what editing sessions will and won't be asked, per engine")
    permissions.add_argument("--engine", required=True, choices=ENGINES, action="append")
    permissions.add_argument("--path", type=Path)
    permissions.add_argument(
        "--shell",
        default=os.environ.get("SHELL") or "/bin/sh",
        help="shell whose aliases to read",
    )
    permissions.add_argument("--no-alias-check", action="store_true")

    automode = commands.add_parser(
        "claude-settings",
        help="Claude settings the herd needs when auto mode is in use",
    )
    automode.add_argument("--engine", required=True, choices=ENGINES, action="append")
    automode.add_argument("--path", type=Path)
    automode.add_argument(
        "--session-mode",
        help="this session's own Claude permission mode, if it is Claude Code",
    )
    automode.add_argument(
        "--project-dir",
        type=Path,
        help="checkout whose .claude/settings*.json also apply",
    )
    automode.add_argument("--draft", type=Path, help="where to write the draft settings file")
    automode.add_argument(
        "--read-only",
        action="store_true",
        help="every session this run starts is read-only, so permission_off_args are never passed",
    )


    paths = commands.add_parser("paths", help="create and print per-repository state paths")
    lock = commands.add_parser("lock", help="take a per-repository lock (exit 3 if held)")
    unlock = commands.add_parser("unlock", help="release a per-repository lock")
    for command in (paths, lock, unlock):
        command.add_argument("--repo", required=True)
        command.add_argument("--skill", required=True)
        command.add_argument("--key")

    snapshot = commands.add_parser("snapshot", help="lease the shared read-only snapshot of one commit to a run")
    snapshot.add_argument("--repo", required=True)
    snapshot.add_argument("--skill", required=True)
    snapshot.add_argument("--key", required=True)
    snapshot.add_argument("--role", required=True, choices=SNAPSHOT_ROLES)
    snapshot.add_argument("--sha", required=True)
    snapshot.add_argument("--source", type=Path, default=Path("."),
                          help="a checkout whose object store holds the commit (default: this directory)")
    release = commands.add_parser("release", help="remove an inactive run's scratch directory (exit 7 if active)")
    release.add_argument("--repo", required=True)
    release.add_argument("--key", required=True)
    release.add_argument("--skill", help="default: the key under every skill")
    gc = commands.add_parser("gc", help="release inactive scratch and remove expired unleased snapshots")
    gc.add_argument("--ttl-days", type=int, help="default: storage.snapshot_ttl_days")
    gc.add_argument("--snapshots-only", action="store_true", help="leave scratch directories alone")
    gc.add_argument("--dry-run", action="store_true")
    migrate = commands.add_parser("migrate-legacy", help="remove inactive pre-snapshot scratch under the old /tmp root")
    migrate.add_argument("--legacy-root", type=Path)
    migrate.add_argument("--dry-run", action="store_true")
    for command in (release, gc, migrate):
        command.add_argument("--idle-hours", type=float, default=DEFAULT_IDLE_HOURS,
                             help="for keys other than pr-<n>: hours without a change before removal")

    approve = commands.add_parser(
        "approve-restart",
        help="for you to run in your own terminal: approve one restart of an ended review run",
    )
    check = commands.add_parser("check-restart", help="read-only: is there a valid restart approval")
    claim = commands.add_parser("claim-restart", help="verify and consume a restart approval (single use)")
    for command in (approve, check, claim):
        command.add_argument("--repo", required=True)
        command.add_argument("--pr", required=True, type=int)
        command.add_argument("--head", required=True)
    approve.add_argument("--ttl-hours", type=int, default=4)
    approve.add_argument("--deep", action="store_true", help="the restart is a Deep review (trigger 6)")
    approve.add_argument("--scope-decision", choices=("keep", "split"))

    transition = commands.add_parser("approve-transition", help="human-only: approve exact cross-actor abandonment, not a restart")
    for field in ("repo", "head", "run-id", "from-actor", "to-actor"):
        transition.add_argument(f"--{field}", required=True)
    transition.add_argument("--pr", type=int, required=True)
    transition.add_argument("--run-comment-id", type=int, required=True)
    transition.add_argument("--ttl-hours", type=int, default=4)
    transition.add_argument("--supersedes", help="the pending, unconsumed transition digest a moved head replaces")

    check_tr = commands.add_parser("check-transition", help="read-only: is there a valid transition approval")
    check_tr.add_argument("--repo", required=True)
    check_tr.add_argument("--pr", required=True, type=int)
    check_tr.add_argument("--head", required=True)
    check_tr.add_argument("--approval-id", help="optional specific transition approval ID")
    check_tr.add_argument("--run-comment-id", type=int, help="restrict discovery to this source run comment")

    plan = commands.add_parser("split-plan", help="persist a scope split's partition plan (identical replan resumes)")
    plan.add_argument("--plan-file", required=True, type=Path,
                      help='JSON {"paths": [original PR paths], "partitions": [{"id": slug, "paths": [...]}]}')
    plan.add_argument("--chosen-by", required=True, choices=SPLIT_AUTHORITIES,
                      help="user: the user typed the split; policy: full auto chose it, so its guards and budget apply")
    record = commands.add_parser("split-record", help="record a partition's created branch or replacement PR")
    record.add_argument("--partition", required=True)
    record.add_argument("--branch")
    record.add_argument("--replacement-pr", type=int)
    status = commands.add_parser("split-status", help="read-only: a split record and its scope accounting")
    supersede = commands.add_parser("split-supersede", help="mark the original PR superseded once every partition has a PR")
    for command in (plan, record, status, supersede):
        command.add_argument("--repo", required=True)
        command.add_argument("--pr", required=True, type=int)
        command.add_argument("--head", required=True, help="freshly observed original PR head; must match the recorded split")
    origin = commands.add_parser("split-origin", help="read-only: the split original and partition a replacement PR carries")
    origin.add_argument("--repo", required=True)
    origin.add_argument("--pr", required=True, type=int)

    args = parser.parse_args(argv)
    try:
        if args.command == "approve-transition":
            if not sys.stdin.isatty():
                raise UsageError("approve-transition requires the user's interactive terminal; nothing written")
            expected = transition_phrase(args.pr, args.run_comment_id, args.from_actor, args.to_actor, args.head,
                                         args.supersedes)
            print(f"Authorize abandonment/ownership transition only for {args.repo}; no restart or coverage is granted. Type '{expected}': ", end="", file=sys.stderr, flush=True)
            _emit(approve_transition(args.repo, args.pr, args.head, args.run_id, args.run_comment_id,
                                     args.from_actor, args.to_actor, args.ttl_hours, sys.stdin.readline(),
                                     args.supersedes))
            return 0
        if args.command == "check-transition":
            _emit(check_transition(args.repo, args.pr, args.head, args.approval_id, args.run_comment_id))
            return 0
        if args.command == "policy":
            _emit(policy_report(args.repo, args.pr))
        elif args.command == "resolve-author":
            loaded_repo: list[dict[str, Any]] = []

            def load_repo() -> dict[str, Any]:
                if not loaded_repo:
                    loaded_repo.append(read_repo(args.repo_dir, args.remote, args.default_branch, not args.no_fetch))
                return loaded_repo[0]

            def builds() -> list[str] | None:
                engines: list[str] | None = load_repo()["config"]["builds"]["engines"]
                return engines

            def exclude_author_policy() -> bool:
                if args.exclude_author is not None:
                    return bool(args.exclude_author)
                review_cfg = load_repo()["config"].get("review") or {}
                return bool(review_cfg.get("exclude_author", False))

            _emit(resolve_author(
                args.repo, args.author, args.trailer_engine, args.tier,
                builds, exclude_author=exclude_author_policy,
            ))
        elif args.command == "record-policy-restart":
            _emit(record_policy_restart(args.repo, args.pr, args.head, args.scope_decision, args.declined_engine))
        elif args.command == "split-plan":
            try:
                plan_value = json.loads(args.plan_file.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise UsageError(f"cannot read {args.plan_file}: {exc}") from exc
            _emit(split_plan(args.repo, args.pr, args.head, plan_value, args.chosen_by))
        elif args.command == "split-record":
            _emit(split_record(args.repo, args.pr, args.head, args.partition, args.branch, args.replacement_pr))
        elif args.command == "split-status":
            _emit(split_status(args.repo, args.pr, args.head))
        elif args.command == "split-supersede":
            _emit(split_supersede(args.repo, args.pr, args.head))
        elif args.command == "split-origin":
            _emit(split_origin(args.repo, args.pr))
        elif args.command == "validate":
            path = Path(args.file)
            try:
                text = path.read_text(encoding="utf-8")
            except OSError as exc:
                raise UsageError(f"cannot read {path}: {exc}") from exc
            _emit(validate_repo(parse_json(text, str(path))))
        elif args.command == "repo":
            _emit(read_repo(args.repo_dir, args.remote, args.default_branch, not args.no_fetch))
        elif args.command == "grill-assign":
            loaded = read_repo(args.repo_dir, args.remote, args.default_branch, not args.no_fetch)
            _emit(grill_assign(args.repo, args.issue, args.kind, loaded))
        elif args.command == "grill-lookup":
            _emit(grill_lookup(args.repo, args.issue, args.completed, args.pass_url))
        elif args.command == "grill-complete":
            _emit(grill_complete(args.repo, args.issue, args.pass_url, args.abandoned))
        elif args.command == "pane-env":
            loaded = read_repo(args.repo_dir, args.remote, args.default_branch, not args.no_fetch)
            source = loaded["source"]
            _emit(pane_env(loaded["config"], repo_dir=args.repo_dir, commit=source["commit"], ref=source["ref"]))
        elif args.command == "gate-fix-paths":
            loaded = read_repo(args.repo_dir, args.remote, args.default_branch, not args.no_fetch)
            result = classify_paths(loaded["config"]["gate_fix"], changed_paths(args.repo_dir, args.base, args.head))
            _emit({"source": loaded["source"], **result})
        elif args.command == "ux-paths":
            loaded = read_repo(args.repo_dir, args.remote, args.default_branch, not args.no_fetch)
            if args.paths_file is not None:
                try:
                    lines = args.paths_file.read_text(encoding="utf-8").splitlines()
                except OSError as exc:
                    raise UsageError(f"cannot read {args.paths_file}: {exc}") from exc
                ux_changed_paths = [line.strip() for line in lines if line.strip()]
            elif args.base is None:
                raise UsageError("--head needs --base")
            else:
                ux_changed_paths = changed_paths(args.repo_dir, args.base, args.head)
            result = ux_paths(loaded["config"]["manual_tests"], ux_changed_paths)
            _emit({"source": loaded["source"], **result})
        elif args.command == "user":
            _emit(read_user(args.path or user_config_path()))
        elif args.command == "user-args":
            entry = read_user(args.path or user_config_path())["config"]["engines"][args.engine]
            launch = herd_launch_args(args.engine, entry, args.read_only)
            if ENGINE_CLIS[args.engine] == "agy" and not args.for_user:
                check = agy_check(launch)
                if not check["launch_permitted"]:
                    raise AgyGateError(check["reason"], check["message"])
            _emit(launch)
        elif args.command == "agy-pane-check":
            _, status = agy_pane_check(args.out, args.launch_args_file)
            return status
        elif args.command == "agy-session":
            _emit(agy_session(args.name, args.check, args.launch_args_file, args.record, args.env))
        elif args.command == "agy-input":
            command = args.herdr_args[1:] if args.herdr_args[:1] == ["--"] else args.herdr_args
            command[1] = agy_input_gate(args.record, command)
            return subprocess.run(["herdr", "agent", *command], check=False).returncode
        elif args.command in ("approve-restart", "check-restart", "claim-restart"):
            if args.command == "check-restart":
                _emit(check_restart(args.repo, args.pr, args.head))
            elif args.command == "claim-restart":
                _emit(claim_restart(args.repo, args.pr, args.head))
            else:
                if not sys.stdin.isatty():
                    raise UsageError("approve-restart reads your confirmation from an interactive terminal; nothing written")
                print(
                    f"Approve one restart of the review run on {args.repo}#{args.pr} at {args.head[:12]}"
                    f" (expires in {args.ttl_hours}h). Type 'restart {args.pr}' to confirm: ",
                    end="",
                    file=sys.stderr,
                    flush=True,
                )
                confirm = sys.stdin.readline()
                _emit(
                    approve_restart(
                        args.repo, args.pr, args.head, args.ttl_hours, args.deep, args.scope_decision, confirm
                    )
                )
        elif args.command == "permissions":
            engines = list(dict.fromkeys(args.engine))
            texts = (
                {}
                if args.no_alias_check
                else {engine: probe_type(ENGINE_CLIS[engine], args.shell) for engine in engines}
            )
            _emit(permission_report(read_user(args.path or user_config_path()), engines, texts))
        elif args.command == "claude-settings":
            loaded = read_user(args.path or user_config_path())
            draft = args.draft or Path(loaded["config"]["storage"]["root"]) / "claude-settings.draft.json"
            engines = list(dict.fromkeys(args.engine))
            _emit(auto_mode_report(loaded, engines, args.session_mode, args.project_dir, draft, args.read_only))
        elif args.command in ("snapshot", "release", "gc"):
            storage = read_user(user_config_path())["config"]["storage"]
            root = Path(storage["root"])
            if args.command == "snapshot":
                _emit(materialize_snapshot(args.repo, args.skill, args.key, args.sha, args.role,
                                           args.source.resolve(), root))
            elif args.command == "release":
                _validate_idle_hours(args.idle_hours)
                flat = flat_repo(args.repo)
                skills = [args.skill] if args.skill else sorted(
                    path.name for path in (_resolved(root) / "scratch" / flat).glob("*") if SKILL_RE.match(path.name))
                results, active = [], False
                for skill in skills:
                    try:
                        results.append(release_scratch(args.repo, skill, args.key, root, args.idle_hours))
                    except ActiveError as exc:
                        active = True
                        results.append({"skill": skill, "removed": False, "reason": exc.reason, "detail": str(exc)})
                _emit({"released": results})
                if active:
                    return ACTIVE_EXIT
            else:
                ttl = args.ttl_days if args.ttl_days is not None else storage["snapshot_ttl_days"]
                if ttl < 1:
                    raise UsageError("--ttl-days must be at least 1")
                collected = collect_garbage(root, ttl, args.idle_hours, not args.snapshots_only, args.dry_run)
                _emit(collected)
                if collected["errors"]:
                    print(f"gc: {collected['errors']} entries could not be collected; see their `error`",
                          file=sys.stderr)
                    return CLEANUP_ERROR_EXIT
        elif args.command == "migrate-legacy":
            storage_root = Path(read_user(user_config_path())["config"]["storage"]["root"])
            _emit(migrate_legacy(args.legacy_root or legacy_scratch_root(), args.idle_hours, args.dry_run,
                                 storage_root=storage_root))
        else:
            storage_root = (
                Path(read_user(user_config_path())["config"]["storage"]["root"]) if args.command == "paths" else None
            )
            resolved = state_paths(args.repo, args.skill, args.key, storage_root)
            if args.command == "paths":
                _private_dir(Path(resolved["state"]))
                _private_dir(Path(resolved["scratch"]))
                _emit(resolved)
            elif args.command == "lock":
                lock_path = Path(resolved["lock"])
                _private_dir(lock_path.parent)
                try:
                    lock_path.mkdir(mode=0o700)
                except FileExistsError:
                    print(f"lock held: {lock_path}", file=sys.stderr)
                    return 3
                _emit({"lock": str(lock_path)})
            else:
                lock_path = Path(resolved["lock"])
                if lock_path.is_dir():
                    lock_path.rmdir()
                _emit({"released": str(lock_path)})
    except ConfigError as exc:
        for error in exc.errors:
            print(f"invalid: {error}", file=sys.stderr)
        return 1
    except UsageError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except ApprovalError as exc:
        print(f"no valid restart approval: {exc}", file=sys.stderr)
        return 4
    except SplitError as exc:
        print(f"split refused [{exc.reason}]: {exc}", file=sys.stderr)
        return 5
    except AuthorError as exc:
        print(f"author unresolved [{exc.reason}]: {exc}", file=sys.stderr)
        return AUTHOR_EXIT
    except GrillOrderError as exc:
        print(f"grill order refused [{exc.reason}]: {exc}", file=sys.stderr)
        return GRILL_ORDER_EXIT
    except ActiveError as exc:
        print(f"active [{exc.reason}]: {exc}; nothing removed", file=sys.stderr)
        return ACTIVE_EXIT
    except AgyGateError as exc:
        action = "input" if args.command == "agy-input" else "launch"
        print(f"agy {action} blocked [{exc.reason}]: {exc}", file=sys.stderr)
        return AGY_BLOCKED
    return 0


if __name__ == "__main__":
    sys.exit(main())
