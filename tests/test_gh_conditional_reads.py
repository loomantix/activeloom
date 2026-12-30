"""Review helpers answer repeated GitHub reads with conditional requests (#838).

A fake `gh` on PATH plays GitHub: it answers 304 only when If-None-Match equals
the current ETag of what the presented credential would see. No test reaches
GitHub.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / ".claude/skills/critique/scripts"
COMMENTS = "repos/o/r/issues/7/comments"
LIST_ARGS = ["api", "--paginate", "--slurp", f"{COMMENTS}?per_page=100"]

FAKE_GH = r'''
import hashlib, json, os, re, sys
from pathlib import Path
state = json.loads(Path(os.environ["FAKE_GH_STATE"]).read_text())
args = sys.argv[1:]
with open(os.environ["FAKE_GH_CALLS"], "a") as log:
    log.write(json.dumps(args) + "\n")
if args[:2] == ["auth", "token"]:
    if state.get("no_token"):
        sys.exit(1)
    print(state["token"])
    sys.exit(0)
if args[:2] == ["api", "user"] and args[2:] == ["--jq", ".login"]:
    print(state["resources"]["user"]["login"])
    sys.exit(0)
if len(args) >= 3 and args[0] == "api" and args[2] == "--include":
    if state.get("interrupted"):
        sys.stdout.write('HTTP/2.0 200 OK\r\nEtag: "partial"\r\n\r\n{"log')
        sys.stderr.write("unexpected EOF\n")
        sys.exit(1)
    if state.get("malformed_body"):
        sys.stdout.write(state["malformed_body"])
        sys.exit(0)
    if state.get("fail"):
        sys.stdout.write("HTTP/2.0 403 Forbidden\r\nX-RateLimit-Resource: core\r\n"
                         "X-RateLimit-Remaining: 0\r\nX-RateLimit-Reset: 1798437486\r\n\r\n{}")
        sys.stderr.write("gh: API rate limit exceeded (HTTP 403)\n")
        sys.exit(1)
    path, _, query = args[1].partition("?")
    value = state["resources"][path]
    if isinstance(value, list):
        match = re.search(r"(?:^|&)page=([0-9]+)", query)
        page = int(match.group(1)) if match else 1
        value = value[(page - 1) * 100:page * 100]
    body = json.dumps(value)
    etag = '"' + hashlib.sha256((state["token"] + body).encode()).hexdigest() + '"'
    sent = args[4].removeprefix("If-None-Match: ") if args[3:4] == ["-H"] else None
    if sent in (etag, "W/" + etag):
        sys.stdout.write(f"HTTP/2.0 304 Not Modified\r\nEtag: {etag}\r\n\r\n")
        sys.stderr.write("gh: HTTP 304\n")
        sys.exit(1)
    sys.stdout.write(f"HTTP/2.0 200 OK\r\nEtag: W/{etag}\r\n\r\n{body}")
    sys.exit(0)
sys.stderr.write("unexpected offline GitHub operation\n")
sys.exit(97)
'''


class FakeGitHub:
    def __init__(self, directory: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.state: dict[str, Any] = {"token": "token-a", "resources": {"user": {"login": "alice"}}}
        self.state_path = directory / "state.json"
        self.calls_path = directory / "calls.jsonl"
        self.cache = directory / "cache"
        binary = directory / "bin"
        binary.mkdir()
        fake = binary / "gh"
        fake.write_text(f"#!{sys.executable}\n{FAKE_GH}")
        fake.chmod(0o700)
        monkeypatch.setenv("PATH", f"{binary}{os.pathsep}{os.environ.get('PATH', '')}")
        monkeypatch.setenv("FAKE_GH_STATE", str(self.state_path))
        monkeypatch.setenv("FAKE_GH_CALLS", str(self.calls_path))
        monkeypatch.setenv("ACTIVELOOM_GH_CACHE_DIR", str(self.cache))
        monkeypatch.delenv("ACTIVELOOM_GH_CACHE", raising=False)
        monkeypatch.delenv("GH_HOST", raising=False)
        self.save()

    def save(self) -> None:
        self.state_path.write_text(json.dumps(self.state))

    def calls(self) -> list[list[str]]:
        if not self.calls_path.exists():
            return []
        lines = self.calls_path.read_text().splitlines()
        self.calls_path.unlink()
        return [json.loads(line) for line in lines]


def load_controller() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "conditional_reads_controller", SCRIPTS / "local-review-handoff.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def github(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeGitHub:
    return FakeGitHub(tmp_path, monkeypatch)


def rows(count: int, start: int = 1) -> list[dict[str, int]]:
    return [{"id": start + index} for index in range(count)]


def conditional(calls: list[list[str]]) -> list[bool]:
    return ["-H" in call for call in calls if "--include" in call]


def test_unchanged_actor_read_is_a_304(github: FakeGitHub) -> None:
    controller = load_controller()
    assert controller._run_gh(["api", "user", "--jq", ".login"]) == "alice\n"
    assert controller._run_gh(["api", "user", "--jq", ".login"]) == "alice\n"
    assert conditional(github.calls()) == [False, True]
    assert controller.REQUEST_COUNTS["conditional"] == {"modified": 1, "notModified": 1, "fallback": 0}
    entries = list(github.cache.iterdir())
    assert len(entries) == 1 and entries[0].stat().st_mode & 0o777 == 0o600
    assert github.cache.stat().st_mode & 0o777 == 0o700
    assert "token-a" not in entries[0].read_text()


def test_changed_response_replaces_the_cached_copy(github: FakeGitHub) -> None:
    controller = load_controller()
    github.state["resources"][COMMENTS] = rows(2)
    github.save()
    assert json.loads(controller._run_gh(LIST_ARGS)) == [rows(2)]
    github.state["resources"][COMMENTS] = rows(3)
    github.save()
    assert json.loads(controller._run_gh(LIST_ARGS)) == [rows(3)]
    assert controller.REQUEST_COUNTS["conditional"]["notModified"] == 0
    assert json.loads(controller._run_gh(LIST_ARGS)) == [rows(3)]
    assert controller.REQUEST_COUNTS["conditional"]["notModified"] == 1


def test_a_page_added_to_a_full_list_is_noticed(github: FakeGitHub) -> None:
    controller = load_controller()
    github.state["resources"][COMMENTS] = rows(100)
    github.save()
    assert json.loads(controller._run_gh(LIST_ARGS)) == [rows(100)]
    github.calls()
    github.state["resources"][COMMENTS] = rows(101)
    github.save()
    assert json.loads(controller._run_gh(LIST_ARGS)) == [rows(100), rows(1, 101)]
    calls = github.calls()
    assert [call[1] for call in calls] == [f"{COMMENTS}?per_page=100", f"{COMMENTS}?per_page=100&page=2"]
    assert conditional(calls) == [True, True]
    assert controller.REQUEST_COUNTS["conditional"]["notModified"] == 1


def test_account_switch_is_seen(github: FakeGitHub) -> None:
    assert load_controller()._run_gh(["api", "user", "--jq", ".login"]) == "alice\n"
    github.state.update(token="token-b", resources={"user": {"login": "bob"}})
    github.save()
    github.calls()
    assert load_controller()._run_gh(["api", "user", "--jq", ".login"]) == "bob\n"
    assert conditional(github.calls()) == [False]


def test_damaged_cache_falls_back_to_a_plain_read(github: FakeGitHub) -> None:
    controller = load_controller()
    controller._run_gh(["api", "user"])
    entry = next(github.cache.iterdir())
    for damage in (
        "{not json",
        '{"v":1,"etag":"x\\r\\ny","body":""}',
        '{"v":1,"etag":"bad\\u0000etag","body":"{\\"login\\":\\"alice\\"}"}',
        "[]",
    ):
        entry.write_text(damage)
        github.calls()
        assert json.loads(controller._run_gh(["api", "user"])) == {"login": "alice"}
        assert conditional(github.calls()) == [False]
    entry.chmod(0o644)
    controller._run_gh(["api", "user"])
    assert conditional(github.calls()) == [False]


def test_read_straight_after_a_write_sees_it(github: FakeGitHub) -> None:
    controller = load_controller()
    github.state["resources"][COMMENTS] = rows(1)
    github.save()
    controller._run_gh(LIST_ARGS)
    github.state["resources"][COMMENTS] = [*rows(1), {"id": 9, "body": "posted"}]
    github.save()
    assert json.loads(controller._run_gh(LIST_ARGS)) == [[*rows(1), {"id": 9, "body": "posted"}]]


def test_failed_transfer_after_200_is_not_cached(github: FakeGitHub) -> None:
    controller = load_controller()
    github.state["interrupted"] = True
    github.save()
    with pytest.raises(controller.HandoffError, match="unexpected EOF"):
        controller._run_gh(["api", "user", "--jq", ".login"])
    assert controller.REQUEST_COUNTS["conditional"]["modified"] == 0
    assert not list(github.cache.iterdir())


def test_real_errors_fail_closed_and_record_rate_limits(github: FakeGitHub) -> None:
    controller = load_controller()
    github.state["fail"] = True
    github.save()
    with pytest.raises(controller.HandoffError, match="rate limit exceeded"):
        controller._run_gh(["api", "user", "--jq", ".login"])
    assert controller.REQUEST_COUNTS["rateLimit"] == {
        "status": 403, "resource": "core", "remaining": 0, "reset": 1798437486,
    }


def test_without_a_readable_credential_the_plain_call_is_unchanged(github: FakeGitHub) -> None:
    github.state["no_token"] = True
    github.save()
    controller = load_controller()
    assert controller._run_gh(["api", "user", "--jq", ".login"]) == "alice\n"
    assert github.calls() == [["auth", "token"], ["api", "user", "--jq", ".login"]]
    assert controller.REQUEST_COUNTS["ghRuns"]["rest"] == 1


def test_python_and_ledger_helpers_share_one_cache(github: FakeGitHub, tmp_path: Path) -> None:
    load_controller()._run_gh(["api", "user", "--jq", ".login"])
    github.calls()
    log = tmp_path / "requests.jsonl"
    result = subprocess.run(
        ["node", str(SCRIPTS / "review-ledger.js"), "whoami"],
        capture_output=True, text=True, check=False, cwd=tmp_path,
        env={**os.environ, "ACTIVELOOM_GH_REQUEST_LOG": str(log)},
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"login": "alice"}
    assert conditional(github.calls()) == [True]
    record = json.loads(log.read_text())
    assert record["tool"] == "review-ledger" and record["command"] == "whoami"
    assert record["conditional"] == {"modified": 0, "notModified": 1, "fallback": 0}


def test_cache_turned_off_leaves_the_plain_call_untouched(
    github: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ACTIVELOOM_GH_CACHE", "off")
    controller = load_controller()
    assert controller._run_gh(["api", "user", "--jq", ".login"]) == "alice\n"
    assert github.calls() == [["api", "user", "--jq", ".login"]]
    assert not github.cache.exists()


def test_unresolvable_home_directory_falls_back_to_plain_read(
    github: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ACTIVELOOM_GH_CACHE_DIR", raising=False)
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    monkeypatch.setattr(Path, "home", lambda: (_ for _ in ()).throw(RuntimeError("no home")))
    controller = load_controller()
    assert controller._run_gh(["api", "user", "--jq", ".login"]) == "alice\n"
    assert github.calls() == [["api", "user", "--jq", ".login"]]
    assert controller.REQUEST_COUNTS["ghRuns"]["rest"] == 1


def test_malformed_200_body_is_not_cached_and_falls_back(github: FakeGitHub) -> None:
    controller = load_controller()
    for stdout in (
        'HTTP/2.0 200 OK\r\nEtag: "no-sep"',
        'HTTP/2.0 200 OK\r\nEtag: "bad-json"\r\n\r\n{truncated',
        'HTTP/2.0 200 OK\r\nEtag: "wrong-shape"\r\n\r\n{}',
    ):
        github.state["malformed_body"] = stdout
        github.save()
        assert controller._run_gh(["api", "user", "--jq", ".login"]) == "alice\n"
    assert controller.REQUEST_COUNTS["conditional"] == {
        "modified": 0,
        "notModified": 0,
        "fallback": 3,
    }
    assert controller.REQUEST_COUNTS["ghRuns"]["rest"] == 3
    assert not list(github.cache.iterdir())


def test_silent_scope_does_not_count_local_gh_as_github_request(
    github: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    controller = load_controller()
    monkeypatch.setattr(controller, "SILENT_SCOPE", ("o/r", 7))
    recorded: list[list[str]] = []

    def fake_run(*a: Any, **kw: Any) -> subprocess.CompletedProcess[str]:
        recorded.append(list(a[0]))
        return subprocess.CompletedProcess(a[0], 0, stdout="alice\n", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert controller._run_gh(["api", "user", "--jq", ".login"]) == "alice\n"
    assert len(recorded) == 1 and "local-gh" in recorded[0]
    assert controller.REQUEST_COUNTS["ghRuns"] == {"rest": 0, "graphql": 0}
    assert controller.REQUEST_COUNTS["conditional"] == {
        "modified": 0,
        "notModified": 0,
        "fallback": 0,
    }
    assert github.calls() == []
