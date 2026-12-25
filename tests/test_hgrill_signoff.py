"""Contract for hgrill's sign-off renderer and loopback return path (`hgrill/scripts/signoff.py`)."""

from __future__ import annotations

import base64
import hashlib
import http.client
import importlib.util
import json
import os
import re
import stat
import subprocess
import sys
import threading
from pathlib import Path
from types import ModuleType
from typing import Any
from urllib.parse import urlsplit

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "prompts/skills/hgrill/scripts/signoff.py"
FIXTURE = Path(__file__).parent / "fixtures/hgrill-signoff/legacy-body.md"
REPO = "example-org/example-repo"


def load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("hgrill_signoff", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve the module by name
    spec.loader.exec_module(module)
    return module


so = load()


def legacy() -> Any:
    return so.load_snapshot(REPO, 7, "Synthetic issue", FIXTURE.read_text(encoding="utf-8"))


def by_id(snapshot: Any) -> dict[str, dict[str, Any]]:
    return {i["id"]: i for i in snapshot.items}


def v1_snapshot() -> dict[str, Any]:
    return {
        "schema": "hgrill-assumptions:v1",
        "items": [
            {
                "id": "P1",
                "kind": "product",
                "title": "Pick a mode",
                "disputed": True,
                "options": [{"key": "a", "text": "fast", "engines": "alpha"}, {"key": "b", "text": "safe", "engines": "beta"}],
                "applied": "b",
                "recommended": "b",
            },
            {"id": "A1", "kind": "assumption", "title": "Rows are immutable", "if_wrong": "edits slip in"},
        ],
        "checked": [],
    }


def v1_body(snapshot: dict[str, Any], prose: str = "**Product calls:**\n1. prose that is ignored") -> str:
    return f"{so.START}\n<!-- hgrill-assumptions:v1 {json.dumps(snapshot)} -->\n{prose}\n{so.END}\n"


def entry_for(snapshot: Any) -> dict[str, Any]:
    entry: dict[str, Any] = so.build_manifest([snapshot])["issues"][0]
    return entry


def all_confirm(snapshot: Any) -> dict[str, Any]:
    answers = []
    for item in snapshot.items:
        if item["kind"] == "refuted":
            answers.append({"id": item["id"], "answer": "decide", "note": "keep per-tenant"})
        elif item["options"] and not item["applied"]:
            answers.append({"id": item["id"], "answer": "choose", "option": item["options"][0]["key"]})
        else:
            answers.append({"id": item["id"], "answer": "confirm"})
    return {
        "schema": "hgrill-signoff:v1",
        "repo": snapshot.repo,
        "issue": snapshot.issue,
        "snapshot_source": snapshot.source,
        "snapshot_hash": snapshot.snapshot_hash,
        "answers": answers,
    }


# --- legacy parser -------------------------------------------------------------------


PASSES = "Passes: [alpha](https://example.invalid/1) · [beta](https://example.invalid/2)"


@pytest.mark.parametrize(
    "suffix",
    [
        " | Order: fixed",
        " | Order: random (uniform-v1)",
        " · [Reconcile](https://example.invalid/3) | Order: random (uniform-v1); excluded: gemini (policy-ineligible)",
        " · [Correction](https://example.invalid/4) | Order: fixed; excluded: codex (unavailable), gemini (unavailable)",
    ],
)
def test_passes_line_order_suffix_is_not_an_item(suffix: str) -> None:
    text = FIXTURE.read_text(encoding="utf-8")
    assert text.count(PASSES) == 1
    snap = so.load_snapshot(REPO, 7, "Synthetic issue", text.replace(PASSES, PASSES + suffix))
    base = legacy()
    assert snap.items == base.items
    assert snap.checked == base.checked


def test_legacy_ids_follow_block_numbering() -> None:
    snap = legacy()
    assert snap.source == "legacy-prose-sha256"
    assert [i["id"] for i in snap.items] == ["R1", "P1", "P2", "P3", "P4", "P5", "A1", "A2"]
    assert snap.checked == ["The export endpoint is rate limited (`api.py:40`)."]


def test_legacy_semicolon_options_and_engine_tails() -> None:
    p1 = by_id(legacy())["P1"]
    assert p1["disputed"] is True
    assert p1["options"] == [
        {"key": "a", "text": "only admins", "engines": "alpha"},
        {"key": "b", "text": "any member", "engines": "beta"},
    ]
    assert (p1["applied"], p1["recommended"]) == ("b", "a")
    assert p1["evidence"] == "none — the passes' judgment"
    assert p1["detail"] == "Recommended (a), because exports carry #12 data"


def test_legacy_three_option_dispute() -> None:
    p2 = by_id(legacy())["P2"]
    assert [o["key"] for o in p2["options"]] == ["a", "b", "c"]
    assert [o["engines"] for o in p2["options"]] == ["alpha", "beta", "gamma"]
    assert p2["options"][2]["text"] == "forever"
    assert (p2["applied"], p2["recommended"]) == ("c", "b")
    assert p2["evidence"] == "`retention.md`"


def test_legacy_options_without_applied_one() -> None:
    p3 = by_id(legacy())["P3"]
    assert len(p3["options"]) == 2 and p3["applied"] is None
    assert so.allowed_answers(p3) == {"choose", "amend"}


def test_legacy_titles_keep_raw_text() -> None:
    items = by_id(legacy())
    assert items["P1"]["title"] == "Who can export a `report` → CSV?"
    assert items["P4"]["title"] == r"Undo is limited to $n \to 10$ steps"
    assert items["P4"]["passes"] == "alpha, beta"
    assert items["P4"]["if_reversed"] == "undo history grows without bound"
    assert items["P5"]["if_reversed"] == ""


def test_legacy_assumption_warning_is_a_dispute_not_options() -> None:
    a2 = by_id(legacy())["A2"]
    assert a2["disputed"] is True
    assert a2["options"] == [] and a2["applied"] is None
    assert a2["reconciled"].startswith("kept auto-select")
    assert a2["if_wrong"].endswith("It also assumes rows are immutable")
    assert so.allowed_answers(a2) == {"confirm", "doubt", "wrong"}


def test_legacy_refuted_entry() -> None:
    r1 = by_id(legacy())["R1"]
    assert r1["title"] == "The widget cache is per user"
    assert r1["detail"].startswith("is false: it is shared per tenant")
    assert so.allowed_answers(r1) == {"decide"}


def test_legacy_proposed_owner_reversal_preserves_new_fact_in_snapshot_and_page() -> None:
    body = (
        f"{so.START}\n"
        "> [!IMPORTANT]\n"
        "> **Automated grill — needs a human check.** For decisions left open by the owner, "
        "Engine A and Engine B grilled this issue on 2026-01-02 and accepted every recommendation. "
        "Check the product calls first: your prior calls stay applied unless you change them.\n\n"
        "**Product calls — yours to confirm:**\n"
        "1. ⚠ **Keep CSV exports admin-only** — your call of 2025-12-01; Engine B proposes reversing it. "
        "Options: (a) admin-only; (b) allow auditors. Applied now: (a). "
        "New fact: audit policy now requires self-serve CSV export (`policy.md:14`).\n\n"
        f"{PASSES}\n"
        f"{so.END}\n"
    )
    snap = so.load_snapshot(REPO, 7, "Synthetic issue", body)
    p1 = by_id(snap)["P1"]
    assert p1["disputed"] is True
    assert p1["passes"] == "your call of 2025-12-01; Engine B proposes reversing it"
    assert p1["options"] == [
        {"key": "a", "text": "admin-only", "engines": ""},
        {"key": "b", "text": "allow auditors", "engines": ""},
    ]
    assert p1["applied"] == "a"
    assert p1["recommended"] is None
    assert p1["detail"] == "New fact: audit policy now requires self-serve CSV export (`policy.md:14`)"
    assert so.allowed_answers(p1) == {"confirm", "choose", "amend"}
    so.validate_submission(all_confirm(snap), entry_for(snap))
    so.validate_submission(_with(all_confirm(snap), "P1", answer="choose", option="b"), entry_for(snap))
    page = so.render_page([snap])
    assert "New fact: audit policy now requires self-serve CSV export" in page
    assert "policy.md:14" in page


def test_legacy_grouped_owner_reversal_preserves_plural_new_facts() -> None:
    body = (
        f"{so.START}\n"
        "**Product calls — yours to confirm:**\n"
        "1. ⚠ **Keep CSV exports admin-only** — your call of 2025-12-01; Engine A, Engine B propose reversing it. "
        "Options: (a) admin-only; (b) allow auditors. Applied now: (a). "
        "New facts: audit policy requires self-serve export (`policy.md:14`); support load doubled (`ops.md:8`).\n\n"
        f"{PASSES}\n"
        f"{so.END}\n"
    )
    p1 = by_id(so.load_snapshot(REPO, 7, "Synthetic issue", body))["P1"]
    assert p1["applied"] == "a"
    assert (
        p1["detail"] == "New facts: audit policy requires self-serve export (`policy.md:14`); "
        "support load doubled (`ops.md:8`)"
    )


@pytest.mark.parametrize(
    "inner",
    [
        # An unknown heading must not file the next assumption as a product call.
        "**Product calls — yours to confirm:**\n1. **Call** — alpha.\n**Assumptions (reconciled):**\n1. **Hidden** — alpha.",
        # A refuted entry in the numbered form must not vanish.
        "**Refuted and not resolved — x:**\n1. ❌ **Numbered** is false: y.\n**Assumptions:**\n1. **A** — alpha.",
        # A quote between items must not drop the items after it.
        "**Assumptions:**\n1. **A one** — alpha.\n> aside\n2. **A two** — alpha.",
        # An unindented wrapped line is not silently discarded.
        "**Assumptions:**\n1. **A one** — alpha.\nwrapped without indent",
        # A misspelled first heading must not drop the items under it.
        "**Product call — yours:**\n1. **X** — alpha.\n\n**Assumptions:**\n1. **A** — alpha.",
        # An unknown heading after Checked must not hide its items.
        "**Assumptions:**\n1. **A** — alpha.\n**Checked, no longer assumptions:**\n- ✅ f.\n**Deferred calls:**\n1. **X** — alpha.",
        # A bullet under a heading the parser does not know (here a plain-text one) is not dropped.
        "Refuted and not resolved:\n- ❌ **Cache is per user** is false: shared.\n\n**Assumptions:**\n1. **A** — alpha.",
        # Numbered items in Owed are not silently skipped.
        "**Assumptions:**\n1. **A** — alpha.\n**Owed to other issues — not yet done there:**\n1. **X** — alpha.",
    ],
)
def test_legacy_unclaimed_section_lines_fail_closed(inner: str) -> None:
    with pytest.raises(so.SignoffError, match="unrecognised line"):
        so.load_snapshot(REPO, 1, "t", f"{so.START}\n{inner}\n{so.END}")


@pytest.mark.parametrize(
    "tail, message",
    [
        ("Options: a) x — alpha; b) y — beta. Applied now: (b).", "no \\(a\\)-style options"),
        ("Options: (a) x — alpha; (b) y — beta. Applied now: (c).", "applied \\(c\\) is not one of the options"),
        ("Options: (a) x — alpha; (b) y — beta. Recommended: (d), because z.", "recommended \\(d\\) is not one"),
    ],
)
def test_legacy_option_structure_fails_closed(tail: str, message: str) -> None:
    inner = f"**Product calls — yours to confirm:**\n1. ⚠ **Q** — the passes disagreed. {tail}"
    with pytest.raises(so.SignoffError, match=message):
        so.load_snapshot(REPO, 1, "t", f"{so.START}\n{inner}\n{so.END}")


@pytest.mark.parametrize(
    "tail",
    [
        # A label inside option text would end the options there and drop (b).
        "Options: (a) keep the old path. If wrong: revert — alpha; (b) two — beta. Applied now: (a).",
        # A repeated label would keep only its last value.
        "Evidence: one. Evidence: two.",
        # Repeated or out-of-order New fact / New facts labels fail closed.
        "Options: (a) one; (b) two. Applied now: (a). New fact: first. New fact: second.",
        "Options: (a) one; (b) two. Applied now: (a). New fact: first. New facts: second.",
        "Options: (a) one; (b) two. New fact: early. Applied now: (a).",
    ],
)
def test_legacy_field_labels_out_of_template_order_fail_closed(tail: str) -> None:
    inner = f"**Product calls — yours to confirm:**\n1. ⚠ **Q** — the passes disagreed. {tail}"
    with pytest.raises(so.SignoffError, match="field labels repeat or are out of order"):
        so.load_snapshot(REPO, 1, "t", f"{so.START}\n{inner}\n{so.END}")


def test_malformed_v1_copy_does_not_fall_back_to_prose() -> None:
    body = f'{so.START}\n<!-- hgrill-assumptions:v1 {{"schema": "x" -->\n**Assumptions:**\n1. **A** — alpha.\n{so.END}'
    with pytest.raises(so.SignoffError, match="no parseable copy"):
        so.load_snapshot(REPO, 1, "t", body)


def test_legacy_option_letters_need_parentheses() -> None:
    inner = (
        "**Product calls — yours to confirm:**\n"
        "1. ⚠ **Q** — the passes disagreed. Options: (a) one — x; (b) two — y. "
        "Applied now: both, pending. Recommended: apply (a) now. Evidence: none."
    )
    p1 = by_id(so.load_snapshot(REPO, 1, "t", f"{so.START}\n{inner}\n{so.END}"))["P1"]
    assert (p1["applied"], p1["recommended"]) == (None, None)


@pytest.mark.parametrize(
    "body, message",
    [
        ("no block here", "no hgrill-assumptions block"),
        (f"{so.START}\nx\n{so.END}\n{so.START}\ny\n{so.END}", "exactly one"),
        (f"{so.END}\n{so.START}\n", "precedes"),
        (f"{so.START}\n**Assumptions:**\n\n{so.END}", "has no product calls"),
    ],
)
def test_block_errors(body: str, message: str) -> None:
    with pytest.raises(so.SignoffError, match=message):
        so.load_snapshot(REPO, 1, "t", body)


def test_disputed_first_keeps_ids() -> None:
    ordered = [i["id"] for i in so.display_order(legacy().items)]
    assert ordered == ["R1", "P1", "P2", "P3", "A2", "P4", "P5", "A1"]


# --- hashing -------------------------------------------------------------------------


def test_legacy_hash_normalizes_line_endings_and_trailing_space() -> None:
    body = FIXTURE.read_text(encoding="utf-8")
    noisy = body.replace("\n", "   \r\n").replace(so.START, so.START + "\n\n")
    base = so.load_snapshot(REPO, 7, "t", body).snapshot_hash
    assert so.load_snapshot(REPO, 7, "t", noisy).snapshot_hash == base
    inner = body.split(so.START)[1].split(so.END)[0]
    assert base == hashlib.sha256(so.normalize_block(inner).encode()).hexdigest()
    changed = body.replace("only admins", "only owners")
    assert so.load_snapshot(REPO, 7, "t", changed).snapshot_hash != base


def test_legacy_hash_ignores_text_outside_markers() -> None:
    body = FIXTURE.read_text(encoding="utf-8")
    assert so.load_snapshot(REPO, 7, "t", body + "\nmore\n").snapshot_hash == so.load_snapshot(REPO, 7, "t", body).snapshot_hash


def test_v1_json_takes_precedence_and_hash_is_canonical() -> None:
    snap = v1_snapshot()
    first = so.load_snapshot(REPO, 3, "t", v1_body(snap))
    assert first.source == "v1-json"
    assert [i["id"] for i in first.items] == ["P1", "A1"]
    reordered = json.loads(json.dumps(snap))
    reordered["items"][0] = dict(reversed(list(reordered["items"][0].items())))
    second = so.load_snapshot(REPO, 3, "t", v1_body(reordered, prose="different prose"))
    assert second.snapshot_hash == first.snapshot_hash
    reordered["snapshot_hash"] = "0" * 64
    assert so.load_snapshot(REPO, 3, "t", v1_body(reordered)).snapshot_hash == first.snapshot_hash
    snap["items"][1]["title"] = "Rows are append-only"
    assert so.load_snapshot(REPO, 3, "t", v1_body(snap)).snapshot_hash != first.snapshot_hash


@pytest.mark.parametrize(
    "mutate, message",
    [
        (lambda s: s.update(schema="v0"), "schema"),
        (lambda s: s["items"].append(dict(s["items"][1])), "duplicate item id"),
        (lambda s: s["items"][1].update(kind="product"), "does not match its id"),
        (lambda s: s["items"][0].update(applied="z"), "not an option"),
        (lambda s: s["items"][1].update(options=[{"key": "a"}]), "only product calls"),
        (lambda s: s["items"][0].update(id="X1"), "invalid item id"),
        (lambda s: s["items"].append({**s["items"][1], "id": "A1\n"}), "invalid item id"),
        (lambda s: s["items"][0]["options"].append({"key": "a\n"}), "invalid option"),
    ],
)
def test_v1_json_validation(mutate: Any, message: str) -> None:
    snap = v1_snapshot()
    mutate(snap)
    with pytest.raises(so.SignoffError, match=message):
        so.load_snapshot(REPO, 3, "t", v1_body(snap))


def test_v1_json_duplicate_keys_rejected() -> None:
    body = f'{so.START}\n<!-- hgrill-assumptions:v1 {{"schema": "hgrill-assumptions:v1", "items": [], "items": []}} -->\n{so.END}'
    with pytest.raises(so.SignoffError, match="duplicate JSON key"):
        so.load_snapshot(REPO, 3, "t", body)


# --- submission validation -----------------------------------------------------------


def test_valid_submission_normalizes_choose_of_applied_option() -> None:
    snap = legacy()
    payload = all_confirm(snap)
    for a in payload["answers"]:
        if a["id"] == "P1":
            a.update(answer="choose", option="b")
    out = so.validate_submission(payload, entry_for(snap))
    p1 = next(a for a in out["answers"] if a["id"] == "P1")
    assert p1 == {"id": "P1", "answer": "confirm", "option": None, "note": ""}
    assert [a["id"] for a in out["answers"]] == [i["id"] for i in snap.items]


def _with(payload: dict[str, Any], iid: str, **changes: Any) -> dict[str, Any]:
    for a in payload["answers"]:
        if a["id"] == iid:
            a.clear()
            a.update(id=iid, **changes)
    return payload


@pytest.mark.parametrize(
    "mutate, message",
    [
        (lambda p: p.update(snapshot_hash="0" * 64), "snapshot_hash does not match"),
        (lambda p: p.update(snapshot_source="v1-json"), "snapshot_source"),
        (lambda p: p.update(issue=8), "repo or issue"),
        (lambda p: p.update(issue=True), "integer"),
        (lambda p: p.update(schema="hgrill-signoff:v0"), "schema"),
        (lambda p: p.update(extra=1), "unknown payload keys"),
        (lambda p: p["answers"].pop(), "unanswered items: A2"),
        (lambda p: p["answers"].append({"id": "P9", "answer": "confirm"}), "unknown item id"),
        (lambda p: p["answers"].append({"id": "A1", "answer": "confirm"}), "duplicate answer"),
        (lambda p: _with(p, "A1", answer="wrong"), "note is required for wrong"),
        (lambda p: _with(p, "A1", answer="wrong", note="   "), "note is required"),
        (lambda p: _with(p, "P1", answer="amend"), "note is required for amend"),
        (lambda p: _with(p, "R1", answer="decide"), "note is required for decide"),
        (lambda p: _with(p, "P5", answer="reverse"), "note is required for reverse"),
        (lambda p: _with(p, "P3", answer="confirm"), "not allowed"),
        (lambda p: _with(p, "P1", answer="reverse", note="x"), "not allowed"),
        (lambda p: _with(p, "P1", answer="choose", option="z"), "choose needs one of the options"),
        (lambda p: _with(p, "A1", answer="confirm", option="a"), "option is only valid with choose"),
        (lambda p: _with(p, "A1", answer="doubt", note="x" * 4001), "at most 4000"),
        (lambda p: _with(p, "A1", answer="confirm", why="x"), "unknown answer keys"),
    ],
)
def test_invalid_submissions(mutate: Any, message: str) -> None:
    snap = legacy()
    payload = all_confirm(snap)
    mutate(payload)
    with pytest.raises(so.SignoffError, match=message):
        so.validate_submission(payload, entry_for(snap))


def test_reverse_with_if_reversed_needs_no_note_and_doubt_note_optional() -> None:
    snap = legacy()
    payload = _with(_with(all_confirm(snap), "P4", answer="reverse"), "A1", answer="doubt")
    out = so.validate_submission(payload, entry_for(snap))
    assert {a["id"]: a["answer"] for a in out["answers"]}["P4"] == "reverse"


def test_manifest_holds_identifiers_only() -> None:
    manifest = json.dumps(so.build_manifest([legacy()]))
    for prose in ("only admins", "widget cache", "rate limited", "Synthetic issue"):
        assert prose not in manifest


# --- page ----------------------------------------------------------------------------


def test_page_is_self_contained_and_csp_hash_matches_script() -> None:
    page = so.render_page([legacy(), so.load_snapshot(REPO, 3, "Other", v1_body(v1_snapshot()))])
    # Count every script element, any case and any attributes: an extra executable
    # script would carry no CSP hash and break self-containment.
    scripts = re.findall(r"<script\b([^>]*)>(.*?)</script\b[^>]*>", page, re.I | re.S)
    assert len(scripts) == 2
    data_attrs = re.compile(r'(?=.*\btype="application/json")(?=.*\bid="signoff-data")', re.I)
    data_blocks = [body for attrs, body in scripts if data_attrs.match(attrs)]
    executable = [body for attrs, body in scripts if not attrs.strip()]
    assert len(data_blocks) == 1 and len(executable) == 1
    digest = base64.b64encode(hashlib.sha256(executable[0].encode()).digest()).decode()
    assert f"script-src 'sha256-{digest}'" in page
    assert not re.search(r"(src|href)=\"?https?:", page)
    data = json.loads(data_blocks[0])
    assert [i["issue"] for i in data["issues"]] == [7, 3]
    assert [i["id"] for i in data["issues"][0]["items"]][:2] == ["R1", "P1"]


def test_page_escapes_hostile_titles() -> None:
    snap = v1_snapshot()
    snap["items"][0]["title"] = "</script><script>alert(1)</script><!--"
    page = so.render_page([so.load_snapshot(REPO, 3, "<b>t</b>", v1_body(snap))])
    assert page.count("</script>") == 2
    assert "<script>alert" not in page and "<b>t</b>" not in page
    assert "innerHTML" not in so.PAGE_JS


def test_page_keeps_same_number_cross_repo_answers_selected() -> None:
    snapshots = [so.load_snapshot(repo, 7, "Synthetic", v1_body(v1_snapshot())) for repo in (REPO, "example-org/other")]
    probe = r"""
const vm = require('node:vm');
const fs = require('node:fs');
const {script, data} = JSON.parse(fs.readFileSync(0, 'utf8'));
const nodes = [];
function node(tag) {
  let checked = false;
  const n = {tag, children: [], attrs: {}, listeners: {}, value: '',
    classList: {toggle() {}},
    appendChild(c) {this.children.push(c); return c;},
    setAttribute(k, v) {this.attrs[k] = v;},
    addEventListener(e, f) {this.listeners[e] = f;},
    fire(e) {this.listeners[e]?.();},
    get checked() {return checked;},
    set checked(v) {
      // Native radios with the same name and no form owner share a group,
      // including radios in hidden tab panels.
      if (v && this.type === 'radio') {
        nodes.filter(o => o !== this && o.type === 'radio' && o.name === this.name)
          .forEach(o => {o.checked = false;});
      }
      checked = v;
    }
  };
  nodes.push(n); return n;
}
const document = {
  getElementById: id => id === 'signoff-data' ? {textContent: JSON.stringify(data)} : node('main'),
  createElement: node, createTextNode: text => ({textContent: text})
};
vm.runInNewContext(script, {document, URLSearchParams,
  location: {protocol: 'file:', search: ''},
  localStorage: {getItem() {return null;}, setItem() {}}});
const tabs = nodes.filter(n => n.attrs.role === 'tab');
const panels = nodes.filter(n => n.attrs.role === 'tabpanel');
const selected = [];
panels.forEach((panel, ix) => {
  tabs[ix].fire('click');
  const cards = panel.children.filter(n => n.className === 'card');
  const option = cards[0].children.find(n => n.className === 'opt').children[0];
  option.checked = true; option.fire('change');
  const choices = cards[1].children.find(n => n.className === 'choices');
  const action = choices.children[ix].children[0];
  action.checked = true; action.fire('change');
  selected.push(option, action);
});
tabs[0].fire('click');
process.stdout.write(JSON.stringify(selected.map(n => n.checked)));
"""
    result = subprocess.run(
        ["node", "-e", probe],
        input=json.dumps({"script": so.PAGE_JS, "data": so.page_data(snapshots)}),
        text=True,
        capture_output=True,
        check=True,
    )
    assert json.loads(result.stdout) == [True, True, True, True]


def test_render_cli_writes_private_files(tmp_path: Path) -> None:
    out = tmp_path / "out"
    code = so.main(["render", "--repo", REPO, "7", "--body", f"7={FIXTURE}", "--out-dir", str(out)])
    assert code == 0
    for name in ("signoff.html", "signoff-manifest.json"):
        assert stat.S_IMODE((out / name).stat().st_mode) == 0o600
    manifest = json.loads((out / "signoff-manifest.json").read_text())
    assert manifest["issues"][0]["snapshot_hash"] == legacy().snapshot_hash


def test_render_cli_rejects_bad_refs(tmp_path: Path) -> None:
    assert so.main(["render", "7", "--out-dir", str(tmp_path)]) == 2
    assert so.main(["render", "--repo", REPO, "7", "7", "--out-dir", str(tmp_path)]) == 2


# --- serve ---------------------------------------------------------------------------


@pytest.fixture
def server(tmp_path: Path) -> Any:
    snap = legacy()
    stored: dict[tuple[str, int], Path] = {}

    def resolve(repo: str, issue: int) -> Path:
        stored[(repo, issue)] = tmp_path / "state" / f"{issue}" / "signoff-answers.json"
        return stored[(repo, issue)]

    srv = so.SignoffServer(so.render_page([snap]).encode(), so.build_manifest([snap]), "tok-123", resolve_path=resolve)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    srv.snap, srv.stored = snap, stored
    yield srv
    srv.shutdown()
    srv.server_close()


def request(srv: Any, method: str, path: str, body: Any = None, headers: dict[str, str] | None = None) -> tuple[int, Any]:
    conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=5)
    data = json.dumps(body).encode() if body is not None and not isinstance(body, bytes) else body
    base = {"Content-Type": "application/json", "X-Signoff-Token": "tok-123"}
    base.update(headers or {})
    conn.request(method, path, body=data, headers=base)
    resp = conn.getresponse()
    raw = resp.read()
    conn.close()
    try:
        return resp.status, json.loads(raw)
    except ValueError:
        return resp.status, raw.decode()


def test_serve_binds_loopback_and_guards_the_page(server: Any) -> None:
    assert server.server_address[0] == "127.0.0.1"
    assert server.url().startswith(f"http://127.0.0.1:{server.port}/?token=")
    assert request(server, "GET", "/?token=tok-123")[0] == 200
    assert request(server, "GET", "/?token=wrong")[0] == 403
    assert request(server, "GET", "/")[0] == 403
    assert request(server, "GET", "/?token=tok-123", headers={"Host": "attacker.example"})[0] == 403


def test_page_navigation_remains_reloadable(server: Any) -> None:
    # Execute the page script with an empty tab list; follow the resulting URL
    # through the real HTTP handler, as a browser reload does.
    probe = r"""
const vm = require('node:vm');
const fs = require('node:fs');
let location = new URL(process.argv[1]);
const node = () => ({appendChild() {}, setAttribute() {}});
const document = {
  getElementById: id => id === 'signoff-data' ? {textContent: '{"issues":[]}'} : node(),
  createElement: node
};
vm.runInNewContext(fs.readFileSync(0, 'utf8'), {
  document, URLSearchParams, location,
  history: {replaceState: (_state, _title, path) => { location = new URL(path, location); }}
});
process.stdout.write(location.href);
"""
    result = subprocess.run(["node", "-e", probe, server.url()], input=so.PAGE_JS, text=True, capture_output=True, check=True)
    url = urlsplit(result.stdout)
    assert request(server, "GET", url.path + ("?" + url.query if url.query else ""))[0] == 200
    assert request(server, "GET", "/")[0] == 403


def test_post_accepts_valid_answers_and_writes_state(server: Any) -> None:
    status, body = request(server, "POST", "/answers", all_confirm(server.snap))
    assert status == 200 and body["ok"] is True
    path = server.stored[(REPO, 7)]
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    record = json.loads(path.read_text())
    assert record["schema"] == "hgrill-signoff-answers:v1"
    assert record["submission"]["snapshot_hash"] == server.snap.snapshot_hash
    assert server.all_done.wait(5)


def test_completion_is_signalled_only_after_the_last_response(server: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    # `serve` exits on all_done; setting it before the 200 is written lets the page report "Not sent".
    done_at_send: list[bool] = []
    original = so.SignoffHandler._json

    def spy(self: Any, status: int, value: dict[str, Any]) -> None:
        done_at_send.append(self.server.all_done.is_set())
        original(self, status, value)

    monkeypatch.setattr(so.SignoffHandler, "_json", spy)
    assert request(server, "POST", "/answers", all_confirm(server.snap))[0] == 200
    assert server.all_done.wait(5)
    assert done_at_send == [False]


def test_completion_is_signalled_when_the_last_response_write_fails(server: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    # The page may be gone (tab closed while sending); the stored answers still complete the run.
    def broken(self: Any, status: int, value: dict[str, Any]) -> None:
        raise BrokenPipeError("client went away")

    monkeypatch.setattr(so.SignoffHandler, "_json", broken)
    conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5)
    headers = {"Content-Type": "application/json", "X-Signoff-Token": "tok-123"}
    conn.request("POST", "/answers", body=json.dumps(all_confirm(server.snap)).encode(), headers=headers)
    with pytest.raises((http.client.HTTPException, OSError)):
        conn.getresponse()
    conn.close()
    assert server.all_done.wait(5)
    assert server.stored[(REPO, 7)].is_file()


@pytest.mark.parametrize(
    "headers, status",
    [
        ({"X-Signoff-Token": "wrong"}, 403),
        ({"X-Signoff-Token": ""}, 403),
        ({"Origin": "https://attacker.example"}, 403),
        ({"Host": "rebound.example"}, 403),
        ({"Content-Type": "text/plain"}, 415),
    ],
)
def test_post_rejects_bad_request_envelope(server: Any, headers: dict[str, str], status: int) -> None:
    assert request(server, "POST", "/answers", all_confirm(server.snap), headers)[0] == status
    assert not server.stored


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost"])
def test_post_accepts_the_browser_origin(server: Any, host: str) -> None:
    # A browser fetch always sends Origin; http.client does not unless told to.
    origin = f"http://{host}:{server.port}"
    headers = {"Origin": origin, "Host": f"{host}:{server.port}"}
    assert request(server, "POST", "/answers", all_confirm(server.snap), headers)[0] == 200


@pytest.mark.parametrize("origin", ["null", "http://127.0.0.1:1", "https://127.0.0.1:{port}"])
def test_post_rejects_near_miss_origins(server: Any, origin: str) -> None:
    headers = {"Origin": origin.format(port=server.port)}
    assert request(server, "POST", "/answers", all_confirm(server.snap), headers)[0] == 403
    assert not server.stored


def test_server_waits_for_every_issue_before_finishing(tmp_path: Path) -> None:
    first = legacy()
    second = so.load_snapshot("other-org/other-repo", 7, "Same number", FIXTURE.read_text(encoding="utf-8"))
    snaps = [first, second]

    def resolve(repo: str, issue: int) -> Path:
        return tmp_path / repo.replace("/", "__") / f"{issue}" / "signoff-answers.json"

    srv = so.SignoffServer(so.render_page(snaps).encode(), so.build_manifest(snaps), "tok-123", resolve_path=resolve)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        assert request(srv, "POST", "/answers", all_confirm(first))[0] == 200
        assert not srv.all_done.is_set()
        assert request(srv, "POST", "/answers", all_confirm(second))[0] == 200
        assert srv.all_done.wait(5)
        assert resolve(first.repo, 7).is_file() and resolve(second.repo, 7).is_file()
    finally:
        srv.shutdown()
        srv.server_close()


def test_post_rejects_wrong_hash_and_bad_items(server: Any) -> None:
    payload = all_confirm(server.snap)
    payload["snapshot_hash"] = "f" * 64
    assert request(server, "POST", "/answers", payload)[0] == 409
    payload = all_confirm(server.snap)
    payload["answers"].append({"id": "A9", "answer": "confirm"})
    status, body = request(server, "POST", "/answers", payload)
    assert status == 400 and "unknown item id" in body["error"]
    payload = all_confirm(server.snap)
    payload["answers"].pop(0)
    assert request(server, "POST", "/answers", payload)[0] == 400
    payload = _with(all_confirm(server.snap), "A1", answer="wrong")
    status, body = request(server, "POST", "/answers", payload)
    assert status == 400 and "note is required" in body["error"]
    payload = all_confirm(server.snap)
    payload["issue"] = 99
    assert request(server, "POST", "/answers", payload)[0] == 404
    assert request(server, "POST", "/answers", b"{not json")[0] == 400
    assert request(server, "POST", "/answers", b"[]")[0] == 400
    assert not server.stored and not server.all_done.is_set()


def test_answers_path_uses_herd_state_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    path = so.answers_path(REPO, 7)
    assert path == tmp_path / "activeloom-herd/example-org__example-repo/hgrill/issue-7/signoff-answers.json"


def test_legacy_options_rejects_unparsed_leading_option() -> None:
    body = (
        "<!-- hgrill-assumptions:start -->\n"
        "**Product calls — yours to confirm:**\n"
        "1. ⚠ **Choice** — disagreed. Options: a) x — alpha; (b) y — beta. Applied now: (b).\n"
        "<!-- hgrill-assumptions:end -->\n"
    )
    with pytest.raises(so.SignoffError, match="unparsed option prefix"):
        so.load_snapshot(REPO, 7, "T", body)


def test_unhashable_json_values_fail_closed(server: Any) -> None:
    with pytest.raises(so.SignoffError, match="kind"):
        so.validate_snapshot(
            {"schema": so.SNAPSHOT_SCHEMA, "items": [{"id": "P1", "kind": [], "title": "T"}], "checked": []}
        )
    entry = so.build_manifest([server.snap])["issues"][0]
    for bad_answer in ({"id": [], "answer": "confirm"}, {"id": "A1", "answer": []}):
        payload = all_confirm(server.snap)
        payload["answers"][0] = bad_answer
        with pytest.raises(so.SignoffError):
            so.validate_submission(payload, entry)
    assert request(server, "POST", "/answers", {"repo": [], "issue": 1})[0] == 400
    assert request(server, "POST", "/answers", {"repo": REPO, "issue": []})[0] == 400


def test_repo_validation_rejects_dotdot_and_translates_herd_usage_error() -> None:
    with pytest.raises(so.UsageError):
        so.parse_ref("org/..#7", None)
    with pytest.raises(so.UsageError):
        so.parse_ref("../repo#7", None)
    with pytest.raises(so.UsageError):
        so.answers_path("org/..", 7)


def test_load_manifest_rejects_empty_duplicate_or_malformed_entries(tmp_path: Path) -> None:
    snap = legacy()
    (tmp_path / "signoff.html").write_text(so.render_page([snap]), encoding="utf-8")
    valid = so.build_manifest([snap])

    bad_manifests: list[dict[str, Any]] = [
        {"schema": "wrong", "issues": valid["issues"]},
        {"schema": valid["schema"], "issues": []},
        {"schema": valid["schema"], "issues": [valid["issues"][0], valid["issues"][0]]},
        {"schema": valid["schema"], "issues": [{**valid["issues"][0], "issue": True}]},
        {"schema": valid["schema"], "issues": [{**valid["issues"][0], "repo": "org/.."}]},
        {"schema": valid["schema"], "issues": [{**valid["issues"][0], "snapshot_source": "unknown"}]},
        {"schema": valid["schema"], "issues": [{**valid["issues"][0], "items": []}]},
    ]
    for bad in bad_manifests:
        (tmp_path / "signoff-manifest.json").write_text(json.dumps(bad), encoding="utf-8")
        with pytest.raises(so.SignoffError):
            so.load_manifest(tmp_path)


def test_post_envelope_limits_headers_and_storage_failure(tmp_path: Path, server: Any) -> None:
    # Security response headers on GET and POST
    conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5)
    conn.request("GET", "/?token=tok-123")
    resp = conn.getresponse()
    resp.read()
    for name, expected in (
        ("Cache-Control", "no-store"),
        ("Referrer-Policy", "no-referrer"),
        ("X-Content-Type-Options", "nosniff"),
        ("X-Frame-Options", "DENY"),
    ):
        assert resp.getheader(name) == expected
    conn.close()

    # > BODY_MAX -> 413
    assert request(server, "POST", "/answers", b"x" * (so.BODY_MAX + 1))[0] == 413
    # Duplicate JSON keys -> 400
    assert request(server, "POST", "/answers", b'{"repo":"a/b","repo":"c/d"}')[0] == 400

    # OSError during store -> 500 and all_done stays unset
    def failing_resolve(repo: str, issue: int) -> Path:
        raise OSError("disk full")

    srv = so.SignoffServer(
        so.render_page([server.snap]).encode(),
        so.build_manifest([server.snap]),
        "tok-123",
        resolve_path=failing_resolve,
    )
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        status, body = request(srv, "POST", "/answers", all_confirm(server.snap))
        assert status == 500 and body["ok"] is False and "OSError" in body["error"]
        assert not srv.all_done.is_set()
    finally:
        srv.shutdown()
        srv.server_close()


def test_cmd_serve_prints_two_json_lines_and_handles_completion_and_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    out = tmp_path / "out"
    assert so.main(["render", "--repo", REPO, "7", "--body", f"7={FIXTURE}", "--out-dir", str(out)]) == 0

    # Timeout path via CLI subprocess
    env = {**os.environ, "XDG_CACHE_HOME": str(tmp_path / "cache")}
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "serve", "--dir", str(out), "--timeout", "0.1"],
        capture_output=True,
        text=True,
        env=env,
        timeout=10,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    lines = [json.loads(line) for line in proc.stdout.strip().splitlines()]
    assert len(lines) == 2
    assert lines[0]["issues"] == 1 and lines[0]["url"].startswith("http://127.0.0.1:")
    assert lines[1] == {"stopped": "timeout", "received": []}

    # Completion path via CLI subprocess
    snap = legacy()
    proc2 = subprocess.Popen(
        [sys.executable, str(SCRIPT), "serve", "--dir", str(out), "--timeout", "10"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    try:
        assert proc2.stdout is not None
        first = json.loads(proc2.stdout.readline())
        token = first["url"].split("token=")[1]
        conn = http.client.HTTPConnection("127.0.0.1", first["port"], timeout=5)
        conn.request(
            "POST",
            "/answers",
            body=json.dumps(all_confirm(snap)).encode(),
            headers={"Content-Type": "application/json", "X-Signoff-Token": token},
        )
        resp = conn.getresponse()
        resp.read()
        conn.close()
        assert resp.status == 200
        rest_out, stderr = proc2.communicate(timeout=10)
        assert proc2.returncode == 0, stderr
        second = json.loads(rest_out.strip())
        assert second == {"stopped": "complete", "received": [f"{REPO}#7"]}
    finally:
        if proc2.poll() is None:
            proc2.kill()
            proc2.wait(timeout=5)


def test_page_js_bulkable_submit_lock_sent_invalidation_and_file_mode() -> None:
    snap = legacy()
    html_page = so.render_page([snap])
    match = re.search(r'<script[^>]*id="signoff-data"[^>]*>(.*?)</script>', html_page, re.S)
    assert match is not None
    data = match.group(1)
    probe = r"""
const vm = require('node:vm');
const fs = require('node:fs');
const data = process.argv[1];
const mode = process.argv[2];

function makeEl(tag) {
  const el = {
    tagName: tag.toUpperCase(), className: '', textContent: '', value: '',
    type: '', name: '', checked: false, disabled: false, hidden: false,
    children: [], listeners: {}, attrs: {},
    classList: { toggle() {} },
    appendChild(c) { this.children.push(c); return c; },
    setAttribute(k, v) { this.attrs[k] = v; },
    addEventListener(ev, fn) { (this.listeners[ev] ||= []).push(fn); },
    fire(ev) { (this.listeners[ev] || []).forEach(fn => fn()); },
  };
  return el;
}
function walk(n, out = []) {
  out.push(n);
  (n.children || []).forEach(c => walk(c, out));
  return out;
}

const root = makeEl('main');
const document = {
  getElementById: id => id === 'signoff-data' ? { textContent: data } : root,
  createElement: makeEl,
  createTextNode: t => ({ nodeType: 3, textContent: String(t) }),
};
let pendingResolve = null;
const fetches = [];
const fetchStub = (url, opts) => {
  fetches.push({ url, body: opts.body });
  return new Promise(resolve => { pendingResolve = resolve; });
};
const loc = mode === 'served'
  ? new URL('http://127.0.0.1:4321/?token=tok-123')
  : new URL('file:///tmp/signoff.html');

vm.runInNewContext(fs.readFileSync(0, 'utf8'), {
  document, URLSearchParams, location: loc, fetch: fetchStub,
  localStorage: { getItem: () => null, setItem: () => {} },
});

const all = walk(root);
const buttons = all.filter(n => n.tagName === 'BUTTON');
const tab = buttons[0];
const bulk = buttons.find(b => b.textContent.startsWith('Accept all remaining'));
const submit = buttons.find(b => b.textContent === 'Submit answers for this issue' || b.textContent === 'Show answer block');
const status = all.find(n => n.className && n.className.startsWith('status'));
const pre = all.find(n => n.tagName === 'PRE');

// Bulk should confirm P1, P2, P4, P5, A1, A2 (6 items) and leave R1 and P3 unanswered.
bulk.fire('click');
const afterBulkProgress = all.find(n => n.textContent && n.textContent.includes(' of 8 answered')).textContent;

// Answer R1 (decide + note) and P3 (choose a)
const cards = all.filter(n => n.className === 'card');
for (const c of cards) {
  const id = walk(c).find(n => n.className === 'id').textContent;
  if (id === 'R1') {
    const r = walk(c).find(n => n.tagName === 'INPUT' && n.type === 'radio');
    r.checked = true; r.fire('change');
    const ta = walk(c).find(n => n.tagName === 'TEXTAREA');
    ta.value = 'key by tenant'; ta.fire('input');
  } else if (id === 'P3') {
    const r = walk(c).find(n => n.tagName === 'INPUT' && n.type === 'radio');
    r.checked = true; r.fire('change');
  }
}

if (mode === 'file') {
  submit.fire('click');
  process.stdout.write(JSON.stringify({
    afterBulkProgress,
    fetches: fetches.length,
    copyVisible: !pre.textContent ? false : pre.textContent.includes('hgrill-signoff:v1'),
  }));
} else {
  submit.fire('click');
  // Edit while fetch is in flight: submit must remain disabled (no concurrent POST).
  const firstTa = all.find(n => n.tagName === 'TEXTAREA');
  firstTa.value = 'edited while sending'; firstTa.fire('input');
  const disabledWhileSending = submit.disabled;
  submit.fire('click');
  const fetchesDuringFlight = fetches.length;

  pendingResolve({ ok: true, status: 200, json: () => Promise.resolve({ ok: true }) });
  setImmediate(() => {
    const tabAfterSend = tab.textContent;
    // Now edit a note after send: checkmark must clear and status must prompt resubmit.
    firstTa.value = 'changed after send'; firstTa.fire('input');
    process.stdout.write(JSON.stringify({
      afterBulkProgress,
      disabledWhileSending,
      fetchesDuringFlight,
      sentBody: JSON.parse(fetches[0].body),
      tabAfterSend,
      tabAfterEdit: tab.textContent,
      statusAfterEdit: status.textContent,
    }));
  });
}
"""
    served = subprocess.run(
        ["node", "-e", probe, data, "served"], input=so.PAGE_JS, text=True, capture_output=True, check=True
    )
    res = json.loads(served.stdout)
    assert res["afterBulkProgress"] == "6 of 8 answered"
    assert res["disabledWhileSending"] is True
    assert res["fetchesDuringFlight"] == 1
    assert "✓" not in res["tabAfterSend"]  # edited during flight, so payload differs from sentBody
    assert "✓" not in res["tabAfterEdit"]
    assert res["statusAfterEdit"] == "Changed since it was sent: submit again."
    # Sent payload from PAGE_JS must pass Python validate_submission
    entry = so.build_manifest([snap])["issues"][0]
    normalized = so.validate_submission(res["sentBody"], entry)
    assert normalized["issue"] == 7 and len(normalized["answers"]) == 8

    file_run = subprocess.run(
        ["node", "-e", probe, data, "file"], input=so.PAGE_JS, text=True, capture_output=True, check=True
    )
    fres = json.loads(file_run.stdout)
    assert fres["afterBulkProgress"] == "6 of 8 answered"
    assert fres["fetches"] == 0
    assert fres["copyVisible"] is True


# --- sign-off state and record (#773, #780) ------------------------------------------

HOLD = "grill: hold"
ACCEPTED_CALLOUT = (
    "> [!NOTE]\n"
    "> **Automated grill — checked and accepted by the issue owner on 2026-02-03.** "
    "Engine A and Engine B grilled this issue on 2026-01-02 and accepted every recommendation."
)


def fixture_body() -> str:
    return FIXTURE.read_text(encoding="utf-8")


def accepted_body() -> str:
    body: str = so.accept_callout(fixture_body(), "2026-02-03")
    return body


class FakeGh:
    """A stubbed `gh` holding one issue's body and labels."""

    def __init__(self, body: str, labels: list[str], fail_on: str | None = None) -> None:
        self.body, self.labels, self.fail_on = body, list(labels), fail_on
        self.calls: list[list[str]] = []
        self.comments: list[dict[str, Any]] = []

    def __call__(self, args: list[str]) -> str:
        self.calls.append(args)
        if args[:2] == ["issue", "view"]:
            data = {"body": self.body, "labels": [{"name": n} for n in self.labels], "comments": self.comments}
            return json.dumps({field: data[field] for field in args[args.index("--json") + 1].split(",")})
        assert args[:2] == ["issue", "edit"]
        if "--body-file" in args:
            if self.fail_on == "body":
                raise so.UsageError("gh issue edit failed: synthetic")
            self.body = Path(args[args.index("--body-file") + 1]).read_text(encoding="utf-8")
        else:
            if self.fail_on == "labels":
                raise so.UsageError("gh issue edit failed: synthetic")
            removed = [args[i + 1] for i, a in enumerate(args) if a == "--remove-label"]
            self.labels = [n for n in self.labels if n not in removed]
        return ""

    def edits(self) -> list[list[str]]:
        return [c for c in self.calls if c[:2] == ["issue", "edit"]]


def test_accept_callout_flips_only_the_callout_and_keeps_the_passes_sentence() -> None:
    body = fixture_body()
    flipped = so.accept_callout(body, "2026-02-03")
    assert ACCEPTED_CALLOUT in flipped
    assert "[!IMPORTANT]" not in flipped and "Remove `grill: hold`" not in flipped
    # Everything outside the callout lines is unchanged, lists and trailing body included.
    def outside(text: str) -> list[str]:
        return [line for line in text.split("\n") if not line.startswith(">")]

    assert outside(flipped) == outside(body)
    assert so.accept_callout(flipped, "2026-09-09") == flipped  # idempotent; the first date stands
    assert so.read_callout(so.extract_block(flipped)).accepted_on == "2026-02-03"


def test_accept_callout_handles_a_wrapped_callout_and_model_names_with_dots() -> None:
    body = (
        f"{so.START}\n> [!IMPORTANT]\n> **Automated grill — needs a human check.** Claude (Opus 5.5, medium)\n"
        "> and Codex (gpt-6.1, medium) grilled this issue on 2026-01-02 and accepted every\n"
        "> recommendation. Check the product calls first.\n\n**Assumptions:**\n1. **x** — a.\n"
        f"{so.END}\n"
    )
    flipped = so.accept_callout(body, "2026-02-03")
    assert (
        "> **Automated grill — checked and accepted by the issue owner on 2026-02-03.** Claude (Opus 5.5, medium) "
        "and Codex (gpt-6.1, medium) grilled this issue on 2026-01-02 and accepted every recommendation.\n\n"
    ) in flipped


def test_accept_callout_handles_owner_calls_prefix() -> None:
    body = (
        f"{so.START}\n"
        "> [!IMPORTANT]\n"
        "> **Automated grill — needs a human check.** For decisions left open by the owner, "
        "Engine A and Engine B grilled this issue on 2026-01-02 and accepted every recommendation. "
        "Check the product calls first: your prior calls stay applied unless you change them.\n\n"
        "**Assumptions:**\n1. **x** — a.\n"
        f"{so.END}\n"
    )
    assert so.signoff_state(body, [HOLD], HOLD)["state"] == "held"
    flipped = so.accept_callout(body, "2026-02-03")
    assert (
        "> **Automated grill — checked and accepted by the issue owner on 2026-02-03.** "
        "For decisions left open by the owner, Engine A and Engine B grilled this issue on 2026-01-02 "
        "and accepted every recommendation.\n\n"
    ) in flipped
    assert so.accept_callout(flipped, "2026-09-09") == flipped
    assert so.signoff_state(flipped, [], HOLD)["state"] == "accepted"


@pytest.mark.parametrize(
    "callout",
    [
        "> [!WARNING]\n> **Automated grill — needs a human check.** A grilled this issue on 2026-01-02 and accepted every recommendation.",
        "> [!IMPORTANT]\n> Someone else's note.",
        "> [!IMPORTANT]\n> **Automated grill — needs a human check.** No passes sentence here.",
    ],
)
def test_accept_callout_fails_closed_on_a_non_template_callout(callout: str) -> None:
    with pytest.raises(so.SignoffError):
        so.accept_callout(f"{so.START}\n{callout}\n\n**Assumptions:**\n1. **x** — a.\n{so.END}\n", "2026-02-03")


def with_json_copy(body: str, copy: str = '<!-- hgrill-assumptions:v1 {"schema": "hgrill-assumptions:v1"} -->') -> str:
    return body.replace(so.START, f"{so.START}\n{copy}\n", 1)


@pytest.mark.parametrize(
    "copy",
    [
        '<!-- hgrill-assumptions:v1 {"schema": "hgrill-assumptions:v1"} -->',
        '<!-- hgrill-assumptions:v1 {"schema":\n "hgrill-assumptions:v1"} -->',
    ],
)
def test_a_leading_json_copy_does_not_hide_the_callout(monkeypatch: pytest.MonkeyPatch, copy: str) -> None:
    body = with_json_copy(fixture_body(), copy)
    assert so.signoff_state(body, [HOLD], HOLD)["state"] == "held"
    gh = FakeGh(body, [HOLD, "needs: grill"])
    monkeypatch.setattr(so, "run_gh", gh)
    assert so.record_signoff(REPO, 7, HOLD, "2026-02-03")["state"] == "accepted"
    assert copy in gh.body and ACCEPTED_CALLOUT in gh.body


def test_content_after_a_leading_comment_is_not_a_callout() -> None:
    body = fixture_body().replace(so.START, f"{so.START}\n<!-- note --> text\n", 1)
    assert so.signoff_state(body, [HOLD], HOLD)["state"] == "unrecognised"


@pytest.mark.parametrize(
    ("body", "labels", "state"),
    [
        ("plain body", ["needs: grill"], "none"),
        (None, [HOLD, "needs: grill"], "held"),
        ("accepted", ["needs: grill", "needs: product-grill"], "accepted"),
        ("accepted", [], "accepted"),
        (None, ["needs: grill"], "half-recorded"),  # hold removed, callout never flipped
        ("accepted", [HOLD], "half-recorded"),  # callout flipped, hold left on
        (f"{so.START}\n> [!TIP]\n> other\n{so.END}", [], "unrecognised"),
        (f"{so.START}\nno end marker", [], "unrecognised"),
    ],
)
def test_signoff_state(body: str | None, labels: list[str], state: str) -> None:
    text = fixture_body() if body is None else accepted_body() if body == "accepted" else body
    result = so.signoff_state(text, labels, HOLD)
    assert result["state"] == state
    assert result["needs"] == [n for n in so.NEEDS_LABELS if n in labels]
    assert (result["repair"] is not None) == (state in ("half-recorded", "unrecognised"))
    if state == "accepted":
        assert result["accepted_on"] == "2026-02-03"


def test_record_flips_callout_then_clears_hold_and_needs_labels(monkeypatch: pytest.MonkeyPatch) -> None:
    gh = FakeGh(fixture_body(), [HOLD, "needs: grill", "needs: product-grill", "priority: high"])
    monkeypatch.setattr(so, "run_gh", gh)
    result = so.record_signoff(REPO, 7, HOLD, "2026-02-03")
    assert result["state"] == "accepted" and result["needs"] == [] and not result["hold"]
    assert result["removed_labels"] == [HOLD, "needs: grill", "needs: product-grill"]
    assert gh.labels == ["priority: high"]
    assert ACCEPTED_CALLOUT in gh.body
    edits = gh.edits()
    assert "--body-file" in edits[0] and "--remove-label" in edits[1]  # callout first, hold stays on if labels fail


def test_record_is_idempotent_and_repairs_a_half_record(monkeypatch: pytest.MonkeyPatch) -> None:
    gh = FakeGh(accepted_body(), [HOLD])
    monkeypatch.setattr(so, "run_gh", gh)
    result = so.record_signoff(REPO, 7, HOLD, "2026-09-09")
    assert result["changed"] == ["labels"] and result["accepted_on"] == "2026-02-03"
    gh.calls.clear()
    again = so.record_signoff(REPO, 7, HOLD, "2026-09-09")
    assert again["changed"] == [] and gh.edits() == []


def test_record_reports_the_part_that_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    gh = FakeGh(fixture_body(), [HOLD, "needs: grill"])
    monkeypatch.setattr(so, "run_gh", gh)
    real_edit = gh.__call__

    def drop_label_edit(args: list[str]) -> str:
        if "--remove-label" in args:
            gh.calls.append(args)
            return ""  # gh says yes, labels unchanged
        return real_edit(args)

    monkeypatch.setattr(so, "run_gh", drop_label_edit)
    with pytest.raises(so.SignoffError, match=r"`grill: hold` is still on; still labelled `needs: grill`"):
        so.record_signoff(REPO, 7, HOLD, "2026-02-03")
    # The callout landed; the issue now reads half-recorded, which dispatch refuses.
    assert so.signoff_state(gh.body, gh.labels, HOLD)["state"] == "half-recorded"


@pytest.mark.parametrize("dropped", [True, False])
def test_record_verifies_the_accepted_block_before_releasing_labels(monkeypatch: pytest.MonkeyPatch, dropped: bool) -> None:
    gh = FakeGh(fixture_body(), [HOLD, "needs: grill"])

    def replace_body(args: list[str]) -> str:
        result = gh(args)
        if "--body-file" in args:
            gh.body = fixture_body() if dropped else gh.body.replace(so.END, "Changed assumption\n" + so.END)
        return result

    monkeypatch.setattr(so, "run_gh", replace_body)
    with pytest.raises(so.SignoffError, match="accepted block did not match"):
        so.record_signoff(REPO, 7, HOLD, "2026-02-03")
    assert gh.labels == [HOLD, "needs: grill"]
    assert len(gh.edits()) == 1


def test_record_stops_before_labels_when_the_body_edit_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    gh = FakeGh(fixture_body(), [HOLD, "needs: grill"], fail_on="body")
    monkeypatch.setattr(so, "run_gh", gh)
    with pytest.raises(so.UsageError, match="writing the accepted callout failed: gh issue edit failed: synthetic"):
        so.record_signoff(REPO, 7, HOLD, "2026-02-03")
    assert gh.labels == [HOLD, "needs: grill"]
    assert so.signoff_state(gh.body, gh.labels, HOLD)["state"] == "held"


def test_record_names_the_failed_label_edit(monkeypatch: pytest.MonkeyPatch) -> None:
    gh = FakeGh(fixture_body(), [HOLD, "needs: grill"], fail_on="labels")
    monkeypatch.setattr(so, "run_gh", gh)
    with pytest.raises(so.UsageError, match="removing labels grill: hold, needs: grill failed: gh issue edit failed: synthetic"):
        so.record_signoff(REPO, 7, HOLD, "2026-02-03")
    assert so.signoff_state(gh.body, gh.labels, HOLD)["state"] == "half-recorded"


@pytest.mark.parametrize("body", ["plain body", f"{so.START}\n> [!TIP]\n> other\n{so.END}"])
def test_record_refuses_without_a_template_block(monkeypatch: pytest.MonkeyPatch, body: str) -> None:
    gh = FakeGh(body, [HOLD])
    monkeypatch.setattr(so, "run_gh", gh)
    with pytest.raises(so.SignoffError):
        so.record_signoff(REPO, 7, HOLD, "2026-02-03")
    assert gh.edits() == []


def test_state_and_record_cli(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    gh = FakeGh(fixture_body(), [HOLD, "needs: grill"])
    monkeypatch.setattr(so, "run_gh", gh)
    assert so.main(["state", "7", "--repo", REPO, "--hold-label", HOLD]) == 0
    assert json.loads(capsys.readouterr().out)["issues"][0]["state"] == "held"
    assert so.main(["record", f"{REPO}#7", "--hold-label", HOLD, "--date", "2026-02-03"]) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "accepted"
    assert so.main(["record", "7", "--repo", REPO, "--hold-label", HOLD, "--date", "02/03/2026"]) == 2
    capsys.readouterr()
    gh.body = fixture_body()
    gh.labels = []
    assert so.main(["state", "7", "--repo", REPO, "--hold-label", HOLD]) == 0
    assert json.loads(capsys.readouterr().out)["issues"][0]["state"] == "half-recorded"


# --- sign-off of a decision that waits on other issues (#779) -------------------------

RULE = "<!-- hgrill-reentry blocked-by: #12, #34 -->"


def decision_comment(rule: str = RULE, kind: str = "grill", n: int = 1) -> dict[str, Any]:
    return {
        "body": f"## Decision\nWaits.\n\n{rule}\n<!-- grill-decision kind: {kind}; outcome: provisional; next: {kind} -->",
        "authorAssociation": "MEMBER", "createdAt": f"2026-01-01T00:00:0{n}Z", "url": f"https://forge.test/c{n}",
    }


def test_signing_off_a_waiting_decision_keeps_only_its_needs_label(monkeypatch: pytest.MonkeyPatch) -> None:
    gh = FakeGh(fixture_body(), [HOLD, "needs: grill", "needs: product-grill"])
    gh.comments = [decision_comment()]
    monkeypatch.setattr(so, "run_gh", gh)
    result = so.record_signoff(REPO, 7, HOLD, "2026-02-03")
    assert result["state"] == "waiting" and result["callout"] == "accepted" and not result["hold"]
    assert result["reentry"] == [{"kind": "grill", "source": "https://forge.test/c1", "blocked_by": [12, 34]}]
    assert gh.labels == ["needs: grill"]
    gh.calls.clear()
    assert so.record_signoff(REPO, 7, HOLD, "2026-02-03")["changed"] == [] and gh.edits() == []
    # A newer decision without the line makes the sign-off terminal again.
    gh.comments.append(decision_comment(rule="", n=2))
    assert so.issue_state(REPO, 7, HOLD)["state"] == "accepted"


def test_a_rule_without_its_needs_label_leaves_the_signoff_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    gh = FakeGh(accepted_body(), ["needs: grill"])
    gh.comments = [decision_comment(kind="product-grill")]
    monkeypatch.setattr(so, "run_gh", gh)
    result = so.issue_state(REPO, 7, HOLD)
    assert result["state"] == "accepted" and result["reentry"] == []


@pytest.mark.parametrize(("body", "labels", "state"), [(None, [HOLD], "held"), (None, [], "half-recorded"), ("accepted", [HOLD], "half-recorded")])
def test_a_rule_does_not_hide_an_unfinished_signoff(
    monkeypatch: pytest.MonkeyPatch, body: str | None, labels: list[str], state: str
) -> None:
    gh = FakeGh(accepted_body() if body else fixture_body(), [*labels, "needs: grill"])
    gh.comments = [decision_comment()]
    monkeypatch.setattr(so, "run_gh", gh)
    assert so.issue_state(REPO, 7, HOLD)["state"] == state


def test_an_unreadable_rule_stops_the_signoff_before_any_edit(monkeypatch: pytest.MonkeyPatch) -> None:
    gh = FakeGh(fixture_body(), [HOLD, "needs: grill"])
    gh.comments = [decision_comment(rule="<!-- hgrill-reentry blocked-by: later -->")]
    monkeypatch.setattr(so, "run_gh", gh)
    with pytest.raises(so.SignoffError, match="unreadable re-entry rule in https://forge.test/c1"):
        so.record_signoff(REPO, 7, HOLD, "2026-02-03")
    assert gh.edits() == []
    gh.body, gh.labels = accepted_body(), ["needs: grill"]
    result = so.issue_state(REPO, 7, HOLD)
    assert result["state"] == "unrecognised" and "post a new decision" in result["repair"]


@pytest.mark.parametrize("comments", [None, "x"])
def test_a_missing_comment_list_stops_signoff_before_edits(monkeypatch: pytest.MonkeyPatch, comments: Any) -> None:
    gh = FakeGh(fixture_body(), [HOLD, "needs: grill"])
    gh.comments = comments
    monkeypatch.setattr(so, "run_gh", gh)
    with pytest.raises(so.UsageError, match="unreadable output"):
        so.record_signoff(REPO, 7, HOLD, "2026-02-03")
    assert gh.edits() == []


def test_a_rule_hidden_by_an_open_fence_stops_signoff(monkeypatch: pytest.MonkeyPatch) -> None:
    gh = FakeGh(fixture_body(), [HOLD, "needs: grill"])
    gh.comments = [decision_comment(rule=f"- ```bash\n  x\n  ```\n\n{RULE}")]
    monkeypatch.setattr(so, "run_gh", gh)
    with pytest.raises(so.SignoffError, match="code fence"):
        so.record_signoff(REPO, 7, HOLD, "2026-02-03")
    assert gh.edits() == []


def test_a_label_and_rule_added_during_the_callout_edit_are_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    gh = FakeGh(fixture_body(), [HOLD, "needs: grill"])

    def add_kind(args: list[str]) -> str:
        result = gh(args)
        if "--body-file" in args:
            gh.labels.append("needs: product-grill")
            gh.comments = [decision_comment(kind="product-grill")]
        return result

    monkeypatch.setattr(so, "run_gh", add_kind)
    assert so.record_signoff(REPO, 7, HOLD, "2026-02-03")["state"] == "waiting"
    assert gh.labels == ["needs: product-grill"]


def test_missing_association_stops_signoff_before_edits(monkeypatch: pytest.MonkeyPatch) -> None:
    gh = FakeGh(fixture_body(), [HOLD, "needs: grill"])
    gh.comments = [decision_comment()]
    del gh.comments[0]["authorAssociation"]
    monkeypatch.setattr(so, "run_gh", gh)
    with pytest.raises(so.SignoffError, match="missing comment author association"):
        so.record_signoff(REPO, 7, HOLD, "2026-02-03")
    assert gh.edits() == []


@pytest.mark.parametrize(("replacement", "error"), [
    ("<!-- hgrill-reentry blocked-by: later -->", "unreadable re-entry rule"),
    ("", "re-entry rules changed"),
])
def test_record_rejects_inconsistent_rule_readback(
    monkeypatch: pytest.MonkeyPatch, replacement: str, error: str
) -> None:
    gh = FakeGh(fixture_body(), [HOLD, "needs: grill"])
    gh.comments = [decision_comment()]

    def replace_rule(args: list[str]) -> str:
        result = gh(args)
        if "--remove-label" in args:
            gh.comments.append(decision_comment(rule=replacement, n=2))
        return result

    monkeypatch.setattr(so, "run_gh", replace_rule)
    with pytest.raises(so.SignoffError, match=error):
        so.record_signoff(REPO, 7, HOLD, "2026-02-03")
    assert gh.labels == ["needs: grill"]


@pytest.mark.parametrize("rule", [RULE, "<!-- hgrill-reentry blocked-by: later -->"])
def test_rule_added_for_a_kind_being_removed(monkeypatch: pytest.MonkeyPatch, rule: str) -> None:
    gh = FakeGh(fixture_body(), [HOLD, "needs: grill", "needs: product-grill"])
    gh.comments = [decision_comment()]

    def add_rule(args: list[str]) -> str:
        result = gh(args)
        if "--remove-label" in args:
            gh.comments.append(decision_comment(rule=rule, kind="product-grill", n=2))
        return result

    monkeypatch.setattr(so, "run_gh", add_rule)
    with pytest.raises(so.SignoffError) as exc:
        so.record_signoff(REPO, 7, HOLD, "2026-02-03")
    assert gh.labels == ["needs: grill"]
    assert f'first run `gh issue edit 7 --repo {REPO} --add-label "needs: product-grill"`' in str(exc.value)
    gh.labels.append("needs: product-grill")
    if rule != RULE:
        assert "unreadable re-entry rule" in str(exc.value)
        with pytest.raises(so.SignoffError, match="unreadable re-entry rule"):
            so.record_signoff(REPO, 7, HOLD, "2026-02-03")
        return
    result = so.record_signoff(REPO, 7, HOLD, "2026-02-03")
    assert result["state"] == "waiting"
    assert {r["kind"] for r in result["reentry"]} == {"grill", "product-grill"}


def test_record_reports_a_lost_waiting_label(monkeypatch: pytest.MonkeyPatch) -> None:
    gh = FakeGh(fixture_body(), [HOLD, "needs: grill"])
    gh.comments = [decision_comment()]

    def drop_all(args: list[str]) -> str:
        result = gh(args)
        if "--remove-label" in args:
            gh.labels = []
        return result

    monkeypatch.setattr(so, "run_gh", drop_all)
    with pytest.raises(so.SignoffError, match="re-entry rule needs `needs: grill` back on") as exc:
        so.record_signoff(REPO, 7, HOLD, "2026-02-03")
    assert f'first run `gh issue edit 7 --repo {REPO} --add-label "needs: grill"`' in str(exc.value)
    assert "rules changed" not in str(exc.value)
    # Following that advice restores the waiting state; the callout is already recorded.
    gh.labels = ["needs: grill"]
    assert so.record_signoff(REPO, 7, HOLD, "2026-02-03")["state"] == "waiting"


def test_a_stuck_hold_is_not_reported_as_a_rule_change(monkeypatch: pytest.MonkeyPatch) -> None:
    gh = FakeGh(fixture_body(), [HOLD, "needs: grill"])
    gh.comments = [decision_comment()]

    def keep_hold(args: list[str]) -> str:
        result = gh(args)
        if "--remove-label" in args:
            gh.labels = [HOLD, "needs: grill"]
        return result

    monkeypatch.setattr(so, "run_gh", keep_hold)
    with pytest.raises(so.SignoffError, match="is still on") as exc:
        so.record_signoff(REPO, 7, HOLD, "2026-02-03")
    assert "rules changed" not in str(exc.value)


@pytest.mark.parametrize("rule", [RULE, "<!-- hgrill-reentry blocked-by: later -->"])
def test_a_rule_posted_during_the_callout_edit_is_read_again(monkeypatch: pytest.MonkeyPatch, rule: str) -> None:
    gh = FakeGh(fixture_body(), [HOLD, "needs: grill"])

    def add_rule(args: list[str]) -> str:
        result = gh(args)
        if "--body-file" in args:
            gh.comments = [decision_comment(rule=rule)]
        return result

    monkeypatch.setattr(so, "run_gh", add_rule)
    if rule == RULE:
        assert so.record_signoff(REPO, 7, HOLD, "2026-02-03")["state"] == "waiting"
        assert gh.labels == ["needs: grill"]
    else:
        with pytest.raises(so.SignoffError, match="unreadable re-entry rule"):
            so.record_signoff(REPO, 7, HOLD, "2026-02-03")
        assert gh.labels == [HOLD, "needs: grill"]


def test_record_reports_a_waiting_label_lost_during_callout_edit(monkeypatch: pytest.MonkeyPatch) -> None:
    gh = FakeGh(fixture_body(), [HOLD, "needs: grill"])
    gh.comments = [decision_comment()]

    def drop_during_body_edit(args: list[str]) -> str:
        result = gh(args)
        if "--body-file" in args:
            gh.labels = [HOLD]
        return result

    monkeypatch.setattr(so, "run_gh", drop_during_body_edit)
    with pytest.raises(so.SignoffError, match="re-entry rule needs `needs: grill` back on") as exc:
        so.record_signoff(REPO, 7, HOLD, "2026-02-03")
    assert f'first run `gh issue edit 7 --repo {REPO} --add-label "needs: grill"`' in str(exc.value)
    assert "rules changed" not in str(exc.value)


def test_callout_error_reports_a_lost_needs_label(monkeypatch: pytest.MonkeyPatch) -> None:
    gh = FakeGh(fixture_body(), [HOLD, "needs: grill"])

    def drop_and_break_during_body_edit(args: list[str]) -> str:
        result = gh(args)
        if "--body-file" in args:
            gh.labels = [HOLD]
            gh.comments = [decision_comment(rule="<!-- hgrill-reentry blocked-by: later -->")]
        return result

    monkeypatch.setattr(so, "run_gh", drop_and_break_during_body_edit)
    with pytest.raises(so.SignoffError, match="unreadable re-entry rule") as exc:
        so.record_signoff(REPO, 7, HOLD, "2026-02-03")
    assert f'first run `gh issue edit 7 --repo {REPO} --add-label "needs: grill"`' in str(exc.value)


@pytest.mark.parametrize("rule", [RULE, "<!-- hgrill-reentry blocked-by: later -->"])
def test_rule_added_during_partial_removal_with_stuck_hold(monkeypatch: pytest.MonkeyPatch, rule: str) -> None:
    gh = FakeGh(fixture_body(), [HOLD, "needs: grill"])

    def partial_remove(args: list[str]) -> str:
        result = gh(args)
        if "--remove-label" in args:
            # needs: grill was removed, hold stayed on, and a decision arrived.
            gh.labels = [HOLD]
            gh.comments = [decision_comment(rule=rule)]
        return result

    monkeypatch.setattr(so, "run_gh", partial_remove)
    with pytest.raises(so.SignoffError, match="is still on") as exc:
        so.record_signoff(REPO, 7, HOLD, "2026-02-03")
    assert f'first run `gh issue edit 7 --repo {REPO} --add-label "needs: grill"`' in str(exc.value)
    if rule != RULE:
        assert "unreadable re-entry rule" in str(exc.value)


# --- agreement patterns (#776) -------------------------------------------------------


@pytest.mark.parametrize(
    "positions, pattern, disputed",
    [
        ("a,a,a", None, False),
        ("a,a,-", None, False),
        ("-,a,a", None, False),
        ("a,-,-", None, False),
        ("-,a,-", None, False),
        ("a,-,a", None, False),
        ("-,-,a", "added", False),
        ("-,a", "added", False),
        ("a,a,b", "alone", True),
        ("a,-,b", "alone", True),
        ("a,b,-", "alone", True),
        ("a,b", "alone", True),
        ("a,b,b", "converged", True),
        ("a,b,a", "returned", True),
        ("a,b,c", "split", True),
        ("a,b,c,c", "converged", True),
        ("a,b,c,a", "returned", True),
        ("a,b,a,-,c", "split", True),
    ],
)
def test_pattern_classification(positions: str, pattern: str | None, disputed: bool) -> None:
    assert so.classify_positions(positions.split(",")) == (pattern, disputed)


@pytest.mark.parametrize("positions", ["a", "-", "-,-", "-,-,-", "a,,b", "a,B", "a,b c", "a,toolongpositionlabel"])
def test_pattern_classification_rejects_invalid_positions(positions: str) -> None:
    with pytest.raises(so.SignoffError):
        so.classify_positions(positions.split(","))


@pytest.mark.parametrize(
    "argv, code, out",
    [
        (["--positions", "a,b,a"], 0, {"pattern": "returned", "disputed": True}),
        (["--positions", "-,-,a"], 0, {"pattern": "added", "disputed": False}),
        (["--positions=-,a,a"], 0, {"pattern": None, "disputed": False}),
        (["--positions", "a"], 1, None),
        (["--positions", "-,-"], 1, None),
        (["--positions", "a,?"], 1, None),
    ],
)
def test_pattern_cli_prints_json(argv: list[str], code: int, out: dict[str, Any] | None) -> None:
    proc = subprocess.run([sys.executable, str(SCRIPT), "pattern", *argv], capture_output=True, text=True, check=False)
    assert proc.returncode == code
    if out is None:
        assert "error" in json.loads(proc.stderr)
    else:
        assert json.loads(proc.stdout) == out


# Hashes computed with signoff.py before #776: blocks and items without the new
# fields must keep them, or answers recorded against older pages stop matching.
LEGACY_SNAPSHOT_HASH = "f2b5f5b167c6547279b330b4aaf064a520bcc65fd5c3aae856bacca5df0d509e"
LEGACY_ITEM_HASHES = {
    "R1": "68f8e942d26aefa36d22bb5e720764860639a8e5dfc8d7a3160fb4ffa4cb2a81",
    "P1": "fc943d95c79b2b5c6328b366bce4f8f83e7e4cb57372ee59589e134c46d579b1",
    "P2": "491d55fed07a177285f9678160cca10fe1885f683f28c5a110645dd8a1c06e2f",
    "P3": "2d3d1fc7ceb3132482c3fe4871653345c73e7cdb5d2ec0c0abf2f789a678c683",
    "P4": "98c3eaaff0f79403581d73f7cac2a1a13bb98616fdfb632550d25efbeccc7580",
    "P5": "24e459eb80931b0f51fc68677b244ab5f53481598987dd425835b5000d638e6a",
    "A1": "73371964794c181d15285e7e056d7e0e0f7ac6f15acd314d9fb876196172875b",
    "A2": "262979c55f2f6d46bbb309e54229a36127d11cce6de0969cbc4297bea1519408",
}
V1_SNAPSHOT_HASH = "2a599a2fe91040db812fb042cea2fd8ad95a26292f23f05e2b76f35fb199bb80"
V1_ITEM_HASHES = {
    "P1": "a60484d99e116f430db7615185ce8746bdaaa473433510889126db2e7cb96a9e",
    "A1": "168cdfeedadd1dd13d00c3caf1e4e8d66f1d477f82492f07b94530727e0b6b5f",
}


def test_existing_snapshot_and_item_hashes_are_unchanged() -> None:
    snap = legacy()
    assert snap.snapshot_hash == LEGACY_SNAPSHOT_HASH
    assert {i["id"]: so.item_hash(i) for i in snap.items} == LEGACY_ITEM_HASHES
    assert {i["id"]: i["item_hash"] for i in entry_for(snap)["items"]} == LEGACY_ITEM_HASHES
    v1 = so.load_snapshot(REPO, 3, "t", v1_body(v1_snapshot()))
    assert v1.snapshot_hash == V1_SNAPSHOT_HASH
    assert {i["id"]: so.item_hash(i) for i in v1.items} == V1_ITEM_HASHES
    assert all("pattern" not in i and "corrected_in" not in i for i in snap.items + v1.items)


def tagged_body() -> str:
    body = fixture_body()
    for old, new in [
        ("⚠ **Who can export a `report` → CSV?** —", "⚠ **Who can export a `report` → CSV?** [hgrill: returned; corrected=4,5] —"),
        ("⚠ **How long are drafts kept?** —", "⚠ **How long are drafts kept?** [hgrill: split] —"),
        ("**Exports are queued, not instant** —", "**Exports are queued, not instant** [hgrill: added] —"),
        ("**The `queue` worker retries `3` times** —", "**The `queue` worker retries `3` times** [hgrill: corrected=4] —"),
        ("⚠ **Auto-selecting the single match is safe** —", "⚠ **Auto-selecting the single match is safe** [hgrill: converged] —"),
    ]:
        assert body.count(old) == 1
        body = body.replace(old, new)
    return body


def test_prose_tags_parse_into_optional_fields() -> None:
    snap = so.load_snapshot(REPO, 7, "t", tagged_body())
    items = by_id(snap)
    assert (items["P1"]["pattern"], items["P1"]["corrected_in"]) == ("returned", [4, 5])
    assert items["P2"]["pattern"] == "split" and "corrected_in" not in items["P2"]
    assert items["P5"]["pattern"] == "added" and not items["P5"]["disputed"]
    assert items["A1"]["corrected_in"] == [4] and "pattern" not in items["A1"]
    assert items["A2"]["pattern"] == "converged"
    for iid in ("R1", "P3", "P4"):
        assert "pattern" not in items[iid] and "corrected_in" not in items[iid]
    # The tag is metadata: every other field reads as in the untagged block.
    base = by_id(legacy())
    for iid, item in items.items():
        rest = {k: v for k, v in item.items() if k not in ("pattern", "corrected_in")}
        assert rest == base[iid]
        assert (so.item_hash(item) == LEGACY_ITEM_HASHES[iid]) == (rest == item)


def test_display_order_ignores_patterns() -> None:
    ordered = [i["id"] for i in so.display_order(so.load_snapshot(REPO, 7, "t", tagged_body()).items)]
    assert ordered == ["R1", "P1", "P2", "P3", "A2", "P4", "P5", "A1"]


def test_ordinary_pattern_prose_is_not_a_field() -> None:
    body = fixture_body().replace(
        "**Exports are queued, not instant** — alpha, beta.", "**Exports are queued, not instant** — alpha, beta. Pattern: a,b,b."
    )
    p5 = by_id(so.load_snapshot(REPO, 7, "t", body))["P5"]
    assert p5["passes"] == "alpha, beta. Pattern: a,b,b"
    assert "pattern" not in p5


@pytest.mark.parametrize(
    "old, new, message",
    [
        ("**Exports are queued, not instant** —", "**Exports are queued, not instant** [hgrill: maybe] —", "malformed"),
        ("**Exports are queued, not instant** —", "**Exports are queued, not instant** [hgrill:] —", "malformed"),
        ("**Exports are queued, not instant** —", "**Exports are queued, not instant** [hgrill: added; added] —", "malformed"),
        ("**Exports are queued, not instant** —", "**Exports are queued, not instant** [hgrill: corrected=4; added] —", "malformed"),
        ("**Exports are queued, not instant** —", "**Exports are queued, not instant** [hgrill: corrected=4; corrected=5] —", "malformed"),
        ("**Exports are queued, not instant** —", "**Exports are queued, not instant** [hgrill: added] [hgrill: corrected=4] —", "once"),
        ("**Exports are queued, not instant** —", "**Exports are queued, not instant** — see [hgrill: added]", "once"),
        ("**Exports are queued, not instant** —", "**Exports are queued [hgrill: added]** —", "once"),
        ("**Exports are queued, not instant** —", "**Exports are queued, not instant** [HGRILL: added] —", "once"),
        ("**Exports are queued, not instant** —", "**Exports are queued, not instant** [hgrill: split] —", "disputed"),
        ("⚠ **How long are drafts kept?** —", "⚠ **How long are drafts kept?** [hgrill: added] —", "undisputed"),
        ("**Exports are queued, not instant** —", "**Exports are queued, not instant** [hgrill: corrected=2] —", "from pass 3"),
        ("**Exports are queued, not instant** —", "**Exports are queued, not instant** [hgrill: corrected=5,4] —", "strictly"),
        ("**Exports are queued, not instant** —", "**Exports are queued, not instant** [hgrill: corrected=4,4] —", "strictly"),
        ("- ❌ **The widget cache is per user** is", "- ❌ **The widget cache is per user** [hgrill: corrected=4] is", "refuted"),
        ("- ✅ The export endpoint", "- ✅ [hgrill: split] The export endpoint", "checked"),
    ],
)
def test_prose_tags_fail_closed(old: str, new: str, message: str) -> None:
    body = fixture_body()
    assert body.count(old) == 1
    with pytest.raises(so.SignoffError, match=message):
        so.load_snapshot(REPO, 7, "t", body.replace(old, new))


def chain(order: tuple[str, ...] = ("claude", "codex", "gemini"), **changes: Any) -> dict[str, Any]:
    value: dict[str, Any] = {"order": list(order), "mode": "fixed", "policy": None, "excluded": [], "corrections": []}
    value.update(changes)
    return value


def test_v1_optional_fields_validate_and_enter_hashes_only_when_set() -> None:
    snap = v1_snapshot()
    snap["items"][0].update(pattern="returned", corrected_in=[4, 5])
    snap["items"][1].update(pattern="added")
    snap["chain"] = chain(
        mode="random",
        policy="uniform-v1",
        corrections=[{"pass": 4, "engine": "claude"}, {"pass": 5, "engine": "codex"}],
    )
    loaded = so.load_snapshot(REPO, 3, "t", v1_body(snap))
    p1, a1 = loaded.items
    assert (p1["pattern"], p1["corrected_in"], a1["pattern"]) == ("returned", [4, 5], "added")
    assert so.item_hash(p1) != V1_ITEM_HASHES["P1"] and loaded.snapshot_hash != V1_SNAPSHOT_HASH
    two = v1_snapshot()
    two["items"][0]["pattern"] = "alone"
    two["chain"] = chain(("codex", "claude"), excluded=[{"engine": "gemini", "reason": "policy-ineligible"}])
    so.load_snapshot(REPO, 3, "t", v1_body(two))


@pytest.mark.parametrize(
    "mutate, message",
    [
        (lambda s: s["items"][0].update(pattern=None), "omit it"),
        (lambda s: s["items"][0].update(pattern="last-alone"), "must be one of"),
        (lambda s: s["items"][0].update(pattern="added"), "undisputed"),
        (lambda s: s["items"][1].update(pattern="split"), "disputed"),
        (lambda s: s["items"][0].update(corrected_in=None), "omit it"),
        (lambda s: s["items"][0].update(corrected_in=[]), "omit it"),
        (lambda s: s["items"][0].update(corrected_in=4), "omit it"),
        (lambda s: s["items"][0].update(corrected_in=[True]), "omit it"),
        (lambda s: s["items"][0].update(corrected_in=[2]), "from pass 3"),
        (lambda s: s["items"][0].update(corrected_in=[5, 4]), "strictly"),
        (lambda s: s["items"].append({"id": "R1", "kind": "refuted", "title": "x", "corrected_in": [4]}), "refuted"),
        (lambda s: s.update(chain=None), "omit it when unknown"),
        (lambda s: s.update(chain={**chain(), "extra": 1}), "exactly"),
        (lambda s: s.update(chain=chain(("claude",))), "at least two distinct"),
        (lambda s: s.update(chain=chain(("claude", "claude"))), "at least two distinct"),
        (lambda s: s.update(chain=chain(("claude", "grok"))), "at least two distinct"),
        (lambda s: s.update(chain=chain(mode="random")), "mode and policy"),
        (lambda s: s.update(chain=chain(policy="uniform-v1")), "mode and policy"),
        (lambda s: s.update(chain=chain(mode="shuffled", policy=None)), "mode and policy"),
        (lambda s: s.update(chain=chain(excluded=[{"engine": "claude", "reason": "unavailable"}])), "outside the order"),
        (lambda s: s.update(chain=chain(("claude", "codex"), excluded=[{"engine": "gemini", "reason": "busy"}])), "reason"),
        (
            lambda s: s.update(
                chain=chain(("claude", "codex"), excluded=[{"engine": "gemini", "reason": "unavailable", "detail": "x"}])
            ),
            "engine, reason",
        ),
        (lambda s: s.update(chain=chain(corrections=[{"pass": 5, "engine": "claude"}])), "without gaps"),
        (lambda s: s.update(chain=chain(corrections=[{"pass": 4.0, "engine": "claude"}])), "without gaps"),
        (lambda s: s.update(chain=chain(corrections=[{"pass": 4, "engine": "grok"}])), "without gaps"),
        (lambda s: s.update(chain=chain(("claude", "codex"), corrections=[{"pass": 3, "engine": "gemini"}])), "without gaps"),
        (lambda s: (s["items"][0].update(corrected_in=[4]), s.update(chain=chain())), "not a chain correction"),
        (lambda s: (s["items"][0].update(pattern="converged"), s.update(chain=chain(("claude", "codex")))), "three original passes"),
        (lambda s: (s["items"][0].update(pattern="returned"), s.update(chain=chain(("claude", "codex")))), "three original passes"),
        (lambda s: (s["items"][0].update(pattern="split"), s.update(chain=chain(("claude", "codex")))), "three original passes"),
    ],
)
def test_v1_optional_field_validation(mutate: Any, message: str) -> None:
    snap = v1_snapshot()
    mutate(snap)
    with pytest.raises(so.SignoffError, match=message):
        so.load_snapshot(REPO, 3, "t", v1_body(snap))


def test_page_shows_pattern_and_correction_badges() -> None:
    page = so.render_page([so.load_snapshot(REPO, 7, "t", tagged_body())])
    data = json.loads(re.search(r'id="signoff-data">(.*?)</script>', page, re.S).group(1))  # type: ignore[union-attr]
    p1 = next(i for i in data["issues"][0]["items"] if i["id"] == "P1")
    assert (p1["pattern"], p1["corrected_in"]) == ("returned", [4, 5])
    assert "'pattern: '+it.pattern" in so.PAGE_JS
    assert "'corrected in pass '+it.corrected_in.join(', ')" in so.PAGE_JS
    manifest = json.dumps(so.build_manifest([so.load_snapshot(REPO, 7, "t", tagged_body())]))
    assert "returned" not in manifest
