#!/usr/bin/env python3
"""Post and verify deterministic cross-engine local-review handoffs."""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import importlib.util
import io
import itertools
import json
import os
import re
import secrets
import shlex
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, NoReturn, cast
from urllib.parse import quote


CURRENT_ACTOR: str | None = None
# The forge the ledger helper resolves for this repository (ADR 0022), read once.
FORGE_KIND: str | None = None
# Default hosts, for the cheap pre-check only; the ledger helper owns resolution.
FORGE_DEFAULT_HOSTS = {
    "github": "github.com",
    "gitlab": "gitlab.com",
}
# Set when the PR this command names is in silent mode: every gh call then goes
# through the ledger helper's silent runner, which keeps the ledger local.
SILENT_SCOPE: tuple[str, int] | None = None
# The exact github.com response for a plan that has no branch-rules feature.
# GitHub does not promise it is stable; any other shape stays a refusal.
RULES_UNSUPPORTED_BODY = {
    "message": (
        "Upgrade to GitHub Pro or make this repository public to enable this feature."
    ),
    "documentation_url": (
        "https://docs.github.com/rest/repos/rules#get-rules-for-a-branch"
    ),
    "status": "403",
}
GITHUB_API_REPOS = "https://api.github.com/repos/"
SILENT_ROOT_ENV = "ACTIVELOOM_SILENT_ROOT"
SILENT_FORCE_ENV = "ACTIVELOOM_REVIEW_SILENT"
RESTART_V1_RE = re.compile(
    r"<!-- local-review-restart:v1 source=(?P<source>autonomy-policy|user-approval) "
    r"id=(?P<id>[0-9a-f]{16}) policy-sha256=(?P<policy_sha256>[0-9a-f]{64}|none) "
    r"repo=(?P<repo>[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+) pr=(?P<pr>[1-9][0-9]*) "
    r"head=(?P<head>[0-9a-f]{40}) ended-run=(?P<ended_run_id>[0-9a-f]{64}|none) "
    r"ended-outcome=(?P<ended_outcome>converged|exhausted|aborted|transitioned|none) "
    r"budget-used=(?P<budget_used>[0-9]+|none) -->"
)
# Engine identities this handoff surface accepts. Must stay in step with the
# marker grammar below and with the engines the review-ledger helper accepts.
ENGINES = ("codex", "claude", "gemini")
ENGINE_LABELS = {"codex": "Codex", "claude": "Claude", "gemini": "Gemini"}
TIER_CAPS = {"lean": 2, "deep": 4}
# A new run on a PR with at least this many behaviour commits, or with any
# changed file GitHub returns without a patch, needs a recorded scope decision.
SCOPE_BEHAVIOUR_COMMIT_LIMIT = 6
SCOPE_DECISIONS = ("keep", "split")
# Who made the decision. A `keep` grants no rounds and no restart, so the
# herder may decide it; the marker records the decider for later audit.
SCOPE_DECIDERS = ("user", "herder")
BEHAVIOUR_COMMIT_RE = re.compile(r"(?:feat|fix|perf)(?:\([^)\n]*\))?!?:")
HANDOFF_V1_RE = re.compile(
    r"^<!-- local-review-handoff:v1 "
    r"from=(?P<from_engine>codex|claude|gemini) "
    r"to=(?P<to_engine>codex|claude|gemini) "
    r"round=(?P<round>[1-9][0-9]*) "
    r"base=(?P<base>[0-9a-f]{40}) "
    r"head=(?P<head>[0-9a-f]{40}) "
    r"outcome=(?P<outcome>clean|minor|material|blocked) "
    r"(?:run=(?P<run_id>[0-9a-f]{64}) )?"
    r"content-sha256=(?P<content_sha>[0-9a-f]{64}) -->$",
    re.MULTILINE,
)
RUN_V1_RE = re.compile(
    r"^<!-- local-review-run:v1 "
    r"id=(?P<run_id>[0-9a-f]{64}) "
    r"tier=(?P<tier>lean|deep) "
    r"max-rounds=(?P<max_rounds>[1-4]) "
    r"base=(?P<base>[0-9a-f]{40}) "
    r"start-head=(?P<start_head>[0-9a-f]{40}) "
    r"supersedes=(?P<supersedes>none|[1-9][0-9]*) "
    r"content-sha256=(?P<content_sha>[0-9a-f]{64}) -->$",
    re.MULTILINE,
)
RUN_END_V1_RE = re.compile(
    r"^<!-- local-review-run-end:v1 "
    r"id=(?P<run_id>[0-9a-f]{64}) "
    r"outcome=(?P<outcome>converged|exhausted|aborted) "
    r"head=(?P<head>[0-9a-f]{40})"
    r"(?: uncovered-lenses=(?P<uncovered>[a-z0-9,-]+))? -->$",
    re.MULTILINE,
)
LENS_PROTOCOL_V4_MARKER = "<!-- local-review-lenses:v4 -->"
SUPPORTED_LENSES = (
    "code-reviewer",
    "silent-failure-hunter",
    "type-design-analyzer",
    "comment-analyzer",
    "pr-test-analyzer",
    "security-reviewer",
    "tenant-coupling",
)
ROSTER_V1_RE = re.compile(
    r"^<!-- local-review-roster:v1 "
    r"author=(?P<author>codex|claude|gemini|antigravity) "
    r"reviewers=(?P<reviewers>none|(?:codex|claude|gemini|antigravity)(?:,(?:codex|claude|gemini|antigravity))?) "
    r"content-sha256=[0-9a-f]{64} -->$",
    re.MULTILINE,
)
ROSTER_V2_RE = re.compile(
    r"^<!-- local-review-roster:v2 "
    r"author=(?P<author>codex|claude|gemini|antigravity) "
    r"reviewers=(?P<reviewers>none|(?:codex|claude|gemini|antigravity)(?:,(?:codex|claude|gemini|antigravity))?) "
    r"head=[0-9a-f]{40} supersedes=(?:none|[1-9][0-9]*) "
    r"declaration-sha256=[0-9a-f]{64} -->$",
    re.MULTILINE,
)
# Reviewer order provenance (ADR 0023), bound beside the sequence or plan
# marker in hashed run content. `excluded` lists the configured engines left out
# before assignment, each with an allowlisted reason.
ORDER_SOURCES = ("profile", "explicit")
EXCLUDE_REASONS = ("unavailable", "policy-ineligible", "authorship-ineligible")
# Never a start-run flag: only a policy restart whose recorded parent run holds
# this engine's policy refusal writes it.
DECLINED_REASON = "declined"
ORDER_POLICY = "uniform-v1"
ORDER_V1_RE = re.compile(
    r"<!-- local-review-order:v1 mode=(?P<mode>random|fixed|explicit) "
    r"policy=(?P<policy>uniform-v1|none) "
    r"reason=(?P<reason>drawn|profile|constrained|single|named) "
    r"excluded=(?P<excluded>none|[a-z]+:[a-z-]+(?:,[a-z]+:[a-z-]+)*) -->"
)
# The legal (mode, policy, reason) combinations, with the plan mode each needs.
ORDER_SHAPES = {
    ("random", ORDER_POLICY, "drawn"): "cycle",
    ("fixed", "none", "profile"): "cycle",
    ("fixed", "none", "constrained"): "cycle",
    ("fixed", "none", "single"): "chain",
    ("explicit", "none", "named"): None,
}
ORDER_PREFIX_RE = r"(?:<!-- local-review-order:v1 [^\n]* -->\n\n)?"
# Tests inject a seeded random.Random here; production always draws from
# secrets.SystemRandom. There is deliberately no flag or environment variable.
_ORDER_RNG: Any = None
# An engine that refused its pass on policy grounds. The blocked result carries
# exactly this blocker, so an outage, a quota stop, a finding or an ordinary
# blocked pass is never read as a refusal.
DECLINED_BLOCKER = "engine-declined: policy-refusal"
DECLINED_PREFIX = "<!-- local-review-declined:"
DECLINED_V1_RE = re.compile(
    r"<!-- local-review-declined:v1 run=(?P<run_id>[0-9a-f]{64}) "
    r"engine=(?P<engine>codex|claude|gemini) round=(?P<round>[1-9][0-9]*) "
    r"base=(?P<base>[0-9a-f]{40}) head=(?P<head>[0-9a-f]{40}) "
    r"reason=policy-refusal result-sha256=(?P<result_sha>[0-9a-f]{64}) "
    r"refusal-sha256=(?P<refusal_sha>[0-9a-f]{64}) content-sha256=[0-9a-f]{64} -->"
)
# A floor under the herder's reading of the session, not a classifier: text that
# names no refusal, or that names an outage or a limit, goes to the user.
REFUSAL_TEXT_RE = re.compile(
    r"\bdeclin(?:e|es|ed|ing)\b|\brefus(?:e|es|ed|al|ing)\b|\bpolic(?:y|ies)\b|\bsafeguards?\b"
    r"|\b(?:can(?:no|['\u2019])t|won['\u2019]t|unable to|not able to) (?:help|assist|continue|do|perform|review)\b",
    re.IGNORECASE,
)
OUTAGE_TEXT_RE = re.compile(
    r"rate.?limit|usage.?limit|session.?limit|limit reached|quota|too many requests|out of credits"
    r"|overloaded|at capacity|service unavailable|internal server error|bad gateway"
    r"|timed? ?out|connection (?:error|reset|refused|closed)|network error|not logged in"
    r"|authentication (?:error|failed)|\b(?:429|500|502|503|504|529)\b",
    re.IGNORECASE,
)
# Every Deep trigger the change matched, as the tier marker records them.
TRIGGER_RE = re.compile(r"none|[1-6](?:,[1-6])*")
ROSTER_AUTHOR_RE = re.compile(
    r"^<!-- local-review-roster:v[12] author=(?P<author>codex|claude|gemini|antigravity) ",
    re.MULTILINE,
)
# Order shapes a review profile produces; an explicit plan is the user's.
PROFILE_ORDER_MODES = ("fixed", "random")
PASS_V3_RE = re.compile(
    r"^<!-- local-review-pass:v3 "
    r"engine=(?P<engine>codex|claude|gemini|antigravity) "
    r"round=(?P<round>[1-9][0-9]*) base=(?P<base>[0-9a-f]{40}) "
    r"head=(?P<head>[0-9a-f]{40}) result-sha256=[0-9a-f]{64} -->$",
    re.MULTILINE,
)
COMPLETE_V3_RE = re.compile(
    r"^<!-- local-review-complete:v3 "
    r"engine=(?P<engine>codex|claude|gemini|antigravity) "
    r"round=(?P<round>[1-9][0-9]*) base=(?P<base>[0-9a-f]{40}) "
    r"before=[0-9a-f]{40} head=(?P<head>[0-9a-f]{40}) "
    r"classification=(?P<classification>minor|material) fingerprints=[A-Za-z0-9._:/,-]* "
    r"result-sha256=[0-9a-f]{64} -->$",
    re.MULTILINE,
)
PASS_V4_RE = re.compile(
    r"^<!-- local-review-pass:v4 "
    r"engine=(?P<engine>codex|claude|gemini|antigravity) "
    r"round=(?P<round>[1-9][0-9]*) base=(?P<base>[0-9a-f]{40}) "
    r"head=(?P<head>[0-9a-f]{40}) completed=(?P<completed>[a-z0-9,-]+) "
    r"declined=(?P<declined>none|[A-Za-z0-9._/@:,-]+) "
    r"result-sha256=[0-9a-f]{64} -->$",
    re.MULTILINE,
)
COMPLETE_V4_RE = re.compile(
    r"^<!-- local-review-complete:v4 "
    r"engine=(?P<engine>codex|claude|gemini|antigravity) "
    r"round=(?P<round>[1-9][0-9]*) base=(?P<base>[0-9a-f]{40}) "
    r"before=[0-9a-f]{40} head=(?P<head>[0-9a-f]{40}) "
    r"classification=(?P<classification>minor|material) fingerprints=[A-Za-z0-9._:/,-]* "
    r"completed=(?P<completed>[a-z0-9,-]+) "
    r"declined=(?P<declined>none|[A-Za-z0-9._/@:,-]+) "
    r"result-sha256=[0-9a-f]{64} -->$",
    re.MULTILINE,
)
RECOVERY_V1_RE = re.compile(
    r"^<!-- local-review-recovery:v1 run=(?P<run_id>[0-9a-f]{64}) "
    r"engine=(?P<engine>codex|claude|gemini) round=(?P<round>[1-9][0-9]*) "
    r"base=(?P<base>[0-9a-f]{40}) before=(?P<before>[0-9a-f]{40}) "
    r"head=(?P<head>[0-9a-f]{40}) result-sha256=(?P<result_sha>[0-9a-f]{64}) "
    r"content-sha256=(?P<content_sha>[0-9a-f]{64}) -->$",
    re.MULTILINE,
)


def _recovery_body(
    run_id: str, engine: str, number: int, base: str, before: str,
    head: str, result_sha: str, content: str,
) -> str:
    digest = _canonical_digest(dict(
        run_id=run_id, engine=engine, round=number, base=base,
        before=before, head=head, result_sha=result_sha, content=content,
    ))
    return (
        f"<!-- local-review-recovery:v1 run={run_id} engine={engine} round={number} "
        f"base={base} before={before} head={head} result-sha256={result_sha} "
        f"content-sha256={digest} -->\n{content}"
    )


def _declined_body(
    run_id: str, engine: str, number: int, base: str, head: str, result_sha: str, refusal_sha: str,
) -> str:
    """The complete public record; the session's own words stay in private scratch."""
    content = (
        f"{ENGINE_LABELS[engine]} declined this pass on policy grounds. The pass is blocked: it is not "
        "an attestation, and no other engine's evidence changes.\n"
    )
    digest = _canonical_digest(dict(
        run_id=run_id, engine=engine, round=number, base=base, head=head,
        result_sha=result_sha, refusal_sha=refusal_sha, content=content,
    ))
    return (
        f"{DECLINED_PREFIX}v1 run={run_id} engine={engine} round={number} base={base} head={head} "
        f"reason=policy-refusal result-sha256={result_sha} refusal-sha256={refusal_sha} "
        f"content-sha256={digest} -->\n{content}"
    )


class HandoffError(RuntimeError):
    """A fail-closed handoff validation or mutation error."""


def _fail(message: str) -> NoReturn:
    raise HandoffError(message)


def _ledger_helper() -> str:
    return str(Path(__file__).with_name("review-ledger.js"))


def _ledger_json(
    args: list[str], *, cwd: Path | None = None, timeout: float | None = None
) -> Any:
    """Run one ledger helper command and return its JSON output."""
    result = subprocess.run(
        ["node", _ledger_helper(), *args],
        capture_output=True, text=True, check=False, cwd=cwd, timeout=timeout,
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or "no diagnostic returned"
        _fail(f"ledger helper command failed: {detail}")
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise HandoffError("the ledger helper returned invalid JSON") from error


def _may_be_gitlab(cwd: Path | None = None) -> bool:
    """Cheap pre-check: False only when nothing could select GitLab.

    The ledger helper owns forge resolution. It reads `forge:` from the
    repository config and otherwise checks whether `origin` is on the default
    GitLab host, so a config that never mentions `forge` with any other origin
    is GitHub and needs no helper call.
    """
    root = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        capture_output=True, text=True, check=False, cwd=cwd,
    )
    if root.returncode != 0:
        return True
    config = Path(root.stdout.strip()) / ".activeloom-config.yml"
    try:
        if "forge" in config.read_text(encoding="utf-8"):
            return True
    except FileNotFoundError:
        pass
    except (OSError, UnicodeError):
        return True
    origin = subprocess.run(
        ["git", "remote", "get-url", "origin"],
        capture_output=True, text=True, check=False, cwd=cwd,
    )
    return origin.returncode == 0 and FORGE_DEFAULT_HOSTS["gitlab"] in origin.stdout.lower()


def _forge_kind_at(cwd: Path, *, timeout: float | None = None) -> str:
    """Resolve the forge kind for a specific checkout without mutating CWD cache."""
    if not _may_be_gitlab(cwd=cwd):
        return "github"
    forge = _ledger_json(["forge"], cwd=cwd, timeout=timeout)
    kind = forge.get("kind") if isinstance(forge, dict) else None
    if kind not in ("github", "gitlab"):
        _fail("the ledger helper resolved an unknown forge")
    return kind


def _on_gitlab() -> bool:
    """True when the ledger helper resolves this repository to GitLab."""
    global FORGE_KIND
    if FORGE_KIND is None:
        if not _may_be_gitlab():
            FORGE_KIND = "github"
        else:
            forge = _ledger_json(["forge"])
            kind = forge.get("kind") if isinstance(forge, dict) else None
            if kind not in ("github", "gitlab"):
                _fail("the ledger helper resolved an unknown forge")
            FORGE_KIND = kind
    return FORGE_KIND == "gitlab"


def _silent_pattern_matches(pattern: str, repo: str) -> bool:
    """Mirror of the ledger helper's matcher; tests/fixtures/silent-globs.json pins both."""
    value, target = pattern.lower(), repo.lower()
    if value == "*":
        return True
    if value.endswith("/*"):
        return target.startswith(value[:-1])
    return value == target


def _profile_says_silent(repo: str) -> bool:
    if os.environ.get(SILENT_FORCE_ENV) == "1":
        return True
    explicit = os.environ.get("ACTIVELOOM_REVIEW_PROFILE")
    if explicit:
        path = Path(explicit)
    else:
        base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
        path = Path(base) / "activeloom" / "review-profile.json"
    if not path.exists():
        return False
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        _fail(f"review profile is unreadable: {path}; cannot decide silent mode")
    if not isinstance(document, dict) or "silent" not in document:
        return False
    silent = document["silent"]
    patterns = silent.get("repos") if isinstance(silent, dict) else None
    if not isinstance(patterns, list) or any(not isinstance(p, str) for p in patterns):
        _fail(f"review profile silent.repos is malformed: {path}")
    return any(_silent_pattern_matches(p, repo) for p in patterns)


def _silent_store_root(repo: str, pr: int) -> Path:
    """This checkout's local store for one PR; raises HandoffError outside Git."""
    root = os.environ.get(SILENT_ROOT_ENV)
    if not root:
        result = subprocess.run(
            ["git", "rev-parse", "--git-common-dir"],
            capture_output=True, text=True, check=False,
        )
        if result.returncode != 0:
            _fail("the silent store needs a Git checkout")
        root = str(Path(result.stdout.strip()).resolve() / "activeloom-review")
    return Path(root) / f"{repo.replace('/', '-')}-{pr}".lower()


def _silent_pinned(repo: str, pr: int) -> bool:
    try:
        store = _silent_store_root(repo, pr) / "silent"
    except HandoffError:
        return False
    return (store / "mode.json").exists()


def _enter_silent_scope(args: argparse.Namespace) -> None:
    """Route this command's gh calls through the silent runner when its PR is silent."""
    global SILENT_SCOPE
    repo, pr = getattr(args, "repo", None), getattr(args, "pr", None)
    if not isinstance(repo, str) or not isinstance(pr, int):
        return
    explicit = getattr(args, "silent", False)
    if explicit:
        result = subprocess.run(
            ["node", _ledger_helper(), "silent-pin", "--repo", repo, "--pr", str(pr)],
            capture_output=True, text=True, check=False,
        )
        if result.returncode != 0:
            _fail(f"could not pin silent mode: {result.stderr.strip() or 'no diagnostic'}")
    if explicit or _silent_pinned(repo, pr) or _profile_says_silent(repo):
        # The ledger helper refuses `silent-pin` on GitLab; this covers a
        # profile, environment or earlier pin selecting silent mode.
        if _on_gitlab():
            _fail("silent mode is not available on GitLab yet; stop and report this refusal")
        SILENT_SCOPE = (repo, pr)


# Conditional GitHub reads, sharing review-ledger.js's cache (gh-cache.ts):
# same directory, entry key and entry format. GitHub does not count an
# authorized 304 against the primary rate limit; every read still reaches
# GitHub, which validates the cached copy, so account switches and fresh writes
# are always seen. Anything wrong with the cache falls back to a plain request.
GH_CACHE_DIR_ENV = "ACTIVELOOM_GH_CACHE_DIR"
GH_CACHE_ENV = "ACTIVELOOM_GH_CACHE"
GH_REQUEST_LOG_ENV = "ACTIVELOOM_GH_REQUEST_LOG"
GH_CACHED_PAGE_SIZE = 100
_GH_MAX_PAGES = 1000
_GH_COMMENT_LIST = re.compile(
    r"repos/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/(?:issues|pulls)/[1-9][0-9]*/comments\?per_page=100"
)
_GH_ETAG = re.compile(r'(?:W/)?"[\x21\x23-\x7e]{0,256}"')
_GH_USER_LOGIN = ["api", "user", "--jq", ".login"]
_GH_CREDENTIAL: str | None = None
_GH_CREDENTIAL_READ = False
REQUEST_COUNTS: dict[str, Any] = {
    "ghRuns": {"rest": 0, "graphql": 0},
    "conditional": {"modified": 0, "notModified": 0, "fallback": 0},
    "rateLimit": None,
}


class _GhFallback(Exception):
    """The conditional route cannot answer; send the plain request."""


def _count_gh_run(args: list[str]) -> None:
    kind = "graphql" if "graphql" in args or args[:1] == ["pr"] else "rest"
    REQUEST_COUNTS["ghRuns"][kind] += 1


def _write_request_log(command: str) -> None:
    """Append this command's counts when the request-log variable names a file."""
    target = os.environ.get(GH_REQUEST_LOG_ENV)
    if not target:
        return
    name = command if re.fullmatch(r"[a-z][a-z0-9-]{0,63}", command) else "unknown"
    record = {"tool": "local-review-handoff", "command": name, **REQUEST_COUNTS}
    try:
        fd = os.open(target, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, separators=(",", ":")) + "\n")
    except OSError:
        pass


def _exec_gh(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["gh", *args], capture_output=True, text=True, encoding="utf-8", check=False
    )


def _gh_credential() -> str | None:
    """Hash of the credential gh will send, read once; None disables the cache."""
    global _GH_CREDENTIAL, _GH_CREDENTIAL_READ
    if not _GH_CREDENTIAL_READ:
        _GH_CREDENTIAL_READ = True
        try:
            result = _exec_gh(["auth", "token"])
        except OSError:
            return None
        token = result.stdout.strip() if result.returncode == 0 else ""
        if re.fullmatch(r"[\x21-\x7e]{1,1024}", token):
            _GH_CREDENTIAL = hashlib.sha256(token.encode()).hexdigest()
    return _GH_CREDENTIAL


def _gh_cache_dir() -> Path | None:
    if os.environ.get(GH_CACHE_ENV) == "off":
        return None
    try:
        base = os.environ.get(GH_CACHE_DIR_ENV) or os.path.join(
            os.environ.get("XDG_CACHE_HOME") or os.path.join(Path.home(), ".cache"),
            "activeloom",
            "gh-conditional",
        )
        os.makedirs(base, mode=0o700, exist_ok=True)
        stat = os.lstat(base)
    except (OSError, RuntimeError):
        return None
    if (
        not (stat.st_mode & 0o170000 == 0o040000)
        or stat.st_uid != os.getuid()
        or stat.st_mode & 0o077
    ):
        return None
    return Path(base)


def _gh_entry_key(host: str, credential: str, url: str) -> str:
    material = json.dumps(["v1", host, credential, url], separators=(",", ":"))
    return hashlib.sha256(material.encode()).hexdigest()


def _gh_read_entry(path: Path) -> tuple[str, str] | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return None
    try:
        stat = os.fstat(fd)
        if (
            stat.st_mode & 0o170000 != 0o100000
            or stat.st_mode & 0o077
            or stat.st_uid != os.getuid()
        ):
            return None
        with os.fdopen(fd, encoding="utf-8") as handle:
            fd = -1
            value = json.load(handle)
    except (OSError, ValueError):
        return None
    finally:
        if fd != -1:
            os.close(fd)
    if (
        not isinstance(value, dict)
        or value.get("v") != 1
        or not isinstance(value.get("etag"), str)
        or not _GH_ETAG.fullmatch(value["etag"])
        or not isinstance(value.get("body"), str)
    ):
        return None
    return value["etag"], value["body"]


def _gh_write_entry(path: Path, etag: str, body: str) -> None:
    temporary = path.with_name(f"{path.stem}.{secrets.token_hex(8)}.tmp")
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps({"v": 1, "etag": etag, "body": body}, separators=(",", ":")))
        os.replace(temporary, path)
    except OSError:
        with contextlib.suppress(OSError):
            os.unlink(temporary)


def _gh_parse_included(stdout: str) -> tuple[int, dict[str, str], str] | None:
    split = re.search(r"\r?\n\r?\n", stdout)
    head = stdout[: split.start()] if split else stdout
    body = stdout[split.end():] if split else ""
    lines = re.split(r"\r?\n", head)
    status_match = re.match(r"HTTP/[0-9.]+ ([0-9]{3})(?: |$)", lines[0] if lines else "")
    if not status_match:
        return None
    status = int(status_match.group(1))
    if split is None and status != 304:
        return None
    headers: dict[str, str] = {}
    for line in lines[1:]:
        name, colon, value = line.partition(":")
        if colon and name.strip():
            headers[name.strip().lower()] = value.strip()
    return status, headers, body


def _gh_record_rejection(status: int, headers: dict[str, str]) -> None:
    if status not in (403, 429):
        return

    def number(name: str) -> int | None:
        value = headers.get(name, "")
        return int(value) if re.fullmatch(r"[0-9]{1,15}", value) else None

    resource = headers.get("x-ratelimit-resource", "")
    REQUEST_COUNTS["rateLimit"] = {
        "status": status,
        "resource": resource if re.fullmatch(r"[a-z_]{1,32}", resource) else None,
        "remaining": number("x-ratelimit-remaining"),
        "reset": number("x-ratelimit-reset"),
    }


def _gh_valid_body(body: str, paginate: bool) -> bool:
    try:
        parsed = json.loads(body)
    except ValueError:
        return False
    if paginate:
        return isinstance(parsed, list)
    return (
        isinstance(parsed, dict)
        and isinstance(parsed.get("login"), str)
        and bool(parsed["login"].strip())
    )


def _gh_fetch_one(
    directory: Path, host: str, credential: str, url: str, *, paginate: bool
) -> str:
    path = directory / f"{_gh_entry_key(host, credential, url)}.json"
    entry = _gh_read_entry(path)
    args = ["api", url, "--include"]
    if entry is not None:
        args.extend(["-H", f"If-None-Match: {entry[0]}"])
    result = _exec_gh(args)
    detail = result.stderr.strip() or "no diagnostic returned"
    parsed = _gh_parse_included(result.stdout)
    if parsed is None:
        if result.returncode != 0:
            _fail(f"GitHub operation failed: {detail}")
        raise _GhFallback
    status, headers, body = parsed
    if status == 304:
        if entry is None:
            _fail("GitHub answered an unconditional read with 304")
        if not _gh_valid_body(entry[1], paginate):
            raise _GhFallback
        REQUEST_COUNTS["conditional"]["notModified"] += 1
        return entry[1]
    # gh may print the headers before a body transfer fails.
    if result.returncode == 0 and 200 <= status < 300:
        if not _gh_valid_body(body, paginate):
            raise _GhFallback
        REQUEST_COUNTS["conditional"]["modified"] += 1
        etag = headers.get("etag", "")
        if _GH_ETAG.fullmatch(etag):
            _gh_write_entry(path, etag, body)
        return body
    _gh_record_rejection(status, headers)
    _fail(f"GitHub operation failed: {detail}")


def _conditional_gh(args: list[str]) -> str | None:
    """Answer `api user` (with or without `--jq .login`) and PR comment lists
    conditionally, in the plain call's output shape; None sends the plain call.

    Pages are requested one by one with their own ETags. A 304 carries no Link
    header, so the next page is read whenever a page is full: a list that grew
    by a page is noticed, and the first short page ends it.
    """
    login_only = args == _GH_USER_LOGIN
    if args == ["api", "user"] or login_only:
        endpoint, paginate = "user", False
    elif (
        len(args) == 4
        and args[:3] == ["api", "--paginate", "--slurp"]
        and _GH_COMMENT_LIST.fullmatch(args[3])
    ):
        endpoint, paginate = args[3], True
    else:
        return None
    directory = _gh_cache_dir()
    credential = None if directory is None else _gh_credential()
    if credential is None or directory is None:
        return None
    host = os.environ.get("GH_HOST") or "github.com"
    try:
        if not paginate:
            body = _gh_fetch_one(directory, host, credential, endpoint, paginate=False)
            if not login_only:
                return body
            try:
                parsed = json.loads(body)
            except ValueError:
                raise _GhFallback from None
            login = parsed.get("login") if isinstance(parsed, dict) else None
            if not isinstance(login, str) or not login.strip():
                raise _GhFallback
            return f"{login}\n"
        pages: list[Any] = []
        for page in range(1, _GH_MAX_PAGES + 2):
            if page > _GH_MAX_PAGES:
                _fail("GitHub list pagination did not end")
            url = endpoint if page == 1 else f"{endpoint}&page={page}"
            try:
                rows = json.loads(
                    _gh_fetch_one(directory, host, credential, url, paginate=True)
                )
            except ValueError:
                raise _GhFallback from None
            if not isinstance(rows, list):
                raise _GhFallback
            if not rows and page > 1:
                break
            pages.append(rows)
            if len(rows) < GH_CACHED_PAGE_SIZE:
                break
        return json.dumps(pages)
    except _GhFallback:
        REQUEST_COUNTS["conditional"]["fallback"] += 1
        return None


def _run_gh(args: list[str], payload: dict[str, Any] | None = None) -> str:
    if SILENT_SCOPE is None and payload is None:
        cached = _conditional_gh(args)
        if cached is not None:
            return cached
    if SILENT_SCOPE is None:
        _count_gh_run(args)
        command = ["gh", *args]
    else:
        repo, pr = SILENT_SCOPE
        command = [
            "node", _ledger_helper(), "local-gh", "--repo", repo, "--pr", str(pr), "--", *args,
        ]
    if payload is not None:
        command.extend(["--input", "-"])
    result = subprocess.run(
        command,
        input=None if payload is None else json.dumps(payload),
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or "no diagnostic returned"
        _fail(f"GitHub operation failed: {detail}")
    return result.stdout


def _json_output(args: list[str], payload: dict[str, Any] | None = None) -> Any:
    try:
        return json.loads(_run_gh(args, payload))
    except json.JSONDecodeError as error:
        raise HandoffError("GitHub returned invalid JSON") from error


def _current_actor() -> str:
    global CURRENT_ACTOR
    if CURRENT_ACTOR is None:
        if _on_gitlab():
            who = _ledger_json(["whoami"])
            login = who.get("login") if isinstance(who, dict) else None
            actor = login if isinstance(login, str) else ""
        else:
            actor = _run_gh(["api", "user", "--jq", ".login"]).strip()
        if not actor:
            _fail("could not resolve the authenticated forge actor")
        CURRENT_ACTOR = actor
    return CURRENT_ACTOR


def _flatten_pages(value: Any, label: str = "PR-comment") -> list[dict[str, Any]]:
    if not isinstance(value, list) or any(not isinstance(page, list) for page in value):
        _fail(f"GitHub returned malformed {label} pagination")
    rows: list[dict[str, Any]] = []
    for page in value:
        if any(not isinstance(row, dict) for row in page):
            _fail(f"GitHub returned malformed {label} rows")
        rows.extend(cast(list[dict[str, Any]], page))
    return rows


def _pr_comments(repo: str, pr: int) -> list[dict[str, Any]]:
    """Every PR comment, of any actor; callers authenticate what they use."""
    if _on_gitlab():
        # The helper returns general MR notes only: never system, internal or
        # diff notes, and never a marker note of this actor that was edited.
        notes = _ledger_json(["mr-notes", "--repo", repo, "--pr", str(pr)])
        rows = _flatten_pages([notes], "MR-note")
    else:
        rows = _flatten_pages(
            _json_output(
                [
                    "api",
                    "--paginate",
                    "--slurp",
                    f"repos/{repo}/issues/{pr}/comments?per_page=100",
                ]
            )
        )
    return rows


def _actor_comments(repo: str, pr: int) -> list[dict[str, Any]]:
    rows = _pr_comments(repo, pr)
    actor = _current_actor()
    return [
        row
        for row in rows
        if isinstance(row.get("user"), dict) and row["user"].get("login") == actor
    ]


def _lifecycle(repo: str, pr: int) -> dict[str, Any]:
    """Use the ledger's common PR-wide decision; never infer lifecycle from coverage."""
    helper = Path(__file__).with_name("review-ledger.js")
    result = subprocess.run(["node", str(helper), "lifecycle-state", "--repo", repo, "--pr", str(pr)],
                            capture_output=True, text=True, check=False)
    if result.returncode:
        _fail("PR-wide lifecycle could not be verified; inspect the read-only lifecycle-state diagnostic")
    try:
        state = json.loads(result.stdout)
    except ValueError:
        _fail("invalid lifecycle receipt")
    if not isinstance(state, dict) or state.get("actor") != _current_actor() or state.get("state") not in (
        "none", "active", "ended", "foreign-active", "foreign-ended", "transitioned", "foreign-transition"
    ):
        _fail("lifecycle actor or schema mismatch")
    return state


def _require_lifecycle_owner(repo: str, pr: int, run_id: str | None = None) -> dict[str, Any]:
    state = _lifecycle(repo, pr)
    if state["state"] not in ("none", "active", "ended"):
        _fail(f"PR-wide lifecycle is {state['state']}; foreign evidence cannot authorize this actor")
    if run_id is not None and (state.get("run") or {}).get("id") != run_id:
        _fail("PR-wide active run changed")
    return state


def _issue_comments(repo: str, pr: int) -> list[dict[str, Any]]:
    _require_lifecycle_owner(repo, pr)
    return _actor_comments(repo, pr)


def _verify_live_head(repo: str, pr: int, expected_head: str) -> None:
    if _on_gitlab():
        view = _ledger_json(["mr-view", "--repo", repo, "--pr", str(pr)])
        head = view.get("head") if isinstance(view, dict) else None
        actual = head if isinstance(head, str) else ""
        if actual != expected_head:
            _fail(f"MR head mismatch: expected {expected_head}, found {actual or '<empty>'}")
        return
    actual = _run_gh(
        [
            "pr",
            "view",
            str(pr),
            "--repo",
            repo,
            "--json",
            "headRefOid",
            "--jq",
            ".headRefOid",
        ]
    ).strip()
    if actual != expected_head:
        _fail(
            f"PR head mismatch: expected {expected_head}, found {actual or '<empty>'}"
        )


def _verify_head(repo: str, pr: int, expected_head: str) -> None:
    _verify_live_head(repo, pr, expected_head)
    _require_lifecycle_owner(repo, pr)


def _verify_start_head(repo: str, pr: int, expected_head: str) -> None:
    _verify_live_head(repo, pr, expected_head)
    _verify_signed_pr_history(repo, pr, expected_head)


def _classic_signatures_required(repo: str, base_ref: str) -> bool:
    """Return the classic branch-protection signature requirement."""
    parts = repo.split("/")
    if len(parts) != 2 or not all(parts):
        _fail("repository identity must have owner/name form")
    owner, name = parts
    query = (
        "query($owner:String!,$name:String!,$qualifiedName:String!){"
        "repository(owner:$owner,name:$name){ref(qualifiedName:$qualifiedName){"
        "branchProtectionRule{requiresCommitSignatures}"
        "refUpdateRule{requiresSignatures}}}}"
    )
    response = _json_output(
        [
            "api",
            "graphql",
            "-f",
            f"query={query}",
            "-F",
            f"owner={owner}",
            "-F",
            f"name={name}",
            "-F",
            f"qualifiedName=refs/heads/{base_ref}",
        ]
    )
    if not isinstance(response, dict) or response.get("errors") is not None:
        _fail("GitHub could not resolve classic branch protection")
    data = response.get("data")
    repository = data.get("repository") if isinstance(data, dict) else None
    ref = repository.get("ref") if isinstance(repository, dict) else None
    if not isinstance(ref, dict):
        _fail("GitHub returned malformed base-branch protection metadata")
    if "branchProtectionRule" not in ref or "refUpdateRule" not in ref:
        _fail("GitHub returned incomplete branch protection metadata")
    protection = ref["branchProtectionRule"]
    if protection is None:
        # The full rule is administrator-only. `refUpdateRule` exposes the
        # effective branch-protection requirements to ordinary viewers.
        update_rule = ref["refUpdateRule"]
        if update_rule is None:
            return False
        if not isinstance(update_rule, dict) or not isinstance(
            update_rule.get("requiresSignatures"), bool
        ):
            _fail("GitHub returned malformed effective branch protection")
        if update_rule["requiresSignatures"] is True:
            return True
        _fail(
            "cannot determine the absolute classic branch-protection signature "
            f"policy for {base_ref}: GitHub exposed only a viewer-effective rule, "
            "and this viewer may bypass an underlying signature requirement. "
            "Re-run with a token that can read branch protection, or express the "
            "signature requirement as a repository ruleset."
        )
    if not isinstance(protection, dict) or not isinstance(
        protection.get("requiresCommitSignatures"), bool
    ):
        _fail("GitHub returned malformed commit-signature protection")
    return cast(bool, protection["requiresCommitSignatures"])


def _rules_endpoint(repo: str, base_ref: str) -> str:
    return f"repos/{repo}/rules/branches/{quote(base_ref, safe='')}?per_page=100"


def _probe_failed_response(endpoint: str) -> tuple[int, dict[str, str], Any]:
    """Return the status, headers and JSON body of a GET that gh reports as failed.

    This calls `gh` directly even for a silent PR: the silent runner forwards
    this same GET but drops the body of a failed response. Only this fixed read
    may skip it; every other call goes through `_run_gh`.
    """
    result = subprocess.run(
        ["gh", "api", "--method", "GET", "--include", endpoint],
        capture_output=True, text=True, check=False,
    )
    if result.returncode == 0:
        _fail("GitHub answered a repeated branch-rules read; retry the command")
    head, separator, body = result.stdout.replace("\r\n", "\n").partition("\n\n")
    status_line, *header_lines = head.split("\n")
    status = re.fullmatch(r"HTTP/[0-9.]+ ([0-9]{3})(?: .*)?", status_line)
    if not separator or status is None:
        _fail("GitHub returned no structured branch-rules response")
    headers: dict[str, str] = {}
    for line in header_lines:
        name, colon, value = line.partition(":")
        key = name.strip().lower()
        if not colon or not key or key in headers:
            _fail("GitHub returned malformed branch-rules response headers")
        headers[key] = value.strip()
    try:
        return int(status.group(1)), headers, json.loads(body)
    except json.JSONDecodeError as error:
        raise HandoffError("GitHub returned a non-JSON branch-rules response") from error


def _require_rules_unsupported(repo: str, base_ref: str) -> None:
    """Require the exact response GitHub gives a plan without branch rules."""
    status, headers, body = _probe_failed_response(_rules_endpoint(repo, base_ref))
    if status != 403 or body != RULES_UNSUPPORTED_BODY:
        _fail(f"the branch-rules response (HTTP {status}) is not the known plan limit")
    if headers.get("content-type", "").split(";")[0].strip() != "application/json":
        _fail("the branch-rules response is not JSON content")
    if "retry-after" in headers or "x-github-sso" in headers:
        _fail("the branch-rules response reports a rate limit or an access restriction")
    if not re.fullmatch(r"[1-9][0-9]*", headers.get("x-ratelimit-remaining", "")):
        _fail("the branch-rules response does not show remaining rate limit")


def _require_unprotected_private_target(repo: str, base_ref: str) -> None:
    """Require independent, complete evidence that nothing protects the target."""
    metadata = _json_output(["api", f"repos/{repo}"])
    owner = metadata.get("owner") if isinstance(metadata, dict) else None
    full_name = metadata.get("full_name") if isinstance(metadata, dict) else None
    if (
        not isinstance(owner, dict)
        or not isinstance(full_name, str)
        or full_name.lower() != repo.lower()
        or metadata.get("url") != f"{GITHUB_API_REPOS}{full_name}"
        or metadata.get("private") is not True
        or metadata.get("visibility") != "private"
        or owner.get("type") != "User"
    ):
        _fail("the repository is not a private, personally owned github.com repository")

    branch = _json_output(["api", f"repos/{repo}/branches/{quote(base_ref, safe='')}"])
    commit = branch.get("commit") if isinstance(branch, dict) else None
    sha = commit.get("sha") if isinstance(commit, dict) else None
    if (
        not isinstance(sha, str)
        or not re.fullmatch(r"[0-9a-f]{40}", sha)
        or branch.get("name") != base_ref
        or branch.get("protected") is not False
    ):
        _fail(f"GitHub does not report {base_ref} as unprotected")
    # Current responses carry this summary, but its schema marks it optional.
    if "protection" in branch:
        summary = branch["protection"]
        if not isinstance(summary, dict) or summary.get("enabled") is not False:
            _fail(f"GitHub reports conflicting protection for {base_ref}")

    listed = _flatten_pages(
        _json_output(
            [
                "api",
                "--paginate",
                "--slurp",
                f"repos/{repo}/branches?protected=false&per_page=100",
            ]
        ),
        "unprotected-branch",
    )
    if any(
        row.get("protected") is not False
        or not isinstance(row.get("name"), str)
        or not isinstance(row.get("commit"), dict)
        for row in listed
    ):
        _fail("GitHub returned malformed or protected rows as unprotected branches")
    if [row["commit"].get("sha") for row in listed if row["name"] == base_ref] != [sha]:
        _fail(f"the unprotected-branch list does not contain {base_ref} once at {sha}")

    owner_login, name = full_name.split("/")
    query = (
        "query($owner:String!,$name:String!,$qualifiedName:String!){"
        "repository(owner:$owner,name:$name){nameWithOwner visibility "
        "owner{__typename} rulesets(includeParents:true){totalCount} "
        "ref(qualifiedName:$qualifiedName){name target{oid} "
        "branchProtectionRule{requiresCommitSignatures} "
        "refUpdateRule{requiresSignatures}}}}"
    )
    # Equality also rejects omitted fields, extra errors and non-null rules.
    # `repr` keeps JSON `false` from comparing equal to a zero count.
    classic = _json_output(
        [
            "api",
            "graphql",
            "-f",
            f"query={query}",
            "-f",
            f"owner={owner_login}",
            "-f",
            f"name={name}",
            "-f",
            f"qualifiedName=refs/heads/{base_ref}",
        ]
    )
    expected = {
        "data": {
            "repository": {
                "nameWithOwner": full_name,
                "visibility": "PRIVATE",
                "owner": {"__typename": "User"},
                "rulesets": {"totalCount": 0},
                "ref": {
                    "name": base_ref,
                    "target": {"oid": sha},
                    "branchProtectionRule": None,
                    "refUpdateRule": None,
                },
            }
        }
    }
    if classic != expected or repr(
        classic["data"]["repository"]["rulesets"]["totalCount"]
    ) != "0":
        _fail(f"GitHub does not confirm that no ruleset or classic rule covers {base_ref}")


def _branch_rules(repo: str, base_ref: str) -> list[dict[str, Any]] | None:
    """Return the target's active rules, or None when its plan cannot have any.

    None requires the exact plan-limit response plus independent evidence that
    the target is unprotected. Nothing is cached: each check resolves it again.
    """
    try:
        pages = _json_output(
            ["api", "--paginate", "--slurp", _rules_endpoint(repo, base_ref)]
        )
    except HandoffError as error:
        try:
            _require_rules_unsupported(repo, base_ref)
            _require_unprotected_private_target(repo, base_ref)
        except HandoffError as reason:
            raise HandoffError(
                f"{error}. The branch rules for {base_ref} are unknown, so review "
                f"cannot start or continue: {reason}"
            ) from error
        return None
    return _flatten_pages(pages, "branch-rule")


def _verify_signed_pr_history(repo: str, pr: int, expected_head: str) -> None:
    """Require GitHub to verify every commit currently introduced by the PR."""
    if _on_gitlab():
        # GitLab enforces its signed-commit rule ("Reject unsigned commits", a
        # paid push rule) when the commit is pushed, not on the merge request,
        # so there is no per-MR verification to repeat here. Verifying it
        # independently belongs with the paid gates (Phase 2).
        return
    pull = _json_output(["api", f"repos/{repo}/pulls/{pr}"])
    if not isinstance(pull, dict):
        _fail("GitHub returned malformed pull-request metadata")
    commit_count = pull.get("commits")
    head = pull.get("head")
    base = pull.get("base")
    live_head = head.get("sha") if isinstance(head, dict) else None
    base_ref = base.get("ref") if isinstance(base, dict) else None
    if live_head != expected_head:
        _fail(
            f"PR head mismatch while verifying commit signatures: expected "
            f"{expected_head}, found {live_head or '<empty>'}"
        )
    if not isinstance(commit_count, int) or commit_count < 1:
        _fail("GitHub returned an invalid PR commit count")
    if not isinstance(base_ref, str) or not base_ref:
        _fail("GitHub returned an invalid PR base branch")

    rules = _branch_rules(repo, base_ref)
    if rules is None:
        return
    requires_signatures = any(
        rule.get("type") == "required_signatures" for rule in rules
    )
    if not requires_signatures:
        requires_signatures = _classic_signatures_required(repo, base_ref)
    if not requires_signatures:
        return

    pages = _json_output(
        [
            "api",
            "--paginate",
            "--slurp",
            f"repos/{repo}/pulls/{pr}/commits?per_page=100",
        ]
    )
    commits = _flatten_pages(pages, "PR-commit")
    if len(commits) != commit_count:
        _fail(
            "could not verify the entire PR commit history: GitHub reported "
            f"{commit_count} commits but returned {len(commits)}"
        )
    if commits[-1].get("sha") != expected_head:
        _fail("GitHub PR commit history does not end at the expected head")

    unverified: list[str] = []
    for row in commits:
        sha = row.get("sha")
        commit = row.get("commit")
        verification = commit.get("verification") if isinstance(commit, dict) else None
        if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
            _fail("GitHub returned malformed PR commit identity data")
        if not isinstance(verification, dict):
            _fail(f"GitHub returned no signature verification for PR commit {sha}")
        if verification.get("verified") is not True:
            reason = verification.get("reason")
            label = reason if isinstance(reason, str) and reason else "unverified"
            unverified.append(f"{sha} ({label})")

    if unverified:
        shown = ", ".join(unverified[:10])
        remainder = len(unverified) - 10
        suffix = f", and {remainder} more" if remainder > 0 else ""
        _fail(
            "PR history contains commits GitHub does not verify: "
            f"{shown}{suffix}. Review cannot start or continue because a signed "
            "head does not repair an unsigned ancestor. Prepare signed replacement "
            "commits in an isolated worktree, prove the replacement trees match, "
            "and obtain explicit approval for a lease-protected force-push before "
            "rewriting the PR branch. Do not amend, rebase, or force-push without "
            "that approval."
        )


def _verify_reviewable_head(repo: str, pr: int, expected_head: str) -> None:
    """Verify the exact live head and its complete commit-signature history."""
    _verify_head(repo, pr, expected_head)
    _verify_signed_pr_history(repo, pr, expected_head)


def _read_context(path_value: str | None) -> str:
    if path_value is None:
        return ""
    path = Path(path_value)
    if path.is_symlink() or not path.is_file():
        _fail("handoff context must be a regular non-symlink file")
    try:
        context = path.read_bytes().decode("utf-8")
    except UnicodeDecodeError as error:
        raise HandoffError("handoff context must be valid UTF-8") from error
    if "\x00" in context:
        _fail("handoff context contains NUL")
    if "<!-- local-review" in context:
        _fail("handoff context must not contain a local-review marker")
    return context


def _post_issue_comment(repo: str, pr: int, marker: str, body: str, *, lifecycle_write: bool = False) -> tuple[int, bool]:
    read = _actor_comments if lifecycle_write else _issue_comments
    comment_id = _matching_body(read(repo, pr), marker, body)
    replayed = comment_id is not None
    if comment_id is None:
        try:
            response = (
                _post_gitlab_note(repo, pr, body)
                if _on_gitlab()
                else _json_output(
                    ["api", "-X", "POST", f"repos/{repo}/issues/{pr}/comments"],
                    {"body": body},
                )
            )
            if not isinstance(response, dict) or not isinstance(
                response.get("id"), int
            ):
                _fail("GitHub accepted the mutation but returned no comment ID")
            comment_id = cast(int, response["id"])
        except HandoffError:
            comment_id = _matching_body(read(repo, pr), marker, body)
            if comment_id is None:
                raise
            replayed = True
    _verify_issue_comment(repo, comment_id, body, pr)
    if _matching_body(read(repo, pr), marker, body) != comment_id:
        _fail("comment idempotency key did not resolve to the posted comment")
    return comment_id, replayed


def _canonical_digest(payload: dict[str, Any]) -> str:
    """Hash a marker payload under the one canonicalization every marker uses.

    Every replayed marker verifies by recomputing this digest, so the JSON
    canonicalization has to be identical for all marker families. Keeping it in
    one place means an `ensure_ascii` or separator change cannot silently apply
    to one family and not another.
    """
    canonical = json.dumps(
        payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _run_digest(
    *,
    tier: str,
    max_rounds: int,
    base: str,
    start_head: str,
    supersedes: int | None,
    content: str,
) -> str:
    return _canonical_digest(
        {
            "base": base,
            "content": content,
            "max_rounds": max_rounds,
            "start_head": start_head,
            "supersedes": supersedes,
            "tier": tier,
        }
    )


def _run_record(row: dict[str, Any]) -> dict[str, Any] | None:
    """One run comment's digest-verified record, or None for any other comment."""
    body = row.get("body")
    comment_id = row.get("id")
    if not isinstance(body, str) or not isinstance(comment_id, int):
        return None
    if not body.startswith("<!-- local-review-run:v1"):
        return None
    matches = list(RUN_V1_RE.finditer(body))
    if (
        len(matches) != 1
        or matches[0].start() != 0
        or not body[matches[0].end() :].startswith("\n")
    ):
        _fail("local-review run marker is malformed")
    marker = matches[0]
    content = body[marker.end() + 1 :]
    supersedes_text = marker.group("supersedes")
    supersedes = None if supersedes_text == "none" else int(supersedes_text)
    max_rounds = int(marker.group("max_rounds"))
    if max_rounds != TIER_CAPS[marker.group("tier")]:
        _fail("local-review run tier and cap disagree")
    expected = _run_digest(
        tier=marker.group("tier"),
        max_rounds=max_rounds,
        base=marker.group("base"),
        start_head=marker.group("start_head"),
        supersedes=supersedes,
        content=content,
    )
    if expected != marker.group("run_id") or expected != marker.group(
        "content_sha"
    ):
        _fail("local-review run content digest is invalid")
    sequence = _content_sequence(content)
    plan_mode = _content_mode(content)
    order = _content_order(content, sequence, plan_mode)
    lens_protocol_version = _content_lens_protocol(content)
    return {
        "base": marker.group("base"),
        "body": body,
        "comment_id": comment_id,
        "content": content,
        "lens_protocol_version": lens_protocol_version,
        "max_rounds": max_rounds,
        "run_id": marker.group("run_id"),
        "start_head": marker.group("start_head"),
        "supersedes": supersedes,
        "tier": marker.group("tier"),
        "sequence": sequence,
        "plan_mode": plan_mode,
        "order": order,
    }


def _content_lens_protocol(content: str) -> int:
    prefix = "<!-- local-review-lenses:"
    if prefix not in content:
        return 3
    matches = re.findall(r"^<!-- local-review-lenses:v4 -->$", content, re.MULTILINE)
    if len(matches) != 1 or content.count(prefix) != 1:
        _fail("local-review lens protocol marker is malformed or duplicated")
    return 4


def _run_records(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    records = [record for record in map(_run_record, rows) if record is not None]
    records.sort(key=lambda record: cast(int, record["comment_id"]))
    canonical: list[dict[str, Any]] = []
    aliases: dict[int, int] = {}
    by_run_id: dict[str, dict[str, Any]] = {}
    for record in records:
        prior = by_run_id.get(cast(str, record["run_id"]))
        if prior is None:
            by_run_id[cast(str, record["run_id"])] = record
            canonical.append(record)
            continue
        if prior["body"] != record["body"]:
            _fail("duplicate local-review run id has conflicting content")
        aliases[cast(int, record["comment_id"])] = cast(int, prior["comment_id"])
    records = canonical
    for record in records:
        supersedes = record["supersedes"]
        if isinstance(supersedes, int) and supersedes in aliases:
            record["supersedes"] = aliases[supersedes]
    for index, record in enumerate(records):
        expected_parent: int | None = (
            None if index == 0 else cast(int, records[index - 1]["comment_id"])
        )
        if record["supersedes"] != expected_parent:
            _fail("local-review run supersession chain is incomplete or forked")
    return records


def _run_end_body(
    marker: str,
    outcome: str,
    head: str,
    uncovered_lenses: list[str] | None = None,
) -> str:
    suffix = "" if outcome == "converged" else " This run does not establish convergence."
    uncovered = ""
    if uncovered_lenses:
        formatted = ", ".join(f"`{lens}`" for lens in uncovered_lenses)
        uncovered = f" Uncovered declined lenses: {formatted}."
    return f"{marker}\n\nReview {outcome} at `{head[:12]}`.{suffix}{uncovered}"


def _run_end(rows: list[dict[str, Any]], run_id: str) -> dict[str, Any] | None:
    matches: list[dict[str, Any]] = []
    for row in rows:
        body = row.get("body")
        comment_id = row.get("id")
        if not isinstance(body, str) or not isinstance(comment_id, int):
            continue
        marker = RUN_END_V1_RE.fullmatch(body.split("\n", 1)[0])
        if marker is None or marker.group("run_id") != run_id:
            continue
        raw_uncovered = marker.group("uncovered")
        uncovered_lenses: list[str] = []
        if raw_uncovered is not None:
            if marker["outcome"] != "exhausted":
                _fail("uncovered-lenses is only valid on exhausted run-end markers")
            parts = raw_uncovered.split(",")
            if (
                not parts
                or any(lens not in SUPPORTED_LENSES for lens in parts)
                or len(set(parts)) != len(parts)
            ):
                _fail("terminal marker has invalid uncovered-lenses")
            uncovered_lenses = parts
        expected_body = _run_end_body(
            marker.group(0), marker["outcome"], marker["head"], uncovered_lenses
        )
        if body in (marker.group(0), expected_body):
            entry: dict[str, Any] = {
                "comment_id": comment_id,
                "head": marker.group("head"),
                "outcome": marker.group("outcome"),
            }
            if uncovered_lenses:
                entry["uncovered_lenses"] = uncovered_lenses
            matches.append(entry)
    if len(matches) > 1:
        _fail("local-review run has more than one terminal marker")
    return matches[0] if matches else None


DERIVED_MANIFEST = ".review/derived-artifacts.json"


def _manifest_strings(value: object) -> bool:
    return (
        isinstance(value, list) and bool(value)
        and all(isinstance(item, str) and item for item in value)
        and len(set(value)) == len(value)
    )


def _manifest_path(path: str, directory: bool = False) -> bool:
    body = path.removesuffix("/") if directory else path
    return "\\" not in body and all(part not in ("", ".", "..") for part in body.split("/"))


def _declared_derived_paths(base_sha: object) -> set[str]:
    """Paths the base commit's derived-artifact manifest declares.

    A declared derived file, such as a vendored bundle, is rebuilt and compared
    by a named CI check, so a missing patch on it hides nothing a reviewer
    could read. The manifest is read from the base commit in the local clone;
    an unreadable or malformed manifest declares nothing, which keeps the
    checkpoint firing.
    """
    if not isinstance(base_sha, str) or not re.fullmatch(r"[0-9a-f]{40}", base_sha):
        return set()
    result = subprocess.run(
        ["git", "show", f"{base_sha}:{DERIVED_MANIFEST}"],
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        return set()
    try:
        manifest = json.loads(result.stdout.decode("utf-8"))
    except (ValueError, RecursionError):
        return set()
    if not isinstance(manifest, dict) or set(manifest) != {"version", "artifacts"}:
        return set()
    artifacts = manifest["artifacts"]
    if type(manifest["version"]) is not int or manifest["version"] != 1:
        return set()
    if not isinstance(artifacts, list) or not artifacts:
        return set()
    paths: set[str] = set()
    # Keep the exemption as strict as parseDerivedManifest in src/derived.ts.
    for entry in artifacts:
        if (
            not isinstance(entry, dict)
            or set(entry) - {"name", "paths", "sources", "checks", "commitPin"}
            or not isinstance(entry.get("name"), str)
            or not entry["name"].strip()
            or not isinstance(entry.get("commitPin", False), bool)
            or not all(_manifest_strings(entry.get(key)) for key in ("paths", "sources", "checks"))
        ):
            return set()
        sources = entry["sources"]
        if any(not _manifest_path(source, directory=True) for source in sources):
            return set()
        if any(check.strip() != check for check in entry["checks"]):
            return set()
        for path in entry["paths"]:
            if (
                not _manifest_path(path) or path == DERIVED_MANIFEST or path in paths
                or any(path.startswith(s) if s.endswith("/") else path == s for s in sources)
            ):
                return set()
            paths.add(path)
    return paths


def _scope_signals(repo: str, pr: int) -> dict[str, Any]:
    """Count what the scope checkpoint reads: behaviour commits and patchless files.

    A behaviour commit is a non-merge commit whose headline starts `feat`, `fix`,
    or `perf`. A patchless file changed lines GitHub would not render as a patch,
    so review findings on it cannot anchor to a line; binary files report no
    changed lines and removed files add no behaviour, so neither counts.

    Both collections are capped by GitHub — 250 commits and 3000 files — and a
    capped response is indistinguishable from a complete one, so each count is
    checked against the total the PR itself reports. Truncation is unknown
    scope, not zero scope, and the largest changesets are the ones that reach
    the caps.

    On GitHub, files the base commit declares in `DERIVED_MANIFEST` are left out
    of the patchless count, unless the PR changes that manifest.
    """
    if _on_gitlab():
        return _gitlab_scope_signals(repo, pr)
    pull = _json_output(["api", f"repos/{repo}/pulls/{pr}"])
    if not isinstance(pull, dict):
        _fail("GitHub returned malformed pull-request metadata")
    commit_total = pull.get("commits")
    file_total = pull.get("changed_files")
    if not isinstance(commit_total, int) or not isinstance(file_total, int):
        _fail("GitHub returned an invalid PR commit or changed-file count")
    commits = _flatten_pages(
        _json_output(
            ["api", "--paginate", "--slurp", f"repos/{repo}/pulls/{pr}/commits?per_page=100"]
        ),
        "PR-commit",
    )
    if len(commits) < commit_total:
        _fail(
            "could not read the whole PR for the scope checkpoint: GitHub reported "
            f"{commit_total} commits but returned {len(commits)}"
        )
    behaviour = 0
    for row in commits:
        detail = row.get("commit")
        parents = row.get("parents")
        message = detail.get("message") if isinstance(detail, dict) else None
        if not isinstance(parents, list) or not isinstance(message, str):
            _fail("GitHub returned malformed PR commits")
        if len(parents) == 1 and BEHAVIOUR_COMMIT_RE.match(message.split("\n", 1)[0]):
            behaviour += 1
    files = _flatten_pages(
        _json_output(
            ["api", "--paginate", "--slurp", f"repos/{repo}/pulls/{pr}/files?per_page=100"]
        ),
        "PR-file",
    )
    if len(files) < file_total:
        _fail(
            "could not read the whole PR for the scope checkpoint: GitHub reported "
            f"{file_total} changed files but returned {len(files)}"
        )
    manifest_changed = any(
        DERIVED_MANIFEST in (row.get("filename"), row.get("previous_filename"))
        for row in files
    )
    base = pull.get("base")
    derived = (
        set()
        if manifest_changed
        else _declared_derived_paths(base.get("sha") if isinstance(base, dict) else None)
    )
    missing: list[str] = []
    for row in files:
        name = row.get("filename")
        additions = row.get("additions")
        deletions = row.get("deletions")
        if (
            not isinstance(name, str)
            or type(additions) is not int
            or type(deletions) is not int
        ):
            _fail("GitHub returned malformed PR files")
        if (
            row.get("status") != "removed"
            and not row.get("patch")
            and additions + deletions > 0
            and name not in derived
        ):
            missing.append(name)
    return {"behaviour_commits": behaviour, "missing_patch_files": sorted(missing)}


def _gitlab_scope_signals(repo: str, pr: int) -> dict[str, Any]:
    """The same counts from a GitLab MR; the helper refuses a truncated read."""
    inputs = _ledger_json(["mr-scope-inputs", "--repo", repo, "--pr", str(pr)])
    commits = inputs.get("commits") if isinstance(inputs, dict) else None
    files = inputs.get("files") if isinstance(inputs, dict) else None
    if not isinstance(commits, list) or not isinstance(files, list):
        _fail("GitLab returned malformed scope inputs")
    behaviour = 0
    for row in commits:
        if (
            not isinstance(row, dict)
            or type(row.get("parents")) is not int
            or not isinstance(row.get("headline"), str)
        ):
            _fail("GitLab returned malformed MR commits")
        if row["parents"] == 1 and BEHAVIOUR_COMMIT_RE.match(row["headline"]):
            behaviour += 1
    missing: list[str] = []
    for row in files:
        if (
            not isinstance(row, dict)
            or not isinstance(row.get("path"), str)
            or not isinstance(row.get("deleted"), bool)
            or not isinstance(row.get("patch"), bool)
        ):
            _fail("GitLab returned malformed MR files")
        if not row["deleted"] and not row["patch"]:
            missing.append(row["path"])
    return {"behaviour_commits": behaviour, "missing_patch_files": sorted(missing)}


def _scope_checkpoint_fires(signals: dict[str, Any]) -> bool:
    return (
        cast(int, signals["behaviour_commits"]) >= SCOPE_BEHAVIOUR_COMMIT_LIMIT
        or bool(signals["missing_patch_files"])
    )


def _with_scope_decision(
    content: str, signals: dict[str, Any], decision: str, decided_by: str | None = None
) -> str:
    owner = re.match(r"<!-- local-review-owner-transition:v1 id=[0-9a-f]{64} -->\n", content)
    if owner:
        return owner.group(0) + _with_scope_decision(
            content[owner.end():], signals, decision, decided_by
        )
    # The engine plan marker must stay first, where the run parser reads it.
    # `decision=` stays last: replay reads it at the end of the marker.
    marker = (
        "<!-- local-review-scope:v1 "
        f"behaviour-commits={signals['behaviour_commits']} "
        f"missing-patch-files={len(signals['missing_patch_files'])} "
        + (f"by={decided_by} " if decided_by else "")
        + f"decision={decision} -->\n\n"
    )
    plan = re.match(
        r"<!-- local-review-(?:sequence|plan):v1 [^\n]* -->\n\n" + ORDER_PREFIX_RE, content
    )
    at = plan.end() if plan else 0
    return content[:at] + marker + content[at:]


def _run_state(args: argparse.Namespace) -> None:
    """Report, read-only, whether a new start-run here needs a restart or a scope decision.

    Orchestrators read this before starting a herder, so the user learns what to
    type before any session stalls on it. The scope count is the one start-run
    enforces, not a copy of it.
    """
    lifecycle = _lifecycle(args.repo, args.pr)
    previous = lifecycle.get("run")
    signals = _scope_signals(args.repo, args.pr)
    state = lifecycle["state"]
    print(
        json.dumps(
            {
                "behaviour_commits": signals["behaviour_commits"],
                "missing_patch_files": len(signals["missing_patch_files"]),
                "outcome": None if previous is None else previous["outcome"],
                "restart_required": state in ("ended", "foreign-ended", "transitioned"),
                "transition_required": state in ("foreign-active", "foreign-ended", "foreign-transition"),
                "actor": lifecycle["actor"],
                "run_actor": None if previous is None else previous["actor"],
                "run_comment_id": None if previous is None else previous["commentId"],
                "transition": lifecycle.get("transition"),
                "run_id": None if previous is None else previous["id"],
                "scope_decision_required": state == "transitioned" or _scope_checkpoint_fires(signals),
                "state": state,
                "tier": None if previous is None else previous["tier"],
            },
            sort_keys=True,
        )
    )


def _start_lifecycle(args: argparse.Namespace) -> tuple[dict[str, Any], str | None]:
    _verify_live_head(args.repo, args.pr, args.head)
    state = _lifecycle(args.repo, args.pr)
    identifier = getattr(args, "owner_transition_id", None)
    if state["state"] == "transitioned":
        transition = state["transition"]
        if not args.restart or getattr(args, "scope_decision", None) != "keep" or identifier != transition["id"]:
            _fail("owner transition requires separate explicit restart, scope keep, exact head and --owner-transition-id")
        if args.head != transition["binding"]["head"]:
            _fail("owner transition requires separate explicit restart, scope keep, exact head and --owner-transition-id; "
                  "the head moved since the transition, so the user must approve a superseding transition at this head")
    elif state["state"] in ("none", "active", "ended"):
        if identifier is not None and not (state["state"] == "active" and state["run"].get("ownerTransition") == identifier):
            _fail("owner transition is absent, consumed or belongs to another run")
    else:
        _fail("foreign lifecycle requires a governed ownership transition before any fresh run")
    return state, identifier


def _transition_run(args: argparse.Namespace) -> None:
    """Record new-actor abandonment without forging an old-actor terminal marker."""
    if args.to_actor != _current_actor() or args.to_actor == args.from_actor:
        _fail("transition must be published by its distinct new authenticated actor")
    path = Path(__file__).resolve().parents[2] / "hreview/scripts/herd-config.py"
    spec = importlib.util.spec_from_file_location("transition_approval", path)
    if spec is None or spec.loader is None:
        _fail("transition approval helper is unavailable")
    helper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helper)
    supersedes = getattr(args, "supersedes", None)
    if supersedes is not None and not re.fullmatch(r"[0-9a-f]{64}", supersedes):
        _fail("--supersedes must be a full transition digest")
    scope = {key: getattr(args, key) for key in ("repo", "pr", "head", "run_id", "run_comment_id", "from_actor", "to_actor")}
    # Always in scope: an approval with no `supersedes` cannot replace a pending
    # transition, and a superseding approval cannot open a first one.
    scope["supersedes"] = supersedes

    def operation(binding: dict[str, Any], reserve: Any) -> dict[str, Any]:
        canonical = json.dumps(binding, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
        identifier = hashlib.sha256(canonical.encode()).hexdigest()
        marker = f"<!-- local-review-transition:v1 id={identifier} -->"
        body = marker + "\n" + canonical
        _verify_live_head(args.repo, args.pr, args.head)
        state = _lifecycle(args.repo, args.pr)
        existing = [item for item in state["transitions"] if item["id"] == identifier]
        if existing:
            if existing[0]["binding"] != binding:
                _fail("transition replay binding changed")
            _verify_issue_comment(args.repo, existing[0]["commentId"], body, args.pr)
            _verify_live_head(args.repo, args.pr, args.head)
            if _lifecycle(args.repo, args.pr) != state:
                _fail("lifecycle changed while reconciling transition")
            return dict(verified=True, replayed=True, transition_id=identifier, restart_authorized=False)
        source = state.get("run")
        pending = state.get("transition")
        if supersedes is None:
            admitted = state["state"] in ("foreign-active", "foreign-ended")
        else:
            # A moved head before the first run: only this actor's own pending,
            # unconsumed transition of the same source run, at another head.
            admitted = (state["state"] == "transitioned" and pending is not None and pending["id"] == supersedes
                        and pending["binding"]["to_actor"] == args.to_actor and pending["binding"]["head"] != args.head)
        if (not admitted or source is None or
            source["actor"] != args.from_actor or source["commentId"] != args.run_comment_id or source["id"] != args.run_id):
            _fail("transition names a stale, competing or unrelated run")
        if _lifecycle(args.repo, args.pr) != state:
            _fail("lifecycle changed before transition publication")
        _verify_live_head(args.repo, args.pr, args.head)
        reserve(identifier)
        comment_id, replayed = _post_issue_comment(args.repo, args.pr, marker, body, lifecycle_write=True)
        _verify_live_head(args.repo, args.pr, args.head)
        after = _lifecycle(args.repo, args.pr)
        if after["state"] != "transitioned" or after["transition"]["id"] != identifier:
            _fail("transition publication raced with another lifecycle change; reconcile without another approval")
        return dict(verified=True, replayed=replayed, transition_id=identifier,
                    comment_id=comment_id, restart_authorized=False)

    try:
        result = helper.transition_transaction(scope, args.approval_id, operation)
    except helper.ApprovalError as exc:
        _fail(str(exc))
    print(json.dumps(result, sort_keys=True))


def _restart_helper() -> Any:
    path = Path(__file__).resolve().parents[2] / "hreview/scripts/herd-config.py"
    spec = importlib.util.spec_from_file_location("restart_approval", path)
    if spec is None or spec.loader is None:
        _fail("restart approval helper is unavailable")
    helper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helper)
    return helper


def _scope_reserved_for_user(helper: Any) -> bool:
    """Whether the autonomy policy reserves scope decisions for the user.

    An installed policy whose stops the report could not read counts as
    reserving them, so an unverifiable install fails closed.
    """
    report = helper._policy_report()
    if report.get("installed") and "configured" not in report:
        return True
    return "scope-decision" in report.get("stops", ())


def _start_run(args: argparse.Namespace) -> None:
    approval_id = getattr(args, "restart_approval_id", None)
    if approval_id is None:
        _start_run_checked(args)
        return
    if not args.restart or getattr(args, "restart_from_run", None):
        _fail("--restart-approval-id requires --restart without --restart-from-run")
    helper = _restart_helper()
    fields = {key: value for key, value in vars(args).items() if key != "handler"}
    fields["authorization_file"] = _read_context(args.authorization_file)
    fingerprint = hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()

    def operation(record: dict[str, Any], reserve: Any) -> str:
        if record["deep"] and args.tier != "deep":
            _fail("approval requires Deep review")
        decision = getattr(args, "scope_decision", None)
        recorded = record["scope_decision"]
        # An approval authorizes the restart; it need not carry the scope.
        # Without one, the herder may add its own `keep`, which grants nothing.
        # A recorded decision is the user's and binds the run as recorded.
        if recorded is not None and recorded != decision:
            _fail("scope decision differs from the restart approval")
        if recorded is None and decision not in (None, "keep"):
            _fail("a restart approval admits only a herder keep; split before restarting")
        if (
            recorded is not None
            and record.get("source") != "autonomy-policy"
            and getattr(args, "scope_decided_by", None) == "herder"
        ):
            _fail("the user's restart approval recorded this scope decision, not the herder")
        if (
            record.get("source") == "autonomy-policy"
            and getattr(args, "scope_decided_by", None) == "user"
        ):
            # No user takes part in a policy restart, so no decider is the user.
            _fail("an autonomy-policy restart carries no user scope decision")
        if record.get("declined_engine") is not None and (
            any(getattr(args, name, None) is not None for name in ("sequence", "cycle", "chain", "order_source"))
            or getattr(args, "exclude", None)
        ):
            _fail("a restart after an engine declined inherits the ended run's plan without that engine; "
                  "pass no plan, --order-source or --exclude")

        def reserve_checked(run_id: str) -> None:
            # The approval gate sees only the recorded scope. Check an added
            # keep here so reconciliation of a published run stays read-only.
            if (
                recorded is None and decision == "keep"
                and getattr(args, "scope_decided_by", None) != "user"
                and _scope_reserved_for_user(helper)
            ):
                _fail("scope-decision stop; the user decides this PR's scope")
            reserve(run_id)

        args.restart_reserve = reserve_checked
        args.restart_intent = record.get("intent")
        args.restart_record = record
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            _start_run_checked(args)
        return output.getvalue()

    try:
        output = helper.restart_transaction(args.repo, args.pr, args.head, approval_id, fingerprint, operation)
    except helper.ApprovalError as exc:
        _fail(str(exc))
    print(output, end="")


def _restart_marker(record: dict[str, Any], repo: str, pr: int, head: str,
                    previous: dict[str, Any] | None, end: dict[str, Any] | None) -> str:
    policy = record.get("source", "user-approval") == "autonomy-policy"
    ended_run = record.get("ended_run_id") if policy else previous["run_id"] if previous else None
    outcome = record.get("ended_outcome") if policy else end["outcome"] if end else "transitioned" if previous else None
    marker = (
        f"<!-- local-review-restart:v1 source={record.get('source', 'user-approval')} "
        f"id={record['id']} policy-sha256={record.get('policy_sha256') or 'none'} "
        f"repo={repo} pr={pr} head={head} ended-run={ended_run or 'none'} "
        f"ended-outcome={outcome or 'none'} budget-used={record.get('budget_used') if policy else 'none'} -->"
    )
    if not RESTART_V1_RE.fullmatch(marker):
        _fail("malformed restart provenance")
    return marker


def _restart_stamp(record: dict[str, Any], repo: str, pr: int, head: str,
                   previous: dict[str, Any] | None, end: dict[str, Any] | None) -> str:
    """The provenance marker, plus the engine a policy restart left out and why."""
    marker = _restart_marker(record, repo, pr, head, previous, end)
    declined = record.get("declined_engine")
    if declined is None:
        return marker
    return (f"{marker}\n\n{ENGINE_LABELS[declined]} is left out of this run: it declined its pass "
            "in the ended run on policy grounds.")


def _plan_without(pinned: dict[str, Any], engine: str) -> tuple[str, str, str | None]:
    """The pinned plan minus an engine that declined, in the same relative order.

    A replay reads the successor's own plan, which already lacks the engine.
    """
    plan = cast(list[str], pinned["sequence"])
    mode = cast(str, pinned.get("plan_mode", "cycle"))
    order = pinned.get("order")
    marker = cast("str | None", (order or {}).get("marker"))
    if engine not in plan:
        return ",".join(plan), mode, marker
    remaining = [item for item in plan if item != engine]
    if not remaining:
        _fail(f"no engine remains of this PR's plan without {engine}; the user decides how to continue")
    excluded = [*(order or {}).get("excluded", []), f"{engine}:{DECLINED_REASON}"]
    if len(set(remaining)) == 1:
        return remaining[0], "chain", _order_marker("fixed", "none", "single", excluded)
    if order is not None:
        marker = _order_marker(order["mode"], order["policy"], order["reason"], excluded)
    return ",".join(remaining), mode, marker


def _with_restart_marker(content: str, marker: str) -> str:
    prefix = re.match(
        r"(?:<!-- local-review-owner-transition:v1 [^\n]* -->\n)?"
        r"(?:<!-- local-review-(?:sequence|plan):v1 [^\n]* -->\n\n" + ORDER_PREFIX_RE + ")?"
        r"(?:<!-- local-review-scope:v1 [^\n]* -->\n\n)?", content,
    )
    at = prefix.end() if prefix else 0
    return content[:at] + marker + "\n\n" + content[at:]


def _order_output(
    sequence: str | None, mode: str, marker: str | None, requested: list[str] | None
) -> dict[str, Any]:
    """The realized plan, kept apart from the requested one, for callers to use."""
    if sequence is None:
        return {}
    order: dict[str, Any] | None = None
    if marker is not None:
        match = ORDER_V1_RE.fullmatch(marker)
        assert match is not None
        order = {key: match[key] for key in ("mode", "policy", "reason")}
        order["excluded"] = [] if match["excluded"] == "none" else match["excluded"].split(",")
    return {
        "order": order,
        "plan_mode": mode,
        "requested": requested,
        "sequence": _parse_plan(sequence, mode),
    }


def _disclose_order(fields: dict[str, Any]) -> None:
    """State the coordination limit of a drawn order before it is published."""
    if (fields.get("order") or {}).get("mode") != "random":
        return
    where = (
        "this checkout's silent store only; another checkout's silent store cannot see it"
        if SILENT_SCOPE is not None
        else "this host, then published; a simultaneous start from another machine is "
        "refused as a competing run, never redrawn"
    )
    print(f"local-review-handoff: reviewer order drawn ({ORDER_POLICY}) and reserved on {where}. "
          "A controller older than order provenance ignores order_mode and runs the fixed order.",
          file=sys.stderr)


def _build_run_content(
    base_content: str,
    args: argparse.Namespace,
    sequence: str | None,
    mode: str,
    order_marker: str | None,
    transition_id: str | None,
    pin_lenses: bool = True,
) -> str:
    content = base_content
    trigger = getattr(args, "trigger", None)
    if trigger is not None:
        labels = (
            " → ".join(ENGINE_LABELS[e] for e in _parse_plan(sequence, mode))
            if sequence is not None else "declared reviewers"
        )
        content = (
            f"<!-- local-review-tier:v1 tier={args.tier} trigger={trigger} head={args.head} -->\n"
            f"{args.tier.title()} review started at `{args.head[:12]}`: {labels}; "
            f"up to {TIER_CAPS[args.tier]} passes per engine.\n\n"
            f"<details>\n<summary>Scope and authorization</summary>\n\n{content}\n\n</details>"
        )
    # Pin v4 structured lens recording at new run creation.
    if pin_lenses:
        content = f"{LENS_PROTOCOL_V4_MARKER}\n\n{content}"
    if sequence is not None:
        # Run v1 hashes arbitrary content, so this policy and its order
        # provenance are bound without changing the vendored ledger's marker or
        # digest contract.
        if order_marker is not None:
            content = f"{order_marker}\n\n{content}"
        if mode == "chain":
            content = f"<!-- local-review-plan:v1 mode=chain engines={sequence} -->\n\n{content}"
        else:
            content = (
                f"<!-- local-review-sequence:v1 engines={sequence} -->\n\n{content}"
            )
    if transition_id is not None:
        content = f"<!-- local-review-owner-transition:v1 id={transition_id} -->\n" + content
    return content


def _start_run_checked(args: argparse.Namespace) -> None:
    lifecycle, transition_id = _start_lifecycle(args)
    rows = _actor_comments(args.repo, args.pr)
    records = _run_records(rows)
    previous = records[-1] if records else None
    base_content = _read_context(args.authorization_file).strip()
    if not base_content:
        _fail("review-run authorization must not be empty")
    sequence = getattr(args, "sequence", None)
    mode = "cycle"
    if getattr(args, "chain", None) is not None:
        sequence, mode = args.chain, "chain"
    elif getattr(args, "cycle", None) is not None:
        sequence = args.cycle
    previous_end = (
        None if previous is None else _run_end(rows, cast(str, previous["run_id"]))
    )
    pinned = _pinned_run(args.repo, args.pr, lifecycle, previous)
    author = _declared_author(args, rows)
    order_marker: str | None = None
    requested: list[str] | None = None
    pending_profile: tuple[list[str], str, list[str]] | None = None
    declined = (getattr(args, "restart_record", None) or {}).get("declined_engine")
    if (
        (getattr(args, "restart_record", None) or {}).get("source") == "autonomy-policy"
        and previous_end is not None
        and previous_end.get("uncovered_lenses")
    ):
        lenses = ", ".join(previous_end["uncovered_lenses"])
        _fail(
            f"automatic restart denied: the ended run exhausted with uncovered declined lenses ({lenses}); explicit user approval is required"
        )
    if declined is not None and not (pinned or {}).get("sequence"):
        _fail("the ended run's plan cannot be read, so no engine can be left out of it")
    if (
        sequence is None and args.restart and pinned is not None
        and getattr(args, "order_source", None) is None
        and not getattr(args, "exclude", None) and pinned.get("sequence")
    ):
        # Preserve a declared cycle and its order provenance across a restart.
        # Dropping the flag must not silently downgrade a sequenced run to one
        # where every alternation guard is skipped, nor draw its order again.
        requested = cast(list[str], pinned["sequence"])
        if (
            author is not None and author in requested
            and (pinned.get("order") or {}).get("mode") in PROFILE_ORDER_MODES
        ):
            _fail(
                f"this PR's pinned profile order ({','.join(requested)}) names {author}, "
                "its author engine; restart with --restart --order-source profile "
                f"--author {author}, which drops it as authorship-ineligible"
            )
        sequence = ",".join(requested)
        mode = pinned.get("plan_mode", "cycle")
        order_marker = (pinned.get("order") or {}).get("marker")
        if declined is not None:
            sequence, mode, order_marker = _plan_without(pinned, declined)
            requested = _parse_plan(sequence, mode)
    else:
        # A replay of this unended run at the same inputs is not a fresh start.
        replay_candidate = (
            previous is not None and previous_end is None
            and previous["tier"] == args.tier and previous["base"] == args.base
            and previous["start_head"] == args.head
        )
        sequence, mode, order_marker, requested, pending_profile = _plan_order(
            args, sequence, mode, pinned, replay_candidate, author
        )
    trigger = getattr(args, "trigger", None)
    if trigger is not None:
        if not TRIGGER_RE.fullmatch(trigger) or (args.tier == "lean") != (
            trigger == "none"
        ):
            _fail("review trigger must match the resolved tier")
    if sequence is not None:
        engines = _parse_plan(sequence, mode)
        if any(engines.count(engine) > TIER_CAPS[args.tier] for engine in engines):
            _fail("plan exceeds the tier's per-engine pass cap")
        sequence = ",".join(engines)
    scope_decision = getattr(args, "scope_decision", None)
    if getattr(args, "scope_decided_by", None) is not None and scope_decision is None:
        _fail("--scope-decided-by requires --scope-decision")
    if scope_decision == "split" and getattr(args, "scope_decided_by", None) == "herder":
        # A split creates new runs, so it is the user's; full auto splits via split-plan.
        _fail("a herder records only keep; a split is the user's, never a start-run")
    max_rounds = TIER_CAPS[args.tier]
    restart_from = getattr(args, "restart_from_run", None)
    replay_restart = False
    if restart_from is not None:
        if not args.restart or not re.fullmatch(r"[0-9a-f]{64}", restart_from):
            _fail("--restart-from-run requires --restart and a full run ID")
        parents = [record for record in records if record["run_id"] == restart_from]
        if len(parents) != 1 or previous is None:
            _fail("restart parent is not an authenticated run")
        parent = parents[0]
        end = _run_end(rows, restart_from)
        if end is None or end["outcome"] != "aborted":
            _fail("restart parent must have an authenticated aborted outcome")
        if previous["run_id"] != restart_from:
            if previous["supersedes"] != parent["comment_id"]:
                _fail("restart parent already has a different successor")
            replay_restart = True
    if (
        pending_profile is None
        and previous is not None
        and previous_end is None
        and (not args.restart or replay_restart or getattr(args, "restart_intent", None))
        and previous["tier"] == args.tier
        and previous["base"] == args.base
        and previous["start_head"] == args.head
    ):
        # A run started before the lens pin existed must still replay unchanged.
        replay_content = _build_run_content(
            base_content, args, sequence, mode, order_marker, transition_id,
            pin_lenses=previous["lens_protocol_version"] == 4,
        )
        scope_match = re.search(
            r"<!-- local-review-scope:v1 [^\n]*decision=(?P<decision>keep|split) -->\n\n",
            previous["content"],
        )
        if scope_match:
            recorded = scope_match.group("decision")
            if scope_decision is not None and scope_decision != recorded:
                _fail(
                    f"scope decision mismatch on replay: run recorded decision={recorded}"
                )
            plan = re.match(
                r"(?:<!-- local-review-owner-transition:v1 id=[0-9a-f]{64} -->\n)?"
                r"<!-- local-review-(?:sequence|plan):v1 [^\n]* -->\n\n" + ORDER_PREFIX_RE,
                replay_content,
            )
            owner = re.match(r"<!-- local-review-owner-transition:v1 id=[0-9a-f]{64} -->\n", replay_content)
            at = plan.end() if plan else owner.end() if owner else 0
            replay_content = (
                replay_content[:at] + scope_match.group(0) + replay_content[at:]
            )
        restart_record = getattr(args, "restart_record", None)
        if restart_record is not None:
            parent = records[-2] if len(records) > 1 else None
            parent_end = _run_end(rows, parent["run_id"]) if parent else None
            replay_content = _with_restart_marker(replay_content, _restart_stamp(
                restart_record, args.repo, args.pr, args.head, parent, parent_end,
            ))
        if previous["content"] == replay_content:
            intent = getattr(args, "restart_intent", None)
            if intent is not None and intent["run_id"] != previous["run_id"]:
                _fail("active run differs from reserved restart")
            _verify_start_head(args.repo, args.pr, args.head)
            _require_lifecycle_owner(args.repo, args.pr, previous["run_id"])
            order_fields = _order_output(sequence, mode, order_marker, requested)
            print(
                json.dumps(
                    {
                        "comment_id": previous["comment_id"],
                        "first_round": 1,
                        "max_rounds": max_rounds,
                        "replayed": True,
                        "run_id": previous["run_id"],
                        "tier": args.tier,
                        "verified": True,
                        **order_fields,
                    },
                    sort_keys=True,
                )
            )
            return

    if replay_restart:
        _fail("restart successor differs or has ended; refusing another budget")
    if (
        scope_decision is not None
        and getattr(args, "scope_decided_by", None) != "user"
        and getattr(args, "restart_reserve", None) is None
        and _scope_reserved_for_user(_restart_helper())
    ):
        # First, typed-restart and transitioned runs; an approval checks at reservation.
        # The same not-user test as the approval path: an omitted decider is not the user.
        _fail("scope-decision stop; the user decides this PR's scope")

    scope_signals: dict[str, Any] | None = None
    if scope_decision is not None:
        scope_signals = _scope_signals(args.repo, args.pr)
    if previous is not None and not args.restart:
        _fail("a local-review run already exists; an explicit restart is required")
    if previous is not None and previous_end is None and lifecycle["state"] != "transitioned":
        _fail("the previous local-review run must be ended before an explicit restart")
    if scope_signals is None:
        scope_signals = _scope_signals(args.repo, args.pr)
        if _scope_checkpoint_fires(scope_signals):
            files = scope_signals["missing_patch_files"]
            shown = ", ".join(files[:5]) + (", ..." if len(files) > 5 else "")
            _fail(
                "scope checkpoint: this PR has "
                f"{scope_signals['behaviour_commits']} behaviour commits "
                f"(checkpoint at {SCOPE_BEHAVIOUR_COMMIT_LIMIT}) and "
                f"{len(files)} changed files GitHub returns without a patch"
                + (f" ({shown})" if files else "")
                + "; assess whether it bundles changes that should be split, then "
                "re-run start-run with --scope-decision keep and --scope-decided-by "
                "naming who decided; a split is the user's"
            )
    supersedes = None if previous is None else cast(int, previous["comment_id"])
    restart_record = getattr(args, "restart_record", None)
    if restart_record is not None:
        if restart_record.get("source") == "autonomy-policy" and (
            previous is None or previous["run_id"] != restart_record["ended_run_id"]
            or previous_end is None or previous_end["outcome"] != restart_record["ended_outcome"]
        ):
            _fail("policy restart parent or outcome changed")
    _verify_start_head(args.repo, args.pr, args.head)
    if _start_lifecycle(args)[0] != lifecycle:
        _fail("PR lifecycle changed before run publication")
    # Reserve and draw only after every pre-publication guard passes, so a
    # rejected command never writes an irreversible local reservation.
    if pending_profile is not None:
        sequence, order_marker = _commit_profile_order(
            args.repo, args.pr, *pending_profile
        )
    content = _build_run_content(
        base_content, args, sequence, mode, order_marker, transition_id
    )
    if scope_decision is not None:
        content = _with_scope_decision(
            content, scope_signals, scope_decision, getattr(args, "scope_decided_by", None)
        )
    if restart_record is not None:
        content = _with_restart_marker(content, _restart_stamp(
            restart_record, args.repo, args.pr, args.head, previous, previous_end,
        ))
    order_fields = _order_output(sequence, mode, order_marker, requested)
    run_id = _run_digest(
        tier=args.tier,
        max_rounds=max_rounds,
        base=args.base,
        start_head=args.head,
        supersedes=supersedes,
        content=content,
    )
    marker = (
        f"<!-- local-review-run:v1 id={run_id} tier={args.tier} "
        f"max-rounds={max_rounds} base={args.base} start-head={args.head} "
        f"supersedes={supersedes if supersedes is not None else 'none'} "
        f"content-sha256={run_id} -->"
    )
    body = f"{marker}\n{content}"
    reserve = getattr(args, "restart_reserve", None)
    if reserve is not None:
        reserve(run_id)
    _disclose_order(order_fields)
    comment_id, replayed = _post_issue_comment(args.repo, args.pr, marker, body, lifecycle_write=True)
    _verify_start_head(args.repo, args.pr, args.head)
    try:
        _require_lifecycle_owner(args.repo, args.pr, run_id)
    except HandoffError as error:
        if order_marker is None:
            raise
        _fail(f"{error}; another start published a competing run for this PR, as a "
              "simultaneous start from another machine does. The PR is blocked and its "
              "order is never redrawn: reconcile the competing runs first")
    print(
        json.dumps(
            {
                "comment_id": comment_id,
                "max_rounds": max_rounds,
                "first_round": 1,
                "replayed": replayed,
                "run_id": run_id,
                "tier": args.tier,
                "verified": True,
                **order_fields,
            },
            sort_keys=True,
        )
    )


ATTESTATION_PREFIXES = (
    "<!-- local-review-pass:v3",
    "<!-- local-review-complete:v3",
    "<!-- local-review-pass:v4",
    "<!-- local-review-complete:v4",
)


def _reader_identity(engine: str) -> str:
    """Gemini attests under either name; both are one reviewer."""
    return "gemini" if engine == "antigravity" else engine


def _pass_stance(*, tier: str, round_number: int, read_before: bool) -> str:
    """Mirror the ledger's convergence split, including the late-joiner rule.

    Lean's final round and Deep's rounds 3+ are convergence rounds, except for an
    engine with no earlier authenticated attestation in this run: it is joining
    late, and its first cold read is adversarial whatever the round.
    """
    if round_number < (2 if tier == "lean" else 3):
        return "adversarial"
    return "convergence" if read_before else "adversarial"


def _pass_authorization(args: argparse.Namespace) -> dict[str, Any]:
    rows = _issue_comments(args.repo, args.pr)
    records = _run_records(rows)
    if not records:
        _fail("no authenticated local-review run exists")
    run = records[-1]
    expected_run = getattr(args, "run_id", None)
    if expected_run is not None and run["run_id"] != expected_run:
        _fail("active run changed before launch; refusing a different budget")
    if _run_end(rows, cast(str, run["run_id"])) is not None:
        _fail("the current local-review run has ended")
    if run["base"] != args.base:
        _fail("local-review run base does not match the requested pass")
    if run.get("sequence"):
        decision = _sequence_decision(rows, run, args.head)
        if decision["status"] != "next":
            _fail(f"review sequence is {decision['status']}; no pass is authorized")
        if (args.engine, args.round) != (decision["engine"], decision["round"]):
            _fail(
                f"next required pass is {decision['engine']} round {decision['round']}"
            )
    start_comment_id = cast(int, run["comment_id"])
    # Ledger 1.4 scopes attestation identities to this authenticated run.
    run_round = args.round
    if run_round < 1:
        _fail("review round must be positive")
    if run_round > cast(int, run["max_rounds"]):
        _fail(
            f"review round {args.round} exceeds the {run['tier']} cap "
            f"of {run['max_rounds']}"
        )
    existing: set[tuple[str, int]] = set()
    highest_round = 0
    # Engines this run already holds a pass or completion attestation for, with
    # the earliest such round. An unparseable attestation-shaped row cannot be
    # attributed, so it marks every engine as having read: fail closed.
    read_rounds: dict[str, int] = {}
    unattributed_read = False
    for row in rows:
        row_id = row.get("id")
        if type(row_id) is not int:
            unattributed_read = True
            continue
        if row_id <= start_comment_id:
            continue
        body = row.get("body")
        if not isinstance(body, str):
            continue
        normalized_body = body.replace("\r\n", "\n")
        if normalized_body.startswith(ATTESTATION_PREFIXES):
            first_line = normalized_body.split("\n", 1)[0]
            attestation = (
                PASS_V4_RE.match(first_line)
                or COMPLETE_V4_RE.match(first_line)
                or PASS_V3_RE.match(first_line)
                or COMPLETE_V3_RE.match(first_line)
            )
            if attestation is None:
                unattributed_read = True
            else:
                reader = _reader_identity(attestation.group("engine"))
                read_round = int(attestation.group("round"))
                read_rounds[reader] = min(read_rounds.get(reader, read_round), read_round)
        for marker in (
            *PASS_V4_RE.finditer(normalized_body),
            *COMPLETE_V4_RE.finditer(normalized_body),
            *PASS_V3_RE.finditer(normalized_body),
            *COMPLETE_V3_RE.finditer(normalized_body),
            *RECOVERY_V1_RE.finditer(normalized_body),
        ):
            engine = marker.group("engine")
            if engine == "antigravity":
                engine = "gemini"
            round_number = int(marker.group("round"))
            existing.add((engine, round_number))
            highest_round = max(highest_round, round_number)
    # A run this controller created always holds a contiguous 1..n, because the
    # no-skip guard below only authorizes round n once n-1 has attested. A gap
    # or a start above 1 therefore means the run predates 1.4, when
    # `_round_offset` numbered in-run passes from the PR-wide maximum. Those
    # rounds are invisible to the run-local budget, so continuing would re-grant
    # the whole cap and let `highest_round` wave a skip through. Fail closed on
    # the migration the workflow documents rather than trusting it was followed.
    in_run_rounds = {round_number for _, round_number in existing}
    if in_run_rounds and in_run_rounds != set(range(1, max(in_run_rounds) + 1)):
        _fail(
            "this run holds pre-1.4 round identities; end it with "
            "finish-run --outcome aborted before authorizing a 1.4 run"
        )
    if (args.engine, args.round) in existing:
        _fail("this engine already completed the requested run round")
    if args.round > highest_round + 1:
        _fail("review passes may not skip a run round")
    _verify_reviewable_head(args.repo, args.pr, args.head)
    return {
        "engine": args.engine,
        "head": args.head,
        "max_rounds": run["max_rounds"],
        "round": args.round,
        "run_round": run_round,
        "run_id": run["run_id"],
        "stance": _pass_stance(
            tier=cast(str, run["tier"]),
            round_number=run_round,
            read_before=unattributed_read
            or read_rounds.get(_reader_identity(args.engine), run_round) < run_round,
        ),
        "tier": run["tier"],
        "verified": True,
    }


def _authorize_pass(args: argparse.Namespace) -> None:
    print(json.dumps(_pass_authorization(args), sort_keys=True))


def _authorize_fix(args: argparse.Namespace) -> None:
    authorization = _pass_authorization(args)
    result = subprocess.run(
        [
            "node", str(Path(__file__).with_name("review-ledger.js")),
            "preflight-fix", "--repo", args.repo, "--pr", str(args.pr),
            "--head", args.head, "--engine", args.engine,
            "--round", str(args.round), "--fingerprint", args.fingerprint,
            "--occurrence", str(args.occurrence),
        ],
        capture_output=True, text=True, check=False,
    )
    if result.returncode:
        _fail(f"fix authorization refused: {result.stderr.strip()}")
    try:
        finding = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise HandoffError("fix preflight returned invalid JSON") from error
    if not isinstance(finding, dict) or finding.get("verified") is not True:
        _fail("fix preflight did not verify the posted finding")
    if finding.get("stance") != authorization["stance"]:
        _fail("fix preflight stance disagrees with the authorized pass")
    if _pass_authorization(args) != authorization:
        _fail("pass authorization changed during fix preflight")
    print(json.dumps({**finding, **authorization}, sort_keys=True))


def _finish_run(args: argparse.Namespace) -> None:
    rows = _issue_comments(args.repo, args.pr)
    records = _run_records(rows)
    if not records:
        _fail("no authenticated local-review run exists")
    run = records[-1]
    if getattr(args, "run_id", None) is not None and args.run_id != run["run_id"]:
        _fail("active review run changed during finalization")
    verify = _verify_reviewable_head if args.outcome == "converged" else _verify_head
    existing = _run_end(rows, cast(str, run["run_id"]))
    uncovered_lenses: list[str] = []
    if args.outcome == "converged":
        if run.get("sequence"):
            decision = _sequence_decision(rows, run, args.head)
            if decision["status"] != "converged":
                _fail("review sequence has not converged; inspect next-pass")
        _verify_convergence_ledger(args)
    elif args.outcome == "exhausted" and run.get("sequence"):
        decision = _sequence_decision(rows, run, args.head)
        if decision["status"] not in (
            "exhausted",
            "plan-complete",
        ):
            _fail("review sequence has not exhausted its cap")
        uncovered_lenses = list(decision.get("uncovered_lenses") or [])
    elif args.outcome == "exhausted" and run.get("lens_protocol_version") == 4:
        # No sequence to decide from, but the marker must still name the gap.
        report = _ledger_json(
            ["coverage", "--repo", args.repo, "--pr", str(args.pr), "--head", args.head]
        )
        uncovered_lenses = list(report.get("uncoveredLenses") or [])
    uncovered_attr = (
        f" uncovered-lenses={','.join(uncovered_lenses)}"
        if uncovered_lenses
        else ""
    )
    marker = (
        f"<!-- local-review-run-end:v1 id={run['run_id']} "
        f"outcome={args.outcome} head={args.head}{uncovered_attr} -->"
    )
    if existing is not None:
        if (
            existing["head"] != args.head
            or existing["outcome"] != args.outcome
            or list(existing.get("uncovered_lenses") or []) != uncovered_lenses
        ):
            _fail("local-review run already ended with a different result")
    verify(args.repo, args.pr, args.head)
    if existing is not None:
        print(
            json.dumps(
                {**existing, "replayed": True, "run_id": run["run_id"]}, sort_keys=True
            )
        )
        return
    body = _run_end_body(marker, args.outcome, args.head, uncovered_lenses)
    comment_id, replayed = _post_issue_comment(args.repo, args.pr, marker, body)
    verify(args.repo, args.pr, args.head)
    output: dict[str, Any] = {
        "comment_id": comment_id,
        "head": args.head,
        "outcome": args.outcome,
        "replayed": replayed,
        "run_id": run["run_id"],
        "verified": True,
    }
    if uncovered_lenses:
        output["uncovered_lenses"] = uncovered_lenses
    print(json.dumps(output, sort_keys=True))


def _handoff_content(args: argparse.Namespace, context: str) -> str:
    next_engine = cast(str, args.to_engine)
    label = ENGINE_LABELS[next_engine]
    context = (
        context.strip()
        or "No additional context. Reconstruct the pass from the PR ledger."
    )
    return f"""## Local review handoff: {args.from_engine} to {next_engine}

Start a fresh {label} terminal session in an isolated worktree, then give it this prompt:

```text
Continue review on PR #{args.pr}.

Find and follow the latest authenticated local-review-handoff:v1 comment before
reviewing. Verify that its exact head is still current, load the complete PR
ledger including resolved threads and prior attestations, and continue as the
{next_engine} reviewer against the pinned base. Do not invoke the other review
engine from this session. For a sequenced run, use next-pass before authorizing
the leg and after it attests; only its converged status permits finishing.
When this pass ends, inspect every declared
engine's authenticated outcome for the round. If they satisfy the repository's convergence
rule, publish the terminal review result and follow its configured finalization
step without another handoff. Otherwise publish the next authenticated handoff
comment and stop so the user can start the following session.
```

Pinned review state:

- repository: `{args.repo}`
- PR: `#{args.pr}`
- base: `{args.base}`
- head: `{args.head}`
- completed pass: `{args.from_engine}` round `{args.round}` (`{args.outcome}`)
- next reviewer: `{next_engine}`

Pass context: {context}
"""


def _handoff_digest(
    *,
    from_engine: str,
    to_engine: str,
    round_number: int,
    base: str,
    head: str,
    outcome: str,
    content: str,
    run_id: str | None = None,
) -> str:
    payload = {
        "base": base,
        "content": content,
        "from_engine": from_engine,
        "head": head,
        "outcome": outcome,
        "round": round_number,
        "to_engine": to_engine,
    }
    if run_id is not None:
        payload["run_id"] = run_id
    return _canonical_digest(payload)


def _post_gitlab_note(repo: str, pr: int, body: str) -> Any:
    """Post a general MR note through the ledger helper, which refuses quick actions."""
    import tempfile

    with tempfile.TemporaryDirectory(prefix="activeloom-note-") as scratch:
        path = Path(scratch) / "body.md"
        path.write_text(body, encoding="utf-8")
        return _ledger_json(
            ["mr-post-note", "--repo", repo, "--pr", str(pr), "--body-file", str(path)]
        )


def _verify_issue_comment(
    repo: str, comment_id: int, expected_body: str, pr: int | None = None
) -> None:
    if _on_gitlab():
        if pr is None:
            _fail("verifying a GitLab note needs its merge request")
        response = _ledger_json(
            ["mr-note", "--repo", repo, "--pr", str(pr), "--comment-id", str(comment_id)]
        )
    else:
        response = _json_output(["api", f"repos/{repo}/issues/comments/{comment_id}"])
    if (
        not isinstance(response, dict)
        or response.get("body") != expected_body
        or not isinstance(response.get("user"), dict)
        or response["user"].get("login") != _current_actor()
    ):
        _fail(f"could not verify PR comment {comment_id} after posting")


def _matching_body(rows: list[dict[str, Any]], marker: str, body: str) -> int | None:
    matches = [row for row in rows if marker in str(row.get("body", ""))]
    if not matches:
        return None
    if len(matches) != 1:
        _fail("handoff idempotency key is duplicated")
    row = matches[0]
    if row.get("body") != body or not isinstance(row.get("id"), int):
        _fail("handoff idempotency key already exists with conflicting content")
    return cast(int, row["id"])


def _handoff_run(rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Resolve the active authenticated run, retaining no-run legacy support."""
    runs = _run_records(rows)
    if not runs:
        return None
    run = runs[-1]
    if _run_end(rows, cast(str, run["run_id"])) is not None:
        _fail("the current review run has ended; authorize a new run before handoff")
    return run


def _verify_handoff_run(repo: str, pr: int, expected_run_id: str | None) -> None:
    """Refuse success if the authenticated run changes during a GitHub call."""
    live_run = _handoff_run(_issue_comments(repo, pr))
    if (live_run["run_id"] if live_run is not None else None) != expected_run_id:
        _fail("review run changed during handoff; reconcile the active run")


def _post_handoff(args: argparse.Namespace) -> None:
    if args.from_engine == args.to_engine:
        _fail("review handoff engines must be different")
    _verify_reviewable_head(args.repo, args.pr, args.head)
    rows = _issue_comments(args.repo, args.pr)
    run = _handoff_run(rows)
    run_id = cast(str, run["run_id"]) if run is not None else None
    if run is not None and (
        run["base"] != args.base or not 1 <= args.round <= run["max_rounds"]
    ):
        _fail("handoff base or round does not belong to the current run")
    if run is not None and run.get("sequence"):
        decision = _sequence_decision(rows, run, args.head)
        if decision["status"] != "next" or not decision["passes"]:
            _fail("sequence has no completed pass requiring a handoff")
        last = decision["passes"][-1]
        if args.to_engine != decision["engine"] or (
            args.from_engine,
            args.round,
            args.head,
            args.outcome,
        ) != (last["engine"], last["round"], last["head"], last["classification"]):
            _fail(
                "handoff must describe the completed pass and target the next required engine"
            )
    content = _handoff_content(args, _read_context(args.context_file))
    digest = _handoff_digest(
        from_engine=args.from_engine,
        to_engine=args.to_engine,
        round_number=args.round,
        base=args.base,
        head=args.head,
        outcome=args.outcome,
        content=content,
        run_id=run_id,
    )
    marker = (
        f"<!-- local-review-handoff:v1 from={args.from_engine} "
        f"to={args.to_engine} round={args.round} base={args.base} "
        f"head={args.head} outcome={args.outcome} "
        + (f"run={run_id} " if run_id is not None else "")
        + f"content-sha256={digest} -->"
    )
    body = f"{marker}\n{content}"
    _verify_reviewable_head(args.repo, args.pr, args.head)
    comment_id, replayed = _post_issue_comment(args.repo, args.pr, marker, body)
    _verify_reviewable_head(args.repo, args.pr, args.head)
    _verify_handoff_run(args.repo, args.pr, run_id)
    print(
        json.dumps(
            {
                "comment_id": comment_id,
                "from_engine": args.from_engine,
                "head": args.head,
                "replayed": replayed,
                "run_id": run_id,
                "to_engine": args.to_engine,
                "verified": True,
            },
            sort_keys=True,
        )
    )


def _show_handoff(args: argparse.Namespace) -> None:
    rows = _issue_comments(args.repo, args.pr)
    run = _handoff_run(rows)
    run_id = cast(str, run["run_id"]) if run is not None else None
    candidates: list[tuple[int, str]] = []
    for row in rows:
        body = row.get("body")
        comment_id = row.get("id")
        if not isinstance(body, str) or not isinstance(comment_id, int):
            continue
        if run is not None and comment_id <= run["comment_id"]:
            continue
        if not body.startswith("<!-- local-review-handoff:v1"):
            continue
        found = list(HANDOFF_V1_RE.finditer(body))
        if len(found) != 1:
            _fail("a local-review handoff marker is malformed")
        # Select within the run rather than selecting the newest and refusing.
        # `_post_handoff` verifies the run only after its comment is on the PR,
        # so a publication that loses that race leaves a marker bound to the
        # superseded run inside this run's window. Refusing on it would let one
        # orphan block every later read; skipping makes it inert.
        if found[0].group("run_id") != run_id:
            continue
        candidates.append((comment_id, body))
    if not candidates:
        _fail("no authenticated local-review handoff comment was found")
    comment_id, body = max(candidates, key=lambda candidate: candidate[0])
    matches = list(HANDOFF_V1_RE.finditer(body))
    if len(matches) != 1:
        _fail("latest local-review handoff marker is malformed")
    marker = matches[0]
    if run is not None and (
        marker.group("base") != run["base"]
        or not 1 <= int(marker.group("round")) <= run["max_rounds"]
    ):
        _fail("handoff base or round does not belong to the current run")
    if marker.start() != 0 or not body[marker.end() :].startswith("\n"):
        _fail("a local-review handoff marker must start the PR comment")
    content = body[marker.end() + 1 :]
    digest = _handoff_digest(
        from_engine=marker.group("from_engine"),
        to_engine=marker.group("to_engine"),
        round_number=int(marker.group("round")),
        base=marker.group("base"),
        head=marker.group("head"),
        outcome=marker.group("outcome"),
        content=content,
        run_id=marker.group("run_id"),
    )
    if digest != marker.group("content_sha"):
        _fail("latest local-review handoff content digest is invalid")
    if marker.group("to_engine") != args.engine:
        _fail(
            f"latest local-review handoff targets {marker.group('to_engine')}, not {args.engine}"
        )
    _verify_head(args.repo, args.pr, marker.group("head"))
    _verify_handoff_run(args.repo, args.pr, run_id)
    print(
        json.dumps(
            {
                "base": marker.group("base"),
                "body": body,
                "comment_id": comment_id,
                "from_engine": marker.group("from_engine"),
                "head": marker.group("head"),
                "outcome": marker.group("outcome"),
                "round": int(marker.group("round")),
                "run_id": run_id,
                "to_engine": marker.group("to_engine"),
                "verified": True,
            },
            sort_keys=True,
        )
    )


def _sha(value: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{40}", value):
        raise argparse.ArgumentTypeError(
            "must be a full lowercase 40-character commit SHA"
        )
    return value


def _trigger(value: str) -> str:
    if not TRIGGER_RE.fullmatch(value):
        raise argparse.ArgumentTypeError(
            "must be none or comma-separated trigger ids from 1 through 6"
        )
    return value


def _parse_sequence(value: str) -> list[str]:
    engines = [
        "gemini" if part.strip() == "antigravity" else part.strip()
        for part in value.split(",")
    ]
    if not 2 <= len(engines) <= len(ENGINES) or len(set(engines)) != len(engines):
        _fail("sequence must contain two or three distinct ordered engines")
    if any(engine not in ENGINES for engine in engines):
        _fail("sequence engines must be codex, claude, or gemini")
    return engines


def _parse_plan(value: str, mode: str) -> list[str]:
    if mode == "cycle":
        return _parse_sequence(value)
    engines = [
        "gemini" if part.strip() == "antigravity" else part.strip()
        for part in value.split(",")
    ]
    if mode != "chain" or not 1 <= len(engines) <= 12:
        _fail("chain must contain one to twelve engine steps")
    if any(engine not in ENGINES for engine in engines):
        _fail("chain engines must be codex, claude, or gemini")
    return engines


def _content_mode(content: str) -> str:
    content = re.sub(r"^<!-- local-review-owner-transition:v1 id=[0-9a-f]{64} -->\n", "", content)
    return "chain" if content.startswith("<!-- local-review-plan:") else "cycle"


def _content_sequence(content: str) -> list[str] | None:
    content = re.sub(r"^<!-- local-review-owner-transition:v1 id=[0-9a-f]{64} -->\n", "", content)
    if "<!-- local-review-plan:" in content:
        match = re.match(
            r"<!-- local-review-plan:v1 mode=chain engines=([^\n]+) -->\n\n", content
        )
        if (
            match is None
            or content.count("<!-- local-review-plan:") != 1
            or "<!-- local-review-sequence:" in content
        ):
            _fail("local-review plan policy is malformed")
        return _parse_plan(match.group(1), "chain")
    prefix = "<!-- local-review-sequence:"
    if prefix not in content:
        return None
    match = re.match(r"<!-- local-review-sequence:v1 engines=([^\n]+) -->\n\n", content)
    if match is None or content.count(prefix) != 1:
        _fail("local-review sequence policy is malformed")
    return _parse_sequence(match.group(1))


def _exclusion(value: str) -> str:
    engine, _, reason = value.partition(":")
    engine = "gemini" if engine == "antigravity" else engine
    if engine not in ENGINES or reason not in EXCLUDE_REASONS:
        raise argparse.ArgumentTypeError(
            "must be <engine>:<reason>, the engine codex, claude or gemini and the reason "
            + ", ".join(EXCLUDE_REASONS)
        )
    return f"{engine}:{reason}"


def _engine_name(value: str) -> str:
    engine = "gemini" if value == "antigravity" else value
    if engine not in ENGINES:
        raise argparse.ArgumentTypeError("must be codex, claude or gemini")
    return engine


def _declared_author(args: argparse.Namespace, rows: list[dict[str, Any]]) -> str | None:
    """This PR's author engine: `--author`, checked against the actor's latest roster.

    The author is never one of its own reviewers, so a profile order must leave
    it out. The roster is read from the authenticated actor's comments only and
    is used to restrict participation, never to add an engine.
    """
    flagged = getattr(args, "author", None)
    rostered: str | None = None
    for row in sorted(rows, key=lambda row: int(row.get("id", 0) or 0)):
        body = row.get("body")
        if not isinstance(body, str):
            continue
        for match in ROSTER_AUTHOR_RE.finditer(body):
            rostered = _engine_name(match["author"])
    if flagged is not None and rostered is not None and flagged != rostered:
        _fail(
            f"--author names {flagged}, but this PR's roster declares author {rostered}; "
            "the roster's author stands"
        )
    return flagged or rostered


def _order_marker(mode: str, policy: str, reason: str, excluded: list[str]) -> str:
    return (
        f"<!-- local-review-order:v1 mode={mode} policy={policy} reason={reason} "
        f"excluded={','.join(excluded) or 'none'} -->"
    )


def _content_order(
    content: str, sequence: list[str] | None, plan_mode: str
) -> dict[str, Any] | None:
    """The run's order provenance, or None for a markerless (unrecorded) run.

    The marker must appear once, directly after the sequence or plan marker, and
    agree with that plan; anything else is conflicting evidence and fails closed.
    """
    prefix = "<!-- local-review-order:"
    if prefix not in content:
        return None
    content = re.sub(r"^<!-- local-review-owner-transition:v1 id=[0-9a-f]{64} -->\n", "", content)
    plan = re.match(r"<!-- local-review-(?:sequence|plan):v1 [^\n]* -->\n\n", content)
    at = plan.end() if plan else 0
    line = content[at:].split("\n", 1)[0] if plan else ""
    match = ORDER_V1_RE.fullmatch(line)
    if (
        sequence is None or match is None or content.count(prefix) != 1
        or not content[at + len(line):].startswith("\n\n")
    ):
        _fail("local-review order evidence is malformed, duplicated or detached from its plan")
    shape = (match["mode"], match["policy"], match["reason"])
    excluded = [] if match["excluded"] == "none" else match["excluded"].split(",")
    engines = [item.split(":", 1)[0] for item in excluded]
    if (
        shape not in ORDER_SHAPES
        or ORDER_SHAPES[shape] not in (None, plan_mode)
        or (match["reason"] == "single") != (plan_mode == "chain" and len(sequence) == 1)
        or any(item.split(":", 1)[1] != DECLINED_REASON
               and (match["mode"] == "explicit" or item.split(":", 1)[1] not in EXCLUDE_REASONS)
               for item in excluded)
        or any(engine not in ENGINES or engine in sequence for engine in engines)
        or len(set(engines)) != len(engines)
    ):
        _fail("local-review order evidence conflicts with its plan")
    return {
        "marker": match.group(0),
        "mode": match["mode"],
        "policy": match["policy"],
        "reason": match["reason"],
        "excluded": excluded,
    }


def _profile_plan(repo: str, tier: str) -> tuple[list[str], str]:
    """The tier's configured order and order mode, read from the review profile."""
    helper = Path(__file__).resolve().parents[2] / "review-setup/scripts/review-profile.py"
    if not helper.is_file():
        _fail(f"--order-source profile needs the review profile helper at {helper}")
    result = subprocess.run(
        [sys.executable, "-I", str(helper), "show", "--repo", repo],
        capture_output=True, text=True, check=False,
    )
    try:
        report = json.loads(result.stdout) if result.returncode == 0 else None
    except json.JSONDecodeError:
        report = None
    if not isinstance(report, dict):
        _fail("the review profile could not be read: "
              + (result.stderr.strip() or "no diagnostic returned"))
    order = (report.get("order") or {}).get(tier) if report.get("configured") else None
    mode = (report.get("order_mode") or {}).get(tier, "fixed")
    if (
        not isinstance(order, list) or not order
        or any(engine not in ENGINES for engine in order) or len(set(order)) != len(order)
    ):
        _fail(f"the review profile has no usable order.{tier}; run review-setup")
    if mode not in ("fixed", "random"):
        _fail(f"the review profile's order_mode.{tier} is not fixed or random")
    return list(order), mode


def _required_positions(participants: list[str]) -> dict[str, int]:
    """Slots a rule pins before a profile cycle is drawn.

    No current rule pins a slot in a profile cycle: the manual-chain rule that
    lists the initiating engine first applies to explicit plans, and the author
    takes no fixed position. A future rule returns its pins here, so drawing
    stays uniform over the orders that remain legal.
    """
    return {}


def _legal_orders(participants: list[str], positions: dict[str, int]) -> list[list[str]]:
    return [
        list(order) for order in itertools.permutations(participants)
        if all(order.index(engine) == slot for engine, slot in positions.items()
               if engine in order)
    ]


def _assign_order(
    participants: list[str], mode: str, positions: dict[str, int], rng: Any = None
) -> tuple[list[str], str, str, str]:
    """Return (sequence, mode, policy, reason) for a profile cycle."""
    if mode == "fixed":
        return list(participants), "fixed", "none", "profile"
    legal = _legal_orders(participants, positions)
    if not legal:
        _fail("no legal reviewer order satisfies the required positions; the run is blocked")
    if len(legal) == 1:
        return legal[0], "fixed", "none", "constrained"
    rng = rng or _ORDER_RNG or secrets.SystemRandom()
    return legal[rng.randrange(len(legal))], "random", ORDER_POLICY, "drawn"


def _order_store(repo: str, pr: int) -> Path:
    """Where this host reserves the PR's order before publishing it.

    A silent PR keeps it beside its local ledger, so each silent store is
    isolated; a public PR uses the user's state directory, shared by every
    checkout on this host.
    """
    if SILENT_SCOPE is not None:
        return _silent_store_root(repo, pr) / "order"
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "activeloom" / "review-order" / quote(repo.lower(), safe="")


def _reserve_order(
    repo: str, pr: int, participants: list[str], draw: Any
) -> tuple[list[str], str]:
    """Commit one order per PR on this host; replay it, never draw again.

    `draw()` returns (sequence, marker) and runs only when no reservation exists.
    The lock makes crashes, retries and concurrent same-host starts converge on
    the first commitment.
    """
    import fcntl

    store = _order_store(repo, pr)
    store.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = store / f"pr-{pr}.json"
    descriptor = os.open(store / f"pr-{pr}.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if path.exists():
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                _fail(f"the order reservation {path} is unreadable; it is never redrawn")
            if (
                not isinstance(record, dict) or record.get("version") != 1
                or not isinstance(record.get("repo"), str)
                or record["repo"].lower() != repo.lower()
                or record.get("pr") != pr
                or not isinstance(record.get("sequence"), list) or not isinstance(record.get("marker"), str)
                or any(engine not in ENGINES for engine in record["sequence"])
            ):
                _fail(f"the order reservation {path} is malformed; it is never redrawn")
            if sorted(record["sequence"]) != sorted(participants):
                _fail(
                    "this PR's reserved reviewer order names other participants "
                    f"({','.join(record['sequence'])}); a changed roster needs restart authority "
                    "with --order-source explicit and an explicit --cycle or --chain"
                )
            return list(record["sequence"]), record["marker"]
        sequence, marker = draw()
        record = {"version": 1, "repo": repo, "pr": pr, "sequence": sequence, "marker": marker}
        temporary = store / f".pr-{pr}.{os.getpid()}.tmp"
        with open(temporary, "w", encoding="utf-8") as handle:
            json.dump(record, handle, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        directory = os.open(store, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        return sequence, marker


def _pinned_run(
    repo: str, pr: int, lifecycle: dict[str, Any], previous: dict[str, Any] | None
) -> dict[str, Any] | None:
    """The authenticated run whose order binds a new start on this PR.

    After an ownership transition the source run belongs to the previous actor,
    so it is read from the PR's full comments and verified by its digest.
    """
    if lifecycle.get("state") != "transitioned":
        return previous
    source = lifecycle.get("run") or {}
    rows = [row for row in _pr_comments(repo, pr) if row.get("id") == source.get("commentId")
            and isinstance(row.get("user"), dict) and row["user"].get("login") == source.get("actor")]
    record = _run_record(rows[0]) if len(rows) == 1 else None
    if record is None or record["run_id"] != source.get("id"):
        return {"sequence": None, "unrecoverable": True}
    return record


def _commit_profile_order(
    repo: str,
    pr: int,
    participants: list[str],
    order_mode: str,
    excluded_list: list[str],
) -> tuple[str, str]:
    """Reserve and verify a profile cycle order right before publication."""
    positions = _required_positions(participants)

    def draw() -> tuple[list[str], str]:
        realized, order_mode_used, policy, reason = _assign_order(
            participants, order_mode, positions
        )
        return realized, _order_marker(order_mode_used, policy, reason, excluded_list)

    realized, marker = _reserve_order(repo, pr, participants, draw)
    # Recheck the original evidence without sampling again on a retry.
    if order_mode == "fixed":
        legal = [participants]
        expected = _order_marker("fixed", "none", "profile", excluded_list)
    else:
        legal = _legal_orders(participants, positions)
        expected = (
            _order_marker("fixed", "none", "constrained", excluded_list) if len(legal) == 1
            else _order_marker("random", ORDER_POLICY, "drawn", excluded_list)
        )
    if realized not in legal or marker != expected:
        _fail("reserved reviewer order conflicts with the profile or exclusions; retry the original inputs")
    return ",".join(realized), marker


def _plan_order(
    args: argparse.Namespace,
    sequence: str | None,
    mode: str,
    pinned: dict[str, Any] | None,
    replay: bool,
    author: str | None = None,
) -> tuple[
    str | None,
    str,
    str | None,
    list[str] | None,
    tuple[list[str], str, list[str]] | None,
]:
    """Validate and resolve plan order without writing a local reservation."""
    source = getattr(args, "order_source", None)
    excluded = list(getattr(args, "exclude", None) or [])
    pinned_sequence = cast(list[str] | None, (pinned or {}).get("sequence"))
    pinned_order = (pinned or {}).get("order") or {}
    pinned_mode = (pinned or {}).get("plan_mode", "cycle")
    if excluded and source != "profile":
        _fail("--exclude applies only with --order-source profile")
    if (pinned or {}).get("unrecoverable") and source != "explicit":
        _fail("the transitioned run's reviewer order cannot be recovered; a new plan needs "
              "restart authority with --order-source explicit and an explicit --cycle or --chain")
    if not pinned_sequence and not (pinned or {}).get("unrecoverable") and source != "profile":
        # A failed publication leaves a commitment even without a sequenced run comment.
        if (_order_store(args.repo, args.pr) / f"pr-{args.pr}.json").exists():
            _fail("this PR has a pending profile order reservation; retry the original profile start")
    if source is None:
        if sequence is None:
            return None, mode, None, None, None
        engines = _parse_plan(sequence, mode)
        if not replay:
            _fail("a fresh sequenced start requires --order-source profile or explicit; "
                  "an inheriting restart omits the plan instead")
        marker = pinned_order.get("marker") if engines == pinned_sequence and mode == pinned_mode else None
        return ",".join(engines), mode, marker, engines, None
    if source == "explicit":
        if sequence is None:
            _fail("--order-source explicit requires an explicit --cycle or --chain")
        engines = _parse_plan(sequence, mode)
        if pinned_sequence and engines == pinned_sequence and mode == pinned_mode:
            return ",".join(engines), mode, pinned_order.get("marker"), engines, None
        if (
            pinned_sequence and pinned_order.get("mode") == "random"
            and set(engines) == set(pinned_sequence)
        ):
            _fail("this PR's reviewer order was drawn; reshuffling the same roster is refused. "
                  "Keep the pinned order, or review on a replacement PR, which draws afresh")
        if mode == "chain" and len(engines) == 1:
            return engines[0], mode, _order_marker("fixed", "none", "single", []), engines, None
        return ",".join(engines), mode, _order_marker("explicit", "none", "named", []), engines, None
    if mode == "chain":
        _fail("a profile order is a cycle; name a chain with --order-source explicit")
    configured, order_mode = _profile_plan(args.repo, args.tier)
    reasons: dict[str, str] = {}
    for item in excluded:
        engine, reason = item.split(":", 1)
        if engine in reasons:
            _fail(f"--exclude names {engine} more than once")
        if engine not in configured:
            _fail(f"--exclude names {engine}, which order.{args.tier} does not hold")
        reasons[engine] = reason
    if author is not None and author in configured:
        # The author is always authorship-ineligible; derive the exclusion so the
        # pinned order can never hand the author a pass the roster denies it.
        if reasons.get(author, "authorship-ineligible") != "authorship-ineligible":
            _fail(
                f"{author} is this PR's author engine; exclude it as "
                f"{author}:authorship-ineligible, not {author}:{reasons[author]}"
            )
        reasons[author] = "authorship-ineligible"
    participants = [engine for engine in configured if engine not in reasons]
    excluded_list = [f"{engine}:{reasons[engine]}" for engine in configured if engine in reasons]
    if len(participants) < 2:
        _fail(
            f"{len(participants)} eligible engine(s) remain of order.{args.tier} "
            f"({','.join(configured)}); a review cycle needs two or three distinct engines. "
            "Name a one-engine --chain with --order-source explicit"
        )
    if author is not None and sequence is not None and author in _parse_plan(sequence, mode):
        _fail(
            f"--cycle names {author}, this PR's author engine, which never reviews its own PR; "
            f"pass --cycle {','.join(participants)} with --exclude {author}:authorship-ineligible"
        )
    if sequence is not None and _parse_plan(sequence, mode) != participants:
        _fail(
            f"--cycle must be order.{args.tier} after the declared exclusions "
            f"({','.join(participants)}); omissions, duplicates, substitutions and "
            "reordering are refused, and every omitted engine needs --exclude <engine>:<reason>"
        )
    if pinned_sequence:
        corrected = [engine for engine in pinned_sequence if engine != author]
        if (
            getattr(args, "restart", False) and author is not None and author in pinned_sequence
            and pinned_mode == "cycle" and pinned_order.get("mode") in PROFILE_ORDER_MODES
            and reasons.get(author) == "authorship-ineligible"
            and sorted(corrected) == sorted(participants)
        ):
            # The one admissible participation change under profile source: an
            # explicit restart that drops the PR's own author from a profile order
            # pinned without its exclusion. The other engines keep their pinned
            # relative order, so nothing is drawn again.
            marker = _order_marker(
                pinned_order["mode"], pinned_order["policy"], pinned_order["reason"], excluded_list
            )
            return ",".join(corrected), mode, marker, participants, None
        if pinned_mode != "cycle" or sorted(pinned_sequence) != sorted(participants):
            _fail(
                f"participation changed since this PR's order was pinned "
                f"({','.join(pinned_sequence)} → {','.join(participants)}); a changed roster "
                "needs restart authority with --order-source explicit and an explicit --cycle or --chain"
            )
        return ",".join(pinned_sequence), mode, pinned_order.get("marker"), participants, None
    return None, mode, None, participants, (participants, order_mode, excluded_list)


def _resolve_order(
    args: argparse.Namespace,
    sequence: str | None,
    mode: str,
    pinned: dict[str, Any] | None,
    replay: bool,
    author: str | None = None,
) -> tuple[str | None, str, str | None, list[str] | None]:
    """Return (realized plan, plan mode, order marker or None, requested plan)."""
    sequence, mode, marker, requested, pending_profile = _plan_order(
        args, sequence, mode, pinned, replay, author
    )
    if pending_profile is not None:
        sequence, marker = _commit_profile_order(args.repo, args.pr, *pending_profile)
    return sequence, mode, marker, requested


def _declined_pass(rows: list[dict[str, Any]], run: dict[str, Any]) -> dict[str, Any] | None:
    """This run's verified policy refusal, or None. Anything malformed fails closed."""
    found: dict[str, Any] | None = None
    for row in rows:
        body = row.get("body")
        if (
            not isinstance(body, str) or not body.startswith(DECLINED_PREFIX)
            or cast(int, row.get("id", 0)) <= run["comment_id"]
        ):
            continue
        match = DECLINED_V1_RE.fullmatch(body.split("\n", 1)[0])
        if match is None or match["run_id"] != run["run_id"] or match["base"] != run["base"] or body != _declined_body(
            match["run_id"], match["engine"], int(match["round"]), match["base"], match["head"],
            match["result_sha"], match["refusal_sha"],
        ):
            _fail(f"declined-pass record is malformed or names another run in comment {row.get('id')}")
        if found is not None and found["body"] != body:
            _fail("this run holds conflicting declined-pass records")
        found = found or {"engine": match["engine"], "round": int(match["round"]), "head": match["head"],
                          "comment_id": row["id"], "body": body}
    return found


def _latest_roster_from_rows(
    rows: list[dict[str, Any]],
) -> tuple[str | None, list[str], bool] | None:
    """Extract (author, reviewers, soloDeclared) from the latest roster marker."""
    latest: tuple[str | None, list[str], bool] | None = None
    for row in sorted(rows, key=lambda item: cast(int, item.get("id", 0))):
        body = row.get("body")
        if not isinstance(body, str):
            continue
        first_line = body.split("\n", 1)[0]
        match = ROSTER_V2_RE.fullmatch(first_line) or ROSTER_V1_RE.fullmatch(first_line)
        if match is None:
            continue
        author = match.group("author").replace("antigravity", "gemini")
        raw_rev = match.group("reviewers")
        if raw_rev == "none":
            latest = (author, [], True)
        else:
            revs = [
                item.replace("antigravity", "gemini")
                for item in raw_rev.split(",")
            ]
            latest = (author, revs, False)
    return latest


def _parse_declined_marker_entries(raw: str) -> list[dict[str, Any]]:
    if raw == "none":
        return []
    entries: list[dict[str, Any]] = []
    for token in raw.split(","):
        parts = token.split(":")
        if len(parts) != 5 or parts[4] not in ("original", "carried"):
            _fail(f"malformed declined lens token in v4 marker: {token}")
        lens, reason, model, refusal_sha, status = parts
        entries.append(
            {
                "lens": lens,
                "reason": reason,
                "model": model,
                "refusalSha256": refusal_sha,
                "carried": status == "carried",
            }
        )
    return entries


def _evaluate_lenses_shared(payload: dict[str, Any]) -> dict[str, Any]:
    """Invoke the single shared TypeScript evaluator in review-ledger.js."""
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".json") as tmp:
        json.dump(payload, tmp)
        tmp.flush()
        return cast(
            dict[str, Any],
            _ledger_json(["evaluate-lenses", "--json-file", tmp.name]),
        )


def _sequence_decision(
    rows: list[dict[str, Any]], run: dict[str, Any], head: str
) -> dict[str, Any]:
    sequence = cast(list[str] | None, run.get("sequence"))
    if not sequence:
        _fail(
            "run has no engine sequence; preserve it or explicitly authorize a restart"
        )
    events: list[dict[str, Any]] = []
    lens_passes: list[dict[str, Any]] = []
    fixed = run.get("plan_mode") == "chain"
    run_lens_version = int(run.get("lens_protocol_version", 3))
    seen: dict[tuple[str, int], str] = {}
    latest: dict[str, dict[str, Any]] = {}
    has_v4 = False
    for row in sorted(rows, key=lambda row: cast(int, row.get("id", 0))):
        comment_id = cast(int, row.get("id", 0))
        if comment_id <= run["comment_id"]:
            continue
        body = row.get("body", "")
        if not isinstance(body, str):
            continue
        recoveries = list(RECOVERY_V1_RE.finditer(body))
        v4_pass = list(PASS_V4_RE.finditer(body))
        v4_complete = list(COMPLETE_V4_RE.finditer(body))
        v3_pass = list(PASS_V3_RE.finditer(body))
        v3_complete = list(COMPLETE_V3_RE.finditer(body))
        markers = [*v4_pass, *v4_complete, *v3_pass, *v3_complete, *recoveries]
        if not markers:
            if (
                "<!-- local-review-pass:" in body
                or "<!-- local-review-complete:" in body
                or "<!-- local-review-recovery:" in body
            ):
                _fail(
                    "sequence contains an unsupported or malformed attestation "
                    f"in comment {comment_id}"
                )
            continue
        if len(markers) != 1:
            _fail(
                "sequence comment must contain exactly one attestation "
                f"in comment {comment_id}"
            )
        marker = markers[0]
        recovered = bool(recoveries)
        is_v4 = bool(v4_pass or v4_complete)
        if not recovered and run_lens_version == 4 and not is_v4:
            _fail(
                "v4 review run rejects downgraded v3 attestation marker "
                f"in comment {comment_id}"
            )
        if recovered:
            content = body[marker.end() + 1:]
            expected = _recovery_body(
                run["run_id"], marker.group("engine"), int(marker.group("round")),
                marker.group("base"), marker.group("before"), marker.group("head"),
                marker.group("result_sha"), content,
            )
            if marker.group("run_id") != run["run_id"] or body != expected:
                _fail(f"sequence recovery digest or run identity is invalid in comment {comment_id}")
        # Keep participation aligned with the ledger's matchAttestationMarker:
        # examples and empty markers are not evidence of a completed pass.
        if (
            marker.start() != 0
            or not body[marker.end() :].startswith("\n")
            or not body[marker.end() + 1 :].strip()
        ):
            _fail(
                "sequence attestation envelope is incomplete or embedded "
                f"in comment {comment_id}"
            )
        engine = marker.group("engine").replace("antigravity", "gemini")
        number = int(marker.group("round"))
        identity = (engine, number)
        if identity in seen:
            if seen[identity] != marker.group(0):
                _fail(
                    "sequence has conflicting attestations for one pass "
                    f"in comment {comment_id}"
                )
            continue
        index = len(events)
        if fixed and index >= len(sequence):
            _fail(f"attestation exceeds the fixed plan in comment {comment_id}")
        expected_engine = sequence[index if fixed else index % len(sequence)]
        expected_round = 1 + sum(event["engine"] == expected_engine for event in events)
        if identity != (expected_engine, expected_round):
            _fail(
                "attested passes violate the declared engine sequence "
                f"in comment {comment_id}"
            )
        if number > run["max_rounds"] or marker.group("base") != run["base"]:
            _fail(
                "sequence attestation exceeds its cap or names a different base "
                f"in comment {comment_id}"
            )
        classification = "blocked" if recovered else marker.groupdict().get("classification", "clean")
        event = {
            "engine": engine,
            "round": number,
            "head": marker.group("head"),
            "classification": classification,
        }
        seen[identity] = marker.group(0)
        events.append(event)
        latest[engine] = event
        pass_record: dict[str, Any] = {
            "engine": engine,
            "round": number,
            "head": marker.group("head"),
            "status": (
                "blocked"
                if recovered
                else ("clean" if classification == "clean" else "changed")
            ),
            "classification": classification,
            "protocolVersion": 4 if is_v4 else 3,
        }
        if is_v4:
            has_v4 = True
            pass_record["completedLenses"] = marker.group("completed").split(",")
            pass_record["declinedLenses"] = _parse_declined_marker_entries(
                marker.group("declined")
            )
        lens_passes.append(pass_record)
    result: dict[str, Any] = {
        "run_id": run["run_id"],
        "head": head,
        "sequence": sequence,
        "passes": events,
        "max_rounds": run["max_rounds"],
        "mode": "chain" if fixed else "cycle",
        "lens_protocol_version": run_lens_version,
    }
    declined = _declined_pass(rows, run)
    if declined is not None:
        # A pass that also attested is a pass, never a refusal.
        position = len(events) if fixed else len(events) % len(sequence)
        if (
            position >= len(sequence) or declined["engine"] != sequence[position]
            or declined["round"] != 1 + sum(event["engine"] == declined["engine"] for event in events)
        ):
            _fail("a declined-pass record conflicts with this run's attestations")
        return {**result, "status": "declined", "engine": declined["engine"], "round": declined["round"],
                "declined_head": declined["head"], "reason": "policy-refusal"}

    lens_eval: dict[str, Any] | None = None
    if has_v4:
        roster = _latest_roster_from_rows(rows)
        if roster is None and len(set(sequence)) == 1:
            # One engine cannot cover its own refusal, so no roster is needed.
            roster = (sequence[0], [], True)
        if roster is None and any(item.get("declinedLenses") for item in lens_passes):
            # Without an author, that engine's own pass would count as cover.
            _fail("declined lenses need a declared roster; run post-roster first")
        author, reviewers, solo_declared = roster or (None, [], False)
        lens_eval = _evaluate_lenses_shared(
            {
                "head": head,
                "author": author,
                "reviewers": reviewers,
                "soloDeclared": solo_declared,
                "passes": lens_passes,
                "sequence": sequence,
                "planMode": "chain" if fixed else "cycle",
                "maxRounds": run["max_rounds"],
            }
        )
    all_declined_covered = (
        True if lens_eval is None else bool(lens_eval["allDeclinedCovered"])
    )
    uncovered_lenses: list[str] = (
        [] if lens_eval is None else list(lens_eval.get("uncoveredLenses") or [])
    )
    declined_lenses_summary: list[dict[str, Any]] = (
        [] if lens_eval is None else list(lens_eval.get("declinedLenses") or [])
    )
    owed_by_engine: dict[str, list[str]] = (
        {} if lens_eval is None else dict(lens_eval.get("owedByEngine") or {})
    )
    suppressed_by_engine: dict[str, list[str]] = (
        {} if lens_eval is None else dict(lens_eval.get("suppressedByEngine") or {})
    )
    eligible_cover_reachable = (
        True if lens_eval is None else bool(lens_eval["eligibleCoverReachable"])
    )
    if declined_lenses_summary:
        result["declined_lenses"] = declined_lenses_summary
        result["uncovered_lenses"] = uncovered_lenses

    # The fixing engine's final-lane attestation covers its post-fix head, but a
    # different engine must finish a non-material pass after the last material fix.
    last_material = next(
        (index for index in range(len(events) - 1, -1, -1)
         if events[index]["classification"] == "material"),
        None,
    )
    independently_reviewed = last_material is None or any(
        event["engine"] != events[last_material]["engine"]
        and event["head"] == head
        and event["classification"] in ("clean", "minor")
        for event in events[last_material + 1:]
    )
    clean = (
        len(latest) == len(set(sequence))
        and all(latest[engine]["head"] == head for engine in sequence)
        and all(latest[engine]["classification"] != "blocked" for engine in sequence)
        and independently_reviewed
    )
    if fixed and len(events) == len(sequence):
        if clean and len(latest) > 1 and all_declined_covered:
            return {**result, "status": "converged"}
        return {
            **result,
            "status": "exhausted" if uncovered_lenses else "plan-complete",
        }
    if not fixed and clean and all_declined_covered:
        return {**result, "status": "converged"}
    if not fixed and clean and not all_declined_covered and not eligible_cover_reachable:
        return {**result, "status": "exhausted"}
    engine = sequence[len(events) if fixed else len(events) % len(sequence)]
    number = 1 + sum(event["engine"] == engine for event in events)
    if number > run["max_rounds"]:
        return {
            **result,
            "status": "exhausted",
            "engine": engine,
            "round": number,
        }
    next_result: dict[str, Any] = {
        **result,
        "status": "next",
        "engine": engine,
        "round": number,
    }
    owed = owed_by_engine.get(engine, [])
    suppressed = suppressed_by_engine.get(engine, [])
    if owed:
        next_result["owed_lenses"] = owed
    if suppressed:
        next_result["suppressed_lenses"] = suppressed
    return next_result


def _next_pass(args: argparse.Namespace) -> None:
    rows = _issue_comments(args.repo, args.pr)
    records = _run_records(rows)
    if not records:
        _fail("no authenticated local-review run exists")
    run = records[-1]
    if _run_end(rows, cast(str, run["run_id"])) is not None:
        _fail("the current local-review run has ended")
    decision = _sequence_decision(rows, run, args.head)
    _verify_head(args.repo, args.pr, args.head)
    print(json.dumps(decision, sort_keys=True))


# Session mode: the user launches a pass in their own terminal. Each engine's
# CLI, how it takes the pinned model and effort, the skills root its sessions
# load helpers from, and how it is asked to run a skill.
USER_LAUNCH = {
    "claude": {"cli": "claude", "root": ".claude"},
    "codex": {"cli": "codex", "root": ".codex"},
    "gemini": {"cli": "agy", "root": ".agents"},
}
INHERIT_MODEL = "inherit"

BLOCKED_RESULT_KEYS = frozenset({
    "version",
    "status",
    "engine",
    "round",
    "baseSha",
    "beforeSha",
    "afterSha",
    "classification",
    "findingFingerprints",
    "finalLaneComplete",
    "blocker",
})
SHA_HEX_RE = re.compile(r"^[0-9a-f]{40}$")
PROTOCOL_TOKEN_RE = re.compile(r"^[A-Za-z0-9._:/-]+$")
ANSI_ESCAPE_RE = re.compile(
    r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])"
)
CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
MAX_BLOCKED_RESULT_BYTES = 256 * 1024
MAX_BLOCKED_REASON_CHARS = 400


def _validate_user_result_file(result_file: str, worktree: Path) -> Path:
    """Read-only validation for a fresh, owner-only per-attempt result path."""
    if any(ch in result_file for ch in ("\r", "\n", "\x00")):
        _fail("--result-file must not contain control characters")
    path = Path(result_file)
    if not path.is_absolute():
        _fail("--result-file must be an absolute path")
    lexical_path = Path(os.path.normpath(str(path)))
    lexical_worktree = Path(os.path.normpath(str(worktree)))
    resolved_worktree = worktree.resolve(strict=False)
    resolved_path = path.resolve(strict=False)
    if (
        lexical_path == lexical_worktree
        or lexical_worktree in lexical_path.parents
        or resolved_path == resolved_worktree
        or resolved_worktree in resolved_path.parents
    ):
        _fail("--result-file must be outside the review worktree")
    parent = path.parent
    try:
        parent_stat = parent.lstat()
    except OSError:
        _fail("--result-file parent directory must exist and be owner-only")
    if stat.S_ISLNK(parent_stat.st_mode) or not stat.S_ISDIR(parent_stat.st_mode):
        _fail("--result-file parent must be a real directory")
    if os.name == "posix" and (
        parent_stat.st_uid != os.getuid() or (parent_stat.st_mode & 0o077) != 0
    ):
        _fail("--result-file parent directory must be owner-only (mode 0700)")
    if path.is_symlink() or path.exists():
        _fail("--result-file must be a fresh, unused path")
    return path


def _sanitize_blocked_reason(raw_blocker: str) -> str:
    """Return a single-line terminal-safe local summary of a blocker string."""
    stripped = ANSI_ESCAPE_RE.sub(" ", raw_blocker)
    cleaned = CONTROL_CHAR_RE.sub(" ", stripped)
    collapsed = " ".join(cleaned.split())
    if len(collapsed) > MAX_BLOCKED_REASON_CHARS:
        return collapsed[: MAX_BLOCKED_REASON_CHARS - 3].rstrip() + "..."
    return collapsed


def _read_matching_blocked_result(
    result_file: str,
    *,
    engine: str,
    round_number: int,
    base_sha: str,
    before_sha: str,
) -> dict[str, Any] | None:
    """Read and validate a v3 blocked result file; ignore malformed or mismatched files."""
    path = Path(result_file)
    if not path.is_absolute():
        _fail("--result-file must be an absolute path")
    parent = path.parent
    try:
        parent_stat = parent.lstat()
    except OSError:
        return None
    if stat.S_ISLNK(parent_stat.st_mode) or not stat.S_ISDIR(parent_stat.st_mode):
        return None
    if os.name == "posix" and (
        parent_stat.st_uid != os.getuid() or (parent_stat.st_mode & 0o077) != 0
    ):
        return None
    open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    # A FIFO can block before fstat gets a chance to reject it.
    open_flags |= getattr(os, "O_NONBLOCK", 0)
    fd: int | None = None
    try:
        fd = os.open(path, open_flags)
        file_stat = os.fstat(fd)
        if not stat.S_ISREG(file_stat.st_mode):
            return None
        if os.name == "posix" and (
            file_stat.st_uid != os.getuid() or (file_stat.st_mode & 0o022) != 0
        ):
            return None
        if file_stat.st_size > MAX_BLOCKED_RESULT_BYTES:
            return None
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_BLOCKED_RESULT_BYTES:
                return None
            chunks.append(chunk)
        raw = b"".join(chunks)
    except OSError:
        return None
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        # Includes UTF-8, JSON syntax, integer length and nesting failures.
        return None
    if not isinstance(data, dict) or set(data.keys()) != BLOCKED_RESULT_KEYS:
        return None
    version = data.get("version")
    round_value = data.get("round")
    if (
        type(version) is not int
        or version not in (3, 4)
        or type(round_value) is not int
        or round_value != round_number
        or round_value < 1
    ):
        return None
    if data.get("status") != "blocked":
        return None
    if data.get("engine") != engine or engine not in ENGINES:
        return None
    file_base = data.get("baseSha")
    file_before = data.get("beforeSha")
    file_after = data.get("afterSha")
    if (
        not isinstance(file_base, str)
        or not SHA_HEX_RE.fullmatch(file_base)
        or file_base != base_sha
        or not isinstance(file_before, str)
        or not SHA_HEX_RE.fullmatch(file_before)
        or file_before != before_sha
        or not isinstance(file_after, str)
        or not SHA_HEX_RE.fullmatch(file_after)
    ):
        return None
    if data.get("classification") is not None:
        return None
    if data.get("finalLaneComplete") is not False:
        return None
    fingerprints = data.get("findingFingerprints")
    if (
        not isinstance(fingerprints, list)
        or any(
            not isinstance(item, str) or not PROTOCOL_TOKEN_RE.fullmatch(item)
            for item in fingerprints
        )
        or len(set(fingerprints)) != len(fingerprints)
    ):
        return None
    blocker = data.get("blocker")
    if (
        not isinstance(blocker, str)
        or not blocker.strip()
        or "\x00" in blocker
        or "<!-- local-review" in blocker
    ):
        return None
    reason = _sanitize_blocked_reason(blocker)
    if not reason:
        return None
    return {
        "after_sha": file_after,
        "reason": reason,
        "result_file": str(path),
        "result_sha256": hashlib.sha256(raw).hexdigest(),
    }


ENV_ENTRY = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=[^\r\n]*")


def _user_launch_line(
    engine: str, worktree: str, model: str, effort: str, extra: list[str],
    env: list[str],
) -> str:
    for entry in env:
        if not ENV_ENTRY.fullmatch(entry):
            _fail(f"--env entry {entry!r} is not KEY=VALUE")
    # The repository's pane-env entries, which every herd session carries.
    pins: list[str] = []
    if engine == "claude":
        # As on a Claude pane: an inherited CLAUDE_CODE_EFFORT_LEVEL takes
        # precedence over --effort, so the pinned pair goes in the environment too.
        if model != INHERIT_MODEL:
            pins.append(f"ANTHROPIC_MODEL={model}")
        pins.append(f"CLAUDE_CODE_EFFORT_LEVEL={effort}")
    argv = ["env", *env, *pins] if env or pins else []
    argv.append(USER_LAUNCH[engine]["cli"])
    if engine == "codex":
        if model != INHERIT_MODEL:
            argv += ["-m", model]
        argv += ["-c", f'model_reasoning_effort="{effort}"']
    else:
        if model == INHERIT_MODEL and engine == "gemini":
            _fail("a gemini pass needs an explicit pinned model; inherit is not supported")
        if model != INHERIT_MODEL:
            argv += ["--model", model]
        argv += ["--effort", effort]
    argv += extra
    return f"cd {shlex.quote(worktree)} && {shlex.join(argv)}"


def _user_skill_line(engine: str, skill: str, target: str) -> str:
    if engine == "codex":
        return f"Use .codex/skills/{skill}/SKILL.md for {target}"
    return f"/{skill} {target}"


def _unbound_user_instructions(
    engine: str, worktree: Path, head: str, skills: list[str], target: str,
) -> list[str]:
    root = USER_LAUNCH[engine]["root"]
    pin_path = worktree / root / "skills/critique/scripts/review-ledger.version"
    try:
        pin = pin_path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        _fail(f"the review worktree has no ledger version pin at {pin_path}")
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", pin):
        _fail(f"the ledger version pin at {pin_path} is malformed")
    helper = f"{root}/skills/critique/scripts/review-ledger.js"
    lines = [
        "2. In that session, check the exact head and the ledger helper pin first:",
        "",
        f'   test "$(git rev-parse HEAD)" = {head}',
        f'   test "$(node {helper} --version)" = {pin}',
        "",
        "3. Then give it this prompt:",
        "",
    ]
    if "refactorpass" in skills:
        lines.append(
            "   " + _user_skill_line(engine, "refactorpass", target)
            + "   (its ledger latch decides whether it runs), then:"
        )
    lines.append("   " + _user_skill_line(engine, skills[-1], target))
    return lines


def _user_handoff(args: argparse.Namespace) -> None:
    """Read-only: render the handoff for the run's next pass, launched by the user."""
    rows = _issue_comments(args.repo, args.pr)
    records = _run_records(rows)
    if not records:
        _fail("no authenticated local-review run exists; no pass is due")
    run = records[-1]
    if _run_end(rows, cast(str, run["run_id"])) is not None:
        _fail("the current local-review run has ended; no pass is due")
    decision = _sequence_decision(rows, run, args.head)
    if decision["status"] != "next":
        _fail(f"no pass is due: the run reports {decision['status']}")
    _verify_head(args.repo, args.pr, args.head)
    engine = cast(str, decision["engine"])
    number = cast(int, decision["round"])
    if args.engine is not None and args.engine != engine:
        _fail(f"the next pass belongs to {engine}, not {args.engine}")
    worktree = Path(args.worktree)
    if not worktree.is_absolute():
        _fail("--worktree must be an absolute path")
    result_path = (
        _validate_user_result_file(args.result_file, worktree)
        if getattr(args, "result_file", None) is not None
        else None
    )
    silent = SILENT_SCOPE is not None
    skills = (
        ["deepcritique"]
        if run["tier"] == "deep"
        else (["refactorpass", "critique"] if number == 1 else ["critique"])
    )
    context = _read_context(args.context_file).strip() if args.context_file else ""
    target = f"{args.pr}{' silent' if silent else ''}"
    # A session whose helper or entry command failed may never have read the schema.
    blocked_template = json.dumps({
        "version": 3,
        "status": "blocked",
        "engine": engine,
        "round": number,
        "baseSha": run["base"],
        "beforeSha": args.head,
        "afterSha": "<current full HEAD SHA>",
        "classification": None,
        "findingFingerprints": [],
        "finalLaneComplete": False,
        "blocker": "<reason>",
    })
    stop_instruction = (
        " If a preflight check or a helper refuses, report the command and its exact "
        "error, post nothing, and stop."
        if result_path is None
        else (
            " If you stop for any reason without publishing the normal review result — "
            "including a preflight check or helper refusal — report the command and its "
            "exact error locally, post nothing new to the PR, and when safe and possible "
            f"write a valid v3 blocked result to {shlex.quote(str(result_path))} "
            "(use write-blocked-result with an owner-only blocker file, or, if the helper "
            "cannot run, write exactly this JSON with mode 0600, replacing only the two "
            f"<...> values: {blocked_template}; "
            f"base {run['base']}, before {args.head}, current head as afterSha, "
            f"engine {engine}, round {number}; keep command and error details private "
            "under existing content checks and free of local-review markers), then stop."
        )
    )
    owed_lenses = list(decision.get("owed_lenses") or [])
    suppressed_lenses = list(decision.get("suppressed_lenses") or [])
    lens_directives = ""
    if owed_lenses:
        lens_directives += (
            f" Owed lenses for this pass (must run even in Lean or convergence rounds; "
            f"convergence fix rules still apply): {', '.join(owed_lenses)}."
        )
    if suppressed_lenses:
        lens_directives += (
            f" Suppressed lenses for this pass (previously declined by this engine in "
            f"this run; do not run or re-request them): {', '.join(suppressed_lenses)}."
        )
    prompt = (
        f"Review pass for {args.repo} PR #{args.pr}, run {run['run_id']}, round "
        f"{number}, pinned base {run['base']}, exact head {args.head}. Post verified "
        "findings inline before edits; validate, commit, push, reply and resolve; "
        "publish the normal review result."
        + (
            (
                " This PR is silent: pass `silent` to the skill and keep the ledger "
                "local per the protocol's Silent mode."
                if args.bound_entry_file is None
                else " This PR is silent: keep the ledger local per the protocol's Silent mode."
            )
            if silent else ""
        )
        + lens_directives
        + (f" {context}" if context else "")
        + " This session owns exactly this one pass: do not launch another engine, "
        "start or finish the run, mark the PR ready, merge, or force-push."
        + stop_instruction
    )
    lines = [
        f"USER PASS: {args.repo}#{args.pr} {engine} r{number} at {args.head[:12]}",
        "",
        "1. Launch in your own terminal (a bare CLI without these pins will not do):",
        "",
        "   " + _user_launch_line(
            engine, str(worktree), args.model, args.effort, args.launch_arg or [],
            args.env or [],
        ),
        "",
    ]
    if args.bound_entry_file is None:
        lines.extend(_unbound_user_instructions(engine, worktree, args.head, skills, target))
    else:
        entry = _read_context(args.bound_entry_file).strip()
        if not entry:
            _fail("bound entry instructions must be present")
        lines.extend(["2. Give the session this plain prompt:", "", entry])
    lines.append("   " + prompt)
    wait_target = (
        f"the {engine} round {number} pass record at this head"
        if result_path is None
        else (
            f"the {engine} round {number} pass record (or a valid blocked result at "
            f"{result_path})"
        )
    )
    lines += [
        "",
        f"The herder waits for {wait_target} and "
        "continues on its own. It posts, attests and edits nothing for this pass.",
    ]
    print("\n".join(lines))


def _user_pass_status(args: argparse.Namespace) -> None:
    """Read-only: poll authoritative run state first, then a per-attempt blocked result."""
    rows = _issue_comments(args.repo, args.pr)
    records = _run_records(rows)
    if not records:
        _fail("no authenticated local-review run exists")
    run = records[-1]
    if _run_end(rows, cast(str, run["run_id"])) is not None:
        _fail("the current local-review run has ended")
    decision = _sequence_decision(rows, run, args.head)
    _verify_head(args.repo, args.pr, args.head)
    landed = next(
        (
            item
            for item in decision["passes"]
            if item["engine"] == args.engine and item["round"] == args.round
        ),
        None,
    )
    if landed is not None:
        print(
            json.dumps(
                {
                    "status": "landed",
                    "run_id": run["run_id"],
                    "head": args.head,
                    "engine": args.engine,
                    "round": args.round,
                    "pass": landed,
                    "next_pass": decision,
                },
                sort_keys=True,
            )
        )
        return
    if (
        decision["status"] != "next"
        or decision.get("engine") != args.engine
        or decision.get("round") != args.round
    ):
        _fail(
            f"pass {args.engine} round {args.round} is no longer due: "
            f"the run reports {decision['status']}"
        )
    if args.result_file is not None:
        blocked = _read_matching_blocked_result(
            args.result_file,
            engine=args.engine,
            round_number=args.round,
            base_sha=cast(str, run["base"]),
            before_sha=args.before,
        )
        if blocked is not None:
            print(
                json.dumps(
                    {
                        "status": "blocked",
                        "run_id": run["run_id"],
                        "head": args.head,
                        "before": args.before,
                        "after_sha": blocked["after_sha"],
                        "engine": args.engine,
                        "round": args.round,
                        "reason": blocked["reason"],
                        "result_file": blocked["result_file"],
                        "result_sha256": blocked["result_sha256"],
                    },
                    sort_keys=True,
                )
            )
            return
    print(
        json.dumps(
            {
                "status": "waiting",
                "run_id": run["run_id"],
                "head": args.head,
                "before": args.before,
                "head_moved": args.head != args.before,
                "engine": args.engine,
                "round": args.round,
            },
            sort_keys=True,
        )
    )


def _recover_pass(args: argparse.Namespace) -> None:
    helper = Path(__file__).with_name("review-ledger.js")
    identity = [
        "--head", args.head, "--base", args.base, "--before", args.before,
        "--engine", args.engine, "--round", str(args.round),
    ]

    def ledger(operation: str, fields: list[str]) -> dict[str, Any]:
        result = subprocess.run(
            ["node", str(helper), operation, *fields],
            capture_output=True, text=True, check=False,
        )
        if result.returncode:
            _fail(f"{operation} refused blocked-pass recovery: {result.stderr.strip()}")
        value = json.loads(result.stdout)
        if not isinstance(value, dict):
            _fail("blocked-pass recovery requires an object receipt")
        return value

    result = ledger("validate-result", [*identity, "--result-file", args.result_file])
    if result.get("status") != "blocked":
        _fail("only a blocked result can consume a failed pass")
    rows = _issue_comments(args.repo, args.pr)
    run = _handoff_run(rows)
    if run is None or run["run_id"] != args.run_id or run["base"] != args.base:
        _fail("blocked-pass recovery names a different active run")
    content = (
        "This blocked pass consumed its review budget and is not an attestation. "
        "The resolved label or ordering slip requires fresh review in the next round.\n"
    )
    body = _recovery_body(
        args.run_id, args.engine, args.round, args.base, args.before, args.head,
        result["resultSha256"], content,
    )
    marker = body.split("\n", 1)[0]
    replayed = _matching_body(rows, marker, body)
    if replayed is None:
        _pass_authorization(args)
    # An unchanged pass may inherit a slip from an earlier publishing pass.
    # Validate that history across the PR, without pretending this pass published it.
    recovery_before = args.base if args.before == args.head else args.before
    receipt = ledger("check-blocked-round", [
        "--repo", args.repo, "--pr", str(args.pr), "--head", args.head,
        "--base", args.base, "--before", recovery_before,
        "--engine", args.engine, "--round", str(args.round),
    ])
    if receipt.get("recoverable") is not True:
        _fail("ledger did not verify the blocked pass's recovery")
    if hashlib.sha256(Path(args.result_file).read_bytes()).hexdigest() != result["resultSha256"]:
        _fail("blocked result changed during recovery")
    _verify_reviewable_head(args.repo, args.pr, args.head)
    comment_id, replayed = _post_issue_comment(args.repo, args.pr, marker, body)
    _verify_reviewable_head(args.repo, args.pr, args.head)
    _verify_handoff_run(args.repo, args.pr, args.run_id)
    print(json.dumps(dict(verified=True, comment_id=comment_id, replayed=replayed)))


def _decline_pass(args: argparse.Namespace) -> None:
    """Record that the engine due next refused its pass on policy grounds.

    The caller has read the refusal in the session. This checks what evidence
    can show: the pass is due and unattested at the exact head, it changed
    nothing, no finding is open, and the saved words name a refusal rather than
    an outage or a limit. It grants nothing; ending or restarting is separate.
    """
    try:
        refusal = Path(args.refusal_file).read_bytes()
        text = refusal.decode("utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise HandoffError("cannot read the saved refusal") from error
    if OUTAGE_TEXT_RE.search(text):
        _fail("the saved text names an outage or a limit, not a policy refusal")
    if not REFUSAL_TEXT_RE.search(text):
        _fail("the saved text states no refusal")
    rows = _issue_comments(args.repo, args.pr)
    run = _handoff_run(rows)
    if run is None or run["run_id"] != args.run_id or run["base"] != args.base:
        _fail("the declined pass names a different active run")
    if not run.get("sequence"):
        _fail("a run without an engine sequence cannot record a declined pass")
    refusal_sha = hashlib.sha256(refusal).hexdigest()
    prior = _declined_pass(rows, run)
    if prior is not None:
        match = DECLINED_V1_RE.match(prior["body"])
        assert match is not None
        if (prior["engine"], prior["round"], prior["head"], match["refusal_sha"]) != (
            args.engine, args.round, args.head, refusal_sha
        ):
            _fail("this run already records a different declined pass")
        _sequence_decision(rows, run, args.head)
        _verify_head(args.repo, args.pr, args.head)
        print(json.dumps(dict(verified=True, comment_id=prior["comment_id"], replayed=True)))
        return
    _pass_authorization(args)
    # An open or undisposed finding is review work to settle, not a refusal.
    _ledger_json(["verify-ledger", "--repo", args.repo, "--pr", str(args.pr), "--head", args.head])
    identity = ["--head", args.head, "--base", args.base, "--before", args.head,
                "--engine", args.engine, "--round", str(args.round), "--result-file", args.result_file]
    if not Path(args.result_file).exists():
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".txt") as blocker:
            blocker.write(DECLINED_BLOCKER + "\n")
            blocker.flush()
            _ledger_json(["write-blocked-result", *identity, "--blocker-file", blocker.name])
    result = _ledger_json(["validate-result", *identity])
    if result.get("status") != "blocked" or result.get("blocker") != DECLINED_BLOCKER:
        _fail("this pass already has another result; only a policy refusal is recorded as declined")
    body = _declined_body(args.run_id, args.engine, args.round, args.base, args.head,
                          result["resultSha256"], refusal_sha)
    _verify_head(args.repo, args.pr, args.head)
    comment_id, replayed = _post_issue_comment(args.repo, args.pr, body.split("\n", 1)[0], body)
    _verify_head(args.repo, args.pr, args.head)
    _verify_handoff_run(args.repo, args.pr, args.run_id)
    print(json.dumps(dict(verified=True, comment_id=comment_id, replayed=replayed)))


def _verify_convergence_ledger(args: argparse.Namespace) -> None:
    helper = Path(__file__).with_name("review-ledger.js")
    for command in ("verify-ledger", "verify-coverage"):
        result = subprocess.run(
            [
                "node",
                str(helper),
                command,
                "--repo",
                args.repo,
                "--pr",
                str(args.pr),
                "--head",
                args.head,
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode:
            _fail(f"{command} refused convergence: {result.stderr.strip()}")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(required=True)
    post = commands.add_parser("post-handoff")
    post.add_argument("--repo", required=True)
    post.add_argument("--pr", required=True, type=int)
    post.add_argument("--head", required=True, type=_sha)
    post.add_argument("--base", required=True, type=_sha)
    post.add_argument("--from-engine", required=True, choices=ENGINES)
    post.add_argument("--to-engine", required=True, choices=ENGINES)
    post.add_argument("--round", required=True, type=int)
    post.add_argument(
        "--outcome", required=True, choices=("clean", "minor", "material", "blocked")
    )
    post.add_argument("--context-file")
    post.set_defaults(handler=_post_handoff)

    show = commands.add_parser("show-handoff")
    show.add_argument("--repo", required=True)
    show.add_argument("--pr", required=True, type=int)
    show.add_argument("--engine", required=True, choices=ENGINES)
    show.set_defaults(handler=_show_handoff)

    start = commands.add_parser("start-run")
    start.add_argument("--repo", required=True)
    start.add_argument("--pr", required=True, type=int)
    start.add_argument("--head", required=True, type=_sha)
    start.add_argument("--base", required=True, type=_sha)
    start.add_argument("--tier", required=True, choices=sorted(TIER_CAPS))
    start.add_argument("--trigger", type=_trigger)
    start.add_argument("--authorization-file", required=True)
    start.add_argument("--restart", action="store_true")
    start.add_argument(
        "--silent", action="store_true",
        help="keep this PR's review ledger local; nothing is posted to GitHub",
    )
    start.add_argument("--restart-approval-id", help="transactionally consume this user-recorded approval")
    start.add_argument("--owner-transition-id", help="bind the separately authorized ownership transition")
    start.add_argument("--restart-from-run", help="idempotent restart of this aborted run only")
    plan = start.add_mutually_exclusive_group()
    plan.add_argument("--sequence", help="legacy alias for --cycle")
    plan.add_argument(
        "--cycle", help="repeat distinct ordered engines until convergence"
    )
    plan.add_argument(
        "--chain", help="fixed engine steps, including repeats; no early exit"
    )
    start.add_argument(
        "--order-source",
        choices=ORDER_SOURCES,
        # Omitted fields must not change reserved restart fingerprints.
        default=argparse.SUPPRESS,
        help="who chose this fresh sequenced start's plan: the review profile or the user",
    )
    start.add_argument(
        "--exclude",
        action="append",
        type=_exclusion,
        default=argparse.SUPPRESS,
        metavar="ENGINE:REASON",
        help="a configured engine this run leaves out, and why ("
        + ", ".join(EXCLUDE_REASONS) + "); profile source only",
    )
    start.add_argument(
        "--author",
        type=_engine_name,
        # Omitted fields must not change reserved restart fingerprints.
        default=argparse.SUPPRESS,
        help="this PR's author engine; a profile order always leaves it out as "
        "authorship-ineligible, and the PR's roster, when present, must agree",
    )
    start.add_argument(
        "--scope-decision",
        choices=SCOPE_DECISIONS,
        help="record a scope decision; required when the scope checkpoint fires",
    )
    start.add_argument(
        "--scope-decided-by",
        choices=SCOPE_DECIDERS,
        # Omitted fields must not change reserved restart fingerprints.
        default=argparse.SUPPRESS,
        help="record who made the scope decision in the scope marker",
    )
    start.set_defaults(handler=_start_run)

    state = commands.add_parser(
        "run-state", help="read-only: latest run state and the scope checkpoint"
    )
    state.add_argument("--repo", required=True)
    state.add_argument("--pr", required=True, type=int)
    state.set_defaults(handler=_run_state)

    transition = commands.add_parser("transition-run", help="record human-approved abandonment without forging an old-actor end")
    for field in ("repo", "run-id", "from-actor", "to-actor", "approval-id"):
        transition.add_argument(f"--{field}", required=True)
    transition.add_argument("--head", required=True, type=_sha)
    transition.add_argument("--pr", required=True, type=int)
    transition.add_argument("--run-comment-id", required=True, type=int)
    transition.add_argument("--supersedes", help="the pending transition digest the approval names as replaced")
    transition.set_defaults(handler=_transition_run)

    authorize = commands.add_parser("authorize-pass")
    authorize.add_argument("--run-id")
    authorize.add_argument("--repo", required=True)
    authorize.add_argument("--pr", required=True, type=int)
    authorize.add_argument("--head", required=True, type=_sha)
    authorize.add_argument("--base", required=True, type=_sha)
    authorize.add_argument("--engine", required=True, choices=ENGINES)
    authorize.add_argument("--round", required=True, type=int)
    authorize.set_defaults(handler=_authorize_pass)

    fix = commands.add_parser("authorize-fix", help="read-only: check a posted finding before editing")
    fix.add_argument("--run-id", required=True)
    fix.add_argument("--repo", required=True)
    fix.add_argument("--pr", required=True, type=int)
    fix.add_argument("--head", required=True, type=_sha)
    fix.add_argument("--base", required=True, type=_sha)
    fix.add_argument("--engine", required=True, choices=ENGINES)
    fix.add_argument("--round", required=True, type=int)
    fix.add_argument("--fingerprint", required=True)
    fix.add_argument("--occurrence", required=True, type=int)
    fix.set_defaults(handler=_authorize_fix)

    next_pass = commands.add_parser("next-pass")
    next_pass.add_argument("--repo", required=True)
    next_pass.add_argument("--pr", required=True, type=int)
    next_pass.add_argument("--head", required=True, type=_sha)
    next_pass.set_defaults(handler=_next_pass)

    user = commands.add_parser(
        "user-handoff",
        help="read-only: print the handoff for the run's next pass, launched by the user",
    )
    user.add_argument("--repo", required=True)
    user.add_argument("--pr", required=True, type=int)
    user.add_argument("--head", required=True, type=_sha)
    user.add_argument("--engine", choices=ENGINES, help="refuse unless the next pass is this engine's")
    user.add_argument("--worktree", required=True, help="absolute path of the review worktree")
    user.add_argument("--model", required=True, help="the run's pinned model for this engine")
    user.add_argument("--effort", required=True, help="the run's pinned effort for this engine")
    user.add_argument(
        "--launch-arg", action="append", metavar="ARG",
        help="one resolved user launch argument (repeat; use --launch-arg=-x for flags)",
    )
    user.add_argument(
        "--env", action="append", metavar="KEY=VALUE",
        help="one pane-env entry the launched session must carry (repeat)",
    )
    user.add_argument("--context-file", help="extra prompt text, such as carried findings")
    user.add_argument("--bound-entry-file", help="verified entry commands and instructions for the assigned lanes")
    user.add_argument(
        "--result-file",
        help="fresh, never-reused owner-only path outside the worktree for a blocked result",
    )
    user.set_defaults(handler=_user_handoff)

    user_status = commands.add_parser(
        "user-pass-status",
        help="read-only: check authoritative run state first, then a per-attempt blocked result file",
    )
    user_status.add_argument("--repo", required=True)
    user_status.add_argument("--pr", required=True, type=int)
    user_status.add_argument("--head", required=True, type=_sha)
    user_status.add_argument("--before", required=True, type=_sha)
    user_status.add_argument("--engine", required=True, choices=ENGINES)
    user_status.add_argument("--round", required=True, type=int)
    user_status.add_argument(
        "--result-file",
        help="per-attempt blocked result path to check when the pass has not landed",
    )
    user_status.set_defaults(handler=_user_pass_status)

    recover = commands.add_parser("recover-pass")
    recover.add_argument("--repo", required=True)
    recover.add_argument("--pr", required=True, type=int)
    recover.add_argument("--head", required=True, type=_sha)
    recover.add_argument("--base", required=True, type=_sha)
    recover.add_argument("--before", required=True, type=_sha)
    recover.add_argument("--engine", required=True, choices=ENGINES)
    recover.add_argument("--round", required=True, type=int)
    recover.add_argument("--run-id", required=True)
    recover.add_argument("--result-file", required=True)
    recover.set_defaults(handler=_recover_pass)

    decline = commands.add_parser(
        "decline-pass", help="record that the engine due next refused its pass on policy grounds"
    )
    decline.add_argument("--repo", required=True)
    decline.add_argument("--pr", required=True, type=int)
    decline.add_argument("--head", required=True, type=_sha)
    decline.add_argument("--base", required=True, type=_sha)
    decline.add_argument("--engine", required=True, choices=ENGINES)
    decline.add_argument("--round", required=True, type=int)
    decline.add_argument("--run-id", required=True)
    decline.add_argument("--refusal-file", required=True,
                         help="private file holding the session's refusal verbatim; only its digest is published")
    decline.add_argument("--result-file", required=True, help="private path for the blocked result")
    decline.set_defaults(handler=_decline_pass)

    finish = commands.add_parser("finish-run")
    finish.add_argument("--repo", required=True)
    finish.add_argument("--pr", required=True, type=int)
    finish.add_argument("--head", required=True, type=_sha)
    finish.add_argument(
        "--run-id", help="require this authenticated run during recovery"
    )
    finish.add_argument(
        "--outcome", required=True, choices=("converged", "exhausted", "aborted")
    )
    finish.set_defaults(handler=_finish_run)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if getattr(args, "round", 1) < 1:
        _fail("round must be positive")
    _enter_silent_scope(args)
    args.handler(args)
    return 0


if __name__ == "__main__":
    import atexit

    atexit.register(_write_request_log, sys.argv[1] if len(sys.argv) > 1 else "")
    try:
        raise SystemExit(main())
    except HandoffError as error:
        print(f"local-review-handoff: {error}", file=sys.stderr)
        raise SystemExit(1) from error
