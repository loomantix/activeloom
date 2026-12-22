#!/usr/bin/env python3
"""Read an hgrill re-entry rule: "do not chain this issue again until these issues close".

The rule is one line directly above the decision marker of a grill decision comment:

  <!-- hgrill-reentry blocked-by: #12, #34 -->
  <!-- grill-decision kind: grill; outcome: provisional; next: grill -->

It is valid only on a `provisional` decision that returns to its own interview
kind, and names other issues of the same repository. Per kind, the newest
decision by an owner, member or collaborator governs, so a newer one without
the line clears the rule. A rule line that cannot be read fails closed until a
newer valid decision replaces it. Quoted, fenced and inline-code examples are
not rules.

Commands:

  check <n> --kind <kind> --repo <owner/name> [--ignore-reentry]
      Decides whether a chain of <kind> may start. Exit 0 `eligible` (no rule,
      or every listed issue is closed), 3 `blocked` (a listed issue is open),
      4 `indeterminate` (an unreadable rule or a failed lookup).
      --ignore-reentry turns `blocked` into `eligible`; never `indeterminate`.

  validate --issue <n> --kind <kind> --file <draft> --repo <owner/name>
      Checks a draft decision comment with the same parser before it is
      posted, and looks up the listed issues: at least one must be open. Exit
      0 valid (`blocked_by` is empty when it carries no rule), 4 invalid or a
      failed lookup.

Both print one JSON object and change nothing. Exit 2 is a usage error.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import re
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
RUBRIC = HERE.parent.parent / "backlog-refinement" / "scripts" / "rubric.py"
KINDS = ("grill", "product-grill")
TRUSTED = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}\Z")
RULE_RE = re.compile(r"<!-- hgrill-reentry blocked-by: (#[1-9][0-9]*(?:, *#[1-9][0-9]*)*) -->")
# Near-miss spellings count as attempts, so they fail closed instead of reading as no rule.
ATTEMPT = r"<!--+\s*hgrill[-_\s]?re[-_\s]?entry"
ATTEMPT_RE = re.compile(ATTEMPT, re.I)
CODE_SPAN_RE = re.compile(r"(`+)[^\n]*?\1")
WRAPPED_RULE_RE = re.compile(rf"`+\s*{ATTEMPT}[^`]*`+", re.I)
DECISION_KIND_RE = re.compile(r"<!-- grill-decision kind: (grill|product-grill);")
FORM = "<!-- hgrill-reentry blocked-by: #<n>, #<m> -->"
EXIT = {"eligible": 0, "blocked": 3, "indeterminate": 4}


class UsageError(Exception):
    """A bad argument or a missing install."""


class RuleError(Exception):
    """A re-entry line that cannot be read, or a lookup that failed."""

    def __init__(self, message: str, source: str | None = None) -> None:
        super().__init__(message)
        self.source = source


@dataclass
class Rule:
    source: str
    blocked_by: list[int]


def _load_rubric() -> Any:
    spec = importlib.util.spec_from_file_location("hgrill_reentry_rubric", RUBRIC)
    if spec is None or spec.loader is None or not RUBRIC.is_file():
        raise UsageError(f"rubric.py not found at {RUBRIC}; install the backlog-refinement skill")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _attempts(text: str, rubric: Any) -> int:
    """Count rule lines, well formed or not, outside quotes, fences and inline code."""
    lines = []
    for line in rubric.prose_lines(text):
        # A whole line wrapped in backticks is a misformatted rule, not an example in a sentence.
        lines.append(line if WRAPPED_RULE_RE.fullmatch(line) else CODE_SPAN_RE.sub("", line))
    return len(ATTEMPT_RE.findall("\n".join(lines)))


def _hidden_by_fence(text: str, kind: str, rubric: Any) -> bool:
    """Whether the comment ends with a rule line and its `kind` marker inside a fence that never closes."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    marker = rubric.DECISION_MARKER.fullmatch(lines[-1]) if len(lines) > 1 else None
    # A closed example ends with its closing fence, so a marker on the last line was meant as a record.
    return bool(marker and marker["kind"] == kind and ATTEMPT_RE.match(lines[-2]))


def parse_rule(text: str, kind: str, issue: int, rubric: Any) -> list[int] | None:
    """The issues a comment's rule waits on, or None when it has no rule for `kind`.

    Raises RuleError for a line that is present but not a valid rule.
    """
    count = _attempts(text, rubric)
    if not count:
        if _hidden_by_fence(text, kind, rubric):
            raise RuleError("a code fence above the re-entry line is not closed, so the line reads as an example")
        return None
    decision = rubric.parse_decision(text)
    prose = rubric.prose_lines(text)
    if decision:
        kinds = {decision["kind"]}
    else:
        plain = "\n".join(CODE_SPAN_RE.sub("", line) for line in prose)
        kinds = set(DECISION_KIND_RE.findall(plain))
    if kinds and kind not in kinds:
        return None  # it belongs to the other interview
    if count != 1:
        raise RuleError("more than one re-entry line")
    if not decision:
        raise RuleError("the re-entry line is not directly above a grill-decision marker that ends the comment")
    if decision["outcome"] != "provisional" or decision["next"] != kind:
        raise RuleError(f"a re-entry line needs `outcome: provisional; next: {kind}`")
    above = [line for line in prose if line][-2]
    match = RULE_RE.fullmatch(above)
    if not match:
        raise RuleError(f"the line directly above the grill-decision marker is not of the form `{FORM}`")
    refs = list(dict.fromkeys(int(ref) for ref in re.findall(r"#([0-9]+)", match.group(1))))
    if issue in refs:
        raise RuleError(f"the re-entry line names its own issue #{issue}")
    return refs


def _trusted(comments: list[dict[str, Any]], rubric: Any) -> list[dict[str, Any]]:
    trusted = []
    for comment in comments:
        if not isinstance(comment, dict):
            raise RuleError("invalid comment record")
        association = comment.get("authorAssociation")
        if not isinstance(association, str) or not association.strip():
            raise RuleError("missing comment author association", comment.get("url"))
        if association in TRUSTED:
            if not isinstance(comment.get("body"), str):
                raise RuleError("missing comment body", comment.get("url"))
            if rubric.comment_time(comment) is None:
                raise RuleError("missing or invalid comment timestamp", comment.get("url"))
            trusted.append(comment)
    return trusted


def prior_decision(comments: list[dict[str, Any]], kind: str) -> str | None:
    """URL of the governing decision for `kind`."""
    rubric = _load_rubric()
    # Newest first, so equal timestamps resolve to the later comment.
    latest = rubric.latest_decision(_trusted(comments, rubric)[::-1], kind)
    return latest[0].get("url") if latest else None


def _comment_order(comment: dict[str, Any], index: int, rubric: Any) -> tuple[datetime, int]:
    floor = datetime.min.replace(tzinfo=timezone.utc)
    return (rubric.comment_time(comment) or floor, index)


def read_rule(comments: list[dict[str, Any]], kind: str, issue: int) -> Rule | None:
    """The rule in force for `kind`, from an issue's comments in posting order. No lookups."""
    rubric = _load_rubric()
    trusted = _trusted(comments, rubric)
    latest = rubric.latest_decision(trusted[::-1], kind)
    if latest:
        latest_idx = next(i for i, c in enumerate(trusted) if c is latest[0])
        latest_key = _comment_order(latest[0], latest_idx, rubric)
        newer = [
            (_comment_order(c, i, rubric), c)
            for i, c in enumerate(trusted)
            if _comment_order(c, i, rubric) > latest_key
        ]
        ordered = [c for _, c in sorted(newer, key=lambda item: item[0], reverse=True)] + [latest[0]]
    else:
        ordered = [
            c
            for _, c in sorted(
                ((_comment_order(c, i, rubric), c) for i, c in enumerate(trusted)),
                key=lambda item: item[0],
                reverse=True,
            )
        ]
    # A misplaced line stops its comment parsing as a decision, so newer comments are read too.
    for comment in ordered:
        source = comment.get("url") or f"a comment on #{issue}"
        try:
            refs = parse_rule(comment.get("body") or "", kind, issue, rubric)
        except RuleError as exc:
            raise RuleError(str(exc), source) from None
        if refs:
            return Rule(source, refs)
    return None


def run_gh(args: list[str]) -> str:
    """Run `gh` and return stdout; a failure is a RuleError. Tests replace this."""
    try:
        proc = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=60, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuleError(f"gh {args[0]} failed: {exc}") from None
    if proc.returncode != 0:
        raise RuleError(f"gh {args[0]} failed: {' '.join(proc.stderr.split())[:300]}")
    return proc.stdout


def fetch_comments(repo: str, issue: int) -> list[dict[str, Any]]:
    try:
        comments = json.loads(run_gh(["issue", "view", str(issue), "--repo", repo, "--json", "comments"]))["comments"]
    except (ValueError, KeyError, TypeError):
        raise RuleError(f"unreadable comments on #{issue}") from None
    if not isinstance(comments, list) or not all(isinstance(c, dict) for c in comments):
        raise RuleError(f"unreadable comments on #{issue}")
    return comments


def open_blockers(repo: str, refs: list[int]) -> list[dict[str, Any]]:
    """The listed issues that are open now. Any reference that is not an issue of `repo` is an error."""
    found = []
    for ref in refs:
        try:
            data = json.loads(run_gh(["api", f"repos/{repo}/issues/{ref}"]))
            state, url, is_pr = data["state"], str(data["html_url"]), "pull_request" in data
        except RuleError as exc:
            raise RuleError(f"could not read listed issue #{ref} ({exc})") from None
        except (ValueError, KeyError, TypeError):
            raise RuleError(f"could not read listed issue #{ref} (unexpected response)") from None
        if is_pr:
            raise RuleError(f"listed #{ref} is a pull request, not an issue")
        if not url.casefold().endswith(f"/{repo}/issues/{ref}".casefold()):
            raise RuleError(f"listed issue #{ref} has moved to another repository")
        if state not in ("open", "closed"):
            raise RuleError(f"listed issue #{ref} has unknown state {state!r}")
        if state == "open":
            found.append({"issue": ref, "url": url})
    return found


def cmd_check(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    out: dict[str, Any] = {"issue": args.issue, "kind": args.kind, "status": "eligible", "report": None,
                           "source": None, "blocked_by": [], "open": [], "overridden": False, "prior_decision": None}
    try:
        comments = fetch_comments(args.repo, args.issue)
        out["prior_decision"] = prior_decision(comments, args.kind)
        rule = read_rule(comments, args.kind, args.issue)
        if rule:
            out["source"], out["blocked_by"] = rule.source, rule.blocked_by
            out["open"] = open_blockers(args.repo, rule.blocked_by)
    except RuleError as exc:
        out["source"] = exc.source or out["source"]
        where = f" in {out['source']}" if out["source"] else ""
        out["status"] = "indeterminate"
        out["report"] = (
            f"#{args.issue} skipped: unreadable re-entry rule{where}: {exc}; "
            "retry a failed lookup, otherwise post a new decision that replaces it"
        )
        return EXIT["indeterminate"], out
    if out["open"]:
        waits = ", ".join(f"#{b['issue']} ({b['url']})" for b in out["open"])
        if args.ignore_reentry:
            out["overridden"] = True
            out["report"] = f"#{args.issue} re-entry rule in {out['source']} overridden; still open: {waits}"
        else:
            out["status"] = "blocked"
            out["report"] = f"#{args.issue} skipped: re-entry rule in {out['source']} waits for {waits} to close"
    return EXIT[out["status"]], out


def cmd_validate(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    try:
        text = Path(args.file).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise UsageError(f"cannot read {args.file}: {exc}") from None
    out: dict[str, Any] = {"issue": args.issue, "kind": args.kind, "valid": True, "error": None, "blocked_by": []}
    rubric = _load_rubric()
    try:
        # Rule errors first: a misplaced rule line is also what stops the decision parsing.
        refs = parse_rule(text, args.kind, args.issue, rubric)
        decision = rubric.parse_decision(text)
        if not decision or decision["kind"] != args.kind:
            raise RuleError(f"the draft does not end with one valid `kind: {args.kind}` grill-decision marker")
        if refs:
            if not open_blockers(args.repo, refs):
                raise RuleError("every listed issue is already closed, so the re-entry line has no effect; drop it")
            out["blocked_by"] = refs
    except RuleError as exc:
        return EXIT["indeterminate"], {**out, "valid": False, "error": str(exc)}
    return 0, out


def _issue(value: str) -> int:
    if not re.fullmatch(r"[1-9][0-9]*", value):
        raise argparse.ArgumentTypeError(f"not an issue number: {value!r}")
    return int(value)


def _repo(value: str) -> str:
    if not REPO_RE.match(value) or any(part in (".", "..") for part in value.split("/")):
        raise argparse.ArgumentTypeError(f"not <owner/name>: {value!r}")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="hgrill re-entry rules")
    sub = parser.add_subparsers(dest="command", required=True)
    check = sub.add_parser("check", help="decide whether a chain may start")
    check.add_argument("issue", type=_issue)
    check.add_argument("--ignore-reentry", action="store_true")
    validate = sub.add_parser("validate", help="check a draft decision comment")
    validate.add_argument("--issue", type=_issue, required=True)
    validate.add_argument("--file", required=True)
    for command in (check, validate):
        command.add_argument("--kind", choices=KINDS, required=True)
        command.add_argument("--repo", type=_repo, required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        code, result = cmd_check(args) if args.command == "check" else cmd_validate(args)
    except UsageError as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 2
    print(json.dumps(result))
    return code


if __name__ == "__main__":
    sys.exit(main())
