#!/usr/bin/env python3
"""Fail-closed preflight for the paid forge capabilities a consumer configures.

ADR 0022: `forge_capabilities` in `.activeloom-config.yml` lists the paid-tier
capabilities a consumer opts into; empty is the free tier. Preflight probes
each listed capability and fails closed when one is unavailable or cannot be
proven, so a plan downgrade or an under-permissioned token never silently
drops a gate. With `--report` it also names paid capabilities it notices but
did not find configured; it never enables them. A gate reads `enabled`, which
is the configured list when every probe passes and empty otherwise.

Probes only read. On the GitLab Free tier several paid endpoints accept a request
without applying it, so a 2xx response is not evidence: each probe reads
effective behaviour (ADR 0022, spike result 4). A capability whose only
direct proof would mutate the project falls back to the namespace plan, which
a bot user may not be allowed to read; then it is unproven and fails closed.

Exit codes: 0 preflight passed, 3 a configured capability is unavailable or
unproven, 2 the configuration or the repository could not be read. The
result is JSON on stdout.

    forge-capabilities.py [--repo-dir DIR] [--project PATH] [--mr IID] [--report]
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import urllib.parse
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Final, Protocol

# Mirrors `FORGE_DEFAULT_HOSTS` and `FORGE_CAPABILITIES` in
# scripts/sync-engine.py; tests/test_forge_capabilities.py holds them equal.
FORGE_DEFAULT_HOSTS: Final[dict[str, str]] = {
    "github": "github.com",
    "gitlab": "gitlab.com",
}
FORGE_CAPABILITIES: Final[dict[str, frozenset[str]]] = {
    "github": frozenset(),
    "gitlab": frozenset({
        "code_owner_approval",
        "external_status_checks",
        "project_access_tokens",
        "pull_mirroring",
        "required_approvals",
        "scoped_labels",
    }),
}

FORGE_HOST_RE: Final[re.Pattern[str]] = re.compile(
    r"(?=.{1,253}(?::|$))[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    r"(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*(?::[0-9]{1,5})?"
)

AVAILABLE: Final = "available"
UNAVAILABLE: Final = "unavailable"
UNPROVEN: Final = "unproven"

# GitLab SaaS namespace plans, by the tier whose features they include. A plan
# not listed here (a retired or unknown one) proves nothing.
PLAN_TIERS: Final[dict[str, int]] = {
    "free": 0,
    "premium": 1,
    "premium_trial": 1,
    "silver": 1,
    "ultimate": 2,
    "ultimate_trial": 2,
    "gold": 2,
}
# The lowest tier that includes each GitLab capability.
CAPABILITY_TIERS: Final[dict[str, int]] = {
    "code_owner_approval": 1,
    "external_status_checks": 2,
    "project_access_tokens": 1,
    "pull_mirroring": 1,
    "required_approvals": 1,
    "scoped_labels": 1,
}

EXIT_OK: Final = 0
EXIT_CONFIG: Final = 2
EXIT_FAIL_CLOSED: Final = 3


@dataclass(frozen=True)
class Response:
    """An API response. `status` is None when no HTTP status could be read."""

    status: int | None
    body: object = None

    @property
    def ok(self) -> bool:
        return self.status is not None and 200 <= self.status < 300


class Api(Protocol):
    """Read-only access to the forge API, relative to its `/api/v4/` root."""

    def get(self, path: str) -> Response: ...


@dataclass(frozen=True)
class Probe:
    capability: str
    status: str
    evidence: str


@dataclass
class Preflight:
    forge: str
    configured: list[str]
    enabled: list[str]
    failures: list[Probe]
    detected: list[str]
    probes: list[Probe] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.failures


class GlabApi:
    """`glab api` against one host. Any failure reads as an unknown status."""

    def __init__(self, host: str, runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run):
        self.host = host
        self.runner = runner

    def get(self, path: str) -> Response:
        try:
            run = self.runner(
                ["glab", "api", "--hostname", self.host, "--include", path],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.SubprocessError, UnicodeDecodeError):
            return Response(None)
        response = parse_included_response(run.stdout)
        # glab also exits nonzero for HTTP denials. Preserve those, but
        # never treat stdout from a failed command as proof of success.
        if run.returncode and response.ok:
            return Response(None)
        return response


def parse_included_response(text: str) -> Response:
    """Split `--include` output into the final response's status and JSON body."""
    remaining = text
    status: int | None = None
    while True:
        match = re.match(r"HTTP/[0-9.]+ ([0-9]{3})\b", remaining)
        if not match:
            break
        status = int(match.group(1))
        parts = re.split(r"\r?\n\r?\n", remaining, maxsplit=1)
        remaining = parts[1] if len(parts) > 1 else ""
    if status is None:
        return Response(None)
    try:
        body = json.loads(remaining) if remaining.strip() else None
    except json.JSONDecodeError:
        body = None
    return Response(status, body)


class GitLabProber:
    """Probe GitLab capabilities for one project with read-only requests."""

    def __init__(self, api: Api, project: str, mr: int | None = None):
        self.api = api
        self.project = project
        self.encoded = urllib.parse.quote(project, safe="")
        self.mr = mr
        self._project_doc: Response | None = None
        self._plan: tuple[str | None, str] | None = None

    def _project(self) -> Response:
        if self._project_doc is None:
            self._project_doc = self.api.get(f"projects/{self.encoded}")
        return self._project_doc

    def plan(self) -> tuple[str | None, str]:
        """The namespace plan, or None with the reason it is not visible."""
        if self._plan is None:
            project = self._project()
            namespace = project.body.get("namespace") if isinstance(project.body, dict) else None
            ns_id = namespace.get("id") if isinstance(namespace, dict) else None
            if not project.ok or not isinstance(ns_id, int):
                self._plan = (None, f"project read returned {project.status}")
            else:
                ns = self.api.get(f"namespaces/{ns_id}")
                plan = ns.body.get("plan") if ns.ok and isinstance(ns.body, dict) else None
                if isinstance(plan, str) and plan:
                    self._plan = (plan, f"namespace plan `{plan}`")
                else:
                    self._plan = (None, f"namespace plan not visible (status {ns.status})")
        return self._plan

    def _by_plan(self, capability: str, why: str) -> Probe:
        plan, evidence = self.plan()
        tier = PLAN_TIERS.get(plan) if plan is not None else None
        if tier is None:
            reason = evidence if plan is None else f"unknown namespace plan `{plan}`"
            return Probe(capability, UNPROVEN, f"{why}; {reason}")
        status = AVAILABLE if tier >= CAPABILITY_TIERS[capability] else UNAVAILABLE
        return Probe(capability, status, f"{why}; {evidence}")

    def _denied_read(self, capability: str, path: str, expected_body: type) -> Probe:
        """A read the free tier refuses (401/403) and a paid plan serves."""
        response = self.api.get(path)
        if response.ok:
            if isinstance(response.body, expected_body):
                return Probe(capability, AVAILABLE, f"GET {path} returned {response.status}")
            return Probe(
                capability,
                UNPROVEN,
                f"GET {path} returned {response.status} with unexpected body",
            )
        if response.status in (401, 403):
            return Probe(
                capability,
                UNAVAILABLE,
                f"GET {path} returned {response.status} (plan or token permission)",
            )
        return Probe(capability, UNPROVEN, f"GET {path} returned {response.status}")

    def probe(self, capability: str) -> Probe:
        probes: dict[str, Callable[[], Probe]] = {
            "code_owner_approval": self._probe_code_owner_approval,
            "external_status_checks": self._probe_external_status_checks,
            "project_access_tokens": self._probe_project_access_tokens,
            "pull_mirroring": self._probe_pull_mirroring,
            "required_approvals": self._probe_required_approvals,
            "scoped_labels": self._probe_scoped_labels,
        }
        return probes[capability]()

    def _probe_pull_mirroring(self) -> Probe:
        return self._denied_read("pull_mirroring", f"projects/{self.encoded}/mirror/pull", dict)

    def _probe_external_status_checks(self) -> Probe:
        return self._denied_read(
            "external_status_checks", f"projects/{self.encoded}/external_status_checks", list
        )

    def _probe_required_approvals(self) -> Probe:
        # Free accepts approval rules but never applies them, so only an MR's
        # effective requirement is evidence.
        if self.mr is None:
            return self._by_plan("required_approvals", "no merge request to read")
        path = f"projects/{self.encoded}/merge_requests/{self.mr}/approvals"
        response = self.api.get(path)
        required = response.body.get("approvals_required") if isinstance(response.body, dict) else None
        if not response.ok or not isinstance(required, int) or isinstance(required, bool):
            return Probe("required_approvals", UNPROVEN, f"GET {path} returned {response.status}")
        if required > 0:
            return Probe("required_approvals", AVAILABLE, f"!{self.mr} requires {required} approval(s)")
        return Probe("required_approvals", UNAVAILABLE, f"!{self.mr} requires no approvals")

    def _probe_code_owner_approval(self) -> Probe:
        # Free reads the flag back `false` even after setting it, so only a
        # `true` read is evidence; anything else falls back to the plan.
        project = self._project()
        branch = project.body.get("default_branch") if isinstance(project.body, dict) else None
        if not project.ok or not isinstance(branch, str) or not branch:
            return self._by_plan("code_owner_approval", "default branch not readable")
        path = f"projects/{self.encoded}/protected_branches/{urllib.parse.quote(branch, safe='')}"
        response = self.api.get(path)
        flag = response.body.get("code_owner_approval_required") if isinstance(response.body, dict) else None
        if response.ok and flag is True:
            return Probe("code_owner_approval", AVAILABLE, f"`{branch}` requires Code Owner approval")
        return self._by_plan("code_owner_approval", f"`{branch}` does not read back Code Owner approval")

    def _probe_project_access_tokens(self) -> Probe:
        # Listing returns [] on Free; only creation would prove it.
        return self._by_plan("project_access_tokens", "only token creation proves it")

    def _probe_scoped_labels(self) -> Probe:
        # Proving exclusivity needs a scratch issue.
        return self._by_plan("scoped_labels", "only a scratch issue proves it")


def preflight(
    forge: str,
    configured: list[str],
    prober: GitLabProber | None,
    *,
    report: bool = False,
) -> Preflight:
    """Probe every configured capability; optionally notice unconfigured ones.

    `enabled` is the configured list only when every configured probe is
    available, and never contains a capability that is not configured.
    """
    known = FORGE_CAPABILITIES[forge]
    probes: list[Probe] = []
    failures: list[Probe] = []
    for capability in configured:
        result = prober.probe(capability) if prober is not None else Probe(
            capability, UNPROVEN, "no prober for this forge"
        )
        probes.append(result)
        if result.status != AVAILABLE:
            failures.append(result)
    detected: list[str] = []
    if report and prober is not None:
        for capability in sorted(known - set(configured)):
            result = prober.probe(capability)
            probes.append(result)
            if result.status == AVAILABLE:
                detected.append(capability)
    enabled = [] if failures else list(configured)
    return Preflight(forge, list(configured), enabled, failures, detected, probes)


def parse_remote(url: str) -> tuple[str, str] | None:
    """Return (host, project path) for an SSH, scp-like or HTTP(S) remote."""
    url = url.strip()
    match = re.match(r"^(?:ssh|git\+ssh|git|https?)://(?:[^@/]*@)?([^/:]+)(?::[0-9]+)?/(.+)$", url)
    if not match:
        match = re.match(r"^(?:[^@/:]+@)?([^/:]+):(?!/)(.+)$", url)
    if not match:
        return None
    path = match.group(2).strip("/")
    if path.endswith(".git"):
        path = path[:-4]
    return match.group(1).lower(), path


class ConfigError(Exception):
    pass


def require_repo_root(repo_dir: Path) -> None:
    """Refuse a directory that is not the top of a Git work tree.

    A missing config reads as GitHub with no capabilities, so a wrong
    directory would otherwise pass the preflight.
    """
    try:
        run = subprocess.run(
            ["git", "-C", str(repo_dir), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as exc:
        raise ConfigError(f"could not run git: {exc}") from exc
    top = run.stdout.strip()
    if run.returncode != 0 or not top or Path(top).resolve() != repo_dir.resolve():
        raise ConfigError(f"{repo_dir} is not the top of a Git work tree; pass --repo-dir")


def read_config(repo_dir: Path) -> dict[str, object]:
    path = repo_dir / ".activeloom-config.yml"
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        if not path.is_symlink():
            return {}
        raise ConfigError(f"{path}: {exc}") from exc
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"{path}: {exc}") from exc
    try:
        import yaml  # noqa: PLC0415 - only needed when a config exists
    except ImportError as exc:
        raise ConfigError("PyYAML is required to read .activeloom-config.yml") from exc
    try:
        doc = yaml.safe_load(raw)
    except (yaml.YAMLError, ValueError, OverflowError, RecursionError) as exc:
        # Parser diagnostics can contain whole lines from the consumer config.
        raise ConfigError(f"{path}: invalid YAML configuration") from exc
    if doc is None:
        return {}
    if not isinstance(doc, dict):
        raise ConfigError(f"{path}: top-level YAML document must be a mapping")
    return doc


def resolve_forge(doc: dict[str, object]) -> tuple[str, str, list[str]]:
    """The forge, its host and its configured capabilities, validated."""
    caps = doc.get("forge_capabilities", [])
    if caps is None or not isinstance(caps, list) or not all(isinstance(c, str) for c in caps):
        raise ConfigError("`forge_capabilities` must be a list of strings")
    if len(set(caps)) != len(caps):
        raise ConfigError("`forge_capabilities` lists a capability more than once")
    raw_forge = doc.get("forge")
    if "forge" not in doc:
        if "forge_host" in doc:
            raise ConfigError("`forge_host` needs an explicit `forge:`")
        if caps:
            raise ConfigError("`forge_capabilities` needs an explicit `forge:`")
        return "github", FORGE_DEFAULT_HOSTS["github"], []
    if not isinstance(raw_forge, str) or raw_forge not in FORGE_DEFAULT_HOSTS:
        raise ConfigError(f"`forge` must be one of {', '.join(sorted(FORGE_DEFAULT_HOSTS))}")
    forge = raw_forge
    unknown = sorted(set(caps) - FORGE_CAPABILITIES[forge])
    if unknown:
        raise ConfigError(f"`forge_capabilities` has no {', '.join(unknown)} for `forge: {forge}`")
    host = doc.get("forge_host", FORGE_DEFAULT_HOSTS[forge])
    if not isinstance(host, str) or not FORGE_HOST_RE.fullmatch(host):
        raise ConfigError("`forge_host` must be a host name")
    if ":" in host and not 1 <= int(host.rpartition(":")[2]) <= 65535:
        raise ConfigError("`forge_host` port must be between 1 and 65535")
    return forge, host, list(caps)


def origin_project(repo_dir: Path, host: str) -> str:
    try:
        run = subprocess.run(
            ["git", "-C", str(repo_dir), "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as exc:
        raise ConfigError(f"could not run git: {exc}") from exc
    parsed = parse_remote(run.stdout) if run.returncode == 0 else None
    if parsed is None:
        raise ConfigError("could not read the `origin` remote; pass --project")
    remote_host, path = parsed
    if remote_host != host.split(":", 1)[0]:
        raise ConfigError(f"`origin` is on {remote_host}, not {host}; pass --project")
    return path


def main(argv: list[str] | None = None, api_factory: Callable[[str], Api] = GlabApi) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repo-dir", type=Path, default=Path.cwd())
    parser.add_argument("--project", help="project path; defaults to the origin remote's")
    parser.add_argument("--mr", type=int, help="a merge request to read effective approvals from")
    parser.add_argument("--report", action="store_true", help="also name unconfigured capabilities found")
    args = parser.parse_args(argv)

    try:
        require_repo_root(args.repo_dir)
        forge, host, configured = resolve_forge(read_config(args.repo_dir))
        prober = None
        if forge == "gitlab" and (configured or args.report):
            project = args.project or origin_project(args.repo_dir, host)
            prober = GitLabProber(api_factory(host), project, args.mr)
    except ConfigError as exc:
        print(json.dumps({"error": str(exc)}))
        return EXIT_CONFIG

    result = preflight(forge, configured, prober, report=args.report)
    out = asdict(result)
    out["ok"] = result.ok
    print(json.dumps(out, indent=2))
    return EXIT_OK if result.ok else EXIT_FAIL_CLOSED


if __name__ == "__main__":
    sys.exit(main())
