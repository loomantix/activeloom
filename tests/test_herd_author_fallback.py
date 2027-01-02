"""Best-guess author resolution for hreview and auto-glance (#581).

Offline: `herd-config.py resolve-author` with the protected policy report stubbed
and, except for the end-to-end case, the review profile stubbed too.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
REPO = "acme/widgets"
ROOTS = (".claude", ".codex", ".agents")
FULL = {"protected": True, "mode": "full", "launch_blocked": False, "stops": [],
        "policy_sha256": "e" * 64, "reason": "ok"}
pytestmark = pytest.mark.usefixtures("offline_github")


def load() -> ModuleType:
    path = ROOT / "prompts/skills/hreview/scripts/herd-config.py"
    spec = importlib.util.spec_from_file_location("herd_config_author", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


herd = load()


class Profile:
    def __init__(self, orders: dict[str, list[str]], workers: set[str]) -> None:
        self.orders, self.workers = orders, workers
        self.order_calls: list[str] = []

    def order(self, tier: str, repo: str) -> list[str]:
        self.order_calls.append(tier)
        return list(self.orders[tier])

    def worker(self, engine: str, repo: str) -> bool:
        return engine in self.workers


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {"policy": dict(FULL),
                             "profile": Profile({"lean": ["claude", "codex"], "deep": ["claude", "codex", "gemini"]},
                                                {"claude", "codex", "gemini"})}
    monkeypatch.setattr(herd, "_policy_report", lambda: dict(state["policy"]))
    monkeypatch.setattr(herd, "_profile_order", lambda tier, repo: state["profile"].order(tier, repo))
    monkeypatch.setattr(herd, "_resolves_as_worker", lambda engine, repo: state["profile"].worker(engine, repo))
    return state


def resolve(author: str | None = None, trailers: tuple[str, ...] = (), tier: str = "lean",
            builds: list[str] | None = None, exclude_author: bool = False) -> dict[str, Any]:
    calls: list[int] = []

    def loader() -> list[str] | None:
        calls.append(1)
        return builds

    result: dict[str, Any] = herd.resolve_author(
        REPO, author, list(trailers), tier, loader, exclude_author=exclude_author
    )
    result["_builds_read"] = bool(calls)
    return result


def test_explicit_flag_wins_over_trailers_and_needs_no_policy(world: dict[str, Any]) -> None:
    world["policy"] = {"protected": False, "mode": "manual", "launch_blocked": False, "stops": ["author"]}
    result = resolve(author="codex", trailers=("claude",))
    assert (result["author"], result["author_source"], result["independence"]) == ("codex", "flag", "declared")
    assert result["exclude_author"] is False
    assert result["reviewers"] == ["claude", "codex"]
    assert not result["_builds_read"]
    strict = resolve(author="codex", trailers=("claude",), exclude_author=True)
    assert strict["exclude_author"] is True
    assert strict["reviewers"] == ["claude"]


def test_a_single_trailer_engine_wins_over_inference(world: dict[str, Any]) -> None:
    result = resolve(trailers=("codex", "codex"), builds=["claude"])
    assert (result["author"], result["author_source"]) == ("codex", "trailer")
    assert result["reviewers"] == ["claude", "codex"]
    assert resolve(trailers=("codex", "codex"), builds=["claude"], exclude_author=True)["reviewers"] == ["claude"]
    assert not result["_builds_read"]


@pytest.mark.parametrize("trailers", [(), ("claude", "codex")])
def test_missing_or_conflicting_trailers_infer_under_full_auto(world: dict[str, Any],
                                                                trailers: tuple[str, ...]) -> None:
    result = resolve(trailers=trailers)
    assert result["author"] == "claude"
    assert result["author_source"] == "inferred"
    assert result["independence"] == "unverified"
    assert result["inferred_from"] == "review-profile order --tier lean"
    assert result["exclude_author"] is False
    assert result["reviewers"] == ["claude", "codex"]
    assert result["policy_sha256"] == FULL["policy_sha256"]
    assert result["evidence"] == ("the commit trailers name 2 engines (claude, codex)" if trailers
                                  else "the commit trailers name no engine")
    strict = resolve(trailers=trailers, exclude_author=True)
    assert strict["exclude_author"] is True
    assert strict["reviewers"] == ["codex"]


def test_a_single_trailer_engine_needs_no_policy(world: dict[str, Any]) -> None:
    for policy in ({"protected": False, "mode": "manual", "launch_blocked": False, "stops": []},
                   {**FULL, "stops": ["author"]}):
        world["policy"] = policy
        assert resolve(trailers=("codex",))["author_source"] == "trailer"


def test_a_deep_pr_still_infers_from_the_lean_order(world: dict[str, Any]) -> None:
    world["profile"].orders["deep"] = ["gemini", "codex", "claude"]
    result = resolve(tier="deep")
    assert result["author"] == "claude"
    assert result["reviewers"] == ["gemini", "codex", "claude"]
    assert world["profile"].order_calls == ["lean", "deep"]
    assert resolve(tier="deep", exclude_author=True)["reviewers"] == ["gemini", "codex"]


def test_builds_engines_take_precedence_over_the_lean_order(world: dict[str, Any]) -> None:
    result = resolve(builds=["codex", "claude"], tier="deep")
    assert (result["author"], result["inferred_from"]) == ("codex", "builds.engines")
    assert result["reviewers"] == ["claude", "codex", "gemini"]
    assert world["profile"].order_calls == ["deep"]
    assert resolve(builds=["codex", "claude"], tier="deep", exclude_author=True)["reviewers"] == ["claude", "gemini"]


def test_the_first_engine_that_resolves_as_a_worker_is_chosen(world: dict[str, Any]) -> None:
    world["profile"].workers = {"codex"}
    assert resolve(builds=["gemini", "claude", "codex"])["author"] == "codex"
    assert resolve()["author"] == "codex"


def test_no_worker_engine_refuses(world: dict[str, Any]) -> None:
    world["profile"].workers = set()
    with pytest.raises(herd.AuthorError) as caught:
        resolve(builds=["claude"])
    assert caught.value.reason == "no-worker"


def test_no_eligible_reviewer_refuses(world: dict[str, Any]) -> None:
    world["profile"].orders["lean"] = ["claude"]
    for exclude_author in (False, True):
        for author in (None, "claude"):
            with pytest.raises(herd.AuthorError) as caught:
                resolve(author=author, exclude_author=exclude_author)
            assert caught.value.reason == "no-reviewer"


@pytest.mark.parametrize("policy", [
    {"protected": False, "mode": "manual", "launch_blocked": False, "stops": [], "reason": "policy never installed"},
    {**FULL, "mode": "manual"},
    {**FULL, "protected": False},
    {**FULL, "launch_blocked": True},
    {**FULL, "launch_blocked": None},
    {**FULL, "stops": None},
    {},
])
def test_manual_unprotected_or_blocked_policy_keeps_asking_for_author(world: dict[str, Any],
                                                                      policy: dict[str, Any]) -> None:
    world["policy"] = policy
    with pytest.raises(herd.AuthorError) as caught:
        resolve(trailers=("claude", "codex"), builds=["claude"])
    assert caught.value.reason == "needs-author"
    assert "--author" in str(caught.value)


def test_the_author_stop_keeps_asking_for_author(world: dict[str, Any]) -> None:
    world["policy"] = {**FULL, "stops": ["author"]}
    with pytest.raises(herd.AuthorError) as caught:
        resolve(builds=["claude"])
    assert caught.value.reason == "needs-author"
    assert "author stop" in str(caught.value)


def test_cli_reports_refusal_with_exit_8_and_reads_no_config_first(world: dict[str, Any],
                                                                   monkeypatch: pytest.MonkeyPatch,
                                                                   capsys: pytest.CaptureFixture[str]) -> None:
    world["policy"] = {**FULL, "stops": ["author"]}

    def unread(*args: Any) -> Any:
        raise AssertionError("repository config read before the policy allowed inference")

    monkeypatch.setattr(herd, "read_repo", unread)
    assert herd.main(["resolve-author", "--repo", REPO]) == herd.AUTHOR_EXIT == 8
    assert capsys.readouterr().err.startswith("author unresolved [needs-author]: ")


def test_cli_forwards_the_author_and_tier(world: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
                                          capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(herd, "read_repo", lambda *args: {"config": {"builds": {"engines": None}, "review": {"exclude_author": False}}})
    assert herd.main(["resolve-author", "--repo", REPO, "--tier", "deep", "--author", "codex"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert (report["tier"], report["author"], report["author_source"]) == ("deep", "codex", "flag")
    assert report["exclude_author"] is False
    assert report["reviewers"] == ["claude", "codex", "gemini"]

    assert herd.main(["resolve-author", "--repo", REPO, "--tier", "deep", "--author", "codex", "--exclude-author"]) == 0
    strict = json.loads(capsys.readouterr().out)
    assert strict["exclude_author"] is True
    assert strict["reviewers"] == ["claude", "gemini"]

    monkeypatch.setattr(herd, "read_repo", lambda *args: {"config": {"builds": {"engines": None}, "review": {"exclude_author": True}}})
    assert herd.main(["resolve-author", "--repo", REPO, "--tier", "deep", "--author", "codex"]) == 0
    from_repo = json.loads(capsys.readouterr().out)
    assert from_repo["exclude_author"] is True
    assert from_repo["reviewers"] == ["claude", "gemini"]

    # A resumed permissive roster overrides a repository that has since turned strict.
    assert herd.main(["resolve-author", "--repo", REPO, "--tier", "deep", "--author", "codex", "--no-exclude-author"]) == 0
    resumed = json.loads(capsys.readouterr().out)
    assert resumed["exclude_author"] is False
    assert resumed["reviewers"] == ["claude", "codex", "gemini"]


def test_manual_mode_is_named_as_the_cause(world: dict[str, Any]) -> None:
    world["policy"] = {**FULL, "mode": "manual", "reason": "command permitted; fresh authentication required"}
    with pytest.raises(herd.AuthorError) as caught:
        resolve()
    assert "the policy mode is manual" in str(caught.value)
    assert "command permitted" not in str(caught.value)


@pytest.mark.parametrize(("code", "stdout", "stderr"), [
    (2, "", "review profile: review profile is unreadable"),
    (3, "", "review profile: no review profile"),
    (1, "", "Traceback (most recent call last):"),
    (-9, "", ""),
])
def test_a_failed_profile_read_is_not_an_unavailable_worker(monkeypatch: pytest.MonkeyPatch, code: int,
                                                            stdout: str, stderr: str) -> None:
    monkeypatch.setattr(herd, "_profile_command",
                        lambda args: subprocess.CompletedProcess(args, code, stdout, stderr))
    with pytest.raises(herd.UsageError, match="resolve --engine codex --role worker failed"):
        herd._resolves_as_worker("codex", REPO)


def test_the_real_helper_separates_unavailable_from_unreadable(tmp_path: Path,
                                                               monkeypatch: pytest.MonkeyPatch) -> None:
    profile = tmp_path / "review-profile.json"
    helper = ROOT / "prompts/skills/review-setup/scripts/review-profile.py"
    env = {"ACTIVELOOM_REVIEW_PROFILE": str(profile), "PATH": "/usr/bin:/bin"}
    subprocess.run([sys.executable, "-I", str(helper), "init", "--accept-defaults"], env=env, check=True,
                   capture_output=True)
    document = json.loads(profile.read_text())
    document["engines"]["claude"]["availability"] = "unavailable"
    document["order"] = {tier: [engine for engine in order if engine != "claude"]
                         for tier, order in document["order"].items()}
    profile.write_text(json.dumps(document))
    monkeypatch.setenv("ACTIVELOOM_REVIEW_PROFILE", str(profile))
    assert herd._resolves_as_worker("claude", REPO) is False
    assert herd._resolves_as_worker("codex", REPO) is True
    profile.write_text("{not json")
    with pytest.raises(herd.UsageError, match="unreadable"):
        herd._resolves_as_worker("codex", REPO)


def test_cli_infers_from_builds_engines(world: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
                                        capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(herd, "read_repo", lambda *args: {"config": {"builds": {"engines": ["codex"]}}})
    assert herd.main(["resolve-author", "--repo", REPO, "--trailer-engine", "claude",
                      "--trailer-engine", "codex", "--no-fetch"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert (report["author"], report["author_source"], report["inferred_from"]) == ("codex", "inferred",
                                                                                    "builds.engines")


def test_inference_uses_the_real_profile_helper(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    profile = tmp_path / "review-profile.json"
    helper = ROOT / "prompts/skills/review-setup/scripts/review-profile.py"
    env = {"ACTIVELOOM_REVIEW_PROFILE": str(profile), "PATH": "/usr/bin:/bin"}
    subprocess.run([sys.executable, "-I", str(helper), "init", "--accept-defaults"], env=env, check=True,
                   capture_output=True)
    document = json.loads(profile.read_text())
    del document["engines"]["claude"]["worker"]
    profile.write_text(json.dumps(document))
    monkeypatch.setenv("ACTIVELOOM_REVIEW_PROFILE", str(profile))
    monkeypatch.setattr(herd, "_policy_report", lambda: dict(FULL))
    result = herd.resolve_author(REPO, None, [], "lean", lambda: None)
    assert (result["author"], result["author_source"]) == ("codex", "inferred")
    assert result["reviewers"] == ["claude", "codex"]
    strict = herd.resolve_author(REPO, None, [], "lean", lambda: None, exclude_author=True)
    assert strict["reviewers"] == ["claude"]


@pytest.mark.parametrize("root", ROOTS)
def test_hreview_resolves_and_reports_the_author_source(root: str) -> None:
    body = (ROOT / root / "skills/hreview/SKILL.md").read_text()
    step = body.split("8. Author:", 1)[1].split("9. Run", 1)[0]
    for requirement in ("resolve-author --repo $repo --tier <tier>", "--trailer-engine <engine>",
                        "`--author` wins over the trailers",
                        "exactly one trailer engine wins over inference", "no `author` stop", "`builds.engines`",
                        "[needs-author]", "asking for `--author`", "[no-reviewer]", "author_source=inferred",
                        "review.exclude_author", "left out of the reviewers", "read-roster --repo $repo",
                        "the roster's `author` stands", "blocks this PR here, before any run",
                        "a failed or incomplete read is a block", "Its `excludeAuthor` stands too",
                        "`--no-exclude-author` when it is `false`"):
        assert requirement in step
    roster = body.split("11. Roster:", 1)[1].split("## Layout", 1)[0]
    assert "author=<author> author_source=<source>" in roster
    assert "independence=unverified" in roster
    assert "`evidence`" in roster
    assert "an empty reviewer list is a block" in roster
    assert "its `author_source`" in body.split("## Final report", 1)[1]


@pytest.mark.parametrize("root", ROOTS)
def test_auto_glance_resolves_and_reports_the_author_source(root: str) -> None:
    body = (ROOT / root / "skills/auto-glance/SKILL.md").read_text()
    pick = body.split("3. **Pick the reviewer.**", 1)[1].split("4. **Start the reviewer**", 1)[0]
    for requirement in ("resolve-author --repo <repo>", "--trailer-engine <engine>", "it wins over the trailers",
                        "without the `author` stop", "[needs-author]", "[no-reviewer]",
                        "a failed or incomplete read is a block"):
        assert requirement in pick
    decide = body.split("6. **Decide.**", 1)[1].split("7. **End the reviewer session**", 1)[0]
    assert decide.count("author line") == 2
    assert "author=<author> author_source=<source>" in decide
    assert "independence=unverified" in decide
    assert "`evidence`" in decide
    assert "`author_source`" in body.split("7. **End the reviewer session**", 1)[1]
