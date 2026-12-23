"""A plan without branch rules is accepted only on complete, exact evidence."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any, Callable

import pytest

ROOT = Path(__file__).resolve().parents[1]
CONTROLLER = ROOT / ".codex/skills/critique/scripts/local-review-handoff.py"
BASE = "b" * 40


def _load(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


github = _load("branch_policy_github", ROOT / "tests/branch_policy_github.py")
REPO, HEAD, PARENT, OTHER = github.REPO, github.HEAD, github.PARENT, github.OTHER
CLASSIC = ["graphql", "data", "repository", "ref"]


@pytest.fixture
def state() -> dict[str, Any]:
    value: dict[str, Any] = github.unsupported_state()
    return value


@pytest.fixture
def verify(state: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> Callable[[], None]:
    module = _load("branch_rules_controller", CONTROLLER)

    def run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert command[0] == "gh"
        code, out, error = github.respond(state, command[1:], kwargs.get("input"))
        return subprocess.CompletedProcess(command, code, out, error)

    monkeypatch.setattr(module, "FORGE_KIND", "github")
    monkeypatch.setattr(module.subprocess, "run", run)

    def call() -> None:
        try:
            module._verify_signed_pr_history(REPO, 7, HEAD)
        except module.HandoffError as error:
            raise AssertionError(f"blocked: {error}") from error

    return call


def blocked(verify: Callable[[], None], reason: str = "") -> None:
    with pytest.raises(AssertionError, match=f"blocked: .*{reason}"):
        verify()


def test_plan_limit_with_complete_evidence_requires_no_signatures(
    state: dict[str, Any], verify: Callable[[], None]
) -> None:
    verify()
    assert not any("/pulls/7/commits" in " ".join(call) for call in state["calls"])


def test_each_check_resolves_the_policy_again(
    state: dict[str, Any], verify: Callable[[], None]
) -> None:
    verify()
    state["branch"]["protected"] = True
    blocked(verify, "does not report main as unprotected")


def test_slashed_target_is_encoded(state: dict[str, Any], verify: Callable[[], None]) -> None:
    state["base_ref"] = state["branch"]["name"] = "release/next"
    state["unprotected"][1][0]["name"] = "release/next"
    state["graphql"]["data"]["repository"]["ref"]["name"] = "release/next"
    verify()
    assert ["api", f"repos/{REPO}/branches/release%2Fnext"] in state["calls"]


@pytest.mark.parametrize(
    ("status", "body", "headers"),
    [
        (401, {"message": "Bad credentials", "status": "401"}, {}),
        (403, {"message": "Resource not accessible by integration", "status": "403"}, {}),
        (403, {**github.PLAN_LIMIT, "message": "Must have admin rights to Repository."}, {}),
        (403, {**github.PLAN_LIMIT, "message": github.PLAN_LIMIT["message"] + " "}, {}),
        (
            403,
            {
                **github.PLAN_LIMIT,
                "documentation_url": "https://docs.github.com/rest/branches/branch-protection",
            },
            {},
        ),
        (403, {**github.PLAN_LIMIT, "status": 403}, {}),
        (403, {**github.PLAN_LIMIT, "errors": []}, {}),
        (403, {"message": github.PLAN_LIMIT["message"]}, {}),
        (403, [github.PLAN_LIMIT], {}),
        (403, "<html>Forbidden</html>", {}),
        (403, "", {}),
        (404, github.PLAN_LIMIT, {}),
        (404, {"message": "Not Found", "status": "404"}, {}),
        (429, {"message": "API rate limit exceeded", "status": "429"}, {"Retry-After": "60"}),
        (500, github.PLAN_LIMIT, {}),
        (502, "<html>Bad gateway</html>", {}),
        (403, github.PLAN_LIMIT, {"Retry-After": "60"}),
        (403, github.PLAN_LIMIT, {"X-GitHub-SSO": "required"}),
        (403, github.PLAN_LIMIT, {"X-Ratelimit-Remaining": "0"}),
        (403, github.PLAN_LIMIT, {"X-Ratelimit-Remaining": "unknown"}),
        (403, github.PLAN_LIMIT, {"Content-Type": "text/html"}),
        (403, github.PLAN_LIMIT, {"content-type": "application/json"}),
    ],
)
def test_any_other_failed_response_blocks(
    state: dict[str, Any],
    verify: Callable[[], None],
    status: int,
    body: Any,
    headers: dict[str, str],
) -> None:
    state["rules"] = {
        "status": status,
        "headers": {**github.OK_HEADERS, **headers},
        "body": body,
    }
    blocked(verify, "branch rules for main are unknown")


@pytest.mark.parametrize("missing", ["Content-Type", "X-Ratelimit-Remaining"])
def test_a_missing_response_header_blocks(
    state: dict[str, Any], verify: Callable[[], None], missing: str
) -> None:
    del state["rules"]["headers"][missing]
    blocked(verify, "branch rules for main are unknown")


@pytest.mark.parametrize(
    ("raw", "reason"),
    [
        (json.dumps(github.PLAN_LIMIT), "no structured branch-rules response"),
        ("HTTP/2.0 403 Forbidden\n", "no structured branch-rules response"),
        (
            f"HTTP/2.0 403\nbad\n\n{json.dumps(github.PLAN_LIMIT)}",
            "malformed branch-rules response headers",
        ),
    ],
)
def test_an_unstructured_response_blocks(
    state: dict[str, Any], verify: Callable[[], None], raw: str, reason: str
) -> None:
    state["rules"]["raw"] = raw
    blocked(verify, reason)


def test_a_failed_later_page_is_not_an_unsupported_feature(
    state: dict[str, Any], verify: Callable[[], None]
) -> None:
    state["rules"] = {
        "status": 200,
        "headers": dict(github.OK_HEADERS),
        "body": [[{"type": "deletion"}]],
        "later_page_fails": True,
    }
    blocked(verify, "answered a repeated branch-rules read")


@pytest.mark.parametrize(
    ("path", "value"),
    [
        # Visibility, owner or host outside the contract.
        (["repo", "private"], False),
        (["repo", "private"], None),
        (["repo", "visibility"], "public"),
        (["repo", "visibility"], "internal"),
        (["repo", "owner", "type"], "Organization"),
        (["repo", "owner"], None),
        (["repo", "full_name"], "example/renamed"),
        (["repo", "url"], f"https://github.example.com/api/v3/repos/{REPO}"),
        (["repo"], []),
        # The exact target branch.
        (["branch", "protected"], True),
        (["branch", "protected"], None),
        (["branch", "protected"], 0),
        (["branch", "name"], "other"),
        (["branch", "commit"], {}),
        (["branch", "commit", "sha"], "short"),
        (["branch", "protection"], {"enabled": True}),
        (["branch", "protection"], {"required_status_checks": {"contexts": []}}),
        (["branch"], None),
        # The complete unprotected listing.
        (["unprotected"], [[]]),
        (["unprotected"], []),
        (["unprotected", 1], {}),
        (["unprotected", 1, 0, "name"], "other"),
        (["unprotected", 1, 0, "commit", "sha"], OTHER),
        (["unprotected", 1, 0, "commit"], None),
        (["unprotected", 1, 0, "protected"], True),
        (["unprotected", 0, 0, "protected"], True),
        (["unprotected", 0, 0, "name"], None),
        (["unprotected", 0, 0, "name"], "main"),
        # Ruleset count and both classic views.
        (["graphql"], {"errors": [{"message": "denied"}]}),
        (["graphql", "errors"], [{"message": "partial"}]),
        (["graphql", "data", "repository"], None),
        (["graphql", "data", "repository", "nameWithOwner"], "example/other"),
        (["graphql", "data", "repository", "visibility"], "PUBLIC"),
        (["graphql", "data", "repository", "owner", "__typename"], "Organization"),
        (["graphql", "data", "repository", "rulesets", "totalCount"], 1),
        (["graphql", "data", "repository", "rulesets", "totalCount"], False),
        (["graphql", "data", "repository", "rulesets"], None),
        (CLASSIC, None),
        ([*CLASSIC, "name"], "other"),
        ([*CLASSIC, "target", "oid"], OTHER),
        ([*CLASSIC, "branchProtectionRule"], {"requiresCommitSignatures": True}),
        ([*CLASSIC, "branchProtectionRule"], {"requiresCommitSignatures": False}),
        ([*CLASSIC, "refUpdateRule"], {"requiresSignatures": True}),
        ([*CLASSIC, "refUpdateRule"], {"requiresSignatures": False}),
    ],
)
def test_incomplete_or_contradictory_evidence_blocks(
    state: dict[str, Any], verify: Callable[[], None], path: list[Any], value: Any
) -> None:
    github.assign(state, path, value)
    blocked(verify, "branch rules for main are unknown")


@pytest.mark.parametrize("view", ["branchProtectionRule", "refUpdateRule"])
def test_an_omitted_classic_view_blocks(
    state: dict[str, Any], verify: Callable[[], None], view: str
) -> None:
    del state["graphql"]["data"]["repository"]["ref"][view]
    blocked(verify, "does not confirm")


def test_supported_signature_rule_still_verifies_the_full_history(
    state: dict[str, Any], verify: Callable[[], None]
) -> None:
    state["rules"] = {
        "status": 200,
        "headers": {},
        "body": [[{"type": "deletion"}], [{"type": "required_signatures"}]],
    }
    blocked(verify, rf"{PARENT} \(unsigned\)")


Run = Callable[..., subprocess.CompletedProcess[str]]


@pytest.fixture
def start_run(tmp_path: Path) -> Run:
    """Run the real start-run against an executable fake `gh`."""
    gh = tmp_path / "gh"
    gh.write_text(
        f"#!{sys.executable} -ISB\nimport runpy\n"
        f"runpy.run_path({str(ROOT / 'tests/branch_policy_github.py')!r}, run_name='__main__')\n"
    )
    gh.chmod(0o755)
    checkout = tmp_path / "checkout"
    subprocess.run(["git", "init", "-q", str(checkout)], check=True)
    origin = f"https://github.com/{REPO}.git"
    subprocess.run(["git", "-C", str(checkout), "remote", "add", "origin", origin], check=True)
    authorization = tmp_path / "authorization.txt"
    authorization.write_text("Review the scoped change.")
    store = tmp_path / "state.json"
    env = {
        **os.environ,
        "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
        "BRANCH_POLICY_STATE": str(store),
        "ACTIVELOOM_SILENT_ROOT": str(tmp_path / "review"),
        "ACTIVELOOM_REVIEW_PROFILE": str(tmp_path / "profile.json"),
        "ACTIVELOOM_REVIEW_SILENT": "0",
    }

    def run(state: dict[str, Any], *extra: str) -> subprocess.CompletedProcess[str]:
        store.write_text(json.dumps(state))
        result = subprocess.run(
            [sys.executable, "-IB", str(CONTROLLER), "start-run", "--repo", REPO, "--pr", "7",
             "--head", HEAD, "--base", BASE, "--tier", "lean",
             "--authorization-file", str(authorization), *extra],
            cwd=checkout, env=env, capture_output=True, text=True, check=False,
        )
        state.clear()
        state.update(json.loads(store.read_text()))
        return result

    return run


def _local_comments(tmp_path: Path) -> list[Any]:
    rows: list[Any] = []
    for path in (tmp_path / "review").rglob("*.json"):
        value = json.loads(path.read_text())
        rows.extend(value.get("issue_comments", []) if isinstance(value, dict) else [])
    return rows


@pytest.mark.regression
@pytest.mark.parametrize("silent", [False, True])
def test_start_run_begins_on_an_unsupported_plan(
    state: dict[str, Any], start_run: Run, tmp_path: Path, silent: bool
) -> None:
    result = start_run(state, *(["--silent"] if silent else []))
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["verified"] is True
    # Resolved before publication and again after it.
    assert state["rules_reads"] == 2
    assert len(state["comments"]) == (0 if silent else 1)
    assert len(_local_comments(tmp_path)) == (1 if silent else 0)


@pytest.mark.regression
@pytest.mark.parametrize("silent", [False, True])
def test_unresolved_policy_publishes_nothing(
    state: dict[str, Any], start_run: Run, tmp_path: Path, silent: bool
) -> None:
    state["rules"]["body"]["message"] = "Resource not accessible by personal access token"
    result = start_run(state, *(["--silent"] if silent else []))
    assert result.returncode != 0
    assert "branch rules for main are unknown" in result.stderr
    assert state["comments"] == [] and _local_comments(tmp_path) == []


@pytest.mark.regression
@pytest.mark.parametrize(
    ("path", "value", "reason"),
    [
        (
            ["rules"],
            {"status": 200, "headers": {}, "body": [[{"type": "required_signatures"}]]},
            f"{PARENT} (unsigned)",
        ),
        (["branch", "commit", "sha"], OTHER, "does not contain main once"),
        (["head"], OTHER, "head mismatch"),
    ],
)
def test_a_change_between_checks_is_caught(
    state: dict[str, Any], start_run: Run, path: list[Any], value: Any, reason: str
) -> None:
    # `head` is read before the rules, so it changes at the first read.
    state["change_at"] = 1 if path == ["head"] else 2
    state["change"] = [[path, value]]
    result = start_run(state)
    assert result.returncode != 0
    assert reason in result.stderr
    assert len(state["comments"]) == (0 if path == ["head"] else 1)
