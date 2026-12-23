#!/usr/bin/env python3
"""Per-user review profile: the model, effort and engine order local reviews use.

Stdlib only, and the only writer of the profile file. Nothing is defaulted
silently: launchers and the review-chain runner resolve settings through this
script, and a missing profile is an error that points at setup. `init` writes
the recommended defaults only when explicitly asked to.

Each engine holds reviewer settings (`model`, `effort`, and for Codex an
optional `fallback` pair), worker settings under `worker` (`model`, `effort`,
optional `fallback` pair; Claude's also takes `execution`, `local` or `cloud`),
an optional reviewer `launch` placement (`pane`, the default, or `user`), and an
optional global `availability`. An engine
marked `unavailable` is never launched and cannot appear in an order. A key the
profile does not hold yet is reported as missing rather than making the whole
profile invalid; older schema_version profiles are read unchanged. The
profile is shared by every repository's synced copy of this helper, so it is
written at the oldest version that holds it: 1 without version 2 settings, 2
without the version 3 `reviewit` setting, 3 without the version 4 worker
`execution` setting, 4 without the version 5 `silent` list, 5 without the
version 6 reviewer `launch` setting, 7 (reserved for the `agy` policy) without
the version 8 `checker` slot, 8 without the version 9 `order_mode`. Older
copies can read those; a copy older than version 6 sets `launch` aside and
keeps launching in a pane, a copy older than version 8 sets `checker` aside,
which leaves invariant classifier rules blocked until it syncs, and a copy
older than version 9 sets `order_mode` aside and runs the fixed order. A copy
from before newer schemas were tolerated refuses the profile instead. A profile holding `silent` also sets `min_reader_version` 5: an
older copy would set the list aside and post to a repository the user asked to
keep quiet, so it must refuse instead.

The optional global `checker` is `{engine, model, effort}`: the headless Claude
or Codex model that answers the repository's invariant classifier rules. It has
no default and is set and cleared only on request; `inherit` is not accepted,
because a checker's model must be chosen explicitly.

The optional `order_mode` maps a tier (`lean`, `deep`) to `fixed` or `random`,
globally and under `repos.<repo>`. Each tier merges separately: the repository
value, else the global value, else `fixed`. The tier's `order` stays the set of
participants; this helper only stores and reports the mode, and drawing an
order is the review controller's job. It sets no reader floor: an older copy
runs the fixed order and records no order provenance. A global `fixed` equals
the default and is not stored; a repository `fixed` is, because it overrides.

The `agy` policy is off while `AGY_POLICY_ACTIVE` is false: nothing can store an
`agy` section, `agy-enable` refuses, `agy-check` reports `policy-inactive`, and
a stored section is set aside as content this copy does not model (a `manual`
one, whose floor is 7, is refused, as a pre-7 reader refuses it).
Turned on (schema version 7 holds it), the global section holds `plan`,
`orchestration` (`manual` or `automated`) and, only for consumer + automated,
`risk_ack`. It is always written whole. `set` and `init` can save a plan only as
`manual`; only `agy-enable`, in a terminal, saves `automated`. `manual` sets
`min_reader_version` 7, because an older copy would ignore the restriction;
`automated` sets no floor. `agy-check` is the launch gate and any error in it
blocks. It guards against accidents and is not a security boundary.

Those copies are version-skewed by design, so reads are forward-tolerant and
writes are not. A profile newer than this helper is read for the settings this
helper models, and anything else is set aside rather than rejected; a write is
then refused, because serializing the pruned document would delete settings a
newer checkout depends on. A change that genuinely breaks older readers sets
`min_reader_version`, which they refuse explicitly instead of misreading.

Exit status: 0 success, 1 refused operation (including an unavailable engine
or hosted review), 2 invalid input or profile, 3 no profile or missing keys.
When keys are missing, stdout carries JSON with a `missing` list of dotted keys
such as `claude.worker.model`.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import shutil
import stat
import sys
import tempfile
from pathlib import Path
from typing import Any, NoReturn

SCHEMA_VERSION = 9
# Turning the policy on means setting this; SCHEMA_VERSION already covers
# AGY_SCHEMA_VERSION. Nothing at run time may change it.
AGY_POLICY_ACTIVE = False
# Version 7 is reserved for the agy policy, so the checker slot is version 8.
AGY_SCHEMA_VERSION = 7
CHECKER_SCHEMA_VERSION = 8
ORDER_MODE_SCHEMA_VERSION = 9
# The oldest schema this reader still understands. A profile NEWER than
# SCHEMA_VERSION is read rather than rejected: the writer below stores the
# lowest version that fits, so a bump means new content exists, not that old
# content changed meaning. A future version that genuinely breaks older readers
# says so with `min_reader_version` instead of relying on the number alone.
OLDEST_READABLE_SCHEMA_VERSION = 1
ENGINES = ("claude", "codex", "gemini")
TIERS = ("lean", "deep")
ROLES = ("reviewer", "worker")
PAIR = ("model", "effort")
AVAILABILITY = ("available", "unavailable")
# How a tier's configured participants are ordered. The first is the default.
ORDER_MODES = ("fixed", "random")
ORDER_MODE_NOTE = (
    "random order needs a review controller that draws it and a checkout whose "
    "review-profile helper models schema_version 9; otherwise the listed order "
    "runs. An older checkout runs the fixed order, records no order provenance "
    "and cannot change this profile until it syncs"
)

# Every key this helper models, in one place. `prune_foreign` keeps exactly
# these from a newer profile and `validate_profile` rejects anything else in a
# profile at or below this version. The two must agree by construction: if they
# drift, a newer profile's added key is silently pruned instead of kept, which
# is the same silent-drop this forward-tolerance exists to prevent — only
# harder to see, because nothing fails.
PROFILE_REQUIRED_KEYS = frozenset({"schema_version", "defaults_version", "confirmed_at"})
PROFILE_OPTIONAL_KEYS = frozenset(
    {
        "engines",
        "order",
        "order_mode",
        "repos",
        "min_reader_version",
        "reviewit",
        "silent",
        "checker",
    }
)
PROFILE_KEYS = PROFILE_REQUIRED_KEYS | PROFILE_OPTIONAL_KEYS
ENGINE_WORKER_KEYS = frozenset({*PAIR, "fallback"})
# Where a build on the worker settings runs. Only Claude has a cloud runner.
EXECUTION = ("local", "cloud")
EXECUTION_ENGINES = ("claude",)
# Where a herd starts this engine's review passes: in a herdr pane, or handed
# to the user to launch in their own terminal. Placement only; it never changes
# model, effort or roster.
LAUNCH = ("pane", "user")
REPO_OVERRIDE_KEYS = frozenset({"engines", "order", "order_mode"})
# The invariant classifier's checker: a headless print-mode engine, Claude or
# Codex only. All three keys are always stored together.
CHECKER_ENGINES = ("claude", "codex")
CHECKER_KEYS = ("engine", "model", "effort")

AGY_PLANS = ("consumer", "api-key", "adc", "business-sign-in")
AGY_ORCHESTRATION = ("manual", "automated")
AGY_KEYS = frozenset({"plan", "orchestration", "risk_ack"})
AGY_RISK_ACK_KEYS = frozenset({"notice_version", "accepted_at"})
TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


def profile_keys() -> frozenset[str]:
    """Top-level keys this helper models; `agy` only while its policy is on."""
    return PROFILE_KEYS | {"agy"} if AGY_POLICY_ACTIVE else PROFILE_KEYS


def engine_settings_keys(engine: str) -> frozenset[str]:
    """Settings keys one engine accepts. `fallback` is codex-only."""
    keys = frozenset({*PAIR, "worker", "availability", "launch"})
    return keys | {"fallback"} if engine == "codex" else keys


def worker_keys(engine: str) -> frozenset[str]:
    """Worker keys one engine accepts. `execution` is Claude-only."""
    if engine in EXECUTION_ENGINES:
        return ENGINE_WORKER_KEYS | {"execution"}
    return ENGINE_WORKER_KEYS

CLIS = {"claude": "claude", "codex": "codex", "gemini": "agy"}
# Values each engine CLI accepts for its effort flag.
EFFORTS = {
    "claude": ("low", "medium", "high", "xhigh", "max"),
    "codex": ("minimal", "low", "medium", "high", "xhigh", "max"),
    "gemini": ("low", "medium", "high"),
}
# `inherit` omits the model flag so the engine CLI's own configured default
# applies. Gemini's launcher needs an explicit model for its skill preflight.
INHERIT = "inherit"
INHERIT_ENGINES = ("claude", "codex")
MODEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:\[\]-]{0,79}")
REPO_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
# A silent pattern: `owner/name`, `owner/*`, or `*`.
SILENT_PATTERN_RE = re.compile(r"\*|[A-Za-z0-9_.-]+/(?:[A-Za-z0-9_.-]+|\*)")
SILENT_MIN_READER = 5
AGY_MANUAL_MIN_READER = AGY_SCHEMA_VERSION
# Floors this helper sets and may lower again. Any other stored value is kept.
OWNED_MIN_READERS = (SILENT_MIN_READER, AGY_MANUAL_MIN_READER)
DEFAULTS_PATH = Path(__file__).resolve().with_name("review-profile.defaults.json")
PIN_MODEL = "ACTIVELOOM_REVIEW_MODEL"
PIN_EFFORT = "ACTIVELOOM_REVIEW_EFFORT"

EXIT_REFUSED = 1
EXIT_INVALID = 2
EXIT_UNCONFIGURED = 3


class ProfileError(Exception):
    def __init__(
        self,
        message: str,
        status: int = EXIT_INVALID,
        missing: list[str] | None = None,
    ):
        super().__init__(message)
        self.status = status
        self.missing = missing


def profile_path() -> Path:
    explicit = os.environ.get("ACTIVELOOM_REVIEW_PROFILE")
    if explicit:
        path = Path(explicit)
        if not path.is_absolute():
            raise ProfileError("ACTIVELOOM_REVIEW_PROFILE must be an absolute path")
        return path
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "activeloom" / "review-profile.json"


# Keys a newer writer stored that this reader does not model. Reads tolerate
# them and drop them from the working document; writes refuse, because writing
# back a document this reader cannot represent would silently delete settings a
# newer checkout is relying on.
FOREIGN_CONTENT: list[str] = []

# The schema_version as it sat on disk. validate_profile relabels the working
# document to SCHEMA_VERSION, so the stored value has to be kept here to tell
# whether a save raises it. None when no profile was read.
STORED_SCHEMA_VERSION: int | None = None


def _foreign(label: str, keys: set[str]) -> None:
    FOREIGN_CONTENT.extend(f"{label}{key}" for key in sorted(keys))


def _sync_remedy() -> str:
    return (
        "this checkout's review-profile helper is older than the profile it "
        "read; sync this checkout to the current upstream before changing "
        "review settings"
    )


def _fail(message: str, status: int = EXIT_INVALID) -> NoReturn:
    raise ProfileError(message, status)


def repository_key(repo: str) -> str:
    if not REPO_RE.fullmatch(repo):
        _fail(f"invalid repository {repo!r}; expected OWNER/REPO")
    return repo.lower()


def validate_pair(engine: str, label: str, settings: dict[str, Any]) -> None:
    if "model" in settings:
        model = settings["model"]
        if not isinstance(model, str) or not MODEL_RE.fullmatch(model):
            _fail(f"{label}: invalid model identifier {model!r}")
        if model == INHERIT and engine not in INHERIT_ENGINES:
            _fail(
                f"{label}: an explicit model is required; {INHERIT!r} is not supported"
            )
    if "effort" in settings:
        effort = settings["effort"]
        if effort not in EFFORTS[engine]:
            _fail(
                f"{label}: invalid effort {effort!r}; "
                f"expected one of {', '.join(EFFORTS[engine])}"
            )


def validate_fallback(engine: str, label: str, fallback: Any) -> None:
    """A fallback is absent, None (disabled), or a complete explicit pair."""
    if fallback is None:
        return
    if not isinstance(fallback, dict) or set(fallback) != set(PAIR):
        _fail(f"{label}: fallback requires both model and effort")
    validate_pair(engine, label, fallback)
    if fallback["model"] == INHERIT:
        _fail(f"{label}: fallback requires an explicit model")


def validate_worker(engine: str, worker: Any) -> None:
    label = f"{engine}.worker"
    if not isinstance(worker, dict):
        _fail(f"{label}: settings must be an object")
    unknown = set(worker) - worker_keys(engine)
    if unknown:
        _fail(f"{label}: unknown keys {sorted(unknown)}")
    if "execution" in worker and worker["execution"] not in EXECUTION:
        _fail(
            f"{label}: invalid execution {worker['execution']!r}; "
            f"expected one of {', '.join(EXECUTION)}"
        )
    validate_pair(engine, label, worker)
    validate_fallback(engine, label, worker.get("fallback"))


def validate_engine_settings(
    engine: str, settings: Any, *, partial: bool = False, repo: bool = False
) -> None:
    if engine not in ENGINES:
        _fail(f"unknown engine {engine!r}; expected one of {', '.join(ENGINES)}")
    if not isinstance(settings, dict):
        _fail(f"{engine}: settings must be an object")
    unknown = set(settings) - engine_settings_keys(engine)
    if unknown:
        _fail(f"{engine}: unknown keys {sorted(unknown)}")
    if not partial and not set(PAIR) <= set(settings):
        _fail(f"{engine}: model and effort are both required")
    if "availability" in settings:
        if repo:
            _fail(
                f"{engine}: availability is global only; "
                "a repository override cannot change it"
            )
        if settings["availability"] not in AVAILABILITY:
            _fail(
                f"{engine}: invalid availability {settings['availability']!r}; "
                f"expected one of {', '.join(AVAILABILITY)}"
            )
    if "launch" in settings and settings["launch"] not in LAUNCH:
        _fail(
            f"{engine}.reviewer.launch: invalid value {settings['launch']!r}; "
            f"expected one of {', '.join(LAUNCH)}"
        )
    validate_fallback(engine, engine, settings.get("fallback"))
    validate_pair(engine, engine, settings)
    if "worker" in settings:
        validate_worker(engine, settings["worker"])


def validate_order(tier: str, order: Any) -> None:
    if tier not in TIERS:
        _fail(f"unknown tier {tier!r}; expected one of {', '.join(TIERS)}")
    if (
        not isinstance(order, list)
        or not 1 <= len(order) <= len(ENGINES)
        or len(set(order)) != len(order)
        or any(engine not in ENGINES for engine in order)
    ):
        _fail(f"order.{tier}: expected 1-3 distinct engines from {', '.join(ENGINES)}")


def validate_order_mode_tier(tier: str) -> None:
    if tier not in TIERS:
        _fail(f"order_mode: unknown tier {tier!r}; expected one of {', '.join(TIERS)}")


def validate_order_mode_value(tier: str, mode: Any) -> None:
    validate_order_mode_tier(tier)
    if mode not in ORDER_MODES:
        _fail(
            f"order_mode.{tier}: invalid value {mode!r}; "
            f"expected one of {', '.join(ORDER_MODES)}"
        )


def validate_order_mode(container: dict[str, Any], label: str) -> None:
    if "order_mode" not in container:
        return
    modes = container["order_mode"]
    if not isinstance(modes, dict) or not modes:
        _fail(f"{label} order_mode must be a nonempty object")
    for tier, mode in modes.items():
        validate_order_mode_value(tier, mode)


def validate_engines_and_orders(
    container: dict[str, Any], label: str, *, repo: bool
) -> None:
    engines = container.get("engines", {})
    if not isinstance(engines, dict):
        _fail(f"{label} engines must be an object")
    for engine, settings in engines.items():
        validate_engine_settings(engine, settings, partial=True, repo=repo)
    order = container.get("order", {})
    if not isinstance(order, dict):
        _fail(f"{label} order must be an object")
    for tier, engines_in_order in order.items():
        validate_order(tier, engines_in_order)
    validate_order_mode(container, label)


def prune_foreign(document: dict[str, Any]) -> dict[str, Any]:
    """Drop content a newer writer stored, recording it in FOREIGN_CONTENT.

    Only ever applied to a profile whose schema_version is newer than this
    helper's. Unknown keys are otherwise a typo or corruption and stay an error,
    but in a newer profile the same strictness turns any additive upstream
    change into a hard failure for every checkout that has not synced yet, so
    the unknown parts are set aside and the known ones still resolve.
    """
    pruned = {
        key: value
        for key, value in document.items()
        if key in profile_keys()
    }
    _foreign("", set(document) - set(pruned))

    def prune_engines(engines: Any, label: str) -> dict[str, Any]:
        if not isinstance(engines, dict):
            return engines
        kept = {}
        for engine, settings in engines.items():
            if engine not in ENGINES:
                _foreign(f"{label}engines.", {engine})
                continue
            if not isinstance(settings, dict):
                kept[engine] = settings
                continue
            allowed = engine_settings_keys(engine)
            settings = dict(settings)
            _foreign(f"{label}engines.{engine}.", set(settings) - allowed)
            settings = {k: v for k, v in settings.items() if k in allowed}
            worker = settings.get("worker")
            if isinstance(worker, dict):
                _foreign(
                    f"{label}engines.{engine}.worker.",
                    set(worker) - worker_keys(engine),
                )
                settings["worker"] = {
                    k: v for k, v in worker.items() if k in worker_keys(engine)
                }
            kept[engine] = settings
        return kept

    def prune_order_mode(container: dict[str, Any], label: str) -> None:
        # A newer writer may add a tier or a mode. An unknown mode reads as
        # `fixed` in its own scope, so a repository that overrode a global
        # `random` does not fall back to it.
        modes = container.get("order_mode")
        if not isinstance(modes, dict) or not modes:
            return
        kept = {
            tier: mode if mode in ORDER_MODES else ORDER_MODES[0]
            for tier, mode in modes.items()
            if tier in TIERS
        }
        _foreign(
            f"{label}order_mode.",
            {tier for tier, mode in modes.items() if tier not in kept or kept[tier] != mode},
        )
        if kept:
            container["order_mode"] = kept
        else:
            del container["order_mode"]

    if "engines" in pruned:
        pruned["engines"] = prune_engines(pruned["engines"], "")
    prune_order_mode(pruned, "")
    reviewit = pruned.get("reviewit")
    if isinstance(reviewit, dict):
        _foreign("reviewit.", set(reviewit) - {"availability"})
        pruned["reviewit"] = {k: v for k, v in reviewit.items() if k == "availability"}
    silent = pruned.get("silent")
    if isinstance(silent, dict):
        _foreign("silent.", set(silent) - {"repos"})
        pruned["silent"] = {k: v for k, v in silent.items() if k == "repos"}
    checker = pruned.get("checker")
    if isinstance(checker, dict):
        _foreign("checker.", set(checker) - set(CHECKER_KEYS))
        pruned["checker"] = {k: v for k, v in checker.items() if k in CHECKER_KEYS}
    agy = pruned.get("agy")
    if isinstance(agy, dict):
        # agy_decision blocks on these: content set aside here may restrict agy.
        _foreign("agy.", set(agy) - AGY_KEYS)
        agy = {k: v for k, v in agy.items() if k in AGY_KEYS}
        ack = agy.get("risk_ack")
        if isinstance(ack, dict):
            _foreign("agy.risk_ack.", set(ack) - AGY_RISK_ACK_KEYS)
            agy["risk_ack"] = {k: v for k, v in ack.items() if k in AGY_RISK_ACK_KEYS}
        pruned["agy"] = agy
    repos = pruned.get("repos")
    if isinstance(repos, dict):
        kept_repos = {}
        for repo, override in repos.items():
            if isinstance(override, dict):
                was_nonempty = bool(override)
                override = dict(override)
                _foreign(f"repos.{repo}.", set(override) - REPO_OVERRIDE_KEYS)
                override = {
                    k: v for k, v in override.items() if k in REPO_OVERRIDE_KEYS
                }
                if "engines" in override:
                    override["engines"] = prune_engines(
                        override["engines"], f"repos.{repo}."
                    )
                prune_order_mode(override, f"repos.{repo}.")
                if was_nonempty and not override:
                    # It held only content this reader does not model.
                    continue
            kept_repos[repo] = override
        pruned["repos"] = kept_repos
    return pruned


def validate_profile(
    document: Any, *, tolerate_foreign: bool = False
) -> dict[str, Any]:
    """Validate structure and values; absent settings are reported by missing_keys."""
    if not isinstance(document, dict):
        _fail("profile must be a JSON object")
    # Tolerance is scoped to profiles a NEWER writer produced. At or below this
    # helper's version an unrecognized key is a typo or corruption, not content
    # from the future, and it stays an error.
    written_by_newer = (
        isinstance(document.get("schema_version"), int)
        and not isinstance(document.get("schema_version"), bool)
        and document["schema_version"] > SCHEMA_VERSION
    )
    # With the policy off this copy models no agy section, whatever the
    # version, so it reads one the way a pre-7 copy did: set aside, or refused
    # below when its floor says the restriction must be enforced. Compute this
    # before prune_foreign strips "agy" on profiles written by a newer schema.
    holds_inactive_agy = (
        not AGY_POLICY_ACTIVE and isinstance(document, dict) and "agy" in document
    )
    if tolerate_foreign and written_by_newer:
        document = prune_foreign(document)
    if tolerate_foreign and holds_inactive_agy and "agy" in document:
        document = {key: value for key, value in document.items() if key != "agy"}
        _foreign("", {"agy"})
    required = PROFILE_REQUIRED_KEYS
    unknown = set(document) - profile_keys()
    if unknown:
        _fail(f"profile has unknown keys {sorted(unknown)}")
    missing = required - set(document)
    if missing:
        _fail(f"profile is missing {sorted(missing)}")
    stored = document["schema_version"]
    if not isinstance(stored, int) or isinstance(stored, bool) or stored < 1:
        _fail(f"unsupported profile schema_version {stored!r}")
    if stored < OLDEST_READABLE_SCHEMA_VERSION:
        _fail(f"unsupported profile schema_version {stored!r}")
    # A newer writer sets this only when its change genuinely breaks older
    # readers. Absent it, a higher schema_version means additional content,
    # which prune_foreign has already set aside.
    floor = document.get("min_reader_version", 1)
    if not isinstance(floor, int) or isinstance(floor, bool) or floor < 1:
        _fail(f"invalid min_reader_version {floor!r}")
    if floor > SCHEMA_VERSION or (
        holds_inactive_agy and floor >= AGY_MANUAL_MIN_READER
    ):
        _fail(
            f"profile requires a reader of at least version {floor} and this one "
            f"is version {SCHEMA_VERSION}: {_sync_remedy()}"
        )
    for key in ("defaults_version", "confirmed_at"):
        if not isinstance(document[key], str) or not document[key]:
            _fail(f"profile {key} must be a nonempty string")
    validate_engines_and_orders(document, "profile", repo=False)
    if "reviewit" in document:
        reviewit = document["reviewit"]
        if not isinstance(reviewit, dict):
            _fail("profile reviewit must be an object")
        unknown = set(reviewit) - {"availability"}
        if unknown:
            _fail(f"reviewit: unknown keys {sorted(unknown)}")
        if "availability" in reviewit:
            if reviewit["availability"] not in AVAILABILITY:
                _fail(
                    f"reviewit: invalid availability {reviewit['availability']!r}; "
                    f"expected one of {', '.join(AVAILABILITY)}"
                )
    silent = None
    if "silent" in document:
        silent = validate_silent(document["silent"])
    if "checker" in document:
        validate_checker(document["checker"])
    if "agy" in document:
        if stored < AGY_SCHEMA_VERSION:
            _fail(f"an agy section requires schema_version {AGY_SCHEMA_VERSION}")
        validate_agy(document["agy"])
    repos = document.get("repos", {})
    if not isinstance(repos, dict):
        _fail("profile repos must be an object")
    normalized_repos = {}
    for repo, override in repos.items():
        key = repository_key(repo)
        if key in normalized_repos:
            _fail(f"repos: duplicate repository {repo!r} ignoring case")
        if not isinstance(override, dict) or not override:
            _fail(f"repos.{repo}: override must be a nonempty object")
        if set(override) - REPO_OVERRIDE_KEYS:
            _fail(f"repos.{repo}: only engines, order and order_mode may be overridden")
        validate_engines_and_orders(override, f"repos.{repo}", repo=True)
        normalized_repos[key] = override
    # Each version holds a subset of the next, so migration only relabels it;
    # every stored value is kept as confirmed.
    migrated = {**document, "schema_version": SCHEMA_VERSION}
    if "repos" in document:
        migrated["repos"] = normalized_repos
    if silent is not None:
        migrated["silent"] = silent
    return migrated


def silent_pattern_matches(pattern: str, repo: str) -> bool:
    """`owner/name`, `owner/*` or `*`, ignoring case. tests/fixtures/silent-globs.json
    pins this to the ledger helper's matcher."""
    value, target = pattern.lower(), repo.lower()
    if value == "*":
        return True
    if value.endswith("/*"):
        return target.startswith(value[:-1])
    return value == target


def validate_silent(silent: Any) -> dict[str, Any]:
    if not isinstance(silent, dict) or set(silent) != {"repos"}:
        _fail('profile silent must be {"repos": [...]}')
    patterns = silent["repos"]
    if not isinstance(patterns, list) or not patterns:
        _fail("profile silent.repos must be a nonempty list")
    normalized: list[str] = []
    for pattern in patterns:
        if not isinstance(pattern, str) or not SILENT_PATTERN_RE.fullmatch(pattern):
            _fail(f"silent.repos: invalid pattern {pattern!r}; expected OWNER/REPO, OWNER/* or *")
        if pattern.lower() not in normalized:
            normalized.append(pattern.lower())
    return {"repos": normalized}


def validate_checker(checker: Any) -> None:
    """A complete explicit {engine, model, effort}; never `inherit`."""
    if not isinstance(checker, dict):
        _fail("checker: settings must be an object")
    unknown = set(checker) - set(CHECKER_KEYS)
    if unknown:
        _fail(f"checker: unknown keys {sorted(unknown)}")
    if set(checker) != set(CHECKER_KEYS):
        _fail(
            "checker: engine, model and effort are all required; "
            "set them together or clear the checker with checker=none"
        )
    engine = checker["engine"]
    if engine not in CHECKER_ENGINES:
        _fail(
            f"checker.engine: invalid value {engine!r}; "
            f"expected one of {', '.join(CHECKER_ENGINES)}"
        )
    if checker["model"] == INHERIT:
        _fail("checker.model: an explicit model is required; inherit is not supported")
    validate_pair(engine, "checker", {"model": checker["model"], "effort": checker["effort"]})


def validate_agy(agy: Any) -> None:
    """Accept only a complete policy. Errors name settings, never their values."""
    if not isinstance(agy, dict):
        _fail("agy: settings must be an object")
    if set(agy) - AGY_KEYS:
        _fail(f"agy: unknown keys; expected only {', '.join(sorted(AGY_KEYS))}")
    if not {"plan", "orchestration"} <= set(agy):
        _fail("agy: plan and orchestration are both required; set agy.plan first")
    if agy["plan"] not in AGY_PLANS:
        _fail(f"agy.plan: invalid value; expected one of {', '.join(AGY_PLANS)}")
    if agy["orchestration"] not in AGY_ORCHESTRATION:
        _fail(
            "agy.orchestration: invalid value; "
            f"expected one of {', '.join(AGY_ORCHESTRATION)}"
        )
    needs_ack = agy["plan"] == "consumer" and agy["orchestration"] == "automated"
    if needs_ack != ("risk_ack" in agy):
        _fail("agy.risk_ack: required for consumer + automated, and only there")
    if not needs_ack:
        return
    ack = agy["risk_ack"]
    if not isinstance(ack, dict) or set(ack) != AGY_RISK_ACK_KEYS:
        _fail("agy.risk_ack: expected exactly notice_version and accepted_at")
    version = ack["notice_version"]
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        _fail("agy.risk_ack.notice_version: expected a positive integer")
    try:
        datetime.datetime.strptime(ack["accepted_at"], TIMESTAMP_FORMAT)
    except (TypeError, ValueError):
        _fail("agy.risk_ack.accepted_at: expected a UTC timestamp")


def agy_is_manual(document: dict[str, Any]) -> bool:
    return bool(document.get("agy", {}).get("orchestration") == "manual")


def unavailable_engines(document: dict[str, Any]) -> set[str]:
    return {
        engine
        for engine, settings in document.get("engines", {}).items()
        if settings.get("availability") == "unavailable"
    }


def require_consistent_orders(document: dict[str, Any]) -> None:
    unavailable = unavailable_engines(document)
    checker = document.get("checker")
    if isinstance(checker, dict) and checker.get("engine") in unavailable:
        _fail(
            f"checker.engine names unavailable engine {checker['engine']}; "
            "change the checker or the availability in the same command",
            EXIT_REFUSED,
        )
    scopes = [("", document)] + [
        (f"repos.{repo} ", override)
        for repo, override in document.get("repos", {}).items()
    ]
    for prefix, container in scopes:
        for tier, engines_in_order in container.get("order", {}).items():
            named = [engine for engine in engines_in_order if engine in unavailable]
            if named:
                _fail(
                    f"{prefix}order.{tier} names unavailable engine(s) "
                    f"{', '.join(named)}; change the order or the availability "
                    "in the same command",
                    EXIT_REFUSED,
                )


def load_defaults() -> dict[str, Any]:
    try:
        document = json.loads(DEFAULTS_PATH.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        _fail(f"recommended defaults are unreadable: {error}")
    if not isinstance(document, dict):
        _fail("recommended defaults must be a JSON object")
    # `notes` is explanatory text for setup; it is never stored in a profile.
    settings = {key: value for key, value in document.items() if key != "notes"}
    validated = validate_profile({**settings, "confirmed_at": "defaults"})
    if document.get("schema_version") != SCHEMA_VERSION or missing_keys(
        effective(validated, None), NEEDS_ALL
    ):
        _fail("recommended defaults must be a complete current-schema profile")
    return dict(document)


def load_profile() -> dict[str, Any] | None:
    # Both module globals describe the profile read by THIS call, and a save
    # decides what to do from them. Clear them first so a second load in one
    # process cannot inherit the first's verdict — stale FOREIGN_CONTENT would
    # refuse a save of a profile that is perfectly representable.
    global STORED_SCHEMA_VERSION
    FOREIGN_CONTENT.clear()
    STORED_SCHEMA_VERSION = None
    path = profile_path()
    if path.is_symlink():
        _fail(f"review profile cannot be a symlink: {path}")
    if not path.exists():
        return None
    try:
        text = path.read_text(encoding="utf-8")
        document = json.loads(text)
        if AGY_POLICY_ACTIVE and isinstance(document, dict) and "agy" in document:
            # Only a saved policy needs unambiguous JSON; other profiles still load.
            document = _agy_json(text)
    except (OSError, ValueError) as error:
        _fail(f"review profile is unreadable: {path}: {error}")
    profile = validate_profile(document, tolerate_foreign=True)
    if isinstance(document, dict):
        stored = document.get("schema_version")
        STORED_SCHEMA_VERSION = stored if isinstance(stored, int) else None
    return profile


def require_profile() -> dict[str, Any]:
    document = load_profile()
    if document is None:
        _fail(
            f"no review profile at {profile_path()}. Run the review-setup skill "
            "(or `npx activeloom review-config init`) and confirm the model, effort "
            "and engine order before launching reviewers.",
            EXIT_UNCONFIGURED,
        )
    return document


def storage_schema_version(document: dict[str, Any]) -> int:
    """The oldest schema that holds the document, so older readers keep accepting it."""
    if "order_mode" in document or any(
        "order_mode" in override for override in document.get("repos", {}).values()
    ):
        return ORDER_MODE_SCHEMA_VERSION
    if "checker" in document:
        return CHECKER_SCHEMA_VERSION
    if "agy" in document:
        return AGY_SCHEMA_VERSION
    engines = document.get("engines", {})
    scopes = [engines] + [
        override.get("engines", {}) for override in document.get("repos", {}).values()
    ]
    if any("launch" in settings for scope in scopes for settings in scope.values()):
        return 6
    if "silent" in document:
        return 5
    if any(
        "execution" in settings.get("worker", {})
        for scope in scopes
        for settings in scope.values()
    ):
        return 4
    if "reviewit" in document:
        return 3
    fits_v1 = (
        set(engines) == set(ENGINES)
        and all(set(PAIR) <= set(settings) for settings in engines.values())
        and set(document.get("order", {})) == set(TIERS)
        and not any(
            {"worker", "availability"} & set(settings)
            for scope in scopes
            for settings in scope.values()
        )
    )
    return 1 if fits_v1 else 2


def refuse_foreign_write() -> None:
    if FOREIGN_CONTENT:
        # Read tolerance stops at the write. Saving now would serialize only the
        # parts this reader models and drop the rest, turning a recoverable
        # version skew into deleted settings.
        _fail(
            f"profile holds settings this helper does not model "
            f"({', '.join(sorted(set(FOREIGN_CONTENT)))}): {_sync_remedy()}",
            EXIT_REFUSED,
        )


def apply_reader_floor(document: dict[str, Any]) -> None:
    """Store the highest floor still needed, and drop one this helper set."""
    previous = document.get("min_reader_version")
    needed = []
    if "silent" in document:
        needed.append(SILENT_MIN_READER)
    if agy_is_manual(document):
        needed.append(AGY_MANUAL_MIN_READER)
    if previous not in (None, *OWNED_MIN_READERS):
        needed.append(previous)
    if needed:
        document["min_reader_version"] = max(needed)
    else:
        document.pop("min_reader_version", None)
    if agy_is_manual(document) and (previous or 1) < AGY_MANUAL_MIN_READER:
        sys.stderr.write(
            "review profile: agy manual mode sets min_reader_version "
            f"{AGY_MANUAL_MIN_READER}; checkouts sharing this profile whose helper "
            "is older cannot use any engine, including Claude and Codex, until "
            "they sync\n"
        )


def drop_global_fixed_order_mode(document: dict[str, Any]) -> None:
    """A global `fixed` is the default, so storing it would only raise the schema."""
    modes = document.get("order_mode")
    if not isinstance(modes, dict):
        return
    kept = {tier: mode for tier, mode in modes.items() if mode != ORDER_MODES[0]}
    if kept:
        document["order_mode"] = kept
    else:
        del document["order_mode"]


def keep_order_mode_overrides_readable(document: dict[str, Any]) -> None:
    """Give an override holding only `order_mode` an empty `order` beside it.

    A reader older than schema 9 sets `order_mode` aside, and an override it
    then finds empty fails its validation, which would refuse the whole profile
    instead of running the fixed order. Every older reader models `order`, and
    an empty one changes nothing.
    """
    if "repos" not in document:
        return
    kept_repos: dict[str, dict[str, Any]] = {}
    for repo, override in document["repos"].items():
        updated = dict(override)
        if updated.get("order") == {} and set(updated) != {"order", "order_mode"}:
            del updated["order"]
        elif set(updated) == {"order_mode"}:
            updated["order"] = {}
        if updated:
            kept_repos[repo] = updated
    if kept_repos:
        document["repos"] = kept_repos
    else:
        del document["repos"]


def save_profile(document: dict[str, Any]) -> Path:
    refuse_foreign_write()
    document = validate_profile(document)
    require_consistent_orders(document)
    drop_global_fixed_order_mode(document)
    keep_order_mode_overrides_readable(document)
    document["schema_version"] = storage_schema_version(document)
    apply_reader_floor(document)
    previous = STORED_SCHEMA_VERSION
    if previous is not None and document["schema_version"] > previous:
        warning = "Checkouts whose helper predates it cannot read this profile until they sync."
        if document["schema_version"] == ORDER_MODE_SCHEMA_VERSION:
            warning = (
                "Older helpers may ignore new settings, or refuse the profile if they "
                "predate newer-schema support or fall below its minimum reader version. "
                "Sync to use all settings."
            )
        sys.stderr.write(
            f"review profile: storing schema_version "
            f"{document['schema_version']} (was {previous}). {warning}\n"
        )
    path = profile_path()
    if path.is_symlink() or path.parent.is_symlink():
        _fail(f"review profile path cannot be a symlink: {path}")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".review-profile-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(document, stream, indent=2, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(name, 0o600)
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)
    return path


def now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime(TIMESTAMP_FORMAT)


def effective(document: dict[str, Any], repo: str | None) -> dict[str, Any]:
    engines = json.loads(json.dumps(document.get("engines", {})))
    order = {tier: list(value) for tier, value in document.get("order", {}).items()}
    override = (
        document.get("repos", {}).get(repository_key(repo))
        if repo is not None
        else None
    )
    if override:
        for engine, settings in override.get("engines", {}).items():
            target = engines.setdefault(engine, {})
            for key, value in settings.items():
                if key == "worker":
                    target.setdefault("worker", {}).update(value)
                else:
                    target[key] = value
        order.update(
            {tier: list(value) for tier, value in override.get("order", {}).items()}
        )
    result = {
        "engines": engines,
        "order": order,
        "order_mode": effective_order_mode(document, override),
        "repo_override": bool(override),
    }
    if "checker" in document:
        # Global only: a repository override cannot change it.
        result["checker"] = dict(document["checker"])
    return result


def effective_order_mode(
    document: dict[str, Any], override: dict[str, Any] | None
) -> dict[str, str]:
    """Per tier: the repository value, else the global value, else `fixed`."""
    modes = dict.fromkeys(TIERS, ORDER_MODES[0])
    modes.update(document.get("order_mode", {}))
    if override:
        modes.update(override.get("order_mode", {}))
    return modes


def warn_random_order_mode(modes: dict[str, str], assignments: list[str]) -> None:
    """Print the caveat when this command assigned a mode and a tier is random."""
    note = order_mode_report(modes).get("order_mode_note")
    if note and any(item.startswith("order_mode.") for item in assignments):
        print(f"review profile: {note}", file=sys.stderr)


def order_mode_report(modes: dict[str, str]) -> dict[str, Any]:
    """The merged modes, with the older-checkout caveat when any tier is random."""
    report: dict[str, Any] = {"order_mode": modes}
    if ORDER_MODES[1] in modes.values():
        report["order_mode_note"] = ORDER_MODE_NOTE
    return report


# A need names what one run requires: ("reviewer" | "worker", engine) or
# ("order", tier).
Need = tuple[str, str]
NEEDS_ALL: list[Need] = [
    *((role, engine) for engine in ENGINES for role in ROLES),
    *(("order", tier) for tier in TIERS),
]


def parse_need(text: str) -> Need:
    section, dot, field = text.partition(".")
    if section in ENGINES and not dot:
        return ("reviewer", section)
    if section in ENGINES and field == "worker":
        return ("worker", section)
    if section == "order" and field in TIERS:
        return ("order", field)
    if text == "reviewit" or (
        section == "reviewit" and (not dot or field == "availability")
    ):
        return ("hosted", "reviewit")
    if text == "checker":
        return ("checker", "checker")
    if AGY_POLICY_ACTIVE and text == "agy":
        return ("policy", "agy")
    _fail(
        f"invalid need {text!r}; expected ENGINE, ENGINE.worker, order.TIER, "
        f"reviewit or checker with ENGINE one of {', '.join(ENGINES)}"
    )


def role_settings(settings: dict[str, Any], role: str) -> dict[str, Any]:
    if role == "worker":
        return dict(settings.get("worker", {}))
    return {key: settings[key] for key in (*PAIR, "fallback") if key in settings}


def missing_keys(merged: dict[str, Any], needs: list[Need]) -> list[str]:
    missing = []
    for kind, name in needs:
        if kind == "order":
            if name not in merged["order"]:
                missing.append(f"order.{name}")
            continue
        if kind in ("hosted", "policy"):
            continue
        if kind == "checker":
            present = merged.get("checker") or {}
            missing.extend(f"checker.{key}" for key in CHECKER_KEYS if key not in present)
            continue
        settings = merged["engines"].get(name, {})
        if settings.get("availability") == "unavailable":
            continue
        present = role_settings(settings, kind)
        prefix = f"{name}.worker" if kind == "worker" else name
        missing.extend(f"{prefix}.{key}" for key in PAIR if key not in present)
    return missing


def suggestions(merged: dict[str, Any], missing: list[str]) -> dict[str, str]:
    """Worker values pre-fill from the same engine's reviewer values."""
    suggested = {}
    for key in missing:
        engine, _, field = key.partition(".worker.")
        if field and field in merged["engines"].get(engine, {}):
            suggested[key] = merged["engines"][engine][field]
    return suggested


def missing_error(missing: list[str]) -> NoReturn:
    raise ProfileError(
        f"the review profile at {profile_path()} is missing {', '.join(missing)}. "
        "Run the review-setup skill (or `npx activeloom review-config set`) to "
        "confirm them.",
        EXIT_UNCONFIGURED,
        missing,
    )


def reviewer_launch(
    document: dict[str, Any], merged: dict[str, Any], engine: str
) -> dict[str, str]:
    """Where a herd starts this engine's reviews, and why when agy policy decides."""
    if CLIS[engine] == "agy" and agy_is_manual(document):
        return {
            "launch": "user",
            "launch_reason": "the agy policy is manual, which overrides reviewer.launch",
        }
    return {"launch": merged["engines"].get(engine, {}).get("launch", LAUNCH[0])}


def resolve(engine: str, repo: str | None, role: str = "reviewer") -> dict[str, Any]:
    if engine not in ENGINES:
        _fail(f"unknown engine {engine!r}")
    if role not in ROLES:
        _fail(f"unknown role {role!r}")
    pinned_model = os.environ.get(PIN_MODEL)
    pinned_effort = os.environ.get(PIN_EFFORT)
    if role == "reviewer" and (pinned_model is not None or pinned_effort is not None):
        # The review-chain runner pins a run's settings when it starts, so a
        # profile edit during the run cannot change the reviewers it launches.
        if pinned_model is None or pinned_effort is None:
            _fail(f"{PIN_MODEL} and {PIN_EFFORT} must be set together")
        settings = {"model": pinned_model, "effort": pinned_effort}
        validate_engine_settings(engine, settings)
        return {"engine": engine, **settings, "source": "run-pinned"}
    document = require_profile()
    merged = effective(document, repo)
    if merged["engines"].get(engine, {}).get("availability") == "unavailable":
        _fail(
            f"{engine} is marked unavailable in the review profile; run the "
            "review-setup skill to change that",
            EXIT_REFUSED,
        )
    missing = missing_keys(merged, [(role, engine)])
    if missing:
        missing_error(missing)
    source = "repository override" if merged["repo_override"] else "user profile"
    result = {"engine": engine, **role_settings(merged["engines"][engine], role)}
    if role == "reviewer":
        result.update(reviewer_launch(document, merged, engine))
        result.update(order_mode_report(merged["order_mode"]))
    if role == "worker":
        result["role"] = role
        if engine in EXECUTION_ENGINES:
            result.setdefault("execution", EXECUTION[0])
    return {**result, "source": source}


def parse_assignment(assignment: str) -> tuple[str, str, str]:
    key, separator, value = assignment.partition("=")
    section, dot, field = key.partition(".")
    if not separator or not dot or not value:
        _fail(f"invalid assignment {assignment!r}; expected e.g. claude.effort=medium")
    return section, field, value


def set_fallback_field(settings: dict[str, Any], field: str, value: str) -> None:
    if settings.get("fallback") is None:
        settings["fallback"] = {}
    settings["fallback"][field] = value


def refuse_automated() -> NoReturn:
    _fail(
        "only agy-enable --plan PLAN, run by the user in a terminal, can save "
        "agy.orchestration=automated",
        EXIT_REFUSED,
    )


def set_agy_field(target: dict[str, Any], field: str, value: str) -> None:
    """A new plan always starts as `manual`, so no partial policy is ever stored."""
    if field == "plan":
        target["agy"] = {"plan": value, "orchestration": "manual"}
    elif field == "orchestration":
        if value == "automated":
            refuse_automated()
        agy = target.setdefault("agy", {})
        if not isinstance(agy, dict):
            _fail("agy: settings must be an object")
        agy["orchestration"] = value
        agy.pop("risk_ack", None)
    else:
        _fail("unknown agy setting; expected agy.plan or agy.orchestration")


def apply_assignments(target: dict[str, Any], assignments: list[str]) -> None:
    """Apply assignments; save_profile validates the complete result."""
    for assignment in assignments:
        if assignment == "checker=none":
            target.pop("checker", None)
            continue
        section, field, value = parse_assignment(assignment)
        if section == "checker":
            if field not in CHECKER_KEYS:
                _fail(
                    f"unknown setting checker.{field}; expected checker.engine, "
                    "checker.model, checker.effort or checker=none"
                )
            checker = target.setdefault("checker", {})
            if not isinstance(checker, dict):
                _fail("checker: settings must be an object")
            checker[field] = value
            continue
        if section == "order":
            order = [engine.strip() for engine in value.split(",")]
            validate_order(field, order)
            target.setdefault("order", {})[field] = order
            continue
        if section == "order_mode":
            validate_order_mode_value(field, value)
            modes = target.setdefault("order_mode", {})
            if not isinstance(modes, dict):
                _fail("order_mode must be an object")
            modes[field] = value
            continue
        if section == "reviewit":
            if field != "availability":
                _fail(f"unknown setting reviewit.{field}; expected reviewit.availability")
            if value not in AVAILABILITY:
                _fail(
                    f"reviewit: invalid availability {value!r}; "
                    f"expected one of {', '.join(AVAILABILITY)}"
                )
            target.setdefault("reviewit", {})["availability"] = value
            continue
        if AGY_POLICY_ACTIVE and section == "agy":
            set_agy_field(target, field, value)
            continue
        if section not in ENGINES:
            _fail(f"unknown setting {section}.{field}")
        settings = target.setdefault("engines", {}).setdefault(section, {})
        worker_field = field.removeprefix("worker.")
        if field in (*PAIR, "availability"):
            validate_engine_settings(section, {field: value}, partial=True)
            settings[field] = value
        elif field == "reviewer.launch":
            validate_engine_settings(section, {"launch": value}, partial=True)
            settings["launch"] = value
        elif section == "codex" and field == "fallback" and value == "none":
            settings["fallback"] = None
        elif section == "codex" and field in ("fallback.model", "fallback.effort"):
            set_fallback_field(settings, field.split(".")[1], value)
        elif field.startswith("worker.") and worker_field in (*PAIR, "execution"):
            validate_worker(section, {worker_field: value})
            settings.setdefault("worker", {})[worker_field] = value
        elif field == "worker.fallback" and value == "none":
            settings.setdefault("worker", {})["fallback"] = None
        elif field in ("worker.fallback.model", "worker.fallback.effort"):
            set_fallback_field(
                settings.setdefault("worker", {}), field.split(".")[2], value
            )
        else:
            _fail(f"unknown setting {section}.{field}")


def command_show(args: argparse.Namespace) -> None:
    defaults = load_defaults()
    document = load_profile()
    report: dict[str, Any] = {
        "path": str(profile_path()),
        "configured": document is not None,
        "current_defaults_version": defaults["defaults_version"],
    }
    if document is not None:
        merged = effective(document, args.repo)
        missing = missing_keys(merged, NEEDS_ALL)
        report.update(
            defaults_version=document["defaults_version"],
            confirmed_at=document["confirmed_at"],
            missing=missing,
            suggested=suggestions(merged, missing),
            launch={
                engine: reviewer_launch(document, merged, engine)["launch"]
                for engine in ENGINES
            },
            **merged,
        )
        report.update(order_mode_report(merged["order_mode"]))
        if "reviewit" in document:
            report["reviewit"] = document["reviewit"]
        report["checker"] = document.get("checker")
        if AGY_POLICY_ACTIVE:
            report["agy"] = document.get("agy")
    print(json.dumps(report, indent=2, sort_keys=True))


def command_init(args: argparse.Namespace) -> None:
    # --replace must also recover from a profile that no longer validates.
    if not args.replace and load_profile() is not None:
        _fail(
            f"a review profile already exists at {profile_path()}; use set to change it",
            EXIT_REFUSED,
        )
    defaults = load_defaults()
    if args.from_file:
        try:
            source = json.loads(Path(args.from_file).read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as error:
            _fail(f"cannot read {args.from_file}: {error}")
        if not isinstance(source, dict):
            _fail("the source file must hold a JSON object")
        document = {**source, "schema_version": SCHEMA_VERSION}
        document.setdefault("defaults_version", defaults["defaults_version"])
        if (
            AGY_POLICY_ACTIVE
            and document.get("min_reader_version") == AGY_MANUAL_MIN_READER
        ):
            # An imported floor says nothing about this profile's readers.
            # save_profile sets it again, with the warning, if it is needed.
            del document["min_reader_version"]
    else:
        document = json.loads(
            json.dumps(
                {
                    key: defaults[key]
                    for key in ("schema_version", "defaults_version", "engines", "order")
                }
            )
        )
    document["confirmed_at"] = now()
    apply_assignments(document, args.assignments)
    if args.accept_defaults:
        propose_from_choices(document, args.assignments)
    if AGY_POLICY_ACTIVE:
        agy = document.get("agy")
        if isinstance(agy, dict) and agy.get("orchestration") == "automated":
            refuse_automated()
    print(save_profile(document))
    warn_random_order_mode(effective_order_mode(document, None), args.assignments)
    if AGY_POLICY_ACTIVE and "agy" not in document:
        print(
            "review profile: the agy policy is unanswered, so agy stays blocked",
            file=sys.stderr,
        )


def propose_from_choices(document: dict[str, Any], assignments: list[str]) -> None:
    """Fit the proposed defaults to the choices made in the same init command.

    A worker value the user did not assign follows that engine's reviewer
    value, and a proposed order leaves out engines marked unavailable.
    """
    assigned = {
        parse_assignment(item)[:2] for item in assignments if item != "checker=none"
    }
    for engine, settings in document["engines"].items():
        for field in PAIR:
            if (engine, field) in assigned and (
                engine,
                f"worker.{field}",
            ) not in assigned:
                settings.setdefault("worker", {})[field] = settings[field]
    unavailable = unavailable_engines(document)
    for tier in TIERS:
        if ("order", tier) not in assigned:
            document["order"][tier] = [
                engine for engine in document["order"][tier] if engine not in unavailable
            ]


def command_set(args: argparse.Namespace) -> None:
    document = require_profile()
    if args.repo is not None:
        for assignment in args.assignments:
            if assignment == "checker=none":
                _fail("checker: global only; a repository override cannot change it")
            sec, _, _ = parse_assignment(assignment)
            if sec == "reviewit":
                _fail(
                    "reviewit: availability is global only; "
                    "a repository override cannot change it"
                )
            if sec == "checker":
                _fail("checker: global only; a repository override cannot change it")
            if AGY_POLICY_ACTIVE and sec == "agy":
                _fail("agy: global only; a repository override cannot change it")
        repo = repository_key(args.repo)
        override = document.setdefault("repos", {}).setdefault(repo, {})
        apply_assignments(override, args.assignments)
    else:
        apply_assignments(document, args.assignments)
    document["confirmed_at"] = now()
    save_profile(document)
    merged = effective(document, args.repo)
    warn_random_order_mode(merged["order_mode"], args.assignments)
    print(json.dumps(merged, indent=2, sort_keys=True))


def command_unset(args: argparse.Namespace) -> None:
    document = require_profile()
    repos = document.get("repos", {})
    repo = repository_key(args.repo)
    for key in args.keys:
        section, _, field = key.partition(".")
        if section == "order_mode":
            validate_order_mode_tier(field)
    if repo not in repos:
        _fail(f"no override for {args.repo}", EXIT_REFUSED)
    if not args.keys:
        del repos[repo]
    for key in args.keys:
        section, _, field = key.partition(".")
        if section in ("order", "order_mode"):
            node: Any = repos[repo].get(section, {})
            path = [field]
        else:
            node = repos[repo].get("engines", {})
            # The reviewer launch placement is stored beside the reviewer pair.
            path = [section, "launch"] if field == "reviewer.launch" else [
                section, *field.split(".")
            ]
        parents = []
        for part in path[:-1]:
            if not isinstance(node, dict) or not isinstance(node.get(part), dict):
                _fail(f"{args.repo} has no override for {key}", EXIT_REFUSED)
            parents.append((node, part))
            node = node[part]
        if not isinstance(node, dict) or path[-1] not in node:
            _fail(f"{args.repo} has no override for {key}", EXIT_REFUSED)
        del node[path[-1]]
        for parent, part in reversed(parents):
            if not parent[part]:
                del parent[part]
    if repo in repos:
        override = repos[repo]
        for name in ("engines", "order", "order_mode"):
            if name in override and not override[name]:
                del override[name]
        if not override:
            del repos[repo]
    if not repos:
        document.pop("repos", None)
    document["confirmed_at"] = now()
    save_profile(document)
    print(json.dumps(effective(document, args.repo), indent=2, sort_keys=True))


def command_silent(args: argparse.Namespace) -> None:
    """Query or change the repositories whose reviews post nothing to GitHub."""
    if args.add or args.remove:
        document = require_profile()
        patterns = list(document.get("silent", {}).get("repos", []))
        for pattern in args.add or []:
            if not SILENT_PATTERN_RE.fullmatch(pattern):
                _fail(f"invalid pattern {pattern!r}; expected OWNER/REPO, OWNER/* or *")
            if pattern.lower() not in patterns:
                patterns.append(pattern.lower())
        for pattern in args.remove or []:
            if pattern.lower() not in patterns:
                _fail(f"{pattern} is not in silent.repos", EXIT_REFUSED)
            patterns.remove(pattern.lower())
        if patterns:
            document["silent"] = {"repos": patterns}
        else:
            document.pop("silent", None)
        document["confirmed_at"] = now()
        save_profile(document)
    document = load_profile() or {}
    patterns = document.get("silent", {}).get("repos", [])
    report: dict[str, Any] = {"repos": patterns}
    if args.repo is not None:
        repository_key(args.repo)
        match = next((p for p in patterns if silent_pattern_matches(p, args.repo)), None)
        report.update({"repo": args.repo, "silent": match is not None, "pattern": match})
    print(json.dumps(report, sort_keys=True))


def command_resolve(args: argparse.Namespace) -> None:
    settings = resolve(args.engine, args.repo, args.role)
    if AGY_POLICY_ACTIVE and CLIS[args.engine] == "agy" and settings["source"] == "run-pinned":
        # Pins supply the model and effort. Placement follows the live profile,
        # so without a profile there is none to report.
        document = load_profile()
        if document is not None:
            merged = effective(document, args.repo)
            settings.update(reviewer_launch(document, merged, args.engine))
    print(json.dumps(settings, sort_keys=True))


def command_launch_args(args: argparse.Namespace) -> None:
    settings = resolve(args.engine, args.repo, args.role)
    print(settings["model"])
    print(settings["effort"])


def command_order(args: argparse.Namespace) -> None:
    merged = effective(require_profile(), args.repo)
    if args.tier not in merged["order"]:
        missing_error([f"order.{args.tier}"])
    print(",".join(merged["order"][args.tier]))


def command_detect(args: argparse.Namespace) -> None:
    # A missing CLI only suggests unavailability; setup asks the user to decide.
    report = {}
    for engine, cli in CLIS.items():
        installed = shutil.which(cli) is not None
        report[engine] = {
            "cli": cli,
            "installed": installed,
            "suggested_availability": AVAILABILITY[0 if installed else 1],
        }
    print(json.dumps(report, indent=2, sort_keys=True))


def command_check(args: argparse.Namespace) -> None:
    needs = [parse_need(item) for item in args.need] if args.need else NEEDS_ALL
    document = load_profile()
    merged = effective(document or {}, args.repo if document else None)
    explicit = bool(args.need)
    unavailable = sorted(
        {
            name
            for kind, name in needs
            if explicit
            and (
                (
                    kind not in ("order", "hosted", "checker", "policy")
                    and merged["engines"].get(name, {}).get("availability")
                    == "unavailable"
                )
                or (
                    kind == "checker"
                    and isinstance(merged.get("checker"), dict)
                    and merged["engines"]
                    .get(merged["checker"].get("engine"), {})
                    .get("availability")
                    == "unavailable"
                )
                or (
                    kind == "hosted"
                    and name == "reviewit"
                    and (document or {}).get("reviewit", {}).get("availability")
                    == "unavailable"
                )
            )
        }
    )
    missing = missing_keys(merged, needs)
    agy = (document or {}).get("agy")
    if ("policy", "agy") in needs and agy is None:
        missing += ["agy.plan", "agy.orchestration"]
    report = {
        "path": str(profile_path()),
        "configured": document is not None,
        "complete": document is not None and not missing and not unavailable,
        "missing": missing,
        "suggested": suggestions(merged, missing),
        "unavailable": unavailable,
        **order_mode_report(merged["order_mode"]),
    }
    if AGY_POLICY_ACTIVE and (not explicit or ("policy", "agy") in needs):
        # Separate from `missing`: an unanswered policy blocks only agy.
        report["agy"] = {"answered": agy is not None, **(agy or {})}
    print(json.dumps(report, indent=2, sort_keys=True))
    if unavailable:
        raise ProfileError(
            f"marked unavailable: {', '.join(unavailable)}", EXIT_REFUSED
        )
    if missing or document is None:
        raise ProfileError(
            f"missing {', '.join(missing) or 'the review profile'}", EXIT_UNCONFIGURED
        )


AGY_NOTICE_VERSION = 1  # raise only for a material change; it expires risk_ack
# The date the text and links were checked against Google's pages. None marks a draft.
AGY_NOTICE_CHECKED: str | None = None
AGY_DOCS = "https://antigravity.google"
AGY_NOTICE_SOURCES = (
    ("Terms", "/terms"),
    ("FAQ", "/docs/faq"),
    ("Headless mode", "/docs/cli/headless/"),
    ("Install and sign-in", "/docs/install?tab=cli"),
)
AGY_WHY = (
    "agy has its own gate because Google's pages restrict third-party and wrapped "
    "use of it. The gate follows the agy program, whichever model it runs. "
    "Saving manual mode requires a schema 7 reader for the shared profile, "
    "including when older checkouts try to use Claude or Codex."
)
AGY_NOTICE_BODY = f"""\
{AGY_WHY}

Consumer plans: Google's FAQ says wrapping agy in third-party coding agents or
applications "is not supported under consumer plans". Its Terms say using
third-party tools to access the service is a breach and may be grounds for
suspension or termination of your account. The default is manual: you start and
operate agy yourself. Opting in to automation records that you accept the risk.
It does NOT make the use compliant. Other documented sign-in routes are an API
key, Application Default Credentials (ADC), and Google Cloud browser sign-in
(Enterprise or pay-as-you-go).

Other plans: ActiveLoom cannot see your agreement, and Google's public pages do
not settle whether orchestrated agy use is allowed. Confirming a route does not
make a use compliant. ActiveLoom can check API-key and ADC configuration.
A business sign-in is declared by you and is not verified.

Terminal panes: the pages do not address terminal multiplexers. ActiveLoom
counts panes it drives as automation. That is its own cautious choice.

This is product policy, not legal advice."""


def agy_notice_label() -> str:
    checked = (
        f"checked against Google's pages on {AGY_NOTICE_CHECKED}"
        if AGY_NOTICE_CHECKED
        else "DRAFT: not yet checked against Google's pages"
    )
    return f"agy policy notice, version {AGY_NOTICE_VERSION} ({checked})"


def agy_notice() -> str:
    links = "\n".join(f"- {name}: {AGY_DOCS}{path}" for name, path in AGY_NOTICE_SOURCES)
    return f"{agy_notice_label()}\n\n{AGY_NOTICE_BODY}\n\nSources:\n{links}"


class AgyBlocked(Exception):
    """A refusal to start or enable agy. Its text never holds a setting's value."""

    def __init__(self, reason: str, detail: str, remedy: str, status: int = EXIT_REFUSED):
        super().__init__(detail)
        self.reason = reason
        self.detail = detail
        self.remedy = remedy
        self.status = status

    def message(self, action: str) -> str:
        return (
            f"{action} blocked: {self.detail}.\nWhy: {AGY_WHY}\nNext: {self.remedy}.\n"
            f"{agy_notice_label()}; run agy-notice to read it."
        )


def undetermined(detail: str, remedy: str) -> AgyBlocked:
    return AgyBlocked("route-undetermined", detail, remedy)


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    if len({key for key, _ in pairs}) != len(pairs):
        raise ValueError("duplicate key")
    return dict(pairs)


def _invalid_constant(_: str) -> NoReturn:
    raise ValueError("non-JSON numeric constant")


def _agy_json(text: str) -> Any:
    return json.loads(text, object_pairs_hook=_unique_keys, parse_constant=_invalid_constant)


def _agy_provider(text: str, label: str) -> tuple[bool, str | None]:
    """Whether one settings source sets modelProvider, and what it selects."""
    unclear = undetermined(
        f"modelProvider cannot be determined from {label}",
        f"make {label} a JSON object whose modelProvider is absent or set to gemini",
    )
    try:
        settings = _agy_json(text)
    except (ValueError, RecursionError):
        raise unclear from None
    if not isinstance(settings, dict):
        raise unclear
    spelled = [key for key in settings if key.casefold() == "modelprovider"]
    if not spelled:
        return False, None
    value = settings[spelled[0]]
    if spelled != ["modelProvider"] or value not in ("", "gemini"):
        raise unclear
    return True, value or None


def _read_agy_settings(path: Path, label: str) -> str | None:
    """Read one settings file. None means no such file; anything unclear blocks."""
    unclear = undetermined(f"{label} cannot be read", f"fix or remove {label}")
    try:
        try:
            os.lstat(path)
        except FileNotFoundError:
            return None
        # A pipe would hang here, or be drained before agy could read it.
        if not stat.S_ISREG(path.stat().st_mode):
            raise unclear
        return path.read_text(encoding="utf-8")
    except (OSError, ValueError):
        raise unclear from None


# Flags that take no value, so the argument after one is itself a flag.
# claude-cli-invocations:start
AGY_SWITCHES = (
    "--continue",
    "--dangerously-skip-permissions",
    "--disable-slash-commands",
    "--sandbox",
)
AGY_VALUE_OPTIONS = (
    "--model", "--effort", "--mode", "--add-dir", "--output-format",
    "--print-timeout", "--print", "-p",
)
# claude-cli-invocations:end
AGY_SETTINGS_FLAG_RE = re.compile(r"--?settings(?:=|\Z)", re.IGNORECASE)


def _agy_settings_overrides(launch_args: list[str]) -> list[str]:
    """The text of each --settings argument: inline JSON, or the file it names."""
    unclear = undetermined(
        "the --settings launch argument is ambiguous",
        "put --settings=VALUE first, with inline JSON or a regular file's absolute path",
    )
    overrides = []
    index = 0
    ambiguous_prefix = False
    while index < len(launch_args):
        arg = launch_args[index]
        if not AGY_SETTINGS_FLAG_RE.match(arg):
            index += 1
            if arg in AGY_VALUE_OPTIONS and index < len(launch_args):
                if not launch_args[index].startswith("-"):
                    index += 1
                    continue
            if arg not in AGY_SWITCHES and not (arg.startswith("-") and "=" in arg):
                # A positional argument or an option of uncertain arity makes
                # the interpretation of any later --settings uncertain.
                ambiguous_prefix = True
            continue
        flag, inline, value = arg.partition("=")
        if flag != "--settings" or ambiguous_prefix:
            raise unclear
        index += 1
        if not inline:
            value = launch_args[index] if index < len(launch_args) else ""
            index += 1
        if value.lstrip().startswith("{"):
            overrides.append(value)
            continue
        # agy may start in another directory, so a relative path is ambiguous.
        if not os.path.isabs(value):
            raise unclear
        text = _read_agy_settings(Path(value), "the --settings file")
        if text is None:
            raise unclear
        overrides.append(text)
    return overrides


def _agy_effective_provider(launch_args: list[str]) -> str | None:
    home = os.environ.get("HOME", "")
    if not os.path.isabs(home):
        raise undetermined(
            "HOME is not an absolute path, so agy's user settings cannot be found",
            "set HOME for the launch",
        )
    label = "agy's user settings file"
    path = Path(home) / ".gemini" / "antigravity-cli" / "settings.json"
    text = _read_agy_settings(path, label)
    user = (False, None) if text is None else _agy_provider(text, label)
    overrides = [
        _agy_provider(text, "--settings")
        for text in _agy_settings_overrides(launch_args)
    ]
    # Google documents neither which source wins nor whether --settings merges
    # with the user file or replaces it. Continue only if every reading agrees.
    possible = {value for is_set, value in [user, *overrides] if is_set}
    possible |= {value for _, value in overrides}
    if len(possible) > 1:
        raise undetermined(
            "the user settings and --settings can select different modelProvider values",
            "give modelProvider the same value in the user settings and every --settings",
        )
    return possible.pop() if possible else None


def check_agy_route(plan: str, launch_args: list[str]) -> str:
    """Block unless the launch's sign-in selectors fit the declared plan."""
    adc = os.environ.get("AGY_ADC_AUTH")
    if adc not in (None, "true"):
        raise undetermined(
            "AGY_ADC_AUTH has a value other than true",
            "set AGY_ADC_AUTH=true for ADC, or unset it",
        )
    provider = _agy_effective_provider(launch_args)
    if adc and provider:
        raise AgyBlocked(
            "route-conflict",
            "AGY_ADC_AUTH and modelProvider select different sign-in routes, and "
            "Google documents no order between them",
            "remove the selector your plan does not use",
        )
    selected = "api-key" if provider else "adc" if adc else None
    expected = plan if plan in ("api-key", "adc") else None
    if selected != expected:
        needs = {
            "api-key": "modelProvider set to gemini and AGY_ADC_AUTH unset",
            "adc": "AGY_ADC_AUTH=true and no modelProvider",
            None: "no modelProvider and AGY_ADC_AUTH unset",
        }[expected]
        raise AgyBlocked(
            "route-mismatch",
            f"the launch settings do not match the {plan} plan",
            f"use {needs} for this plan, or choose the plan you actually use",
        )
    if plan == "api-key" and not os.environ.get("GEMINI_API_KEY", "").strip():
        raise AgyBlocked(
            "route-mismatch",
            "the api-key plan needs a nonempty GEMINI_API_KEY",
            "set GEMINI_API_KEY in the environment agy will start with",
        )
    return "configuration-checked" if expected else "declared-not-verified"


def agy_decision(launch_args: list[str]) -> dict[str, Any]:
    """Read the saved profile now; run pins and repository overrides do not apply."""
    document = load_profile()
    agy = (document or {}).get("agy")
    if any(key.startswith("agy.") for key in FOREIGN_CONTENT):
        raise AgyBlocked(
            "profile-newer",
            "the saved agy policy holds settings this helper does not model",
            "sync this checkout",
            EXIT_INVALID,
        )
    if agy is None:
        raise AgyBlocked(
            "unanswered",
            "the agy plan question has not been answered",
            "run the review-setup skill and answer the agy plan question",
            EXIT_UNCONFIGURED,
        )
    plan = agy["plan"]
    if agy["orchestration"] == "manual":
        raise AgyBlocked(
            "manual",
            "the agy policy is manual, so only you may start or operate agy",
            "use another engine, or run the pass yourself where the workflow offers "
            f"one. To allow automation, run agy-enable --plan {plan} yourself",
        )
    # A newer copy's acknowledgement covers a notice at least as recent as this one.
    if "risk_ack" in agy and agy["risk_ack"]["notice_version"] < AGY_NOTICE_VERSION:
        raise AgyBlocked(
            "acknowledgement-outdated",
            "the notice changed after you accepted the consumer-plan risk",
            f"run agy-enable --plan {plan} yourself to read and accept it again",
        )
    return {
        "decision": "allowed",
        "plan": plan,
        "orchestration": agy["orchestration"],
        "route": check_agy_route(plan, launch_args),
    }


def command_agy_check(args: argparse.Namespace) -> None:
    if args.launch_args is not None and not AGY_POLICY_ACTIVE:
        print(json.dumps({"decision": "policy-inactive"}))
        return
    try:
        if args.launch_args is None:
            raise AgyBlocked(
                "invalid-arguments",
                "agy-check was not called as agy-check -- ARGS",
                "put every agy launch argument after --",
                EXIT_INVALID,
            )
        report = agy_decision(args.launch_args)
    except AgyBlocked as error:
        blocked = error
    except Exception:
        # Fail closed. The original error may quote a stored value, so drop it.
        blocked = AgyBlocked(
            "check-failed",
            "the saved review profile or launch settings could not be checked",
            "run check to see any profile error, then fix it and try again",
            EXIT_INVALID,
        )
    else:
        print(json.dumps(report, sort_keys=True))
        return
    print(json.dumps({"decision": "blocked", "reason": blocked.reason}, sort_keys=True))
    raise ProfileError(blocked.message("agy launch"), blocked.status)


def agy_phrase(plan: str) -> str:
    phrase = f"enable automated agy on {plan}"
    return f"{phrase} and accept the risk" if plan == "consumer" else phrase


def require_enable_route(plan: str) -> None:
    try:
        check_agy_route(plan, [])
    except AgyBlocked as error:
        raise ProfileError(error.message("agy-enable"), error.status) from None


def command_agy_enable(args: argparse.Namespace) -> None:
    """The only writer of `automated`. A terminal does not prove who typed."""
    if not AGY_POLICY_ACTIVE:
        _fail("policy-inactive: agy automation cannot be enabled yet", EXIT_REFUSED)
    plan = args.plan
    # Not argparse `choices`, whose error repeats whatever was typed.
    if plan not in AGY_PLANS:
        _fail(f"--plan: invalid value; expected one of {', '.join(AGY_PLANS)}")
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        _fail(
            "agy-enable needs a terminal; run it yourself, not through an agent",
            EXIT_REFUSED,
        )
    before = require_profile().get("agy")
    refuse_foreign_write()
    require_enable_route(plan)
    phrase = agy_phrase(plan)
    print(f"{agy_notice()}\n\nPlan to confirm: {plan}")
    print(f"To turn on automation, type exactly:\n{phrase}\n> ", end="", flush=True)
    try:
        typed = sys.stdin.readline().strip()
    except (KeyboardInterrupt, UnicodeError):
        typed = ""
    if typed != phrase:
        _fail("the phrase did not match; nothing was changed", EXIT_REFUSED)
    # Reload: the profile may have changed while this waited for the phrase.
    document = require_profile()
    if document.get("agy") != before:
        _fail(
            "the agy policy changed while waiting; nothing was changed. Run "
            "agy-enable again",
            EXIT_REFUSED,
        )
    require_enable_route(plan)
    document["agy"] = {"plan": plan, "orchestration": "automated"}
    document["confirmed_at"] = now()
    if plan == "consumer":
        document["agy"]["risk_ack"] = {
            "notice_version": AGY_NOTICE_VERSION,
            "accepted_at": document["confirmed_at"],
        }
    save_profile(document)
    print(json.dumps(document["agy"], indent=2, sort_keys=True))


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = root.add_subparsers(dest="command", required=True)
    commands.add_parser("path", help="print the profile path")
    commands.add_parser("defaults", help="print the recommended defaults")
    commands.add_parser("detect", help="report which engine CLIs are on PATH")
    show = commands.add_parser("show", help="print the stored profile, if any")
    show.add_argument("--repo")
    init = commands.add_parser("init", help="write a first profile")
    source = init.add_mutually_exclusive_group(required=True)
    source.add_argument("--accept-defaults", action="store_true")
    source.add_argument("--from-file")
    init.add_argument("--replace", action="store_true")
    init.add_argument("assignments", nargs="*")
    set_parser = commands.add_parser("set", help="change stored settings")
    set_parser.add_argument("--repo")
    set_parser.add_argument("assignments", nargs="+")
    unset = commands.add_parser("unset", help="remove a repository override")
    unset.add_argument("--repo", required=True)
    unset.add_argument("keys", nargs="*")
    for name in ("resolve", "launch-args"):
        command = commands.add_parser(name, help="settings one engine launches with")
        command.add_argument("--engine", required=True, choices=ENGINES)
        command.add_argument("--role", choices=ROLES, default="reviewer")
        command.add_argument("--repo")
    check = commands.add_parser(
        "check", help="report the keys a run needs that the profile lacks"
    )
    check.add_argument(
        "--need",
        nargs="+",
        action="extend",
        metavar="ENGINE[.worker]|order.TIER|checker",
    )
    check.add_argument("--repo")
    silent = commands.add_parser(
        "silent", help="repositories whose reviews keep their ledger local"
    )
    silent.add_argument("--repo", help="report whether this repository is silent")
    silent.add_argument("--add", action="append", metavar="PATTERN")
    silent.add_argument("--remove", action="append", metavar="PATTERN")
    order = commands.add_parser("order", help="engine order for a tier")
    order.add_argument("--tier", required=True, choices=TIERS)
    order.add_argument("--repo")
    commands.add_parser("agy-notice", help="print the versioned agy policy notice")
    commands.add_parser(
        "agy-check",
        help="exit 0 only if agy may start; put agy's launch arguments after --",
    )
    enable = commands.add_parser(
        "agy-enable", help="allow agy automation; the user runs this in a terminal"
    )
    enable.add_argument("--plan", required=True, metavar="|".join(AGY_PLANS))
    return root


HANDLERS = {
    "path": lambda args: print(profile_path()),
    "defaults": lambda args: print(
        json.dumps(load_defaults(), indent=2, sort_keys=True)
    ),
    "detect": command_detect,
    "show": command_show,
    "init": command_init,
    "set": command_set,
    "unset": command_unset,
    "resolve": command_resolve,
    "launch-args": command_launch_args,
    "order": command_order,
    "check": command_check,
    "silent": command_silent,
    "agy-notice": lambda args: print(agy_notice()),
    "agy-check": command_agy_check,
    "agy-enable": command_agy_enable,
}


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    launch_args: list[str] | None = []
    # Look past `--` too: argparse may drop a leading one and run the command.
    if next((arg for arg in argv if not arg.startswith("-")), None) == "agy-check":
        # Keep launch arguments away from argparse: its errors repeat them, and
        # --help exits 0. None marks arguments outside the `--` split.
        split = argv[0] == "agy-check" and argv[1:2] in ([], ["--"])
        launch_args = argv[2:] if split else None
        argv = ["agy-check"]
    args = parser().parse_args(argv)
    args.launch_args = launch_args
    try:
        HANDLERS[args.command](args)
    except ProfileError as error:
        if error.missing:
            print(json.dumps({"missing": error.missing, "path": str(profile_path())}))
        print(f"review profile: {error}", file=sys.stderr)
        return error.status
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
