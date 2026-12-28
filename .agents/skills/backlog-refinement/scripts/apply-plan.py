#!/usr/bin/env python3
"""Apply a reviewed refinement plan to GitHub issues.

Assessors propose; this script applies. It reads a JSON plan (one entry per
issue, shape below), validates the whole plan before touching anything, prints
what it would do, and only mutates with ``--apply``. Mutations run one issue at
a time, in a fixed order — body, labels, comment, close — and each finished
issue is recorded in ``<plan>.applied.json`` so a re-run resumes rather than
double-posting. Split recovery uses the private ``<plan>.children.json`` state
to bind every created child to this exact plan before the first GitHub write.

Interview handbacks add ``decision_comment`` (the exact posted record) and,
for a split, ``children`` with stable keys, titles, bodies and assessments.
See the skill's Interview handback section for the schema and confirmation
flags. Child creation/linking and assessment precede the parent's mutations.
A dont-build handback on an issue already closed as not planned posts only its
comment, with no label, body or close change; other handback work refuses a
closed issue. A failed child create is retried a bounded number of times, each
retry first adopting a child that already carries the recovery marker.

Plan shape::

    {"issues": [{
        "number": 22,
        "verdict": "ready" | "exclude" | "refined-only" | "stale" | "dont-build",
        "add_labels": ["dev: agent", "priority: medium"],
        "remove_labels": [],
        "comment": "Backlog refinement (...): ...",
        "body": "ready rewrite or explicitly bound existing-child update, or null",
        # An existing child with a null body and comment is carried unchanged.
        "close_reason": "completed" | "not planned" (stale/dont-build), or null,
        "evidence": ["file:line, commit or PR that shows the work shipped"],
        "validated": true   # stale only: the orchestrator re-ran the evidence
    }]}

`agent: refined` is always added. Label hygiene follows the core rubric: a
ready issue loses any `agent-bail:`/`needs:`/`status: blocked` left from an
earlier assessment, and an excluded or stale one loses `dev: agent`. hgrill's
hold label (`grill.hold_label` in `.activeloom-herd.json`, default
`agent-bail: grill-review`) is the owner's sign-off: a plan never names it,
it never counts as a bail, and hygiene never removes it. The preview prints
each issue's computed label changes, hygiene included. A stale
issue is closed when the local rubric sets `stale-action: close` (the default)
and the entry is validated: `validated: true` with non-empty `evidence`, set by
the orchestrator after re-running that evidence against the integration
branch. An unvalidated stale entry is only recommended for close. Handback
closes instead require explicit issue-specific confirmation. Otherwise the
plan's comment stands as the recommendation. With `Rewrite mode:
suggest`, a rewritten body is posted as a comment instead of replacing the body.

    apply-plan.py plan.json            # validate and preview
    apply-plan.py plan.json --apply    # apply, resuming past finished issues
    apply-plan.py --preflight-parent N # read-only: refuse a split parent with a second bail

A split moves the parent's exclusion to its children: the parent keeps exactly
`agent-bail: epic`. A coordination parent that also carries another bail can
never take an existing-child handback, so the preview, the apply guard and
``--preflight-parent`` refuse it with one remediation line before any write.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from typing import Any, Iterator, NoReturn

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from rubric import (  # noqa: E402
    DEFAULT_HOLD_LABEL,
    RubricConfig,
    comment_time,
    decision_is_newer,
    latest_decision,
    load_config,
    parse_decision,
    parse_question,
    repo_root,
)

REFINED = "agent: refined"
READY = "dev: agent"
STALE = "agent-bail: stale"
BLOCKED = "status: blocked"
BAIL_PREFIX = "agent-bail:"
NEEDS_PREFIX = "needs:"
PENDING_INTERVIEWS = frozenset({"needs: grill", "needs: product-grill"})
OWED_LINE = re.compile(r"^Owed to #(\d+):[ \t]*\S", re.MULTILINE)
OWED_NEAR_MISS = re.compile(r"[\s>*_`+\-\d.)]*owed to\s*(?:(?:child|issue|sub-?issue)\s*)?:?\s*#?\d", re.IGNORECASE)
GRILL_CLASS_BAILS = frozenset({
    "agent-bail: open-decision",
    "agent-bail: spec-gap",
    "agent-bail: epic",
})
EPIC = "agent-bail: epic"
VERDICTS = ("ready", "exclude", "refined-only", "stale", "dont-build")
CLOSE_REASONS = ("completed", "not planned")
TIMEOUT = 60
# A child create makes at most this many POSTs; each retry first looks for the
# recovery marker, since a create can succeed on the server while its response fails.
CREATE_ATTEMPTS = 3
CREATE_RETRY_DELAY = 2
HERD_FILE = ".activeloom-herd.json"


def fail(message: str) -> NoReturn:
    sys.stderr.write(message.rstrip() + "\n")
    sys.exit(1)


class GhFailed(SystemExit):
    """A failed gh call. Uncaught, it exits 1 with the message, like ``fail``;
    only the child create catches it, to retry."""

    def __init__(self, message: str) -> None:
        super().__init__(message.rstrip())


def gh(args: list[str], *, stdin: str | None = None) -> str:
    try:
        result = subprocess.run(
            ["gh", *args], input=stdin, capture_output=True, text=True, timeout=TIMEOUT
        )
    except subprocess.TimeoutExpired:
        raise GhFailed(f"Timed out after {TIMEOUT}s: gh {' '.join(args[:3])}") from None
    except OSError as exc:
        fail(f"Could not run gh: {exc}")
    if result.returncode != 0:
        raise GhFailed(result.stderr.strip() or f"gh {' '.join(args[:3])} exited {result.returncode}")
    return result.stdout


# --- validation (pure) ------------------------------------------------------


def refinement_label(label: str, priority_labels: tuple[str, ...]) -> bool:
    """Whether ``label`` belongs to a family the core rubric lets refinement set."""
    return (
        label in (REFINED, READY, BLOCKED)
        or label.startswith((BAIL_PREFIX, NEEDS_PREFIX))
        or label in priority_labels
    )


def validate(
    plan: Any, repo_labels: set[str], priority_labels: tuple[str, ...],
    *, hold_label: str = DEFAULT_HOLD_LABEL, current: dict[int, set[str]] | None = None,
) -> list[str]:
    """Every problem with the plan; empty means it is safe to apply.

    ``current`` maps issue numbers to their labels now, so a refusal can name
    the exclusion an issue already carries.
    """
    if not isinstance(plan, dict) or not isinstance(plan.get("issues"), list):
        return ['The plan must be an object with an "issues" list.']
    errors: list[str] = []
    if hold_label == REFINED:
        errors.append(f"the hgrill hold must differ from {REFINED!r}; every assessment sets it")
    if REFINED not in repo_labels:
        errors.append(f"label {REFINED!r} does not exist in this repository; every entry adds it")
    seen: set[int] = set()
    for index, entry in enumerate(plan["issues"]):
        where = f"issues[{index}]"
        if not isinstance(entry, dict):
            errors.append(f"{where}: not an object")
            continue
        number = entry.get("number")
        if not isinstance(number, int) or isinstance(number, bool) or number <= 0:
            errors.append(f"{where}: number must be a positive integer")
            continue
        where = f"#{number}"
        if number in seen:
            errors.append(f"{where}: appears more than once")
        seen.add(number)
        verdict = entry.get("verdict")
        if verdict not in VERDICTS:
            errors.append(f"{where}: verdict must be one of {', '.join(VERDICTS)}")
            continue
        add, remove = entry.get("add_labels", []), entry.get("remove_labels", [])
        if not isinstance(add, list) or not isinstance(remove, list) or not all(isinstance(x, str) for x in [*add, *remove]):
            errors.append(f"{where}: add_labels and remove_labels must be lists of label names")
            continue
        for label in [*add, *remove]:
            # Also catches placeholder text ("none", "none (no label present)")
            # that an assessor wrote where it meant an empty list.
            if label not in repo_labels:
                errors.append(f"{where}: label {label!r} does not exist in this repository")
            elif not refinement_label(label, priority_labels):
                errors.append(f"{where}: label {label!r} is not one refinement sets")
        if set(add) & set(remove):
            errors.append(f"{where}: a label is both added and removed")
        if hold_label in [*add, *remove]:
            errors.append(f"{where}: {hold_label!r} is the hgrill hold; only the owner's sign-off removes it, "
                          "so leave it out of add_labels and remove_labels")
        comment = entry.get("comment")
        body = entry.get("body")
        carried = entry.get("handback_parent") is not None and body is None and comment is None
        if not carried and (not isinstance(comment, str) or not comment.strip()):
            errors.append(f"{where}: comment is required — every assessment explains itself")
        if body is not None and ((verdict != "ready" and not entry.get("handback_parent")) or not isinstance(body, str) or not body.strip()):
            errors.append(f"{where}: body is only for a ready verdict, and must be non-empty text")
        close_reason = entry.get("close_reason")
        if verdict == "stale" and close_reason not in CLOSE_REASONS:
            errors.append(f"{where}: stale needs close_reason {' or '.join(map(repr, CLOSE_REASONS))}")
        if verdict not in ("stale", "dont-build") and close_reason is not None:
            errors.append(f"{where}: close_reason is only for a stale or dont-build verdict")
        if verdict == "dont-build" and close_reason != "not planned":
            errors.append(f"{where}: dont-build needs close_reason 'not planned'")
        validated = entry.get("validated", False)
        evidence = entry.get("evidence", [])
        if not isinstance(validated, bool):
            errors.append(f"{where}: validated must be true or false")
        elif validated:
            if verdict != "stale":
                errors.append(f"{where}: validated is only for a stale verdict")
            if not isinstance(evidence, list) or not any(isinstance(x, str) and x.strip() for x in evidence):
                errors.append(f"{where}: a validated stale entry needs non-empty evidence")
        bails = [x for x in add if x.startswith(BAIL_PREFIX) and x != hold_label]
        needs = [x for x in add if x.startswith(NEEDS_PREFIX)]
        labels_now = (current or {}).get(number, set())
        carried_bails = sorted(x for x in labels_now
                               if x.startswith(BAIL_PREFIX) and x not in (hold_label, STALE))
        omitted = verdict == "exclude" and not bails and bool(carried_bails)
        if sum(x in priority_labels for x in add) > 1:
            errors.append(f"{where}: more than one priority label")
        if len(needs) > 1:
            errors.append(f"{where}: more than one needs: label — choose the interview that comes first")
        if verdict == "ready":
            if READY not in add:
                errors.append(f"{where}: ready must add {READY!r}")
            if bails or needs or BLOCKED in add:
                errors.append(f"{where}: ready cannot carry agent-bail:, needs: or {BLOCKED!r} labels")
            if body is None:
                errors.append(f"{where}: ready needs the rewritten body")
        elif READY in add:
            errors.append(f"{where}: only a ready verdict adds {READY!r}")
        if omitted:
            errors.append(
                f"{where}: exclude restates no agent-bail: label, but the issue carries "
                f"{', '.join(map(repr, carried_bails))}; restate the exclusion it keeps in add_labels"
                + (f" (the hold {hold_label!r} stays on and is left out)" if hold_label in labels_now else "")
            )
        elif verdict == "exclude" and (len(bails) != 1 or STALE in bails):
            errors.append(f"{where}: exclude takes exactly one agent-bail: label other than stale")
        if verdict == "stale" and bails != [STALE]:
            errors.append(f"{where}: stale takes {STALE!r} and no other bail")
        if verdict == "refined-only" and (bails or needs):
            errors.append(f"{where}: refined-only carries no agent-bail: or needs: label")
        if needs and not bails:
            errors.append(f"{where}: a needs: label only accompanies an agent-bail: label")
        conflict = split_parent_conflict(number, labels_now, hold_label) if entry.get("existing_children") else None
        if conflict:
            errors.append(conflict)
        errors.extend(validate_handback(entry, repo_labels, priority_labels, hold_label, omitted=omitted))
    return errors if errors else validate_existing_children(plan)


def split_parent_conflict(number: int, labels: set[str], hold_label: str = DEFAULT_HOLD_LABEL) -> str | None:
    """The remediation line for an epic parent that carries a second bail, else None."""
    bails = {x for x in labels if x.startswith(BAIL_PREFIX)} - {hold_label}
    extra = sorted(bails - {EPIC})
    if EPIC not in bails or not extra:
        return None
    names = ', '.join(map(repr, extra))
    return (f"#{number}: split parent carries {EPIC!r} plus {names}; remove {names} from #{number} "
            "after confirming each child carries it, then rerun")


def validate_existing_children(plan: dict[str, Any]) -> list[str]:
    """Validate the complete, explicit scope of an existing-child handback."""
    entries = {e['number']: e for e in plan['issues'] if isinstance(e, dict)
               and type(e.get('number')) is int}
    bound = [e for e in entries.values() if 'existing_children' in e or 'handback_parent' in e]
    if not bound:
        return []
    errors = []
    claimed: set[int] = set()
    for entry in bound:
        number = entry['number']
        children = entry.get('existing_children')
        parent = entry.get('handback_parent')
        if children is not None:
            if (not isinstance(children, list) or not children
                    or any(type(n) is not int or n <= 0 for n in children)):
                errors.append(f'#{number}: existing_children must be non-empty positive issue numbers')
                continue
            if len(set(children)) != len(children) or number in children or parent is not None:
                errors.append(f'#{number}: existing-child ownership must be unique and acyclic')
            text = entry.get('decision_comment')
            decision = parse_decision(text) if isinstance(text, str) else None
            if (decision is None or decision['outcome'] != 'settled' or decision['next'] != 'refine'
                    or entry.get('body') is not None):
                errors.append(f'#{number}: existing coordination parent needs a settled/refine record, not a body rewrite')
            for child in children:
                if child in claimed or child not in entries or entries[child].get('handback_parent') != number:
                    errors.append(f'#{number}: existing child #{child} must occur once and bind this parent')
                claimed.add(child)
        else:
            siblings = entries.get(parent, {}).get('existing_children') if type(parent) is int else None
            if not isinstance(siblings, list) or number not in siblings:
                errors.append(f'#{number}: handback_parent needs its matching coordination entry')
            if entry.get('decision_comment') is not None:
                errors.append(f'#{number}: existing child takes no separate decision')
        add = entry.get('add_labels', [])
        needs = [x for x in add if x.startswith(NEEDS_PREFIX)]
        verdict = entry.get('verdict')
        expected = (['agent-bail: epic'] if children is not None
                    else [READY] if verdict == 'ready'
                    else [x for x in add if x.startswith(BAIL_PREFIX)])
        if ((verdict != 'exclude' if children is not None else verdict not in ('ready', 'exclude'))
                or entry.get('children') or entry.get('close_reason') is not None
                or entry.get('remove_labels') or len(expected) != 1
                or set(add) - {REFINED, *expected, *needs} or not set(expected) <= set(add)
                or expected == [STALE]):
            errors.append(f'#{number}: existing handback preserves its ready or excluded state, with no new interview, priority or close')
        if children is None:
            errors.extend(validate_child_carry(entry, expected, needs))
        elif needs:
            errors.append(f'#{number}: a pending parent interview needs its own next route')
        if not isinstance(entry.get('expected_body_sha256'), str) or not re.fullmatch(r'[0-9a-f]{64}', entry['expected_body_sha256']):
            errors.append(f'#{number}: existing handback needs the reviewed current body SHA256')
    if len(bound) != len(entries):
        errors.append('Existing-child handbacks contain only their explicit parents and owned children')
    pending = {e['number'] for e in bound if any(x.startswith(NEEDS_PREFIX) for x in e.get('add_labels', []))}
    for entry in bound:
        text = entry.get('decision_comment')
        lines = text.splitlines() if isinstance(text, str) else []
        if any(OWED_NEAR_MISS.match(x) and not OWED_LINE.match(x) for x in lines):
            errors.append(f'#{entry["number"]}: write each owed change on its own line as "Owed to #<child>: <change>"')
        for owed in OWED_LINE.findall(text) if isinstance(text, str) else []:
            if int(owed) not in pending or entries[int(owed)].get('handback_parent') != entry['number']:
                errors.append(f"#{entry['number']}: Owed to #{owed} must name a child of this parent carried with a pending interview")
    return errors


def validate_child_carry(entry: dict[str, Any], expected: list[str], needs: list[str]) -> list[str]:
    """Only a grill-class exclusion may be carried, and a pending interview always is."""
    number = entry['number']
    grill_class = entry.get('verdict') == 'exclude' and len(expected) == 1 and expected[0] in GRILL_CLASS_BAILS
    unchanged = entry.get('body') is None and entry.get('comment') is None
    if needs and not unchanged:
        return [f'#{number}: a child with a pending interview keeps its body and gets no comment; '
                f'record any change in the parent decision as "Owed to #{number}: <change>"']
    if needs and (not grill_class or needs[0] not in PENDING_INTERVIEWS):
        return [f'#{number}: only a grill-class bail with needs: grill or needs: product-grill can carry a pending interview']
    if entry.get('body') is None and (not unchanged or not grill_class):
        return [f'#{number}: existing child needs its exact replacement body and comment; '
                'only a grill-class exclusion can be carried unchanged, with a null body and comment']
    return []


def validate_handback(
    entry: dict[str, Any], labels: set[str], priorities: tuple[str, ...],
    hold_label: str = DEFAULT_HOLD_LABEL, *, omitted: bool = False,
) -> list[str]:
    """Keep each decision outcome consistent with its proposed assessment.

    ``omitted``: the caller already refused an exclusion that drops the
    issue's carried bail, so the outcome check does not restate that cause.
    """
    where = f"#{entry['number']}"
    errors = []
    text = entry.get("decision_comment")
    decision = parse_decision(text) if isinstance(text, str) else None
    if text is not None and decision is None:
        errors.append(f"{where}: decision_comment must end with a valid grill-decision marker")
    add = entry.get("add_labels", [])
    bails = [x for x in add if x.startswith(BAIL_PREFIX) and x != hold_label]
    needs = [x for x in add if x.startswith(NEEDS_PREFIX)]
    verdict = entry["verdict"]
    children = entry.get("children", [])
    if verdict == "dont-build":
        if not decision or decision['outcome'] != 'dont-build':
            errors.append(f"{where}: dont-build needs its decision_comment")
        if any(x.startswith((BAIL_PREFIX, NEEDS_PREFIX)) or x == BLOCKED for x in add):
            errors.append(f"{where}: dont-build carries no bail, needs or blocked label")
    if decision:
        outcome, next_step = decision['outcome'], decision['next']
        if outcome == 'settled' and next_step == 'none':
            errors.append(f"{where}: settled must continue to refine, grill or product-grill")
        if outcome == 'settled' and next_step == 'refine' and needs:
            errors.append(f"{where}: settled with next: refine removes the resolved needs: label")
        if outcome == 'settled' and next_step == 'refine' and not omitted and not (
            verdict in ('ready', 'stale')
            or (verdict == 'exclude' and len(bails) == 1 and bails[0] not in GRILL_CLASS_BAILS)
            or bool(entry.get('existing_children'))
        ):
            errors.append(
                f"{where}: settled with next: refine requires ready, stale, or a permanent bail"
            )
        if verdict == 'ready' and (outcome != 'settled' or next_step != 'refine'):
            errors.append(f"{where}: ready requires settled with next: refine")
        if outcome == 'provisional' and (
            verdict != 'exclude'
            or next_step != decision['kind']
            or needs != [f"needs: {decision['kind']}"]
        ):
            errors.append(f"{where}: provisional must stay excluded and return to its interview")
        if outcome == 'dont-build' and (verdict != 'dont-build' or next_step != 'none'):
            errors.append(f"{where}: dont-build requires its verdict and next: none")
        if outcome == 'split' and (not children or next_step != 'refine'):
            errors.append(f"{where}: split requires children and next: refine")
        if outcome != 'split' and children:
            errors.append(f"{where}: only a split decision creates children")
        if next_step in ('grill', 'product-grill') and outcome != 'provisional':
            if verdict != 'exclude' or needs != [f'needs: {next_step}']:
                errors.append(f"{where}: next interview must match the needs: label")
        if needs and outcome != 'provisional':
            comment = entry.get('comment')
            final_line = comment.rstrip().splitlines()[-1] if isinstance(comment, str) and comment.strip() else ''
            question = parse_question(final_line)
            if (not question or needs != [f"needs: {question['kind']}"]
                    or not final_line.startswith(f"Question for /{question['kind']}: ")):
                errors.append(f"{where}: the next gap needs a matching Question for /grill or /product-grill line")
    if not isinstance(children, list):
        return [*errors, f"{where}: children must be a list"]
    if children:
        if verdict != 'exclude' or [x for x in add if x.startswith(BAIL_PREFIX)] != ['agent-bail: epic'] or needs:
            errors.append(f"{where}: a split parent is an excluded epic with no needs: label")
        keys = set()
        for child in children:
            if not isinstance(child, dict):
                errors.append(f"{where}: each child must be an object")
                continue
            key = child.get('key')
            if not isinstance(key, str) or not re.fullmatch(r'[a-z0-9][a-z0-9-]{0,63}', key) or key in keys:
                errors.append(f"{where}: child key must be a unique short lowercase slug")
            else:
                keys.add(key)
            if not all(isinstance(child.get(x), str) and child[x].strip() for x in ('title', 'body')):
                errors.append(f"{where}: each child needs a title and body")
            elif '<!-- refinement-child' in child['body'] or '\n' in child['title']:
                errors.append(f"{where}: child body must not supply a recovery marker; title must be one line")
            assessment = child.get('assessment')
            if not isinstance(assessment, dict) or any(x in assessment for x in ('number', 'children', 'decision_comment')):
                errors.append(f"{where}: child assessment must omit number, children and decision_comment")
            else:
                if assessment.get('verdict') not in ('ready', 'exclude'):
                    errors.append(f"{where}: assess each child as ready or exclude")
                if '<!-- refinement-child' in str(assessment.get('body', '')):
                    errors.append(f"{where}: child assessment must not supply a recovery marker")
                errors.extend(f"{where} child: {e}" for e in validate(
                    {'issues': [{'number': 1, **assessment}]}, labels, priorities, hold_label=hold_label))
    return errors


def label_changes(
    entry: dict[str, Any], current: set[str], priority_labels: tuple[str, ...] = (),
    hold_label: str = DEFAULT_HOLD_LABEL,
) -> tuple[list[str], list[str]]:
    """Labels to add and remove, including the rubric's hygiene rules.

    The hold label shares the bail prefix but is the owner's sign-off, so no
    sweep below removes it.
    """
    add = list(dict.fromkeys([*entry.get("add_labels", []), REFINED]))
    remove = set(entry.get("remove_labels", []))
    assessment_labels = current - {hold_label}
    swept = {x for x in assessment_labels if x.startswith((BAIL_PREFIX, NEEDS_PREFIX))}
    # An existing priority stands: never stack a second one on it.
    if (current - remove) & set(priority_labels):
        add = [x for x in add if x not in priority_labels or x in current]
    if entry["verdict"] == "ready":
        remove |= swept | {BLOCKED}
    else:
        remove.add(READY)
    if entry["verdict"] in ("stale", "dont-build"):
        remove.add(BLOCKED)
    if entry["verdict"] == "dont-build":
        remove |= swept
    # Replace an earlier assessment's bail/needs rather than stacking a second;
    # a needs: label only ever accompanies the bail it was set with.
    if any(x.startswith(BAIL_PREFIX) and x != hold_label for x in add):
        remove |= swept
    if any(x.startswith(NEEDS_PREFIX) for x in add):
        remove |= {x for x in current if x.startswith(NEEDS_PREFIX)}
    to_add = [x for x in add if x not in current and x != hold_label]
    to_remove = sorted((remove & assessment_labels) - set(add))
    return to_add, to_remove


# --- application ------------------------------------------------------------


def progress_path(plan_path: str) -> str:
    return plan_path + ".applied.json"


def load_progress(path: str) -> set[int]:
    try:
        with open(path, encoding="utf-8") as fh:
            return set(json.load(fh))
    except FileNotFoundError:
        return set()


def save_progress(path: str, done: set[int]) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(sorted(done), fh)


@contextmanager
def plan_apply_lock(plan_path: str) -> Iterator[None]:
    """Serialize one plan's progress and child create-and-record transitions."""
    lock_path = plan_path + ".apply.lock"
    try:
        descriptor = open(lock_path, "a+", encoding="utf-8")
    except OSError as exc:
        fail(f"Could not lock plan application {lock_path}: {exc}")
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
    except OSError as exc:
        descriptor.close()
        fail(f"Could not lock plan application {lock_path}: {exc}")
    try:
        yield
    finally:
        descriptor.close()


def child_recovery_path(plan_path: str) -> str:
    return plan_path + ".children.json"


def plan_digest(plan: dict[str, Any]) -> str:
    canonical = json.dumps(plan, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def save_child_recovery(path: str, state: dict[str, Any]) -> None:
    directory = os.path.dirname(os.path.abspath(path))
    with tempfile.NamedTemporaryFile(
        "w", dir=directory, prefix=".children-", delete=False, encoding="utf-8"
    ) as fh:
        json.dump(state, fh, sort_keys=True)
        tmp = fh.name
    os.replace(tmp, path)


def load_child_recovery(path: str, plan: dict[str, Any]) -> dict[str, Any] | None:
    keys = [
        f"{entry['number']}:{child['key']}"
        for entry in plan["issues"]
        for child in entry.get("children", [])
    ]
    digest = plan_digest(plan)
    try:
        with open(path, encoding="utf-8") as fh:
            state = json.load(fh)
    except FileNotFoundError:
        if not keys:
            return None
        created_state: dict[str, Any] = {
            "plan_sha256": digest,
            "children": {
                key: {"nonce": secrets.token_hex(16), "number": None} for key in keys
            },
        }
        save_child_recovery(path, created_state)
        return created_state
    except (OSError, json.JSONDecodeError) as exc:
        fail(f"Could not read child recovery state {path}: {exc}")
    if not isinstance(state, dict):
        fail(f"Child recovery state {path} does not match this plan; use a new plan path")
    records = state.get("children")
    valid = (
        state.get("plan_sha256") == digest
        and isinstance(records, dict)
        and set(records) == set(keys)
        and all(
            isinstance(record, dict)
            and isinstance(record.get("nonce"), str)
            and re.fullmatch(r"[0-9a-f]{32}", record["nonce"])
            and (
                record.get("number") is None
                or (
                    isinstance(record.get("number"), int)
                    and not isinstance(record.get("number"), bool)
                    and record["number"] > 0
                )
            )
            for record in records.values()
        )
    )
    if not valid:
        fail(f"Child recovery state {path} does not match this plan; use a new plan path")
    return state


def check_handback(entry: dict[str, Any], issue: dict[str, Any], hold_label: str = DEFAULT_HOLD_LABEL) -> None:
    """A draft can be previewed; application needs the recorded, confirmed decision."""
    if not entry.get('decision_comment') and not entry.get('children'):
        return
    if issue.get('assignees'):
        fail(f"#{entry['number']}: assigned since assessment; reassess without reassigning")
    text = entry.get('decision_comment')
    if text:
        decision = parse_decision(text)
        if decision is None:
            fail(f"#{entry['number']}: post a current confirmed decision before applying")
        # A re-run may find this entry's own comment already posted; it is newer
        # than the decision but does not supersede it. The two can be one text.
        own = (entry.get('comment') or '').strip()
        comments = [
            c for c in issue.get('comments', [])
            if c.get('body', '').strip() != own or own == text.strip()
        ]
        record = latest_decision(comments, decision['kind'])
        if (
            not record
            or record[0].get('body', '').strip() != text.strip()
            or not decision_is_newer(comments, record[0], decision['kind'])
        ):
            fail(f"#{entry['number']}: post a current confirmed decision before applying")


def read_json_object(path: str) -> dict[str, Any]:
    """Read a required private handback artifact without creating or repairing it."""
    try:
        with open(path, encoding='utf-8') as fh:
            value = json.load(fh)
    except (OSError, ValueError) as exc:
        fail(f'Could not read handback artifact {path}: {exc}')
    if not isinstance(value, dict):
        fail(f'Handback artifact {path} must be an object')
    return value


def check_coordination_decision(entry: dict[str, Any], issue: dict[str, Any], hold_label: str) -> None:
    """A settled coordination record must supersede both interview frontiers."""
    check_handback(entry, issue, hold_label)
    comments = issue.get('comments', [])
    text = entry['decision_comment']
    decision = parse_decision(text)
    record = latest_decision(comments, decision['kind']) if decision else None
    if record is None or comment_time(record[0]) is None:
        fail('Coordination decision has no verified ordering')
    current_time = comment_time(record[0])
    for kind in ('grill', 'product-grill'):
        other = latest_decision(comments, kind)
        if other and other[0].get('body', '').strip() != text.strip():
            other_time = comment_time(other[0])
            if other_time is None or current_time is None or other_time >= current_time:
                fail('A newer or unordered interview decision blocks coordination settlement')
        if not decision_is_newer(comments, record[0], kind):
            fail('An unresolved interview question blocks coordination settlement')


def existing_child_ownership(paths: list[str]) -> dict[tuple[int, int], tuple[str, str]]:
    """Derive ownership from original split plans and their private recovery records."""
    owned: dict[tuple[int, int], tuple[str, str]] = {}
    for path in paths:
        original = read_json_object(path)
        recovery = read_json_object(child_recovery_path(path))
        digest = plan_digest(original)
        if recovery.get('plan_sha256') != digest or not isinstance(original.get('issues'), list):
            fail('Original split plan and private recovery identity do not match')
        records = recovery.get('children')
        if not isinstance(records, dict):
            fail('Original split has no private child records')
        for parent in original['issues']:
            if not isinstance(parent, dict) or type(parent.get('number')) is not int:
                fail('Original split parent is invalid')
            if not parent.get('children'):
                continue
            if not isinstance(parent['children'], list) or parent['number'] not in load_progress(progress_path(path)):
                fail('Existing children require a completed original split, not an unfinished creation intent')
            decision_text = parent.get('decision_comment')
            if decision_text is not None:
                decision = parse_decision(decision_text) if isinstance(decision_text, str) else None
                if decision is None or decision['outcome'] != 'split' or decision['next'] != 'refine':
                    fail('Original ownership decision is not a split')
            for child in parent.get('children', []):
                key = child.get('key') if isinstance(child, dict) else None
                record = records.get(f"{parent['number']}:{key}")
                if (not isinstance(key, str) or not re.fullmatch(r'[a-z0-9][a-z0-9-]{0,63}', key)
                        or not isinstance(record, dict)
                        or type(record.get('number')) is not int or record['number'] <= 0
                        or not isinstance(record.get('nonce'), str)
                        or not re.fullmatch(r'[0-9a-f]{32}', record['nonce'])):
                    fail('Original split child has no completed private ownership record')
                pair = (parent['number'], record['number'])
                marker = f"<!-- refinement-child parent: {pair[0]}; key: {key}; nonce: {record['nonce']} -->"
                if pair in owned:
                    fail('Existing child has duplicate private ownership records')
                owned[pair] = (marker, plan_digest({'original': digest, 'record': record}))
    return owned


class ExistingHandback:
    """Preflight and journal one exact approved existing-child handback."""

    def __init__(self, plan: dict[str, Any], path: str, originals: list[str],
                 config: RubricConfig, done: set[int]) -> None:
        self.entries = {e['number']: e for e in json.loads(json.dumps(plan))['issues']}
        self.config = config
        self.path = path + '.existing-handback.json'
        self.owned = existing_child_ownership(originals)
        self.markers: dict[int, str] = {}
        proofs = []
        for parent in self.entries.values():
            for child in parent.get('existing_children', []):
                proof = self.owned.get((parent['number'], child))
                if proof is None:
                    fail(f'#{child}: private creation proof for this parent is required')
                self.markers[child] = proof[0]
                proofs.append([parent['number'], child, *proof])
        identity = {
            'plan_sha256': plan_digest(plan),
            'repo': json.loads(gh(['repo', 'view', '--json', 'nameWithOwner']))['nameWithOwner'],
            'ownership_sha256': plan_digest({'proofs': proofs}),
            'rewrite_mode': config.rewrite_mode,
        }
        if os.path.exists(self.path):
            self.state = read_json_object(self.path)
            if any(self.state.get(k) != v for k, v in identity.items()):
                fail('Existing handback identity changed; use a new reviewed plan path')
            for key in ('started', 'done'):
                values = self.state.get(key)
                if (not isinstance(values, list) or any(type(n) is not int for n in values)
                        or len(set(values)) != len(values) or not set(values) <= self.entries.keys()):
                    fail('Existing handback progress is invalid')
            if not set(self.state['done']) <= set(self.state['started']) or not done <= set(self.state['done']):
                fail('Existing handback progress is not bound to this plan')
        else:
            if done:
                fail('Unbound progress cannot authorize an existing-child handback')
            self.state = {**identity, 'started': [], 'done': []}
        self.guard()
        self.save()

    def save(self) -> None:
        """Atomically persist intent/progress before relying on a possibly posted write."""
        save_child_recovery(self.path, self.state)

    def guard(self) -> None:
        """Re-read the whole scope, relationship and decision before each mutation."""
        if json.loads(gh(['repo', 'view', '--json', 'nameWithOwner']))['nameWithOwner'] != self.state['repo']:
            fail('Existing handback repository identity changed')
        for number, entry in self.entries.items():
            issue = json.loads(gh(['issue', 'view', str(number), '--json', 'state,labels,comments,assignees,body']))
            labels = {x['name'] for x in issue.get('labels', [])} - {self.config.hold_label}
            conflict = split_parent_conflict(number, labels, self.config.hold_label) if entry.get('existing_children') else None
            if conflict:
                fail(conflict)
            bails = {x for x in labels if x.startswith(BAIL_PREFIX)}
            expected = {x for x in entry['add_labels'] if x.startswith(BAIL_PREFIX)}
            needs = {x for x in labels if x.startswith(NEEDS_PREFIX)}
            is_ready = entry['verdict'] == 'ready'
            if (issue.get('state') != 'OPEN' or issue.get('assignees') or bails != expected
                    or REFINED not in labels or (READY in labels) != is_ready
                    or (is_ready and BLOCKED in labels)
                    or needs != {x for x in entry['add_labels'] if x.startswith(NEEDS_PREFIX)}):
                fail(f'#{number}: existing handback requires OPEN, unassigned, unchanged ready or excluded state and no pending interview it does not carry')
            body = issue.get('body')
            if not isinstance(body, str):
                fail(f'#{number}: missing current body precondition')
            target = entry['body'].rstrip() + '\n' if entry.get('body') else None
            intended = number in self.state['started'] and self.config.rewrite_mode == 'edit'
            if number in self.state['done'] and intended and target is not None and body != target:
                fail(f'#{number}: completed replacement body changed outside this exact approved handback')
            if hashlib.sha256(body.encode()).hexdigest() != entry['expected_body_sha256'] and not (intended and body == target):
                fail(f'#{number}: body changed outside this exact approved handback')
            if entry.get('existing_children'):
                checked = dict(issue)
                if number in self.state['started']:
                    checked['comments'] = [c for c in issue.get('comments', [])
                                           if c.get('body', '').strip() != entry['comment'].strip()]
                check_coordination_decision(entry, checked, self.config.hold_label)
                pages = json.loads(gh(['api', f'repos/{{owner}}/{{repo}}/issues/{number}/sub_issues', '--paginate', '--slurp']))
                if not isinstance(pages, list) or any(not isinstance(page, list) for page in pages):
                    fail(f'#{number}: incomplete native child inventory')
                if any(not isinstance(row, dict) or type(row.get('number')) is not int for page in pages for row in page):
                    fail(f'#{number}: invalid native child inventory')
                linked = {row['number'] for page in pages for row in page}
                if not set(entry['existing_children']) <= linked:
                    fail(f'#{number}: existing native parent-child relationship changed')
            else:
                marker = self.markers[number]
                replacement = entry.get('body')
                if body.count(marker) != 1 or (replacement is not None and replacement.count(marker) != 1):
                    fail(f'#{number}: exact privately recorded child marker must be preserved')
                if replacement is not None and re.findall(r'<!-- refinement-child\b.*?-->', body) != re.findall(r'<!-- refinement-child\b.*?-->', replacement):
                    fail(f'#{number}: replacement must preserve all child markers exactly')

    def begin(self, number: int) -> None:
        """Record bounded publication intent only after the complete scope passes."""
        self.guard()
        if number not in self.state['started']:
            self.state['started'].append(number)
            self.save()

    def complete(self, number: int) -> None:
        """Verify publication, then save progress before the legacy projection."""
        self.guard()
        entry = self.entries[number]
        issue = json.loads(gh(['issue', 'view', str(number), '--json', 'body,comments']))
        comments = {c.get('body', '').strip() for c in issue.get('comments', [])}
        if entry.get('comment') is not None and entry['comment'].strip() not in comments:
            fail(f'#{number}: refinement comment readback did not match')
        if entry.get('body'):
            prefix = ('Suggested agent-ready body (rewrite mode: suggest):\n\n'
                      if entry['verdict'] == 'ready'
                      else 'Suggested reviewed body (still excluded; rewrite mode: suggest):\n\n')
            if self.config.rewrite_mode == 'edit':
                if issue.get('body') != entry['body'].rstrip() + '\n':
                    fail(f'#{number}: replacement body readback did not match')
            elif (prefix + entry['body']).strip() not in comments:
                fail(f'#{number}: excluded body suggestion readback did not match')
        if number not in self.state['done']:
            self.state['done'].append(number)
            self.save()


def find_marked_child(issues: list[dict[str, Any]], marker: str, parent: str, key: str) -> dict[str, Any] | None:
    """The one issue whose body carries this exact recovery marker, else None."""
    matches = [i for i in issues if marker in (i.get('body') or '')]
    if len(matches) > 1:
        fail(f"#{parent}: multiple children match {key}; reconcile manually")
    if not matches:
        return None
    child: dict[str, Any] = json.loads(gh(['api', f"repos/{{owner}}/{{repo}}/issues/{matches[0]['number']}"]))
    if marker not in (child.get('body') or ''):
        fail(f"#{parent}: listed child {key} lost its recovery marker")
    return child


def list_issues() -> list[dict[str, Any]]:
    """Every issue's number and body, read from the repository, not the search index."""
    issues = json.loads(gh(['issue', 'list', '--state', 'all', '--limit', '10000', '--json', 'number,body']))
    if len(issues) >= 10000:
        fail('Child lookup reached its limit; refusing possible duplicate creation')
    return issues


def create_child(child: dict[str, Any], marker: str, parent: str) -> dict[str, Any]:
    """Create one child, retrying a failed create a bounded number of times.

    A failed call may still have created the issue, so every retry first looks
    for the recovery marker and adopts a match instead of posting again. A late
    match can still appear after that lookup, so a retried create looks once more
    and stops if another issue carries the marker.
    """
    payload = json.dumps({'title': child['title'], 'body': child['body'].rstrip() + '\n\n' + marker})
    error = ''
    for attempt in range(1, CREATE_ATTEMPTS + 1):
        if attempt > 1:
            time.sleep(CREATE_RETRY_DELAY * (attempt - 1))
            found = find_marked_child(list_issues(), marker, parent, child['key'])
            if found is not None:
                return found
        try:
            created = json.loads(gh(['api', 'repos/{owner}/{repo}/issues', '--method', 'POST', '--input', '-'],
                                   stdin=payload))
        except (GhFailed, ValueError) as exc:
            error = str(exc) or type(exc).__name__
        else:
            if isinstance(created, dict) and type(created.get('number')) is int and 'id' in created:
                if attempt > 1:
                    others = [i for i in list_issues() if i['number'] != created['number']]
                    find_marked_child([*others, created], marker, parent, child['key'])
                return created
            error = 'the create response is not the created issue'
        sys.stderr.write(f"#{parent}: creating child {child['key']} failed "
                         f"(attempt {attempt} of {CREATE_ATTEMPTS}): {error}\n")
    fail(f"#{parent}: child {child['key']} was not created after {CREATE_ATTEMPTS} attempts; "
         "re-running this plan adopts it by its recovery marker if GitHub created it")


def apply_children(
    entry: dict[str, Any],
    config: RubricConfig,
    recovery: dict[str, Any] | None,
    recovery_path: str | None,
) -> None:
    """Use durable child markers to resume creation/linking without relying on search indexing."""
    children = entry.get('children', [])
    if not children:
        return
    if recovery is None or recovery_path is None:
        fail(f"#{entry['number']}: child recovery state is required before creation")
    issues = list_issues()
    parent = str(entry['number'])
    linked = json.loads(gh(['api', f'repos/{{owner}}/{{repo}}/issues/{parent}/sub_issues', '--paginate', '--slurp']))
    linked_ids = {item['id'] for page in linked for item in page}
    for child in children:
        recovery_key = f"{parent}:{child['key']}"
        record = recovery["children"][recovery_key]
        marker = (
            f"<!-- refinement-child parent: {parent}; key: {child['key']}; "
            f"nonce: {record['nonce']} -->"
        )
        if record['number'] is not None:
            created = json.loads(gh(['api', f"repos/{{owner}}/{{repo}}/issues/{record['number']}"]))
            if marker not in created.get('body', ''):
                fail(f"#{parent}: recorded child {child['key']} lost its recovery marker")
        else:
            created = find_marked_child(issues, marker, parent, child['key'])
            if created is None:
                created = create_child(child, marker, parent)
                issues.append(created)
            record['number'] = created['number']
            save_child_recovery(recovery_path, recovery)
        if created['id'] not in linked_ids:
            gh(['api', f'repos/{{owner}}/{{repo}}/issues/{parent}/sub_issues', '--method', 'POST', '--input', '-'],
               stdin=json.dumps({'sub_issue_id': created['id']}))
            linked_ids.add(created['id'])
        assessment = {'number': created['number'], **child['assessment']}
        if assessment.get('body'):
            assessment['body'] = assessment['body'].rstrip()+'\n\n'+marker
        apply_entry(assessment, config, require_open=True)


def apply_entry(
    entry: dict[str, Any],
    config: RubricConfig,
    *,
    close_confirmed: bool = False,
    child_recovery: dict[str, Any] | None = None,
    child_recovery_file: str | None = None,
    require_open: bool = False,
    existing_handback: ExistingHandback | None = None,
) -> str:
    bound = 'existing_children' in entry or 'handback_parent' in entry
    if bound and existing_handback is None:
        fail('Existing-child entries require full-plan preflight and private ownership proof')
    if existing_handback is not None:
        if entry != existing_handback.entries.get(entry['number']):
            fail('Entry differs from the exact preflighted handback')
        existing_handback.begin(entry['number'])
        if entry.get('comment') is None:
            return 'carried unchanged'
    number = str(entry["number"])
    fields = 'state,stateReason,labels,comments,assignees' + (',body' if bound else '')
    issue = json.loads(gh(["issue", "view", number, "--json", fields]))
    current = {label["name"] for label in issue.get("labels") or []}
    existing = {c.get("body", "").strip() for c in issue.get("comments") or []}
    if issue["state"] != "OPEN":
        if agrees_with_close(entry, issue) and not require_open and not bound:
            # A later grill pass agreeing with an earlier don't-build close:
            # record its decision, but change no label or body and close nothing.
            check_handback(entry, issue, config.hold_label)
            if not close_confirmed:
                fail(f"#{number}: a dont-build decision requires explicit confirmation")
            if entry["comment"].strip() not in existing:
                gh(["issue", "comment", number, "--body-file", "-"], stdin=entry["comment"])
            return "already closed as not planned; decision recorded"
        if require_open or entry.get('decision_comment') or entry.get('children'):
            fail(f"#{number}: required handback work cannot be applied to a closed issue")
        return "skipped: already closed"
    if not bound:
        check_handback(entry, issue, config.hold_label)
    if entry['verdict'] == 'dont-build' and not close_confirmed:
        fail(f"#{number}: closing a dont-build decision requires explicit confirmation")
    if entry.get('decision_comment') and entry['verdict'] == 'stale' and not close_confirmed:
        fail(f"#{number}: handback closes require explicit confirmation")
    apply_children(entry, config, child_recovery, child_recovery_file)
    notes = []
    body = entry.get("body")
    if body:
        if config.rewrite_mode == "suggest":
            prefix = ('Suggested agent-ready body (rewrite mode: suggest):\n\n'
                      if entry['verdict'] == 'ready'
                      else 'Suggested reviewed body (still excluded; rewrite mode: suggest):\n\n')
            suggestion = prefix + body
            if suggestion.strip() not in existing:
                if existing_handback is not None:
                    existing_handback.guard()
                gh(["issue", "comment", number, "--body-file", "-"], stdin=suggestion)
            notes.append("body suggested")
        elif not bound or issue.get('body') != body.rstrip() + '\n':
            with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False, encoding="utf-8") as fh:
                fh.write(body.rstrip() + "\n")
                tmp = fh.name
            try:
                if existing_handback is not None:
                    existing_handback.guard()
                gh(["issue", "edit", number, "--body-file", tmp])
            finally:
                os.unlink(tmp)
            notes.append("body rewritten")
    add, remove = label_changes(entry, current, config.priority_labels, config.hold_label)
    if add or remove:
        args = ["issue", "edit", number]
        if add:
            args += ["--add-label", ",".join(add)]
        if remove:
            args += ["--remove-label", ",".join(remove)]
        if existing_handback is not None:
            existing_handback.guard()
        gh(args)
    if entry["comment"].strip() not in existing:
        if existing_handback is not None:
            existing_handback.guard()
        gh(["issue", "comment", number, "--body-file", "-"], stdin=entry["comment"])
    if entry["verdict"] in ("stale", "dont-build"):
        if close_confirmed or auto_closes(entry, config):
            gh(["issue", "close", number, "--reason", entry["close_reason"]])
            notes.append(f"closed as {entry['close_reason']}")
        elif config.stale_action == "close":
            notes.append("close recommended (not validated)")
        else:
            notes.append("close recommended (stale-action: recommend)")
    return ", ".join(notes) or "labelled"


def agrees_with_close(entry: dict[str, Any], issue: dict[str, Any]) -> bool:
    """A dont-build decision on an issue already closed as not planned."""
    text = entry.get('decision_comment')
    decision = parse_decision(text) if isinstance(text, str) else None
    return (
        decision is not None
        and decision['outcome'] == 'dont-build'
        and entry['verdict'] == 'dont-build'
        and entry.get('close_reason') == 'not planned'
        and not entry.get('children')
        and issue.get('state') == 'CLOSED'
        and issue.get('stateReason') == 'NOT_PLANNED'
    )


def auto_closes(entry: dict[str, Any], config: RubricConfig) -> bool:
    """A stale entry closes without a per-issue confirmation only when the repo
    allows it and the orchestrator validated the evidence."""
    return (
        entry["verdict"] == "stale"
        and not entry.get("decision_comment")
        and config.stale_action == "close"
        and entry.get("validated") is True
    )


def preview(
    plan: dict[str, Any], config: RubricConfig, done: set[int],
    current: dict[int, set[str]], closed: set[int] = frozenset(),
) -> None:
    """Print what apply does: each issue's computed label changes, hygiene included."""
    print(f"{'#':<7}{'verdict':<14}notes; labels")
    for entry in plan["issues"]:
        if entry["number"] in closed:
            labels = "(no label change)"
        elif entry["number"] in current:
            add, remove = label_changes(entry, current[entry["number"]], config.priority_labels, config.hold_label)
            labels = " ".join([*(f"+{x}" for x in add), *(f"-{x}" for x in remove)]) or "(no label change)"
        else:
            labels = "(not read: already applied)"
        notes = []
        if entry.get("body"):
            notes.append("body→comment" if config.rewrite_mode == "suggest" else "body")
        if entry["verdict"] == "stale":
            if auto_closes(entry, config):
                notes.append(f"close ({entry['close_reason']})")
            elif config.stale_action == "close":
                notes.append("recommend close (not validated)")
            else:
                notes.append("recommend close")
        if 'handback_parent' in entry and entry.get('comment') is None:
            notes.append('carried unchanged')
        if entry["number"] in done:
            notes.append("already applied")
        if entry["number"] in closed:
            notes = ["closed now"]
        print(f"#{entry['number']:<6}{entry['verdict']:<14}{', '.join(notes) or '-'}; {labels}")
        if entry.get('decision_comment') or entry.get('children') or entry.get('handback_parent'):
            print(json.dumps(entry, indent=2))


def load_hold_label(root: str) -> str:
    """The repository's hgrill hold label; an unreadable herd config stops, never guesses."""
    path = os.path.join(root, HERD_FILE)
    if not os.path.exists(path):
        return DEFAULT_HOLD_LABEL
    try:
        with open(path, encoding="utf-8") as fh:
            config = json.load(fh)
    except (OSError, json.JSONDecodeError) as exc:
        fail(f"Could not read {HERD_FILE} for grill.hold_label: {exc}")
    grill = config.get("grill", {}) if isinstance(config, dict) else None
    hold = grill.get("hold_label", DEFAULT_HOLD_LABEL) if isinstance(grill, dict) else None
    if not isinstance(hold, str) or not hold.strip() or "\n" in hold:
        fail(f"{HERD_FILE}: grill.hold_label must be a non-empty single-line string")
    return hold


def read_current_labels(plan: Any, done: set[int]) -> tuple[dict[int, set[str]], set[int]]:
    """Read pending issues and coordination parents whose live bails guard retries."""
    current: dict[int, set[str]] = {}
    closed: set[int] = set()
    entries = plan.get("issues") if isinstance(plan, dict) else None
    for entry in entries if isinstance(entries, list) else []:
        number = entry.get("number") if isinstance(entry, dict) else None
        if type(number) is not int or number <= 0 or number in current:
            continue
        if number in done and not entry.get("existing_children"):
            continue
        issue = json.loads(gh(["issue", "view", str(number), "--json", "state,labels"]))
        current[number] = {x["name"] for x in issue.get("labels") or []}
        if issue.get("state") != "OPEN":
            closed.add(number)
    return current, closed


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("plan", nargs="?", help="path to the plan JSON")
    parser.add_argument('--preflight-parent', type=int, metavar='ISSUE',
                        help='read-only: refuse a split parent carrying agent-bail: epic plus another bail')
    parser.add_argument("--apply", action="store_true", help="mutate GitHub (default: preview only)")
    parser.add_argument('--confirm-summary', action='store_true', help='the interview summary was confirmed')
    parser.add_argument('--confirm-handback', action='store_true', help='the displayed handback was confirmed')
    parser.add_argument('--confirm-close', action='append', type=int, default=[], metavar='ISSUE', help='explicitly confirmed close for this issue')
    parser.add_argument('--confirm-split', action='append', type=int, default=[], metavar='ISSUE', help='human-approved split outside an interview')
    parser.add_argument('--existing-child-plan', action='append', default=[], metavar='PLAN',
                        help='original split plan whose private child recovery proves ownership (read-only)')
    args = parser.parse_args()
    if (args.plan is None) == (args.preflight_parent is None):
        parser.error('give a plan path or --preflight-parent ISSUE, not both')
    plan_options = (args.apply, args.existing_child_plan, args.confirm_summary, args.confirm_handback,
                    args.confirm_close, args.confirm_split)
    if args.preflight_parent is not None and (args.preflight_parent <= 0 or any(plan_options)):
        parser.error('--preflight-parent takes one positive issue number and no other options')
    return args


def preflight_parent(number: int) -> int:
    """Read-only chain preflight: no plan, lock, journal or write."""
    hold = load_hold_label(repo_root())
    issue = json.loads(gh(["issue", "view", str(number), "--json", "labels"]))
    conflict = split_parent_conflict(number, {x["name"] for x in issue.get("labels") or []}, hold)
    if conflict:
        fail(conflict)
    print(f"#{number}: no split-parent bail conflict")
    return 0


def main() -> int:
    args = parse_args()
    if args.preflight_parent is not None:
        return preflight_parent(args.preflight_parent)
    try:
        with open(args.plan, encoding="utf-8") as fh:
            plan = json.load(fh)
    except (OSError, json.JSONDecodeError) as exc:
        fail(f"Could not read plan {args.plan}: {exc}")
    root = repo_root()
    config = load_config(root)._replace(hold_label=load_hold_label(root))
    labels = {x["name"] for x in json.loads(gh(["label", "list", "--limit", "1000", "--json", "name"]))}
    progress = progress_path(args.plan)
    done = load_progress(progress)
    current, closed = read_current_labels(plan, done)
    errors = validate(plan, labels, config.priority_labels, hold_label=config.hold_label, current=current)
    if errors:
        fail("The plan is not safe to apply; nothing was changed:\n  " + "\n  ".join(errors))
    bound = any('existing_children' in e or 'handback_parent' in e for e in plan['issues'])
    if bound:
        journal = args.plan + '.existing-handback.json'
        if os.path.exists(journal):
            if read_json_object(journal).get('plan_sha256') != plan_digest(plan):
                fail('Existing handback identity changed; use a new reviewed plan path')
        elif done:
            fail('Unbound progress cannot authorize an existing-child handback')
    preview(plan, config, done, current, closed)
    if not args.apply:
        print("\nPreview only. Re-run with --apply to make these changes.")
        return 0
    with plan_apply_lock(args.plan):
        done = load_progress(progress)
        if bound and (not args.confirm_summary or not args.confirm_handback):
            fail('Existing-child updates require exact --confirm-summary and --confirm-handback, including auto mode')
        # Validate every confirmation and recorded decision before the first write.
        for entry in plan['issues']:
            if bound:
                # The bound path checks every participant together, including retries.
                continue
            if entry['number'] in done:
                continue
            if entry.get('decision_comment'):
                if not args.confirm_summary:
                    fail('Handback requires --confirm-summary; auto never skips summary confirmation')
                if config.grill_handback != 'auto' and not args.confirm_handback:
                    fail('Handback requires --confirm-handback (or grill-handback: auto in the user settings or local rubric)')
                if entry['verdict'] in ('dont-build', 'stale') and entry['number'] not in args.confirm_close:
                    fail(f"#{entry['number']}: handback close requires --confirm-close {entry['number']}")
            elif entry.get('children') and entry['number'] not in args.confirm_split:
                fail(f"#{entry['number']}: child creation requires --confirm-split {entry['number']}")
            if entry.get('decision_comment') or entry.get('children'):
                issue = json.loads(gh(['issue', 'view', str(entry['number']), '--json', 'state,labels,comments,assignees']))
                check_handback(entry, issue, config.hold_label)
        recovery_file = child_recovery_path(args.plan)
        child_recovery = load_child_recovery(recovery_file, plan)
        existing_handback = ExistingHandback(plan, args.plan, args.existing_child_plan, config, done) if bound else None
        if existing_handback is not None:
            done = set(existing_handback.state['done'])
        entries = sorted(plan['issues'], key=lambda e: bool(e.get('existing_children'))) if bound else plan['issues']
        for entry in entries:
            if entry["number"] in done:
                continue
            result = apply_entry(
                entry,
                config,
                close_confirmed=entry['number'] in args.confirm_close,
                child_recovery=child_recovery,
                child_recovery_file=recovery_file if child_recovery else None,
                existing_handback=existing_handback,
            )
            if existing_handback is not None:
                existing_handback.complete(entry['number'])
            done.add(entry["number"])
            save_progress(progress, done)
            print(f"#{entry['number']}: {result}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
