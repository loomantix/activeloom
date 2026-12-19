"""Capability preflight (scripts/forge-capabilities.py, ADR 0022).

Preflight probes each configured paid capability and fails closed when one is
unavailable or unproven; it may notice unconfigured ones but never enables
them. The contract suite runs with every capability off (the free tier) and
with each one stubbed on, from tests/fixtures/forge-capability-probes.json.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

from tests.conftest import SCRIPTS_DIR, _load_script

FIXTURE = json.loads(
    (Path(__file__).parent / "fixtures" / "forge-capability-probes.json").read_text()
)
GITLAB_CAPABILITIES = sorted(FIXTURE["paid"])


@pytest.fixture(scope="module")
def fc() -> ModuleType:
    return _load_script("forge_capabilities", SCRIPTS_DIR / "forge-capabilities.py")


class FakeApi:
    """Serves fixture responses and records every path it is asked for."""

    def __init__(self, fc: ModuleType, responses: dict[str, dict[str, Any]]):
        self.fc = fc
        self.responses = responses
        self.paths: list[str] = []

    def get(self, path: str) -> Any:
        self.paths.append(path)
        hit = self.responses.get(path)
        if hit is None:
            return self.fc.Response(404, {"message": "404 Not Found"})
        return self.fc.Response(hit["status"], hit.get("body"))


def responses(*on: str, **overrides: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Free-tier responses with the named capabilities stubbed on."""
    merged = dict(FIXTURE["free"])
    for capability in on:
        merged.update(FIXTURE["paid"][capability])
    merged.update(overrides)
    return merged


def prober(fc: ModuleType, api: FakeApi, mr: int | None = FIXTURE["mr"]) -> Any:
    return fc.GitLabProber(api, FIXTURE["project"], mr)


def test_constants_mirror_the_sync_engine(fc: ModuleType, sync_engine: ModuleType) -> None:
    assert fc.FORGE_DEFAULT_HOSTS == sync_engine.FORGE_DEFAULT_HOSTS
    assert fc.FORGE_CAPABILITIES == sync_engine.FORGE_CAPABILITIES
    assert set(fc.CAPABILITY_TIERS) == fc.FORGE_CAPABILITIES["gitlab"]
    assert GITLAB_CAPABILITIES == sorted(fc.FORGE_CAPABILITIES["gitlab"])


def test_all_capabilities_off_passes_and_enables_nothing(fc: ModuleType) -> None:
    api = FakeApi(fc, responses())
    result = fc.preflight("gitlab", [], prober(fc, api))
    assert result.ok
    assert result.enabled == []
    assert api.paths == []


def test_free_tier_report_detects_nothing(fc: ModuleType) -> None:
    api = FakeApi(fc, responses())
    result = fc.preflight("gitlab", [], prober(fc, api), report=True)
    assert result.ok
    assert result.enabled == []
    assert result.detected == []
    assert {p.capability for p in result.probes} == set(GITLAB_CAPABILITIES)


@pytest.mark.parametrize("capability", GITLAB_CAPABILITIES)
def test_configured_capability_stubbed_on_is_enabled(fc: ModuleType, capability: str) -> None:
    result = fc.preflight("gitlab", [capability], prober(fc, FakeApi(fc, responses(capability))))
    assert result.ok, result.failures
    assert result.enabled == [capability]


@pytest.mark.parametrize("capability", GITLAB_CAPABILITIES)
def test_configured_capability_on_free_fails_closed(fc: ModuleType, capability: str) -> None:
    result = fc.preflight("gitlab", [capability], prober(fc, FakeApi(fc, responses())))
    assert not result.ok
    assert result.enabled == []
    assert [f.capability for f in result.failures] == [capability]
    assert result.failures[0].status == fc.UNAVAILABLE


@pytest.mark.parametrize("capability", GITLAB_CAPABILITIES)
def test_unconfigured_capability_is_reported_never_enabled(
    fc: ModuleType, capability: str
) -> None:
    result = fc.preflight(
        "gitlab", [], prober(fc, FakeApi(fc, responses(capability))), report=True
    )
    assert result.ok
    assert result.enabled == []
    assert capability in result.detected


@pytest.mark.parametrize(
    "capability", ["external_status_checks", "pull_mirroring", "required_approvals"]
)
def test_one_unavailable_capability_disables_every_configured_one(
    fc: ModuleType, capability: str
) -> None:
    """These three read a direct answer that no plan overrides, so one stays
    off while every other capability is on."""
    others = [c for c in GITLAB_CAPABILITIES if c != capability]
    result = fc.preflight(
        "gitlab", GITLAB_CAPABILITIES, prober(fc, FakeApi(fc, responses(*others)))
    )
    assert not result.ok
    assert result.enabled == []
    assert [f.capability for f in result.failures] == [capability]


def test_every_capability_on_passes(fc: ModuleType) -> None:
    result = fc.preflight(
        "gitlab",
        GITLAB_CAPABILITIES,
        prober(fc, FakeApi(fc, responses(*GITLAB_CAPABILITIES))),
        report=True,
    )
    assert result.ok
    assert result.enabled == GITLAB_CAPABILITIES
    assert result.detected == []


@pytest.mark.parametrize("capability", ["project_access_tokens", "scoped_labels"])
@pytest.mark.parametrize(
    "namespace_response",
    [
        {"status": 403, "body": {}},
        {"status": 200, "body": {}},
        {"status": 200, "body": {"plan": None}},
        {"status": 200, "body": {"plan": ""}},
    ],
)
def test_hidden_plan_leaves_a_plan_only_capability_unproven(
    fc: ModuleType, capability: str, namespace_response: dict[str, Any]
) -> None:
    api = FakeApi(fc, responses(**{"namespaces/42": namespace_response}))
    result = fc.preflight("gitlab", [capability], prober(fc, api))
    assert not result.ok
    assert result.enabled == []
    assert result.failures[0].status == fc.UNPROVEN
    assert "not visible" in result.failures[0].evidence


def test_failed_project_read_leaves_plan_unproven(fc: ModuleType) -> None:
    api = FakeApi(fc, responses(**{"projects/example%2Fdogfood": {"status": 500, "body": None}}))
    result = fc.preflight("gitlab", ["scoped_labels"], prober(fc, api))
    assert not result.ok
    assert result.enabled == []
    assert result.failures[0].status == fc.UNPROVEN


@pytest.mark.parametrize(
    "mr_response",
    [
        {"status": 403, "body": {}},
        {"status": 500, "body": None},
        {"status": None, "body": None},
        {"status": 200, "body": {}},
        {"status": 200, "body": {"approvals_required": True}},
    ],
)
def test_required_approvals_fails_closed_on_invalid_mr_response(
    fc: ModuleType, mr_response: dict[str, Any]
) -> None:
    api = FakeApi(
        fc,
        responses(
            "scoped_labels",
            **{"projects/example%2Fdogfood/merge_requests/7/approvals": mr_response},
        ),
    )
    result = fc.preflight("gitlab", ["required_approvals"], prober(fc, api))
    assert not result.ok
    assert result.enabled == []
    assert result.failures[0].status == fc.UNPROVEN


def test_code_owner_approval_falls_back_to_plan(fc: ModuleType) -> None:
    paid = FakeApi(
        fc,
        responses(
            "scoped_labels",
            **{"projects/example%2Fdogfood/protected_branches/main": {"status": 404, "body": {}}},
        ),
    )
    ok = fc.preflight("gitlab", ["code_owner_approval"], prober(fc, paid))
    assert ok.ok
    assert ok.enabled == ["code_owner_approval"]

    hidden = FakeApi(
        fc,
        responses(
            **{
                "namespaces/42": {"status": 200, "body": {}},
                "projects/example%2Fdogfood/protected_branches/main": {"status": 404, "body": {}},
            }
        ),
    )
    unproven = fc.preflight("gitlab", ["code_owner_approval"], prober(fc, hidden))
    assert not unproven.ok
    assert unproven.enabled == []
    assert unproven.failures[0].status == fc.UNPROVEN

    no_project = FakeApi(fc, responses(**{"projects/example%2Fdogfood": {"status": 503}}))
    failed_proj = fc.preflight("gitlab", ["code_owner_approval"], prober(fc, no_project))
    assert not failed_proj.ok
    assert failed_proj.failures[0].status == fc.UNPROVEN


def test_unknown_plan_proves_nothing(fc: ModuleType) -> None:
    api = FakeApi(fc, responses(**{"namespaces/42": {"status": 200, "body": {"plan": "bronze"}}}))
    result = fc.preflight("gitlab", ["scoped_labels"], prober(fc, api))
    assert result.failures[0].status == fc.UNPROVEN


def test_required_approvals_without_an_mr_uses_the_plan(fc: ModuleType) -> None:
    on = fc.preflight(
        "gitlab", ["required_approvals"], prober(fc, FakeApi(fc, responses("scoped_labels")), mr=None)
    )
    assert on.ok
    hidden = FakeApi(fc, responses(**{"namespaces/42": {"status": 403}}))
    off = fc.preflight("gitlab", ["required_approvals"], prober(fc, hidden, mr=None))
    assert off.failures[0].status == fc.UNPROVEN


def test_paid_plan_does_not_override_an_mr_that_requires_no_approvals(fc: ModuleType) -> None:
    api = FakeApi(fc, responses("scoped_labels"))
    result = fc.preflight("gitlab", ["required_approvals"], prober(fc, api))
    assert result.failures[0].status == fc.UNAVAILABLE
    assert "requires no approvals" in result.failures[0].evidence


def test_denied_read_is_final_even_on_a_paid_plan(fc: ModuleType) -> None:
    api = FakeApi(fc, responses("scoped_labels"))
    result = fc.preflight("gitlab", ["pull_mirroring"], prober(fc, api))
    assert result.failures[0].status == fc.UNAVAILABLE


@pytest.mark.parametrize("status", [None, 404, 429, 503])
@pytest.mark.parametrize(
    ("capability", "endpoint"),
    [("pull_mirroring", "mirror/pull"), ("external_status_checks", "external_status_checks")],
)
def test_failed_direct_read_stays_unproven_on_ultimate(
    fc: ModuleType, capability: str, endpoint: str, status: int | None
) -> None:
    data = responses()
    data["namespaces/42"] = {"status": 200, "body": {"plan": "ultimate"}}
    data[f"projects/example%2Fdogfood/{endpoint}"] = {"status": status}
    api = FakeApi(fc, data)
    result = fc.preflight("gitlab", ["scoped_labels", capability], prober(fc, api))
    assert not result.ok
    assert result.enabled == []
    assert result.failures[0].status == fc.UNPROVEN
    assert result.failures[0].capability == capability


@pytest.mark.parametrize(
    ("capability", "endpoint", "bad_body"),
    [
        ("pull_mirroring", "mirror/pull", None),
        ("pull_mirroring", "mirror/pull", []),
        ("external_status_checks", "external_status_checks", None),
        ("external_status_checks", "external_status_checks", {}),
    ],
)
def test_denied_read_fails_closed_on_unexpected_2xx_body(
    fc: ModuleType, capability: str, endpoint: str, bad_body: Any
) -> None:
    data = responses(**{f"projects/example%2Fdogfood/{endpoint}": {"status": 200, "body": bad_body}})
    result = fc.preflight("gitlab", [capability], prober(fc, FakeApi(fc, data)))
    assert not result.ok
    assert result.enabled == []
    assert result.failures[0].status == fc.UNPROVEN


def test_probes_only_read(fc: ModuleType) -> None:
    calls: list[list[str]] = []

    def runner(argv: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 1, "HTTP/2.0 403 Forbidden\r\n\r\n{}", "")

    api = fc.GlabApi("gitlab.example.com", runner=runner)
    fc.preflight("gitlab", [], fc.GitLabProber(api, "example/dogfood", 7), report=True)
    assert calls
    for argv in calls:
        assert argv[:5] == ["glab", "api", "--hostname", "gitlab.example.com", "--include"]
        assert not {"-X", "--method", "-f", "-F", "--field", "--raw-field", "--input"} & set(argv)


@pytest.mark.parametrize(("status", "expected"), [(200, "unproven"), (403, "unavailable")])
def test_failed_glab_cannot_prove_availability(fc: ModuleType, status: int, expected: str) -> None:
    def runner(argv: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, 1, f"HTTP/2 {status}\n\n[]", "")

    api = fc.GlabApi("gitlab.example.com", runner=runner)
    result = fc.preflight("gitlab", ["external_status_checks"], fc.GitLabProber(api, "example/dogfood"))
    assert result.enabled == []
    assert result.failures[0].status == expected


def test_glab_failure_reads_as_unknown_status(fc: ModuleType) -> None:
    def missing(*_: Any, **__: Any) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError("glab")

    assert fc.GlabApi("gitlab.example.com", runner=missing).get("projects/1").status is None


@pytest.mark.parametrize(
    ("text", "status", "body"),
    [
        ('HTTP/2.0 200 OK\r\nContent-Type: application/json\r\n\r\n{"plan": "free"}', 200, {"plan": "free"}),
        ("HTTP/1.1 403 Forbidden\nX: y\n\n{\"message\": \"403\"}", 403, {"message": "403"}),
        (
            'HTTP/1.1 200 Connection established\r\n\r\nHTTP/2 403 Forbidden\r\n\r\n{"message": "403"}',
            403,
            {"message": "403"},
        ),
        (
            'HTTP/1.1 301 Moved Permanently\r\nLocation: https://gitlab.example.com/api/v4/x\r\n\r\nHTTP/2.0 200 OK\r\n\r\n{"enabled": true}',
            200,
            {"enabled": True},
        ),
        ("HTTP/2.0 204 No Content\r\n\r\n", 204, None),
        ("HTTP/2.0 200 OK\r\n\r\nnot json", 200, None),
        ("glab: not logged in", None, None),
        ("", None, None),
    ],
)
def test_parse_included_response(fc: ModuleType, text: str, status: int | None, body: Any) -> None:
    response = fc.parse_included_response(text)
    assert (response.status, response.body) == (status, body)


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("git@gitlab.example.com:example/dogfood.git", ("gitlab.example.com", "example/dogfood")),
        ("ssh://git@gitlab.example.com:2222/group/sub/dogfood.git", ("gitlab.example.com", "group/sub/dogfood")),
        ("https://GitLab.Example.com/example/dogfood", ("gitlab.example.com", "example/dogfood")),
        ("https://user@gitlab.example.com:8443/example/dogfood.git\n", ("gitlab.example.com", "example/dogfood")),
        ("/local/path", None),
    ],
)
def test_parse_remote(fc: ModuleType, url: str, expected: tuple[str, str] | None) -> None:
    assert fc.parse_remote(url) == expected


def _repo(tmp_path: Path, config: dict[str, Any] | None, remote: str | None = None) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    if remote:
        subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", remote], check=True)
    if config is not None:
        (repo / ".activeloom-config.yml").write_text(yaml.safe_dump(config))
    return repo


def _main(fc: ModuleType, argv: list[str], api: FakeApi | None, capsys: pytest.CaptureFixture[str]) -> tuple[int, dict[str, Any]]:
    hosts: list[str] = []

    def factory(host: str) -> FakeApi:
        hosts.append(host)
        assert api is not None, "no API call expected"
        return api

    code = fc.main(argv, api_factory=factory)
    out = json.loads(capsys.readouterr().out)
    out["_hosts"] = hosts
    return code, out


def test_main_without_config_is_github_free(fc: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = _repo(tmp_path, None)
    code, out = _main(fc, ["--repo-dir", str(repo)], None, capsys)
    assert code == fc.EXIT_OK
    assert out["forge"] == "github" and out["enabled"] == [] and out["ok"]


@pytest.mark.parametrize("where", ["missing", "subdirectory", "not-a-repo"])
def test_main_refuses_a_directory_that_is_not_the_repository(
    fc: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str], where: str
) -> None:
    repo = _repo(tmp_path, {"forge": "gitlab", "forge_capabilities": ["pull_mirroring"]})
    if where == "missing":
        target = tmp_path / "nonexistent"
    elif where == "subdirectory":
        target = repo / "sub"
        target.mkdir()
    else:
        target = tmp_path / "plain"
        target.mkdir()
    code, out = _main(fc, ["--repo-dir", str(target)], None, capsys)
    assert code == fc.EXIT_CONFIG
    assert "Git work tree" in out["error"]


def test_main_fails_closed_with_exit_3(fc: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = _repo(
        tmp_path,
        {"forge": "gitlab", "forge_host": "gitlab.example.com", "forge_capabilities": ["pull_mirroring"]},
        remote="git@gitlab.example.com:example/dogfood.git",
    )
    code, out = _main(fc, ["--repo-dir", str(repo)], FakeApi(fc, responses()), capsys)
    assert code == fc.EXIT_FAIL_CLOSED
    assert out["enabled"] == [] and not out["ok"]
    assert out["failures"][0]["capability"] == "pull_mirroring"
    assert out["_hosts"] == ["gitlab.example.com"]


def test_main_passes_and_reports_without_enabling(fc: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = _repo(
        tmp_path,
        {"forge": "gitlab", "forge_host": "gitlab.example.com", "forge_capabilities": ["pull_mirroring"]},
    )
    api = FakeApi(fc, responses("pull_mirroring", "external_status_checks"))
    code, out = _main(
        fc, ["--repo-dir", str(repo), "--project", "example/dogfood", "--report"], api, capsys
    )
    assert code == fc.EXIT_OK
    assert out["enabled"] == ["pull_mirroring"]
    assert out["detected"] == ["external_status_checks"]


def test_main_refuses_an_origin_on_another_host(fc: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = _repo(
        tmp_path,
        {"forge": "gitlab", "forge_host": "gitlab.example.com", "forge_capabilities": ["scoped_labels"]},
        remote="git@git.example.org:example/dogfood.git",
    )
    code, out = _main(fc, ["--repo-dir", str(repo)], None, capsys)
    assert code == fc.EXIT_CONFIG
    assert "pass --project" in out["error"]


@pytest.mark.parametrize(
    "config",
    [
        {"forge_capabilities": ["scoped_labels"]},
        {"forge": "gitlab", "forge_capabilities": ["merge_trains"]},
        {"forge": "github", "forge_capabilities": ["scoped_labels"]},
        {"forge": "gitlab", "forge_capabilities": None},
        {"forge": "gitlab", "forge_capabilities": ["scoped_labels", "scoped_labels"]},
        {"forge": "bitbucket"},
        {"forge": None},
    ],
)
def test_main_refuses_invalid_config(fc: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str], config: dict[str, Any]) -> None:
    repo = _repo(tmp_path, config)
    code, out = _main(fc, ["--repo-dir", str(repo), "--project", "example/dogfood"], None, capsys)
    assert code == fc.EXIT_CONFIG
    assert out["error"]


@pytest.mark.parametrize("value", ["2026-02-31", "[private-value}"])
def test_main_sanitizes_yaml_errors(
    fc: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str], value: str
) -> None:
    repo = _repo(tmp_path, None)
    (repo / ".activeloom-config.yml").write_text(f"forge: gitlab\nother: {value}\n", encoding="utf-8")
    code, out = _main(fc, ["--repo-dir", str(repo)], None, capsys)
    assert code == fc.EXIT_CONFIG
    assert "invalid YAML" in out["error"]
    assert value not in out["error"]


def test_main_refuses_unreadable_or_broken_config(
    fc: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _repo(tmp_path, None)
    cfg = repo / ".activeloom-config.yml"

    cfg.symlink_to(tmp_path / "missing-target.yml")
    code, out = _main(fc, ["--repo-dir", str(repo)], None, capsys)
    assert code == fc.EXIT_CONFIG
    assert out["error"]
    cfg.unlink()

    cfg.write_bytes(b"\xff\xfe")
    code, out = _main(fc, ["--repo-dir", str(repo)], None, capsys)
    assert code == fc.EXIT_CONFIG
    assert out["error"]
    cfg.unlink()

    cfg.mkdir()
    code, out = _main(fc, ["--repo-dir", str(repo)], None, capsys)
    assert code == fc.EXIT_CONFIG
    assert out["error"]


def test_config_contract_matches_sync(fc: ModuleType) -> None:
    fixture = Path(__file__).parent / "fixtures" / "forge-config-cases.json"
    for case in json.loads(fixture.read_text())["config_cases"]:
        if case["errors"]:
            with pytest.raises(fc.ConfigError):
                fc.resolve_forge(case["config"])
        else:
            fc.resolve_forge(case["config"])
