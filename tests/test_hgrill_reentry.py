"""Contract for hgrill's re-entry rules (`hgrill/scripts/reentry.py`)."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "prompts/skills/hgrill/scripts/reentry.py"
REPO = "example-org/example-repo"
ISSUE = 7
RULE = "<!-- hgrill-reentry blocked-by: #12, #34 -->"


def load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("hgrill_reentry", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


re_ = load()


def marker(kind: str = "grill", outcome: str = "provisional", next_: str | None = None) -> str:
    return f"<!-- grill-decision kind: {kind}; outcome: {outcome}; next: {next_ or kind} -->"


def decision(rule: str | None = RULE, **kwargs: Any) -> str:
    return "\n\n".join(["## Decision\nWaits on input.", *([rule] if rule else []), marker(**kwargs)])


class FakeGh:
    """A stubbed `gh`: one issue's comments, and other issues by number."""

    def __init__(self, bodies: list[Any], issues: dict[int, dict[str, Any]] | None = None) -> None:
        self.comments = []
        for i, body in enumerate(bodies):
            text, association = body if isinstance(body, tuple) else (body, "MEMBER")
            self.comments.append({
                "body": text, "authorAssociation": association,
                "createdAt": f"2026-01-01T00:00:{i:02d}Z", "url": f"https://forge.test/c{i}",
            })
        self.issues = {12: self.issue(12, "open"), 34: self.issue(34, "closed")} if issues is None else issues
        self.api_calls: list[list[str]] = []

    @staticmethod
    def issue(number: int, state: str, **extra: Any) -> dict[str, Any]:
        return {"state": state, "html_url": f"https://forge.test/{REPO}/issues/{number}", **extra}

    def __call__(self, args: list[str]) -> str:
        if args[0] == "issue":
            assert args == ["issue", "view", str(ISSUE), "--repo", REPO, "--json", "comments"]
            return json.dumps({"comments": self.comments})
        self.api_calls.append(args)
        ref = int(args[1].rsplit("/", 1)[1])
        assert args == ["api", f"repos/{REPO}/issues/{ref}"]
        if ref not in self.issues:
            raise re_.RuleError("gh api failed: HTTP 404")
        return json.dumps(self.issues[ref])


def check(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], gh: FakeGh,
          *flags: str, kind: str = "grill") -> tuple[int, dict[str, Any]]:
    monkeypatch.setattr(re_, "run_gh", gh)
    code = re_.main(["check", str(ISSUE), "--repo", REPO, "--kind", kind, *flags])
    out: dict[str, Any] = json.loads(capsys.readouterr().out)
    return code, out


def test_an_open_blocker_stops_dispatch_and_names_the_rule(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out = check(monkeypatch, capsys, FakeGh([decision()]))
    assert (code, out["status"], out["blocked_by"]) == (3, "blocked", [12, 34])
    assert out["report"] == (
        f"#7 skipped: re-entry rule in https://forge.test/c0 waits for #12 (https://forge.test/{REPO}/issues/12) to close"
    )


def test_a_rule_lapses_when_all_close_and_returns_on_reopen(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    gh = FakeGh([decision()])
    gh.issues[12]["state"] = "closed"
    code, out = check(monkeypatch, capsys, gh)
    assert (code, out["status"], out["report"]) == (0, "eligible", None)
    gh.issues[34]["state"] = "open"
    assert check(monkeypatch, capsys, gh)[0] == 3


@pytest.mark.parametrize(
    "bodies",
    [
        [],
        ["plain comment"],
        [decision(None)],
        [decision(), decision(None)],  # an ordinary omission clears it
        [decision(), decision(None, outcome="settled", next_="refine")],
        [decision("<!-- hgrill-reentry blocked-by: nope -->"), decision(None)],  # supersedes a broken one
        [decision("> " + RULE)],
        [decision(f"```\n{RULE}\n```")],
        [f"## Decision\n\n```\n{RULE}\n{marker()}\n```"],  # a closed example of the whole record
        [decision(f"The form is `{RULE}`, on its own line.")],
        [decision(f"`{RULE}` was dropped because #12 closed.")],
        [decision(None), f"`{RULE}` is the form."],
        [(decision(), "NONE")],  # untrusted cannot set
        [(decision(), "CONTRIBUTOR")],
        [decision(kind="product-grill")],  # the other interview's rule
        [decision("<!-- hgrill-reentry -->", kind="product-grill")],
        [f"## Decision\n\n{marker(kind='product-grill')}\n{RULE}"],  # other kind's misplaced rule (parse_decision=None)
    ],
)
def test_no_rule_in_force(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], bodies: list[Any]) -> None:
    code, out = check(monkeypatch, capsys, FakeGh(bodies))
    assert (code, out["blocked_by"]) == (0, [])


@pytest.mark.parametrize(
    "later",
    [
        (decision(None), "NONE"),  # untrusted cannot clear
        decision(None, kind="product-grill"),  # nor can the other interview
        "a later plain comment",
    ],
)
def test_a_rule_survives_comments_that_do_not_govern(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], later: Any
) -> None:
    assert check(monkeypatch, capsys, FakeGh([decision(), later]))[0] == 3


@pytest.mark.parametrize("association", ["OWNER", "MEMBER", "COLLABORATOR"])
def test_each_trusted_association_sets_and_clears_a_rule(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], association: str
) -> None:
    assert check(monkeypatch, capsys, FakeGh([(decision(), association)]))[0] == 3
    assert check(monkeypatch, capsys, FakeGh([decision(), (decision(None), association)]))[0] == 0


def test_equal_timestamps_resolve_to_the_later_comment(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    gh = FakeGh([decision(), decision(None)])
    gh.comments[1]["createdAt"] = gh.comments[0]["createdAt"]
    assert check(monkeypatch, capsys, gh)[0] == 0


def test_edited_earlier_decision_governs_over_later_superseded_rule(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    gh = FakeGh([decision(None), decision()])
    gh.comments[0]["updatedAt"] = "2026-01-01T00:05:00Z"
    code, out = check(monkeypatch, capsys, gh)
    assert (code, out["status"], out["prior_decision"], out["blocked_by"]) == (0, "eligible", "https://forge.test/c0", [])

    gh2 = FakeGh([decision("<!-- hgrill-reentry blocked-by: #12 -->"), decision("<!-- hgrill-reentry blocked-by: #34 -->")])
    gh2.comments[0]["updatedAt"] = "2026-01-01T00:05:00Z"
    code2, out2 = check(monkeypatch, capsys, gh2)
    assert (code2, out2["source"], out2["blocked_by"]) == (3, "https://forge.test/c0", [12])


def test_inline_code_other_kind_marker_does_not_bypass_broken_rule(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    broken = f"See `{marker(kind='product-grill')}`.\n{RULE}"
    code, out = check(monkeypatch, capsys, FakeGh([broken]), "--ignore-reentry")
    assert (code, out["status"], out["source"]) == (4, "indeterminate", "https://forge.test/c0")


MALFORMED = {
    "empty": decision("<!-- hgrill-reentry blocked-by: -->"),
    "no-refs": decision("<!-- hgrill-reentry blocked-by: later -->"),
    "cross-repo": decision("<!-- hgrill-reentry blocked-by: other/repo#12 -->"),
    "self": decision("<!-- hgrill-reentry blocked-by: #7 -->"),
    "duplicate": decision(f"{RULE}\n{RULE}"),
    "below": f"## Decision\n\n{marker()}\n{RULE}",
    "not-adjacent": decision(f"{RULE}\n\nMore prose."),
    "in-prose": decision(f"- {RULE}"),
    "code-wrapped": decision(f"`{RULE}`"),
    "wrapped-line": decision("<!--\nhgrill-reentry blocked-by: #12 -->"),
    "no-marker": f"## Decision\n\n{RULE}",
    "settled": decision(outcome="settled", next_="refine"),
    "settled-same-next": decision(outcome="settled"),
    "upper-case": decision("<!-- HGRILL-Reentry blocked-by: #12 -->"),
    "re-entry": decision("<!-- hgrill-re-entry blocked-by: #12 -->"),
    "three-dashes": decision("<!--- hgrill-reentry blocked-by: #12 -->"),
    "trailing-text": decision(f"{RULE} until ready"),
    "list-item-fence": decision(f"- ```bash\n  x\n  ```\n\n{RULE}"),
    "nested-fence": decision(f"````\n```\n````\n\n{RULE}"),
    "other-next": decision(next_="product-grill"),
}


@pytest.mark.parametrize("name", MALFORMED)
def test_an_unreadable_rule_fails_closed_even_with_the_override(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    gh = FakeGh([decision(None), MALFORMED[name]])
    for flags in ([], ["--ignore-reentry"]):
        code, out = check(monkeypatch, capsys, gh, *flags)
        assert (code, out["status"]) == (4, "indeterminate")
        assert out["report"].startswith("#7 skipped: unreadable re-entry rule in https://forge.test/c1: ")
        assert "post a new decision" in out["report"]


@pytest.mark.parametrize(
    ("listed", "error"),
    [
        (None, "could not read listed issue #34"),
        (FakeGh.issue(34, "closed", pull_request={}), "is a pull request"),
        ({"state": "closed", "html_url": "https://forge.test/other/repo/issues/34"}, "moved to another repository"),
        ({"state": "closed"}, "unexpected response"),
        (FakeGh.issue(34, "odd"), "unknown state"),
    ],
)
def test_a_bad_reference_is_indeterminate_not_overridable(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], listed: dict[str, Any] | None, error: str
) -> None:
    gh = FakeGh([decision()], {12: FakeGh.issue(12, "open"), **({34: listed} if listed else {})})
    code, out = check(monkeypatch, capsys, gh, "--ignore-reentry")
    assert code == 4 and error in out["report"] and "https://forge.test/c0" in out["report"]


@pytest.mark.parametrize("field", ["authorAssociation", "body", "createdAt"])
def test_incomplete_comment_cannot_bypass_a_rule(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], field: str
) -> None:
    gh = FakeGh([decision(None), decision()])
    del gh.comments[1][field]
    code, out = check(monkeypatch, capsys, gh, "--ignore-reentry")
    assert (code, out["status"], out["source"]) == (4, "indeterminate", "https://forge.test/c1")


def test_unparseable_timestamp_cannot_bypass_a_rule(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    gh = FakeGh([decision(None), decision()])
    gh.comments[1]["createdAt"] = "not-a-date"
    code, out = check(monkeypatch, capsys, gh, "--ignore-reentry")
    assert (code, out["status"], out["source"]) == (4, "indeterminate", "https://forge.test/c1")
    assert "timestamp" in out["report"]


def test_a_rule_naming_its_own_issue_is_refused_before_any_lookup(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    gh = FakeGh([MALFORMED["self"]], {ISSUE: FakeGh.issue(ISSUE, "open")})
    code, out = check(monkeypatch, capsys, gh, "--ignore-reentry")
    assert code == 4 and "names its own issue #7" in out["report"] and gh.api_calls == []


def test_a_failed_comment_read_is_indeterminate(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def fail(args: list[str]) -> str:
        raise re_.RuleError("gh issue failed: offline")

    monkeypatch.setattr(re_, "run_gh", fail)
    assert re_.main(["check", "7", "--repo", REPO, "--kind", "grill", "--ignore-reentry"]) == 4
    assert "offline" in json.loads(capsys.readouterr().out)["report"]


@pytest.mark.parametrize("payload", ["{}", '{"comments": null}', '{"comments": ["x"]}', "not json"])
def test_an_incomplete_comment_read_is_indeterminate(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], payload: str
) -> None:
    monkeypatch.setattr(re_, "run_gh", lambda args: payload)
    assert re_.main(["check", "7", "--repo", REPO, "--kind", "grill", "--ignore-reentry"]) == 4
    assert "unreadable comments" in json.loads(capsys.readouterr().out)["report"]


def test_a_gh_timeout_is_indeterminate(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    def expire(*args: Any, **kwargs: Any) -> None:
        raise re_.subprocess.TimeoutExpired("gh", 60)

    monkeypatch.setattr(re_.subprocess, "run", expire)
    assert re_.main(["check", "7", "--repo", REPO, "--kind", "grill"]) == 4
    assert "timed out" in json.loads(capsys.readouterr().out)["report"]


def test_a_broken_rule_in_the_same_second_still_fails_closed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    gh = FakeGh([decision(None), MALFORMED["below"]])
    gh.comments[1]["createdAt"] = gh.comments[0]["createdAt"]
    assert check(monkeypatch, capsys, gh)[0] == 4


def test_the_override_passes_open_blockers_and_says_so(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out = check(monkeypatch, capsys, FakeGh([decision()]), "--ignore-reentry")
    assert (code, out["status"], out["overridden"]) == (0, "eligible", True)
    assert "overridden; still open: #12" in out["report"]


def test_the_prior_decision_is_reported_for_prose_rules(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    gh = FakeGh(["Stop if #12 is open.\n" + decision(None), decision(None, kind="product-grill"), "later"])
    code, out = check(monkeypatch, capsys, gh)
    assert (code, out["prior_decision"]) == (0, "https://forge.test/c0")
    assert check(monkeypatch, capsys, FakeGh([]))[1]["prior_decision"] is None
    untrusted = FakeGh([decision(None), (decision(None), "NONE")])
    assert check(monkeypatch, capsys, untrusted)[1]["prior_decision"] == "https://forge.test/c0"


@pytest.mark.parametrize("kind", ["grill", "product-grill"])
def test_validate_accepts_what_check_reads(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path, kind: str
) -> None:
    draft = tmp_path / "draft.md"
    draft.write_text(decision(kind=kind), encoding="utf-8")
    monkeypatch.setattr(re_, "run_gh", FakeGh([]))
    argv = ["validate", "--issue", "7", "--repo", REPO, "--kind", kind, "--file", str(draft)]
    assert re_.main(argv) == 0
    assert json.loads(capsys.readouterr().out)["blocked_by"] == [12, 34]
    assert check(monkeypatch, capsys, FakeGh([decision(kind=kind)]), kind=kind)[0] == 3
    draft.write_text(decision(None, kind=kind), encoding="utf-8")
    assert re_.main(argv) == 0
    assert json.loads(capsys.readouterr().out)["blocked_by"] == []


def test_validate_rejects_a_rule_whose_issues_are_all_closed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    draft = tmp_path / "draft.md"
    draft.write_text(decision(), encoding="utf-8")
    monkeypatch.setattr(re_, "run_gh", FakeGh([], {n: FakeGh.issue(n, "closed") for n in (12, 34)}))
    assert re_.main(["validate", "--issue", "7", "--repo", REPO, "--kind", "grill", "--file", str(draft)]) == 4
    assert "already closed" in json.loads(capsys.readouterr().out)["error"]


@pytest.mark.parametrize("draft", [*MALFORMED.values(), decision(kind="product-grill"), "no marker", decision("<!-- hgrill-reentry blocked-by: #99 -->")])
def test_validate_rejects_a_bad_draft(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path, draft: str
) -> None:
    path = tmp_path / "draft.md"
    path.write_text(draft, encoding="utf-8")
    monkeypatch.setattr(re_, "run_gh", FakeGh([]))
    assert re_.main(["validate", "--issue", "7", "--repo", REPO, "--kind", "grill", "--file", str(path)]) == 4
    out = json.loads(capsys.readouterr().out)
    assert out["valid"] is False and out["error"]


def test_usage_errors_exit_2(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    assert re_.main(["validate", "--issue", "7", "--repo", REPO, "--kind", "grill", "--file", str(tmp_path / "none")]) == 2
    for argv in (
        ["check", "0", "--repo", REPO, "--kind", "grill"],
        ["check", "7", "--repo", "x", "--kind", "grill"],
        ["check", "7", "--repo", "../other", "--kind", "grill"],
        ["check", "7", "--repo", "owner/..", "--kind", "grill"],
        ["check", "7", "--repo", "./repo", "--kind", "grill"],
        ["check", "7", "--repo", "owner/.", "--kind", "grill"],
    ):
        with pytest.raises(SystemExit) as exc:
            re_.main(argv)
        assert exc.value.code == 2
    monkeypatch.setattr(re_, "RUBRIC", tmp_path / "missing.py")
    monkeypatch.setattr(re_, "run_gh", FakeGh([]))
    assert re_.main(["check", "7", "--repo", REPO, "--kind", "grill"]) == 2
    capsys.readouterr()
