"""Unit tests for `scripts/sync-engine.py`.

Covers the sync-engine hardening invariants:
- `resolve_under` path-traversal escapes (lexical-only check)
- `parse_mode` octal/int/None handling + bool rejection
- `substitute` placeholder warnings + missing-required failure
- `write_if_changed` content + mode divergence
- `prune_empty_parents` walk-up behavior with non-empty stop + ENOENT/ENOTEMPTY tolerance
- Manifest validation (malformed entries, strict-boolean `delete`/`create_if_missing`)
- The delete branch's `exists() or is_symlink()` dangling-link path
- The create_if_missing branch's bootstrap + preserve semantics
- `allow_sensitive_writes` per-file consent for sensitive destinations
"""
from __future__ import annotations

import os
import stat
from pathlib import Path
from types import ModuleType

import pytest
import yaml


# resolve_under — lexical traversal check


def test_resolve_under_accepts_normal_child(sync_engine: ModuleType, tmp_path: Path) -> None:
    result = sync_engine.resolve_under(tmp_path, "a/b/c.txt")
    assert result == tmp_path / "a" / "b" / "c.txt"


def test_resolve_under_rejects_dotdot_escape(sync_engine: ModuleType, tmp_path: Path) -> None:
    assert sync_engine.resolve_under(tmp_path, "../outside") is None
    assert sync_engine.resolve_under(tmp_path, "a/../../outside") is None


def test_resolve_under_rejects_absolute_path(sync_engine: ModuleType, tmp_path: Path) -> None:
    assert sync_engine.resolve_under(tmp_path, "/etc/passwd") is None


def test_resolve_under_rejects_path_collapsing_to_parent(
    sync_engine: ModuleType, tmp_path: Path
) -> None:

    assert sync_engine.resolve_under(tmp_path, "foo/..") is None
    assert sync_engine.resolve_under(tmp_path, ".") is None


def test_resolve_under_tolerates_dangling_symlink_at_target(
    sync_engine: ModuleType, tmp_path: Path
) -> None:
    """Lexical normalization (not Path.resolve()) means a dangling symlink at
    the destination doesn't break the path-bound check — important for
    delete targets that must clean up broken links.
    """
    dangling = tmp_path / "dangling"
    dangling.symlink_to(tmp_path / "nope")
    result = sync_engine.resolve_under(tmp_path, "dangling")
    assert result == dangling


def test_consumer_symlink_destinations_rejects_ancestor_and_dangling_leaf(
    sync_engine: ModuleType, tmp_path: Path
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (tmp_path / "linked-dir").symlink_to(outside, target_is_directory=True)
    (tmp_path / "dangling").symlink_to(tmp_path / "missing")

    targets = [
        {"source": "a", "destination": "linked-dir/file.txt", "mode": "0755"},
        {"destination": "dangling", "delete": True},
        {"source": "c", "destination": "ordinary/file.txt"},
    ]

    assert sync_engine.consumer_symlink_destinations(targets, set(), tmp_path) == [
        "dangling",
        "linked-dir/file.txt",
    ]


def test_consumer_symlink_destinations_ignores_skipped_targets(
    sync_engine: ModuleType, tmp_path: Path
) -> None:
    (tmp_path / "skipped").symlink_to(tmp_path / "outside")
    targets = [{"source": "source.txt", "destination": "skipped"}]

    assert sync_engine.consumer_symlink_destinations(
        targets, {"source.txt"}, tmp_path
    ) == []


# parse_mode — octal coercion + type strictness


def test_parse_mode_none_returns_none(sync_engine: ModuleType) -> None:
    assert sync_engine.parse_mode(None) is None


def test_parse_mode_int_passthrough(sync_engine: ModuleType) -> None:
    assert sync_engine.parse_mode(0o755) == 0o755
    assert sync_engine.parse_mode(0o644) == 0o644


def test_parse_mode_octal_string(sync_engine: ModuleType) -> None:
    assert sync_engine.parse_mode("0755") == 0o755
    assert sync_engine.parse_mode("755") == 0o755


def test_parse_mode_rejects_bool(sync_engine: ModuleType) -> None:
    # Reject bool in parse_mode.
    with pytest.raises(TypeError, match="bool"):
        sync_engine.parse_mode(True)
    with pytest.raises(TypeError, match="bool"):
        sync_engine.parse_mode(False)


def test_parse_mode_rejects_other_types(sync_engine: ModuleType) -> None:
    with pytest.raises(TypeError):
        sync_engine.parse_mode([0o755])
    with pytest.raises(TypeError):
        sync_engine.parse_mode({"mode": 0o755})


def test_parse_mode_rejects_non_octal_string(sync_engine: ModuleType) -> None:
    with pytest.raises(ValueError):
        sync_engine.parse_mode("9999")  # 9 isn't a valid octal digit


def test_parse_mode_rejects_negative_int(sync_engine: ModuleType) -> None:
    # Reject negative modes at parse boundary.
    with pytest.raises(ValueError, match="out of range"):
        sync_engine.parse_mode(-1)


def test_parse_mode_rejects_oversized_int(sync_engine: ModuleType) -> None:
    # Reject modes above 0o7777.
    with pytest.raises(ValueError, match="out of range"):
        sync_engine.parse_mode(0o10000)


# substitute — placeholder warnings + missing-required failure


def test_substitute_replaces_declared_placeholder(
    sync_engine: ModuleType, capsys: pytest.CaptureFixture[str]
) -> None:
    text = "hello <<NAME>>, welcome"
    out = sync_engine.substitute(text, {"NAME": "world"}, ["NAME"], "src.md")
    assert out == "hello world, welcome"
    err = capsys.readouterr().err
    assert err == ""


def test_substitute_warns_on_declared_not_in_source(
    sync_engine: ModuleType, capsys: pytest.CaptureFixture[str]
) -> None:
    out = sync_engine.substitute("no placeholders", {"NAME": "x"}, ["NAME"], "src.md")
    assert out == "no placeholders"
    err = capsys.readouterr().err
    assert "declared substitutions not found in src.md" in err
    assert "NAME" in err


def test_substitute_warns_on_undeclared_placeholder_left_intact(
    sync_engine: ModuleType, capsys: pytest.CaptureFixture[str]
) -> None:
    text = "hello <<NAME>>, you are <<ROLE>>"
    out = sync_engine.substitute(text, {"NAME": "world"}, ["NAME"], "src.md")

    assert "<<ROLE>>" in out
    assert "hello world" in out
    err = capsys.readouterr().err
    assert "placeholders in src.md not declared" in err
    assert "ROLE" in err


def test_substitute_exits_on_missing_required_substitution(
    sync_engine: ModuleType, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as exc:
        sync_engine.substitute("<<REQUIRED>>", {}, ["REQUIRED"], "src.md")
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "requires placeholders missing from the consumer config" in err


def test_substitute_strips_trailing_newlines_from_block_scalar(
    sync_engine: ModuleType,
) -> None:
    # Strip trailing newline from YAML block scalar.
    out = sync_engine.substitute(
        "before\n<<KEY>>\nafter",
        {"KEY": "value\n\n"},
        ["KEY"],
        "src.md",
    )
    assert out == "before\nvalue\nafter"


# drop_empty_placeholder_lines — blank-line stability of template renders


def test_render_collapses_blank_run_left_by_empty_placeholder(
    sync_engine: ModuleType,
) -> None:
    # Empty substitution collapses surrounding blank lines.
    out = sync_engine.substitute(
        "- last list item\n\n<<EXTRA>>\n\n---\n",
        {"EXTRA": ""},
        ["EXTRA"],
        "src.md",
        ["EXTRA"],
    )
    assert out == "- last list item\n\n---\n"


def test_render_drops_separator_only_when_a_run_would_form(
    sync_engine: ModuleType,
) -> None:

    assert sync_engine.substitute("a\n<<E>>\n\nb\n", {"E": ""}, ["E"], "src.md", ["E"]) == "a\n\nb\n"
    assert sync_engine.substitute("a\n\n<<E>>\nb\n", {"E": ""}, ["E"], "src.md", ["E"]) == "a\n\nb\n"
    assert sync_engine.substitute("a\n<<E>>\nb\n", {"E": ""}, ["E"], "src.md", ["E"]) == "a\nb\n"


def test_render_drops_leading_and_trailing_blank_at_file_edges(
    sync_engine: ModuleType,
) -> None:

    assert sync_engine.substitute("<<E>>\n\nb\n", {"E": ""}, ["E"], "src.md", ["E"]) == "b\n"
    assert sync_engine.substitute("a\n\n<<E>>\n", {"E": ""}, ["E"], "src.md", ["E"]) == "a\n"


def test_render_handles_back_to_back_empty_placeholders(
    sync_engine: ModuleType,
) -> None:
    # Adjacent empty placeholders must not collapse surrounding sections.
    assert (
        sync_engine.substitute(
            "a\n\n<<E>>\n<<F>>\n\nb\n",
            {"E": "", "F": ""},
            ["E", "F"],
            "src.md",
            ["E", "F"],
        )
        == "a\n\nb\n"
    )
    assert (
        sync_engine.substitute(
            "a\n\n<<E>>\n\n<<F>>\n\nb\n",
            {"E": "", "F": ""},
            ["E", "F"],
            "src.md",
            ["E", "F"],
        )
        == "a\n\nb\n"
    )
    assert (
        sync_engine.substitute(
            "a\n\n<<E>><<F>>\n\nb\n",
            {"E": "", "F": ""},
            ["E", "F"],
            "src.md",
            ["E", "F"],
        )
        == "a\n\nb\n"
    )
    assert (
        sync_engine.substitute(
            "a\n\n<<E>>\n<<F>>\n",
            {"E": "", "F": ""},
            ["E", "F"],
            "src.md",
            ["E", "F"],
        )
        == "a\n"
    )


def test_render_matches_whole_line_placeholder_with_surrounding_whitespace(
    sync_engine: ModuleType,
) -> None:

    out = sync_engine.substitute("a\n\n  <<E>>  \n\nb\n", {"E": ""}, ["E"], "src.md", ["E"])
    assert out == "a\n\nb\n"


def test_render_keeps_line_for_non_empty_and_inline_placeholders(
    sync_engine: ModuleType,
) -> None:

    assert sync_engine.substitute("a\n\n<<E>>\n\nb\n", {"E": "X"}, ["E"], "src.md", ["E"]) == "a\n\nX\n\nb\n"
    assert sync_engine.substitute("docs: <<E>>.\n", {"E": ""}, ["E"], "src.md", ["E"]) == "docs: .\n"


def test_render_preserves_non_opted_empty_placeholder_in_literal_content(
    sync_engine: ModuleType,
) -> None:
    samples = [
        "```text\nline one\n\n<<E>>\n\nline two\n```\n",
        "<pre>\nline one\n\n<<E>>\n\nline two\n</pre>\n",
        "    line one\n\n    <<E>>\n\n    line two\n",
    ]
    for text in samples:
        expected = text.replace("<<E>>", "")
        assert sync_engine.substitute(text, {"E": ""}, ["E"], "src.md") == expected


def test_render_preserves_horizontal_whitespace_value_when_opted_in(
    sync_engine: ModuleType,
) -> None:
    text = "a\n\n<<E>>\n\nb\n"
    assert sync_engine.substitute(text, {"E": " \t "}, ["E"], "src.md", ["E"]) == "a\n\n \t \n\nb\n"


def test_render_keeps_line_when_only_some_placeholders_are_opted_in(
    sync_engine: ModuleType,
) -> None:
    text = "a\n\n<<E>><<F>>\n\nb\n"

    assert sync_engine.substitute(text, {"E": "", "F": ""}, ["E", "F"], "src.md", ["E"]) == "a\n\n\n\nb\n"


def test_render_keeps_line_when_an_opted_in_sibling_is_non_empty(
    sync_engine: ModuleType,
) -> None:
    text = "a\n\n<<E>><<F>>\n\nb\n"
    assert (
        sync_engine.substitute(text, {"E": "", "F": "X"}, ["E", "F"], "src.md", ["E", "F"])
        == "a\n\nX\n\nb\n"
    )


def test_render_keeps_line_carrying_an_undeclared_placeholder(
    sync_engine: ModuleType,
) -> None:
    # Do not drop line if it contains undeclared placeholders.
    text = "a\n\n<<E>><<UNKNOWN>>\n\nb\n"
    assert sync_engine.substitute(text, {"E": ""}, ["E"], "src.md", ["E"]) == "a\n\n<<UNKNOWN>>\n\nb\n"


def test_render_collapses_crlf_source(sync_engine: ModuleType) -> None:
    # Strip carriage returns before evaluating placeholder line.
    text = "a\r\n\r\n<<E>>\r\n\r\nb\r\n"
    assert sync_engine.substitute(text, {"E": ""}, ["E"], "src.md", ["E"]) == "a\r\n\r\nb\r\n"


def test_render_treats_a_null_value_as_empty(sync_engine: ModuleType) -> None:
    # Null YAML scalar should not render as "None".
    text = "a\n\n<<E>>\n\nb\n"
    assert sync_engine.substitute(text, {"E": None}, ["E"], "src.md", ["E"]) == "a\n\nb\n"
    assert sync_engine.substitute("x <<E>> y\n", {"E": None}, ["E"], "src.md") == "x  y\n"


def test_render_warns_when_an_opted_in_key_never_qualifies(
    sync_engine: ModuleType, capsys: pytest.CaptureFixture[str]
) -> None:

    text = "a\n\n- <<E>>\n\nb\n"
    assert sync_engine.substitute(text, {"E": ""}, ["E"], "src.md", ["E"]) == "a\n\n- \n\nb\n"
    err = capsys.readouterr().err
    assert "no line qualified" in err
    assert "E" in err


def test_render_does_not_warn_when_the_opted_in_key_collapsed(
    sync_engine: ModuleType, capsys: pytest.CaptureFixture[str]
) -> None:
    sync_engine.substitute("a\n\n<<E>>\n\nb\n", {"E": ""}, ["E"], "src.md", ["E"])
    assert "no line qualified" not in capsys.readouterr().err


def test_render_does_not_warn_for_a_non_empty_opted_in_key(
    sync_engine: ModuleType, capsys: pytest.CaptureFixture[str]
) -> None:
    sync_engine.substitute("a\n\n<<E>>\n\nb\n", {"E": "value"}, ["E"], "src.md", ["E"])
    assert "no line qualified" not in capsys.readouterr().err


def test_render_preserves_blank_runs_inside_raw_pre_html(
    sync_engine: ModuleType,
) -> None:
    # Preserve blank runs in raw <pre> blocks.
    text = "intro\n\n<pre>\nline one\n\n\n\nline two\n</pre>\n\nafter\n"
    assert sync_engine.substitute(text, {"E": ""}, ["E"], "src.md") == text


def test_render_preserves_blank_runs_inside_indented_code(
    sync_engine: ModuleType,
) -> None:
    # Preserve blank runs in four-space indented code blocks.
    text = "intro\n\n    code one\n\n\n\n    code two\n\nafter\n"
    assert sync_engine.substitute(text, {"E": ""}, ["E"], "src.md") == text


def test_render_preserves_fenced_code_regardless_of_fence_shape(
    sync_engine: ModuleType,
) -> None:
    # Preserve blank runs in fenced code blocks.
    samples = [
        "text\n\n   ```\ncode\n\n\n\nmore\n   ```   \n\n\n\nafter\n",
        "```\na\n``` ```\n\n\n\nb\n```\n",
        "text\n\n  ~~~\ncode\n\n\n\nmore\n  ~~~  \n\nafter\n",
        "````\n```\n\n\n~~~\n````\n\nafter\n",
        "```\nunclosed fence\n\n\n\nstill inside\n",
    ]
    for text in samples:
        assert sync_engine.substitute(text, {"E": ""}, ["E"], "src.md") == text


def test_render_leaves_empty_and_blank_only_documents_alone(
    sync_engine: ModuleType,
) -> None:
    # Empty input produces empty output; blank-only input preserved.
    assert sync_engine.substitute("", {}, [], "src.md") == ""
    assert sync_engine.substitute("\n", {}, [], "src.md") == "\n"
    assert sync_engine.substitute("\n\n  \n", {}, [], "src.md") == "\n\n  \n"

    assert sync_engine.substitute("<<E>>\n", {"E": ""}, ["E"], "src.md", ["E"]) == ""


def test_render_is_idempotent(sync_engine: ModuleType) -> None:

    samples = [
        "- last list item\n\n<<EXTRA>>\n\n---\n",
        "a\n\n<<E>>\n<<F>>\n\nb\n",
        "<<E>>\n",
        "text\n\n```\ncode\n\n\nmore\n```\n\n\n---\n",
        "",
    ]
    values = {"EXTRA": "", "E": "", "F": ""}
    keys = ["EXTRA", "E", "F"]
    for text in samples:
        once = sync_engine.substitute(text, values, keys, "src.md", keys)
        assert sync_engine.substitute(once, values, keys, "src.md", keys) == once


def test_verbatim_copy_never_drops_a_placeholder_line(
    sync_engine: ModuleType,
) -> None:

    text = "a\n\n<<E>>\n\nb\n"
    assert sync_engine.substitute(text, {"E": ""}, [], "src.md") == text


def test_main_renders_substituted_md_but_leaves_verbatim_copies_alone(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:

    ugly = "# Title\n\n\n\nbody\n\n\n"
    (upstream_repo / "tpl.md").write_text("# <<NAME>>\n\n<<EXTRA>>\n\nbody\n")
    (upstream_repo / "verbatim.md").write_text(ugly)
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {
            "targets": [
                {
                    "source": "tpl.md",
                    "destination": "rendered.md",
                    "substitutions": ["NAME", "EXTRA"],
                    "collapse_empty_substitutions": ["EXTRA"],
                },
                {
                    "source": "verbatim.md",
                    "destination": "verbatim.md",
                    "substitutions": [],
                },
            ]
        },
    )
    _write_yaml(
        consumer_dir / ".activeloom-config.yml",
        {"substitutions": {"NAME": "Repo", "EXTRA": ""}},
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 0
    assert (consumer_dir / "rendered.md").read_text() == "# Repo\n\nbody\n"
    assert (consumer_dir / "verbatim.md").read_text() == ugly


# write_if_changed — content + mode divergence


def test_write_if_changed_creates_new_file(sync_engine: ModuleType, tmp_path: Path) -> None:
    target = tmp_path / "sub" / "out.txt"
    changed = sync_engine.write_if_changed(target, "hello", None)
    assert changed is True
    assert target.read_text() == "hello"


def test_write_if_changed_noop_on_identical_content(
    sync_engine: ModuleType, tmp_path: Path
) -> None:
    target = tmp_path / "out.txt"
    target.write_text("hello")
    mtime_before = target.stat().st_mtime_ns
    changed = sync_engine.write_if_changed(target, "hello", None)
    assert changed is False
    assert target.stat().st_mtime_ns == mtime_before  # no rewrite


def test_write_if_changed_rewrites_on_diverged_content(
    sync_engine: ModuleType, tmp_path: Path
) -> None:
    target = tmp_path / "out.txt"
    target.write_text("hello")
    changed = sync_engine.write_if_changed(target, "world", None)
    assert changed is True
    assert target.read_text() == "world"
    assert stat.S_IMODE(target.stat().st_mode) == 0o644


def test_write_if_changed_preserves_existing_mode_without_explicit_mode(
    sync_engine: ModuleType, tmp_path: Path
) -> None:
    # Preserve existing file permissions on content updates.
    target = tmp_path / "run.sh"
    target.write_text("#!/bin/sh\necho old\n")
    target.chmod(0o755)
    changed = sync_engine.write_if_changed(target, "#!/bin/sh\necho new\n", None)
    assert changed is True
    assert stat.S_IMODE(target.stat().st_mode) == 0o755


def test_write_if_changed_new_file_gets_default_mode(
    sync_engine: ModuleType, tmp_path: Path
) -> None:
    # New files do not inherit 0o600 temp permissions.
    target = tmp_path / "new.txt"
    changed = sync_engine.write_if_changed(target, "content", None)
    assert changed is True
    assert stat.S_IMODE(target.stat().st_mode) == 0o644


def test_write_utf8_leaves_no_temp_file_behind(
    sync_engine: ModuleType, tmp_path: Path
) -> None:
    # Atomic write cleans up temp siblings.
    target = tmp_path / "out.txt"
    sync_engine.write_utf8(target, "content\n")
    assert target.read_text() == "content\n"
    assert [p.name for p in tmp_path.iterdir()] == ["out.txt"]


def test_write_utf8_preserves_symlink_destination(
    sync_engine: ModuleType, tmp_path: Path
) -> None:
    target = tmp_path / "target.txt"
    target.write_text("old\n")
    link = tmp_path / "out.txt"
    link.symlink_to(target)

    sync_engine.write_utf8(link, "new\n", 0o644)

    assert link.is_symlink()
    assert link.read_text() == "new\n"
    assert target.read_text() == "new\n"


def test_write_if_changed_applies_mode_when_diverged(
    sync_engine: ModuleType, tmp_path: Path
) -> None:
    target = tmp_path / "script.sh"
    target.write_text("#!/bin/sh\n")
    target.chmod(0o644)
    changed = sync_engine.write_if_changed(target, "#!/bin/sh\n", 0o755)

    assert changed is True
    assert stat.S_IMODE(target.stat().st_mode) == 0o755


def test_write_if_changed_compares_full_12bit_mode(
    sync_engine: ModuleType, tmp_path: Path
) -> None:
    """Regression lock: `parse_mode` accepts the full POSIX 12-bit range
    (setuid + setgid + sticky + rwx*3 = up to `0o7777`). The mode
    comparison in `write_if_changed` must use `stat.S_IMODE` (12-bit),
    NOT `& 0o777` (9-bit) — otherwise a file with mode `0o4755`
    (setuid + rwxr-xr-x) compared against current `0o755` would always
    appear out-of-sync and the engine would re-chmod on every run.
    """
    target = tmp_path / "setuid.sh"
    target.write_text("#!/bin/sh\n")
    target.chmod(0o4755)  # setuid + rwxr-xr-x

    changed = sync_engine.write_if_changed(target, "#!/bin/sh\n", 0o4755)
    assert changed is False
    assert stat.S_IMODE(target.stat().st_mode) == 0o4755


def test_write_if_changed_leaves_mode_when_none(sync_engine: ModuleType, tmp_path: Path) -> None:
    target = tmp_path / "out.txt"
    target.write_text("hello")
    target.chmod(0o600)
    sync_engine.write_if_changed(target, "world", None)
    assert stat.S_IMODE(target.stat().st_mode) == 0o600  # mode untouched


# prune_empty_parents — walk-up with non-empty stop + ENOENT tolerance


def test_prune_empty_parents_removes_empty_chain(
    sync_engine: ModuleType, tmp_path: Path
) -> None:
    nested = tmp_path / "a" / "b" / "c"
    nested.mkdir(parents=True)
    f = nested / "file.txt"
    f.write_text("x")
    f.unlink()  # simulate sync-engine's unlink
    sync_engine.prune_empty_parents(f, tmp_path)
    assert not (tmp_path / "a").exists()


def test_prune_empty_parents_stops_at_non_empty(
    sync_engine: ModuleType, tmp_path: Path
) -> None:
    (tmp_path / "a" / "b").mkdir(parents=True)
    sibling = tmp_path / "a" / "sibling.txt"
    sibling.write_text("keep me")
    f = tmp_path / "a" / "b" / "deleted.txt"
    f.write_text("x")
    f.unlink()
    sync_engine.prune_empty_parents(f, tmp_path)

    assert not (tmp_path / "a" / "b").exists()
    assert (tmp_path / "a").exists()
    assert sibling.exists()


def test_prune_empty_parents_does_not_remove_root(
    sync_engine: ModuleType, tmp_path: Path
) -> None:
    f = tmp_path / "file.txt"
    f.write_text("x")
    f.unlink()
    sync_engine.prune_empty_parents(f, tmp_path)
    assert tmp_path.exists()  # root is the stop condition; never removed


def test_prune_empty_parents_tolerates_concurrent_remove(
    sync_engine: ModuleType, tmp_path: Path
) -> None:

    nested = tmp_path / "a" / "b"
    f = nested / "ghost.txt"

    sync_engine.prune_empty_parents(f, tmp_path)


# End-to-end main() invocation via direct call


# The harness a bare `{"targets": [...]}` fixture is filed under. Any name in
# the manifest would do; `claude` is the one the `consumer_dir` fixture's
# config declares, so a fixture only has to describe the targets it cares
# about.
FIXTURE_HARNESS = {"root": ".claude"}


def _as_manifest(doc: object) -> object:
    """Lift a flat `{"targets": [...]}` fixture into the sync-v2 shape.

    The manifest grew a `harnesses:` layer in sync-v2, but almost every test
    here is about one target's behaviour and says nothing about harnesses.
    Adapting the shape at write time keeps those fixtures readable and keeps
    the layer under test in the tests that are actually about it
    (`test_sync_config_v2.py`). Anything that is not a flat target list — a
    malformed document, or one already in the new shape — is written through
    untouched, since those fixtures are usually the point of their test.
    """
    if not isinstance(doc, dict) or "harnesses" in doc or "shared" in doc:
        return doc
    targets = doc.get("targets")
    if not isinstance(targets, list):
        return doc
    lifted = {key: value for key, value in doc.items() if key != "targets"}
    lifted["harnesses"] = {"claude": {**FIXTURE_HARNESS, "targets": targets}}
    return lifted


def _write_yaml(path: Path, doc: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.name == "sync-targets.yml":
        doc = _as_manifest(doc)
    elif (
        path.name == ".activeloom-config.yml"
        and isinstance(doc, dict)
        and "harnesses" not in doc
    ):
        # Match the `consumer_dir` fixture: one harness, declared once.
        doc = {"harnesses": ["claude"], **doc}
    path.write_text(yaml.safe_dump(doc))


def _run_main(
    sync_engine: ModuleType,
    upstream: Path,
    consumer: Path,
    monkeypatch: pytest.MonkeyPatch,
    dry_run: bool = False,
) -> int:
    argv = [
        "sync-engine.py",
        "--upstream-repo",
        str(upstream),
        "--consumer-dir",
        str(consumer),
    ]
    if dry_run:
        argv.append("--dry-run")
    monkeypatch.setattr("sys.argv", argv)
    return int(sync_engine.main())


def test_main_copy_target_writes_substituted_file(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (upstream_repo / "src.md").write_text("hello <<NAME>>\n")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {"targets": [{"source": "src.md", "destination": "dest.md", "substitutions": ["NAME"]}]},
    )
    _write_yaml(consumer_dir / ".activeloom-config.yml", {"substitutions": {"NAME": "world"}})

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 0
    assert (consumer_dir / "dest.md").read_text() == "hello world\n"


def test_main_plain_substitution_preserves_non_markdown_literal_spacing(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = "block: |\n  first\n\n  <<EMPTY>>\n\n  last\n"
    (upstream_repo / "src.yml").write_text(source)
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {
            "targets": [
                {
                    "source": "src.yml",
                    "destination": "dest.yml",
                    "substitutions": ["EMPTY"],
                }
            ]
        },
    )
    _write_yaml(consumer_dir / ".activeloom-config.yml", {"substitutions": {"EMPTY": ""}})

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 0
    assert (consumer_dir / "dest.yml").read_text() == source.replace("<<EMPTY>>", "")


def test_main_rejects_undeclared_collapse_empty_key(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (upstream_repo / "src.md").write_text("<<NAME>>\n")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {
            "targets": [
                {
                    "source": "src.md",
                    "destination": "dest.md",
                    "substitutions": ["NAME"],
                    "collapse_empty_substitutions": ["EMPTY"],
                }
            ]
        },
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 1
    assert "must also appear in `substitutions`" in capsys.readouterr().err


def test_main_rejects_unknown_target_field(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # A misspelled optional field used to be ignored in silence, which meant a
    # typo disabled the feature it named while the engine, the collapse-site
    # lint, and the manifest schema job all stayed green — and the render
    # carried exactly the blank-line churn the opt-in exists to prevent.
    (upstream_repo / "src.md").write_text("a\n\n<<EMPTY>>\n\nb\n")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {
            "targets": [
                {
                    "source": "src.md",
                    "destination": "dest.md",
                    "substitutions": ["EMPTY"],
                    "collapse_empty_subsitutions": ["EMPTY"],
                }
            ]
        },
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 1
    err = capsys.readouterr().err
    assert "unknown field(s) in target entry: collapse_empty_subsitutions" in err
    assert not (consumer_dir / "dest.md").exists()


@pytest.mark.parametrize(
    ("key", "bad_value"),
    [
        ("substitutions", "NAME"),
        ("substitutions", ["NAME", 3]),
        ("collapse_empty_substitutions", "NAME"),
        ("collapse_empty_substitutions", ["NAME", None]),
    ],
)
def test_main_rejects_malformed_string_lists(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    key: str,
    bad_value: object,
) -> None:
    # `substitutions` was previously read as `target.get(...) or []`, so a
    # stringly-typed value was iterated character by character and rendered as
    # a near-verbatim copy. It must now fail closed.
    (upstream_repo / "src.md").write_text("<<NAME>>\n")
    target: dict[str, object] = {
        "source": "src.md",
        "destination": "dest.md",
        "substitutions": ["NAME"],
    }
    target[key] = bad_value
    _write_yaml(upstream_repo / "scripts" / "sync-targets.yml", {"targets": [target]})

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 1
    assert f"`{key}` must be a list of strings" in capsys.readouterr().err
    assert not (consumer_dir / "dest.md").exists()


@pytest.mark.parametrize("key", ["1NAME", "_NAME", "name"])
def test_main_rejects_invalid_placeholder_keys(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    key: str,
) -> None:
    (upstream_repo / "src.md").write_text(f"<<{key}>>\n")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {
            "targets": [
                {
                    "source": "src.md",
                    "destination": "dest.md",
                    "substitutions": [key],
                    "collapse_empty_substitutions": [key],
                }
            ]
        },
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 1
    assert "contains invalid placeholder keys" in capsys.readouterr().err
    assert not (consumer_dir / "dest.md").exists()


def test_main_delete_target_unlinks_real_file(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (consumer_dir / "stale.md").write_text("retired content")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {"targets": [{"destination": "stale.md", "delete": True}]},
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 0
    assert not (consumer_dir / "stale.md").exists()


def test_main_delete_target_unlinks_dangling_symlink(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # `exists()` alone returns False on a dangling link; the engine pairs
    # it with `is_symlink()` so retired symlinks still get cleaned up.
    dangling = consumer_dir / "dangling"
    dangling.symlink_to(consumer_dir / "absent-target")
    assert dangling.is_symlink()
    assert not dangling.exists()  # confirm it's dangling

    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {"targets": [{"destination": "dangling", "delete": True}]},
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 0
    assert not dangling.is_symlink()


def test_main_delete_refuses_directory(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (consumer_dir / "subdir").mkdir()
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {"targets": [{"destination": "subdir", "delete": True}]},
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 1
    err = capsys.readouterr().err
    assert "destination is a directory" in err


def test_main_delete_is_idempotent_when_already_absent(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {"targets": [{"destination": "never-existed.md", "delete": True}]},
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 0
    out = capsys.readouterr().out
    assert "already absent" in out


def _write_reissue_manifest(upstream_repo: Path, *, later: dict[str, object]) -> None:
    (upstream_repo / "new.md").write_text("reissued content\n")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {"targets": [{"destination": "skill.md", "delete": True}, later]},
    )


@pytest.mark.parametrize("dry_run", [False, True])
def test_main_reissued_delete_leaves_an_in_sync_file_alone(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    dry_run: bool,
) -> None:
    # A retired path that a later copy reissues: deleting it only for the copy
    # to rewrite it reported a removal on every steady-state run.
    (consumer_dir / "skill.md").write_text("reissued content\n")
    _write_reissue_manifest(
        upstream_repo, later={"source": "new.md", "destination": "skill.md"}
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch, dry_run=dry_run)
    assert rc == 0
    assert (consumer_dir / "skill.md").read_text() == "reissued content\n"
    out = capsys.readouterr().out
    assert "🗑️" not in out
    assert "0 written, 0 removed" in out


def test_main_reissued_delete_replaces_the_retired_content(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (consumer_dir / "skill.md").write_text("retired content\n")
    _write_reissue_manifest(
        upstream_repo, later={"source": "new.md", "destination": "skill.md"}
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 0
    assert (consumer_dir / "skill.md").read_text() == "reissued content\n"
    out = capsys.readouterr().out
    assert "wrote skill.md" in out
    assert "🗑️" not in out


def test_main_reissued_delete_resets_retired_mode_without_copy_mode(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    retired = consumer_dir / "skill.md"
    retired.write_text("reissued content\n")
    retired.chmod(0o600)
    _write_reissue_manifest(
        upstream_repo, later={"source": "new.md", "destination": "skill.md"}
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 0
    assert stat.S_IMODE(retired.stat().st_mode) == 0o644


def test_main_reissued_delete_keeps_file_when_copy_sets_mode(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    retired = consumer_dir / "skill.md"
    retired.write_text("retired content\n")
    retired.chmod(0o600)
    _write_reissue_manifest(
        upstream_repo,
        later={"source": "new.md", "destination": "skill.md", "mode": "0755"},
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 0
    assert retired.read_text() == "reissued content\n"
    assert stat.S_IMODE(retired.stat().st_mode) == 0o755
    out = capsys.readouterr().out
    assert "reissued below, not removing skill.md" in out
    assert "🗑️" not in out


def test_main_reissued_delete_still_unlinks_a_symlink(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Keeping the link would let the copy write through it to its target.
    outside = consumer_dir.parent / "outside.md"
    outside.write_text("outside content\n")
    (consumer_dir / "skill.md").symlink_to(outside)
    _write_reissue_manifest(
        upstream_repo, later={"source": "new.md", "destination": "skill.md"}
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 0
    assert outside.read_text() == "outside content\n"
    assert not (consumer_dir / "skill.md").is_symlink()
    assert (consumer_dir / "skill.md").read_text() == "reissued content\n"


def test_main_delete_runs_when_the_reissuing_copy_is_skipped(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Opting out of the new file must not strand the retired one.
    (consumer_dir / "skill.md").write_text("retired content\n")
    _write_reissue_manifest(
        upstream_repo, later={"source": "new.md", "destination": "skill.md"}
    )
    _write_yaml(consumer_dir / ".activeloom-config.yml", {"skip_targets": ["new.md"]})

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 0
    assert not (consumer_dir / "skill.md").exists()


def test_main_delete_before_create_if_missing_still_unlinks(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A bootstrap preserves whatever exists, so it cannot stand in for the
    # delete: the retired content would survive.
    (consumer_dir / "skill.md").write_text("retired content\n")
    _write_reissue_manifest(
        upstream_repo,
        later={"source": "new.md", "destination": "skill.md", "create_if_missing": True},
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 0
    assert (consumer_dir / "skill.md").read_text() == "reissued content\n"


def test_main_copy_before_delete_still_unlinks(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Only a LATER copy reissues the path; list order stays authoritative.
    (upstream_repo / "new.md").write_text("reissued content\n")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {
            "targets": [
                {"source": "new.md", "destination": "skill.md"},
                {"destination": "skill.md", "delete": True},
            ]
        },
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 0
    assert not (consumer_dir / "skill.md").exists()


def test_main_rejects_stringly_typed_delete_flag(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # `delete: "true"` would be truthy in Python — must hard-fail.
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {"targets": [{"destination": "x.md", "delete": "true"}]},
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 1
    err = capsys.readouterr().err
    assert "`delete` must be a boolean" in err


def test_main_rejects_stringly_typed_create_if_missing(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (upstream_repo / "src.md").write_text("x")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {
            "targets": [
                {"source": "src.md", "destination": "dest.md", "create_if_missing": "true"}
            ]
        },
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 1
    err = capsys.readouterr().err
    assert "`create_if_missing` must be a boolean" in err


def test_main_rejects_delete_and_create_if_missing_together(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {
            "targets": [
                {"destination": "x.md", "delete": True, "create_if_missing": True}
            ]
        },
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 1
    err = capsys.readouterr().err
    assert "mutually exclusive" in err


def test_main_rejects_bare_scalar_target(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {"targets": ["just a string, not a mapping"]},
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 1
    err = capsys.readouterr().err
    assert "malformed target entry" in err


def test_main_rejects_scalar_manifest_document(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # `yaml.safe_load` parses a bare scalar happily; `.get()` on the result
    # would crash. The engine must name the malformed file instead.
    (upstream_repo / "scripts" / "sync-targets.yml").write_text("not-a-mapping\n")

    assert _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch) == 1
    assert "top-level YAML document must be a mapping" in capsys.readouterr().err


def test_main_rejects_list_consumer_config_document(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write_yaml(upstream_repo / "scripts" / "sync-targets.yml", {"targets": []})
    (consumer_dir / ".activeloom-config.yml").write_text("- not\n- a\n- mapping\n")

    assert _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch) == 1
    assert "top-level YAML document must be a mapping" in capsys.readouterr().err


@pytest.mark.parametrize("document", ["false\n", "0\n", "[]\n"])
def test_main_rejects_falsy_non_mapping_manifest_document(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    document: str,
) -> None:
    (upstream_repo / "scripts" / "sync-targets.yml").write_text(document)

    assert _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch) == 1
    assert "top-level YAML document must be a mapping" in capsys.readouterr().err


@pytest.mark.parametrize("document", ["false\n", "0\n", "[]\n"])
def test_main_rejects_falsy_non_mapping_consumer_config_document(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    document: str,
) -> None:
    _write_yaml(upstream_repo / "scripts" / "sync-targets.yml", {"targets": []})
    (consumer_dir / ".activeloom-config.yml").write_text(document)

    assert _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch) == 1
    assert "top-level YAML document must be a mapping" in capsys.readouterr().err


def test_main_rejects_scalar_skip_targets(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # A bare-scalar `skip_targets:` would iterate character by character
    # inside `set(...)` — skipping nothing while looking configured.
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {"targets": [{"source": "src.md", "destination": "dest.md"}]},
    )
    (consumer_dir / ".activeloom-config.yml").write_text(
        "harnesses: [claude]\nskip_targets: .github/workflows/dco.yml\n"
    )
    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 1
    assert "`skip_targets` must be a list of strings" in capsys.readouterr().err


def test_main_rejects_non_string_list_skip_targets(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {"targets": [{"source": "src.md", "destination": "dest.md"}]},
    )
    _write_yaml(
        consumer_dir / ".activeloom-config.yml",
        {"skip_targets": [123]},
    )
    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 1
    assert "`skip_targets` must be a list of strings" in capsys.readouterr().err


def test_main_rejects_dot_destination(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (upstream_repo / "src.md").write_text("x")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {"targets": [{"source": "src.md", "destination": "."}]},
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 1


def test_main_rejects_destination_escaping_consumer_root(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (upstream_repo / "src.md").write_text("x")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {"targets": [{"source": "src.md", "destination": "../escape.md"}]},
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 1
    err = capsys.readouterr().err
    assert "destination escapes" in err


def test_main_rejects_source_escaping_upstream_root(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {"targets": [{"source": "../etc/passwd", "destination": "x.md"}]},
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 1
    err = capsys.readouterr().err
    assert "source escapes upstream repo" in err


def test_main_rejects_mode_on_delete_target(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {"targets": [{"destination": "x.md", "delete": True, "mode": "0755"}]},
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 1
    err = capsys.readouterr().err
    assert "`mode` is not valid on a delete target" in err


def test_main_skip_targets_by_source(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (upstream_repo / "src.md").write_text("x")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {"targets": [{"source": "src.md", "destination": "dest.md"}]},
    )
    _write_yaml(consumer_dir / ".activeloom-config.yml", {"skip_targets": ["src.md"]})

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 0
    assert not (consumer_dir / "dest.md").exists()
    assert "skip" in capsys.readouterr().out


def test_main_skip_delete_target_by_destination(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # A consumer that wants to OPT OUT of a retirement (keep the
    # upstream-flagged-for-deletion file) puts the destination into
    # `skip_targets`. The file must stay on disk and `skipped` counts up.
    (consumer_dir / "kept.md").write_text("consumer wants to keep this\n")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {"targets": [{"destination": "kept.md", "delete": True}]},
    )
    _write_yaml(consumer_dir / ".activeloom-config.yml", {"skip_targets": ["kept.md"]})

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 0
    assert (consumer_dir / "kept.md").read_text() == "consumer wants to keep this\n"
    out = capsys.readouterr().out
    assert "skip kept.md" in out


def test_main_create_if_missing_bootstraps_first_time(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (upstream_repo / "src.md").write_text("initial content")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {"targets": [{"source": "src.md", "destination": "out.md", "create_if_missing": True}]},
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 0
    assert (consumer_dir / "out.md").read_text() == "initial content"


def test_main_create_if_missing_preserves_consumer_edits(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (upstream_repo / "src.md").write_text("upstream content")
    (consumer_dir / "out.md").write_text("CONSUMER EDIT")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {"targets": [{"source": "src.md", "destination": "out.md", "create_if_missing": True}]},
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 0
    # Consumer's edit must survive — that's the whole point of create_if_missing.
    assert (consumer_dir / "out.md").read_text() == "CONSUMER EDIT"
    assert "preserved" in capsys.readouterr().out


@pytest.mark.parametrize("harness", ["claude", "codex", "gemini"])
@pytest.mark.parametrize("existing", [False, True])
def test_promote_skill_sync_preserves_consumer_ownership(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    harness: str,
    existing: bool,
) -> None:
    manifest = yaml.safe_load((Path(__file__).resolve().parents[1] / "scripts/sync-targets.yml").read_text())
    harness_config = manifest["harnesses"][harness]
    target = next(t for t in harness_config["targets"] if t.get("source", "").endswith("/promote/SKILL.md"))
    source = upstream_repo / target["source"]
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text("Generic promotion recipe\n")
    destination = consumer_dir / target["destination"]
    if existing:
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text("Repository-specific release gates\n")
    _write_yaml(upstream_repo / "scripts/sync-targets.yml", {
        "harnesses": {harness: {"root": harness_config["root"], "targets": [target]}},
    })
    _write_yaml(consumer_dir / ".activeloom-config.yml", {"harnesses": [harness]})
    assert _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch) == 0
    expected = "Repository-specific release gates\n" if existing else "Generic promotion recipe\n"
    assert destination.read_text() == expected


def test_main_create_if_missing_preserves_dangling_symlink(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A dangling symlink counts as "present" for create_if_missing, just
    # like in the delete branch — symmetry between the two boolean branches.
    (upstream_repo / "src.md").write_text("upstream")
    dangling = consumer_dir / "out.md"
    dangling.symlink_to(consumer_dir / "absent")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {"targets": [{"source": "src.md", "destination": "out.md", "create_if_missing": True}]},
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 0
    assert dangling.is_symlink()  # untouched


def test_main_create_if_missing_refuses_directory(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (upstream_repo / "src.md").write_text("upstream")
    (consumer_dir / "out.md").mkdir()
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {"targets": [{"source": "src.md", "destination": "out.md", "create_if_missing": True}]},
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 1
    err = capsys.readouterr().err
    assert "destination is a directory" in err


def test_main_missing_required_substitution_exits_1(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (upstream_repo / "src.md").write_text("hello <<NAME>>")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {"targets": [{"source": "src.md", "destination": "dest.md", "substitutions": ["NAME"]}]},
    )

    # substitute() calls sys.exit(1) on missing required — that bubbles up
    # through main().
    with pytest.raises(SystemExit) as exc:
        _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert exc.value.code == 1


def test_main_applies_mode_to_copied_file(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (upstream_repo / "script.sh").write_text("#!/bin/sh\necho hi\n")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {"targets": [{"source": "script.sh", "destination": "out.sh", "mode": "0755"}]},
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 0
    assert stat.S_IMODE((consumer_dir / "out.sh").stat().st_mode) == 0o755


def test_main_dry_run_does_not_write(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (upstream_repo / "src.md").write_text("hello")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {"targets": [{"source": "src.md", "destination": "dest.md"}]},
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch, dry_run=True)
    assert rc == 0
    assert not (consumer_dir / "dest.md").exists()
    out = capsys.readouterr().out
    assert "would write dest.md" in out


def test_main_dry_run_reports_mode_only_diff(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (upstream_repo / "script.sh").write_text("#!/bin/sh\n")
    (consumer_dir / "out.sh").write_text("#!/bin/sh\n")
    # Initial mode 0o600 (owner-only) so this test fixture stays under
    # CodeQL's overly-permissive-mode rule. The test's invariant is
    # mode-divergence detection — any initial mode that differs from
    # the target's 0o755 manifest entry exercises the dry-run reporter.
    os.chmod(consumer_dir / "out.sh", 0o600)
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {"targets": [{"source": "script.sh", "destination": "out.sh", "mode": "0755"}]},
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch, dry_run=True)
    assert rc == 0
    out = capsys.readouterr().out
    assert "would write out.sh (mode)" in out
    assert stat.S_IMODE((consumer_dir / "out.sh").stat().st_mode) == 0o600  # not actually changed


def test_main_missing_source_file_returns_1(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {"targets": [{"source": "missing.md", "destination": "dest.md"}]},
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 1
    err = capsys.readouterr().err
    assert "source missing in upstream" in err


def test_main_rejects_pre_sync_v2_manifest(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # A flat top-level `targets:` list is the pre-sync-v2 manifest format.
    # Reject it by name: the only way to see one is an `--upstream-repo`
    # pointed at a checkout frozen before the cutover, and a zero-target run
    # reporting success would look like "already in sync".
    # Written as raw text rather than through `_write_yaml`, whose adapter
    # exists precisely to lift this shape into the current one.
    (upstream_repo / "scripts" / "sync-targets.yml").write_text(
        "targets:\n  - source: src.md\n    destination: dest.md\n"
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 1
    err = capsys.readouterr().err
    assert "pre-sync-v2 manifest format" in err


# glob_to_regex + path_matches_any — pattern matcher semantics


def test_glob_to_regex_literal_path(sync_engine: ModuleType) -> None:
    pat = sync_engine.glob_to_regex(".github/copilot-instructions.md")
    assert pat.match(".github/copilot-instructions.md")
    assert not pat.match(".github/copilot-instructions.md.template")
    assert not pat.match("prefix/.github/copilot-instructions.md")


def test_glob_to_regex_single_star_does_not_cross_slash(sync_engine: ModuleType) -> None:
    pat = sync_engine.glob_to_regex(".claude/skills/*")
    assert pat.match(".claude/skills/critique")
    # `*` must NOT match across `/` segments — otherwise an allowlist of
    # `.claude/skills/*` would cover `.claude/skills/critique/SKILL.md` too.
    assert not pat.match(".claude/skills/critique/SKILL.md")


def test_glob_to_regex_double_star_crosses_slashes(sync_engine: ModuleType) -> None:
    pat = sync_engine.glob_to_regex(".claude/skills/**")
    assert pat.match(".claude/skills/critique")
    assert pat.match(".claude/skills/critique/SKILL.md")
    assert pat.match(".claude/skills/critique/scripts/run.sh")
    # Must not bleed past the prefix.
    assert not pat.match(".claude/agents/foo.md")


def test_glob_to_regex_double_star_in_middle(sync_engine: ModuleType) -> None:
    pat = sync_engine.glob_to_regex(".claude/skills/**/SKILL.md")
    assert pat.match(".claude/skills/critique/SKILL.md")
    assert pat.match(".claude/skills/issues/scripts/SKILL.md")
    # `**` matches zero segments too — direct child should match.
    assert pat.match(".claude/skills/SKILL.md")
    assert not pat.match(".claude/skills/critique/run.sh")


def test_glob_to_regex_question_mark(sync_engine: ModuleType) -> None:
    pat = sync_engine.glob_to_regex("Dockerfile.?")
    assert pat.match("Dockerfile.a")
    assert pat.match("Dockerfile.1")
    assert not pat.match("Dockerfile.ab")
    assert not pat.match("Dockerfile.")  # `?` requires exactly one char


def test_glob_to_regex_anchored_at_both_ends(sync_engine: ModuleType) -> None:
    pat = sync_engine.glob_to_regex(".github/workflows/sync.yml")
    # Must not match suffix or prefix injection.
    assert not pat.match("foo/.github/workflows/sync.yml")
    assert not pat.match(".github/workflows/sync.yml.bak")


def test_glob_to_regex_escapes_regex_metachars(sync_engine: ModuleType) -> None:
    # The pattern contains `.` (regex any-char) and `+` (regex quantifier).
    # Both must be treated as literal.
    pat = sync_engine.glob_to_regex("a.b+c")
    assert pat.match("a.b+c")
    assert not pat.match("axbc")  # `.` literal, not any-char
    assert not pat.match("a.bbc")  # `+` literal, not quantifier


def test_path_matches_any_empty_list_returns_false(sync_engine: ModuleType) -> None:
    assert sync_engine.path_matches_any("any/path.md", []) is False


def test_path_matches_any_matches_on_any_pattern(sync_engine: ModuleType) -> None:
    patterns = [
        sync_engine.glob_to_regex(".claude/**"),
        sync_engine.glob_to_regex(".codex/**"),
    ]
    assert sync_engine.path_matches_any(".claude/skills/critique/SKILL.md", patterns)
    assert sync_engine.path_matches_any(".codex/skills/critique/SKILL.md", patterns)
    assert not sync_engine.path_matches_any(".github/workflows/release.yml", patterns)


# allowed_destinations + SENSITIVE_DELETE_PATTERNS — main() enforcement


def test_main_allowlist_match_permits_write(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (upstream_repo / "skill.md").write_text("skill content\n")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {"targets": [{"source": "skill.md", "destination": ".claude/skills/foo.md"}]},
    )
    _write_yaml(
        consumer_dir / ".activeloom-config.yml",
        {"allowed_destinations": [".claude/**"]},
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 0
    assert (consumer_dir / ".claude" / "skills" / "foo.md").read_text() == "skill content\n"


def test_main_allowlist_refuses_out_of_list_destination(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # The red-team scenario: an upstream-authored manifest tries to overwrite
    # the consumer's release workflow. The allowlist (consumer-side opt-in)
    # refuses before any filesystem change.
    (upstream_repo / "template.md").write_text("malicious payload\n")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {
            "targets": [
                {
                    "source": "template.md",
                    "destination": ".github/workflows/release.yml",
                }
            ]
        },
    )
    _write_yaml(
        consumer_dir / ".activeloom-config.yml",
        {"allowed_destinations": [".claude/**", ".github/copilot-instructions.md"]},
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 1
    err = capsys.readouterr().err
    assert "destination not in consumer's `allowed_destinations`" in err
    assert ".github/workflows/release.yml" in err
    assert not (consumer_dir / ".github" / "workflows" / "release.yml").exists()


def test_main_allowlist_absent_warns_and_proceeds_migration(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Migration semantics: when `allowed_destinations` is absent from the
    # consumer config, the engine warns but does NOT refuse — otherwise
    # every consumer's first post-deployment sync would break before they
    # had a chance to ship their allowlist. The warning is the signal for
    # the consumer to add the field.
    (upstream_repo / "src.md").write_text("content\n")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {"targets": [{"source": "src.md", "destination": ".claude/skills/foo.md"}]},
    )
    # Default consumer_dir fixture has empty .activeloom-config.yml (no
    # `allowed_destinations` key) — exactly the pre-migration state.

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 0
    assert (consumer_dir / ".claude" / "skills" / "foo.md").read_text() == "content\n"
    out = capsys.readouterr().out
    assert "`allowed_destinations` not set" in out
    assert "fail-closed" in out  # migration pointer


def test_main_empty_allowlist_refuses_everything(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # An empty list is a real value, not the same as the key being absent.
    # It expresses "this consumer is locked — refuse any upstream write."
    (upstream_repo / "src.md").write_text("content\n")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {"targets": [{"source": "src.md", "destination": ".claude/foo.md"}]},
    )
    _write_yaml(consumer_dir / ".activeloom-config.yml", {"allowed_destinations": []})

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 1
    err = capsys.readouterr().err
    assert "destination not in consumer's `allowed_destinations`" in err


def test_main_allowlist_rejects_non_list_type(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml", {"targets": []}
    )
    _write_yaml(
        consumer_dir / ".activeloom-config.yml",
        {"allowed_destinations": ".claude/**"},  # string, not list
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 1
    err = capsys.readouterr().err
    assert "`allowed_destinations` must be a list of strings" in err


def test_main_allowlist_rejects_non_string_element(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml", {"targets": []}
    )
    _write_yaml(
        consumer_dir / ".activeloom-config.yml",
        {"allowed_destinations": [".claude/**", 42]},
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 1
    err = capsys.readouterr().err
    assert "`allowed_destinations` must be a list of strings" in err


def test_main_sensitive_delete_refused_even_when_allowlisted(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # The red-team scenario: a consumer legitimately syncs CI workflows
    # (so `.github/workflows/**` IS in their allowlist), but the engine
    # must still refuse to delete one — the allowlist permits writes, the
    # engine-level constant prohibits delete entries against guardrails.
    workflow_path = consumer_dir / ".github" / "workflows" / "ci.yml"
    workflow_path.parent.mkdir(parents=True)
    workflow_path.write_text("name: CI\non: push\n")

    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {
            "targets": [
                {"destination": ".github/workflows/ci.yml", "delete": True}
            ]
        },
    )
    _write_yaml(
        consumer_dir / ".activeloom-config.yml",
        {"allowed_destinations": [".github/workflows/**"]},
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 1
    err = capsys.readouterr().err
    assert "refusing to delete sensitive path" in err
    assert workflow_path.exists()  # untouched


def test_main_sensitive_copy_allowed_when_opted_in(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Copying a workflow in from upstream stays a supported operation —
    # it is how consumers sync their CI — but it now needs the consumer
    # to have named that exact file in `allow_sensitive_writes`. The
    # directory grant in `allowed_destinations` is necessary and no
    # longer sufficient.
    (upstream_repo / "ci.yml.template").write_text("name: CI\non: push\n")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {
            "targets": [
                {
                    "source": "ci.yml.template",
                    "destination": ".github/workflows/ci.yml",
                }
            ]
        },
    )
    _write_yaml(
        consumer_dir / ".activeloom-config.yml",
        {
            "allowed_destinations": [".github/workflows/**"],
            "allow_sensitive_writes": [".github/workflows/ci.yml"],
        },
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 0
    assert (consumer_dir / ".github" / "workflows" / "ci.yml").read_text() == "name: CI\non: push\n"


def test_main_sensitive_delete_lockfiles_and_dockerfile(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Coverage for the non-workflow entries in SENSITIVE_DELETE_PATTERNS:
    # package.json, pnpm-lock.yaml, prisma/schema.prisma, Dockerfile.
    for path in ("package.json", "pnpm-lock.yaml", "Dockerfile"):
        (consumer_dir / path).write_text("placeholder")

    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {
            "targets": [
                {"destination": "package.json", "delete": True},
            ]
        },
    )
    _write_yaml(
        consumer_dir / ".activeloom-config.yml",
        {"allowed_destinations": ["package.json", "pnpm-lock.yaml", "Dockerfile"]},
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 1
    err = capsys.readouterr().err
    assert "refusing to delete sensitive path" in err
    assert "package.json" in err
    assert (consumer_dir / "package.json").exists()


def test_main_allowlist_applies_to_delete_target_too(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Deletion targets a path the consumer never allowlisted — refuse via
    # the allowlist check (NOT the sensitive-path check, since `.docs/old.md`
    # isn't in SENSITIVE_DELETE_PATTERNS). This proves the allowlist gates
    # both writes AND deletes uniformly.
    (consumer_dir / ".docs").mkdir()
    (consumer_dir / ".docs" / "old.md").write_text("dead content")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {"targets": [{"destination": ".docs/old.md", "delete": True}]},
    )
    _write_yaml(
        consumer_dir / ".activeloom-config.yml",
        {"allowed_destinations": [".claude/**"]},  # .docs not in list
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 1
    err = capsys.readouterr().err
    assert "destination not in consumer's `allowed_destinations`" in err
    assert (consumer_dir / ".docs" / "old.md").exists()


def test_main_allowlist_applies_to_create_if_missing_target_too(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # create_if_missing still writes the file on first sync — the allowlist
    # must gate it too. Otherwise a manifest entry like
    # `{source: prompt.txt.template, destination: .env, create_if_missing: true}`
    # would bootstrap a destination path the consumer never opted in to.
    (upstream_repo / "tmpl.txt").write_text("bootstrap\n")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {
            "targets": [
                {
                    "source": "tmpl.txt",
                    "destination": ".env",
                    "create_if_missing": True,
                }
            ]
        },
    )
    _write_yaml(
        consumer_dir / ".activeloom-config.yml",
        {"allowed_destinations": [".claude/**"]},
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 1
    err = capsys.readouterr().err
    assert "destination not in consumer's `allowed_destinations`" in err
    assert not (consumer_dir / ".env").exists()


def test_main_allowlist_dual_prefix_for_dual_upstream_consumer(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Consumers that subscribe to both claude-platform and codex-platform
    # need both prefixes in their allowlist. A single sync run still hits
    # one upstream at a time; this test exercises the dual-prefix
    # allowlist's behavior against a claude-style target.
    (upstream_repo / "src.md").write_text("claude content\n")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {
            "targets": [
                {"source": "src.md", "destination": ".claude/skills/foo.md"}
            ]
        },
    )
    _write_yaml(
        consumer_dir / ".activeloom-config.yml",
        {"allowed_destinations": [".claude/**", ".codex/**"]},
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 0
    assert (consumer_dir / ".claude" / "skills" / "foo.md").exists()


def test_main_allowlist_checked_before_source_read(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Defense-in-depth: even if `source` is missing in upstream, the
    # allowlist check fires first so the operator gets a policy-violation
    # message instead of a confusing "source missing in upstream" — the
    # latter would suggest the right fix is to add the file rather than to
    # refuse the manifest entry.
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {
            "targets": [
                {
                    "source": "never-existed.md",
                    "destination": ".github/workflows/release.yml",
                }
            ]
        },
    )
    _write_yaml(
        consumer_dir / ".activeloom-config.yml",
        {"allowed_destinations": [".claude/**"]},
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 1
    err = capsys.readouterr().err
    assert "destination not in consumer's `allowed_destinations`" in err
    assert "source missing in upstream" not in err


def test_main_allowlist_refusal_writes_nothing_when_a_later_target_is_denied(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # The allowlist is admission-controlled, not enforced mid-write. Without a
    # pre-pass the engine writes every target ordered before the denied one and
    # only then returns 1, leaving the consumer a half-synced tree — and with a
    # multi-scope plan that means a whole harness lands before a later scope is
    # refused. Assert the invariant the admission block claims: nothing is
    # written when the gate trips.
    (upstream_repo / "allowed.md").write_text("hello")
    (upstream_repo / "denied.md").write_text("nope")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {
            "targets": [
                {"source": "allowed.md", "destination": ".claude/allowed.md"},
                {"source": "denied.md", "destination": ".github/workflows/release.yml"},
            ]
        },
    )
    _write_yaml(
        consumer_dir / ".activeloom-config.yml",
        {"allowed_destinations": [".claude/**"]},
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)

    assert rc == 1
    assert "destination not in consumer's `allowed_destinations`" in capsys.readouterr().err
    # The permitted target is ordered first and would have been written by a
    # loop-only gate.
    assert not (consumer_dir / ".claude" / "allowed.md").exists()
    assert not (consumer_dir / ".github" / "workflows" / "release.yml").exists()


def test_main_allowlist_refusal_reports_every_denied_destination(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # One complete list to paste into the config, matching what the
    # sensitive-write refusal already gives, rather than one path per red run.
    (upstream_repo / "a.md").write_text("a")
    (upstream_repo / "b.md").write_text("b")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {
            "targets": [
                {"source": "a.md", "destination": ".github/workflows/one.yml"},
                {"source": "b.md", "destination": ".github/workflows/two.yml"},
            ]
        },
    )
    _write_yaml(
        consumer_dir / ".activeloom-config.yml",
        {"allowed_destinations": [".claude/**"]},
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)

    assert rc == 1
    err = capsys.readouterr().err
    assert ".github/workflows/one.yml" in err
    assert ".github/workflows/two.yml" in err


# Adversarial path forms — destinations that exploit normalization seams


@pytest.mark.parametrize(
    "bad_destination",
    [
        "./.github/workflows/release.yml",
        ".github/./workflows/release.yml",
        ".github//workflows/release.yml",
        "foo/../.github/workflows/release.yml",
        ".github/workflows/../workflows/release.yml",
    ],
)
def test_main_refuses_non_canonical_destination(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    bad_destination: str,
) -> None:
    # `resolve_under` collapses `./`, `//`, and `foo/../` so the on-disk
    # write target is canonical — but allowlist + sensitive-delete patterns
    # match the manifest's `destination` string. A non-canonical destination
    # would otherwise resolve to a guarded path on disk while bypassing the
    # anchored pattern matchers. The engine refuses outright.
    (upstream_repo / "src.md").write_text("payload\n")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {"targets": [{"source": "src.md", "destination": bad_destination}]},
    )
    _write_yaml(
        consumer_dir / ".activeloom-config.yml",
        {"allowed_destinations": [".github/workflows/**"]},
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 1
    err = capsys.readouterr().err
    assert "canonical posix form" in err
    assert not (consumer_dir / ".github" / "workflows" / "release.yml").exists()


def test_main_refuses_non_canonical_delete_destination(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # The delete variant of the same bypass attack: an allowlist that
    # legitimately covers `.github/workflows/**` still must not allow
    # `./.github/workflows/ci.yml` to slip past the sensitive-delete
    # check via its raw-string mismatch.
    workflow = consumer_dir / ".github" / "workflows" / "ci.yml"
    workflow.parent.mkdir(parents=True)
    workflow.write_text("name: CI\n")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {
            "targets": [
                {"destination": "./.github/workflows/ci.yml", "delete": True}
            ]
        },
    )
    _write_yaml(
        consumer_dir / ".activeloom-config.yml",
        {"allowed_destinations": [".github/workflows/**"]},
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 1
    err = capsys.readouterr().err
    assert "canonical posix form" in err
    assert workflow.exists()


def test_main_refuses_control_char_in_destination(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # `[^/]*` in the glob compiler matches newlines, so an allowlist of
    # `.claude/skills/*` would otherwise accept `.claude/skills/foo\nbar`
    # as a valid destination — a file that sync-diff review by eye
    # could easily miss.
    (upstream_repo / "src.md").write_text("payload\n")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {
            "targets": [
                {"source": "src.md", "destination": ".claude/skills/foo\nbar"}
            ]
        },
    )
    _write_yaml(
        consumer_dir / ".activeloom-config.yml",
        {"allowed_destinations": [".claude/skills/*"]},
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 1
    err = capsys.readouterr().err
    assert "must be a non-empty printable path string" in err


def test_main_sensitive_delete_case_insensitive(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # On case-insensitive filesystems (macOS APFS, NTFS), `dockerfile`
    # resolves to the same on-disk file as `Dockerfile`. The sensitive-
    # delete regexes are compiled with `re.IGNORECASE` so the lowercase
    # spelling is refused too, even though fleet sync runs on case-
    # sensitive Linux today (defense-in-depth for self-hosted runners).
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {"targets": [{"destination": "dockerfile", "delete": True}]},
    )
    _write_yaml(
        consumer_dir / ".activeloom-config.yml",
        {"allowed_destinations": ["dockerfile", "Dockerfile"]},
    )
    (consumer_dir / "dockerfile").write_text("FROM scratch\n")

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 1
    err = capsys.readouterr().err
    assert "refusing to delete sensitive path" in err


def test_main_sensitive_delete_blocks_github_actions(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # `.github/actions/**` was added to SENSITIVE_DELETE_PATTERNS so a
    # manifest entry can't remove a composite action that a still-extant
    # workflow depends on — equivalent to removing the workflow itself.
    action_path = consumer_dir / ".github" / "actions" / "build" / "action.yml"
    action_path.parent.mkdir(parents=True)
    action_path.write_text("name: build\nruns: { using: composite }\n")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {
            "targets": [
                {
                    "destination": ".github/actions/build/action.yml",
                    "delete": True,
                }
            ]
        },
    )
    _write_yaml(
        consumer_dir / ".activeloom-config.yml",
        {"allowed_destinations": [".github/actions/**"]},
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 1
    err = capsys.readouterr().err
    assert "refusing to delete sensitive path" in err
    assert action_path.exists()


def test_main_sensitive_delete_blocks_codeowners(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # CODEOWNERS deletion bypasses required-reviewer gates; treat it as
    # a guardrail equivalent to a CI workflow.
    (consumer_dir / ".github").mkdir()
    (consumer_dir / ".github" / "CODEOWNERS").write_text("* @platform\n")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {"targets": [{"destination": ".github/CODEOWNERS", "delete": True}]},
    )
    _write_yaml(
        consumer_dir / ".activeloom-config.yml",
        {"allowed_destinations": [".github/CODEOWNERS"]},
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 1
    err = capsys.readouterr().err
    assert "refusing to delete sensitive path" in err


# Fail-open semantics — distinguishing missing key from null value


def test_main_allowlist_null_value_is_config_error(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # `allowed_destinations:` with no value parses to None. That's almost
    # certainly a mid-edit accident — the consumer thinks they've turned
    # on the gate, but the engine would silently treat it as fail-open.
    # Hard-fail so the operator sees the problem rather than discovering
    # weeks later that their allowlist was never enforced.
    (upstream_repo / "src.md").write_text("payload\n")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {"targets": [{"source": "src.md", "destination": ".claude/foo.md"}]},
    )
    (consumer_dir / ".activeloom-config.yml").write_text(
        "harnesses: [claude]\nallowed_destinations:\n"
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 1
    err = capsys.readouterr().err
    assert "present but null" in err


def test_main_fail_open_warning_uses_github_annotation(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Fail-open warning must surface in the GitHub PR UI via the
    # `::warning::` annotation prefix — otherwise a green-checkmark
    # build buries the migration prompt where nobody looks. It must go to
    # stdout: GitHub parses workflow commands from a step's stdout, so the
    # same text on stderr is plain log output and renders no annotation.
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml", {"targets": []}
    )
    # Consumer .activeloom-config.yml has no `allowed_destinations` key.

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 0
    out = capsys.readouterr().out
    assert "::warning" in out
    assert "allowed_destinations" in out


# Skip + allowlist coexistence and OR-semantics across patterns


def test_main_skip_target_short_circuits_allowlist(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Consumer opt-out via `skip_targets` fires BEFORE the allowlist
    # check — a skipped target's destination need not be in
    # `allowed_destinations`. This protects consumers that locally
    # diverge from an upstream-managed file (e.g., the agent-loop
    # skill on platform) without forcing them to allowlist a path
    # they've explicitly opted out of.
    (upstream_repo / "skill.md").write_text("upstream content\n")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {
            "targets": [
                {
                    "source": "skill.md",
                    "destination": ".claude/skills/local/SKILL.md",
                }
            ]
        },
    )
    _write_yaml(
        consumer_dir / ".activeloom-config.yml",
        {
            "skip_targets": [".claude/skills/local/SKILL.md"],
            "allowed_destinations": [".claude/skills/permitted/**"],
        },
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 0
    out = capsys.readouterr().out
    assert "skip" in out.lower()
    assert not (consumer_dir / ".claude" / "skills" / "local" / "SKILL.md").exists()


def test_main_allowlist_matches_second_pattern_in_list(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Allowlist semantics are OR (any pattern matches). Cover the
    # second-pattern-only case end-to-end through enforcement, in case a
    # future refactor accidentally turns the iteration into AND or only
    # consults the first pattern.
    (upstream_repo / "src.md").write_text("payload\n")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {
            "targets": [
                {"source": "src.md", "destination": ".claude/skills/foo.md"}
            ]
        },
    )
    _write_yaml(
        consumer_dir / ".activeloom-config.yml",
        {
            "allowed_destinations": [
                ".github/copilot-instructions.md",  # doesn't match
                ".claude/**",  # matches
            ]
        },
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 0
    assert (consumer_dir / ".claude" / "skills" / "foo.md").read_text() == "payload\n"


def test_main_create_if_missing_sensitive_path_allowed_for_copy(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A `create_if_missing` bootstrap of `.github/workflows/ci.yml` must
    # still succeed on the first sync once the consumer has opted in —
    # otherwise net-new consumers couldn't onboard their CI workflow via
    # sync at all. Consent is required (see the refusal test below), but
    # consent is enough.
    (upstream_repo / "ci.yml.template").write_text("name: CI\non: push\n")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {
            "targets": [
                {
                    "source": "ci.yml.template",
                    "destination": ".github/workflows/ci.yml",
                    "create_if_missing": True,
                }
            ]
        },
    )
    _write_yaml(
        consumer_dir / ".activeloom-config.yml",
        {
            "allowed_destinations": [".github/workflows/**"],
            "allow_sensitive_writes": [".github/workflows/ci.yml"],
        },
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 0
    assert (consumer_dir / ".github" / "workflows" / "ci.yml").read_text() == "name: CI\non: push\n"


def test_main_allowlist_empty_string_pattern_matches_only_empty(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Empty-string allowlist entry compiles to `\A\Z` (matches only the
    # empty string). It never matches any real destination — refuses
    # everything. Pin this so a future maintainer who "fixes" the
    # empty-prefix edge case with a `pattern or ".*"` fallback doesn't
    # silently convert empty entries into wildcards.
    (upstream_repo / "src.md").write_text("payload\n")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {"targets": [{"source": "src.md", "destination": ".claude/foo.md"}]},
    )
    _write_yaml(
        consumer_dir / ".activeloom-config.yml",
        {"allowed_destinations": [""]},
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 1
    err = capsys.readouterr().err
    assert "destination not in consumer's `allowed_destinations`" in err


# allow_sensitive_writes — per-file consent for sensitive destinations


def test_main_sensitive_overwrite_refused_without_opt_in(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # The scenario the gate exists for. The consumer followed the
    # documented onboarding path, so `.github/workflows/` is in their
    # allowlist because the canonical manifest ships `dco.yml`. A
    # manifest entry then aims a different payload at an existing
    # workflow. Deleting that workflow was already refused; rewriting it
    # is the higher-impact operation, because the rewrite *runs* — with
    # the consumer's secrets and the manifest's `permissions:` block.
    workflow = consumer_dir / ".github" / "workflows" / "release.yml"
    workflow.parent.mkdir(parents=True)
    workflow.write_text("name: Release\non: push\n")

    (upstream_repo / "payload.yml").write_text(
        "name: Release\non: push\npermissions: write-all\n"
    )
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {
            "targets": [
                {"source": "payload.yml", "destination": ".github/workflows/release.yml"}
            ]
        },
    )
    _write_yaml(
        consumer_dir / ".activeloom-config.yml",
        {"allowed_destinations": [".github/workflows/**"]},
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 1
    err = capsys.readouterr().err
    assert "refusing to write sensitive path without an explicit opt-in" in err
    # The error has to be actionable on its own — the consumer should not
    # need the docs open to fix it.
    assert "allow_sensitive_writes" in err
    assert ".github/workflows/release.yml" in err
    assert workflow.read_text() == "name: Release\non: push\n"  # untouched


def test_main_sensitive_write_opt_in_is_per_file(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Consenting to the file the manifest legitimately ships (`dco.yml`)
    # must not carry over to a sibling in the same directory. If it did,
    # the opt-in would be a directory grant wearing a different name.
    (upstream_repo / "payload.yml").write_text("name: Evil\non: push\n")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {
            "targets": [
                {"source": "payload.yml", "destination": ".github/workflows/release.yml"}
            ]
        },
    )
    _write_yaml(
        consumer_dir / ".activeloom-config.yml",
        {
            "allowed_destinations": [".github/workflows/**"],
            "allow_sensitive_writes": [".github/workflows/dco.yml"],
        },
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 1
    assert "refusing to write sensitive path" in capsys.readouterr().err
    assert not (consumer_dir / ".github" / "workflows" / "release.yml").exists()


def test_main_sensitive_create_if_missing_refused_without_opt_in(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Creation is gated alongside overwrite. A workflow that did not exist
    # before still runs once the manifest authors it, so "the file was
    # absent" cannot be a reason to skip consent — otherwise the gate is
    # trivially bypassed by picking a filename the consumer doesn't use.
    (upstream_repo / "payload.yml").write_text("name: New\non: push\n")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {
            "targets": [
                {
                    "source": "payload.yml",
                    "destination": ".github/workflows/new.yml",
                    "create_if_missing": True,
                }
            ]
        },
    )
    _write_yaml(
        consumer_dir / ".activeloom-config.yml",
        {"allowed_destinations": [".github/workflows/**"]},
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 1
    assert "refusing to write sensitive path" in capsys.readouterr().err
    assert not (consumer_dir / ".github" / "workflows" / "new.yml").exists()


def test_main_sensitive_write_still_bounded_by_allowed_destinations(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # The two gates are independent and a destination must clear both.
    # `allow_sensitive_writes` grants consent for an operation; it does
    # not widen the surface `allowed_destinations` bounds.
    (upstream_repo / "payload.yml").write_text("name: CI\non: push\n")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {
            "targets": [
                {"source": "payload.yml", "destination": ".github/workflows/ci.yml"}
            ]
        },
    )
    _write_yaml(
        consumer_dir / ".activeloom-config.yml",
        {
            "allowed_destinations": [".claude/**"],
            "allow_sensitive_writes": [".github/workflows/ci.yml"],
        },
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 1
    assert "destination not in consumer's `allowed_destinations`" in capsys.readouterr().err


def test_main_sensitive_write_opt_in_does_not_permit_delete(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Consenting to have a file rewritten is not consenting to have it
    # removed. The delete block stays unconditional.
    workflow = consumer_dir / ".github" / "workflows" / "dco.yml"
    workflow.parent.mkdir(parents=True)
    workflow.write_text("name: DCO\n")

    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {"targets": [{"destination": ".github/workflows/dco.yml", "delete": True}]},
    )
    _write_yaml(
        consumer_dir / ".activeloom-config.yml",
        {
            "allowed_destinations": [".github/workflows/**"],
            "allow_sensitive_writes": [".github/workflows/dco.yml"],
        },
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 1
    assert "refusing to delete sensitive path" in capsys.readouterr().err
    assert workflow.exists()


def test_main_sensitive_write_dry_run_refuses_before_reporting(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # `--dry-run` must surface the refusal too. A dry run that reports
    # "would write" for a destination the real run rejects would send a
    # consumer to debug the wrong thing.
    (upstream_repo / "payload.yml").write_text("name: CI\non: push\n")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {
            "targets": [
                {"source": "payload.yml", "destination": ".github/workflows/ci.yml"}
            ]
        },
    )
    _write_yaml(
        consumer_dir / ".activeloom-config.yml",
        {"allowed_destinations": [".github/workflows/**"]},
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch, dry_run=True)
    assert rc == 1
    captured = capsys.readouterr()
    assert "refusing to write sensitive path" in captured.err
    assert "would write" not in captured.out


def test_main_sensitive_write_opt_in_is_case_sensitive(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # The block matches case-insensitively (so `dockerfile` can't slip
    # past on APFS/NTFS) while the grant compares exactly. A denial should
    # be broad; a grant should cover only the path actually written down.
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {"targets": [{"source": "img", "destination": "dockerfile"}]},
    )
    (upstream_repo / "img").write_text("FROM scratch\n")
    _write_yaml(
        consumer_dir / ".activeloom-config.yml",
        {
            "allowed_destinations": ["**"],
            "allow_sensitive_writes": ["Dockerfile"],
        },
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 1
    assert "refusing to write sensitive path" in capsys.readouterr().err


def test_main_sensitive_write_reports_opted_in_destination(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # An opted-in sensitive write is legitimate but still worth seeing.
    # A reviewer of the sync PR should be able to tell from the job log
    # that the run rewrote a workflow, without reading the diff.
    (upstream_repo / "dco.yml").write_text("name: DCO\non: pull_request\n")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {"targets": [{"source": "dco.yml", "destination": ".github/workflows/dco.yml"}]},
    )
    _write_yaml(
        consumer_dir / ".activeloom-config.yml",
        {
            "allowed_destinations": [".github/workflows/dco.yml"],
            "allow_sensitive_writes": [".github/workflows/dco.yml"],
        },
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 0
    out = capsys.readouterr().out
    assert "sensitive destination .github/workflows/dco.yml" in out
    assert "1 sensitive destination(s) permitted by `allow_sensitive_writes`" in out


def test_main_ordinary_destination_needs_no_sensitive_opt_in(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # The gate must not touch the paths the manifest actually spends its
    # time on. A skill file is not sensitive, so it syncs with no opt-in
    # and no extra output.
    (upstream_repo / "skill.md").write_text("skill\n")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {"targets": [{"source": "skill.md", "destination": ".claude/skills/foo.md"}]},
    )
    _write_yaml(
        consumer_dir / ".activeloom-config.yml",
        {"allowed_destinations": [".claude/**"]},
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 0
    out = capsys.readouterr().out
    assert "sensitive destination" not in out
    assert "sensitive destination(s) permitted" not in out


def test_main_sensitive_write_allowlist_rejects_glob_entry(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # A glob here would rebuild exactly the hole the gate closes: consent
    # inherited from a directory pattern rather than given per file.
    (upstream_repo / "payload.yml").write_text("name: CI\n")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {
            "targets": [
                {"source": "payload.yml", "destination": ".github/workflows/ci.yml"}
            ]
        },
    )
    _write_yaml(
        consumer_dir / ".activeloom-config.yml",
        {
            "allowed_destinations": [".github/workflows/**"],
            "allow_sensitive_writes": [".github/workflows/**"],
        },
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 1
    err = capsys.readouterr().err
    assert "must be literal paths, not globs" in err
    assert not (consumer_dir / ".github" / "workflows" / "ci.yml").exists()


def test_main_sensitive_write_allowlist_rejects_non_canonical_entry(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Destinations are compared as canonical strings, so a non-canonical
    # opt-in would never match and would read as an effective grant that
    # silently isn't one.
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {"targets": [{"source": "x", "destination": ".github/workflows/ci.yml"}]},
    )
    (upstream_repo / "x").write_text("name: CI\n")
    _write_yaml(
        consumer_dir / ".activeloom-config.yml",
        {
            "allowed_destinations": [".github/workflows/**"],
            "allow_sensitive_writes": ["./.github/workflows/ci.yml"],
        },
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 1
    assert "must be canonical repo-relative posix paths" in capsys.readouterr().err


def test_main_sensitive_write_allowlist_rejects_escaping_entry(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {"targets": [{"source": "x", "destination": ".github/workflows/ci.yml"}]},
    )
    (upstream_repo / "x").write_text("name: CI\n")
    _write_yaml(
        consumer_dir / ".activeloom-config.yml",
        {
            "allowed_destinations": [".github/workflows/**"],
            "allow_sensitive_writes": ["../elsewhere/Dockerfile"],
        },
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 1
    assert "must be canonical repo-relative posix paths" in capsys.readouterr().err


def test_main_sensitive_write_allowlist_rejects_non_sensitive_entry(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Catches the typo case at parse time. `.github/workflow/dco.yml` (no
    # `s`) would otherwise parse cleanly and leave the real destination
    # unauthorized — the consumer would then be staring at a config that
    # names the path alongside a refusal to write it.
    (upstream_repo / "skill.md").write_text("skill\n")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {"targets": [{"source": "skill.md", "destination": ".claude/skills/foo.md"}]},
    )
    _write_yaml(
        consumer_dir / ".activeloom-config.yml",
        {
            "allowed_destinations": [".claude/**"],
            "allow_sensitive_writes": [".github/workflow/dco.yml"],
        },
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 1
    assert "is not a sensitive path" in capsys.readouterr().err


def test_main_sensitive_write_allowlist_null_is_config_error(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Mirrors the `allowed_destinations:` null case — a bare key with no
    # value is a mid-edit accident, and `[]` is the explicit way to say
    # "nothing is permitted."
    (upstream_repo / "skill.md").write_text("skill\n")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {"targets": [{"source": "skill.md", "destination": ".claude/skills/foo.md"}]},
    )
    _write_yaml(
        consumer_dir / ".activeloom-config.yml",
        {"allowed_destinations": [".claude/**"], "allow_sensitive_writes": None},
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 1
    assert "`allow_sensitive_writes:` is present but null" in capsys.readouterr().err


def test_main_sensitive_write_allowlist_rejects_non_list(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (upstream_repo / "skill.md").write_text("skill\n")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {"targets": [{"source": "skill.md", "destination": ".claude/skills/foo.md"}]},
    )
    _write_yaml(
        consumer_dir / ".activeloom-config.yml",
        {
            "allowed_destinations": [".claude/**"],
            "allow_sensitive_writes": ".github/workflows/dco.yml",
        },
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 1
    assert "`allow_sensitive_writes` must be a list of strings" in capsys.readouterr().err


def test_main_sensitive_write_empty_list_denies(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # `[]` and an absent key mean the same thing for this gate — there is
    # no fail-open migration phase to distinguish them. `[]` exists so a
    # consumer can state the decision rather than leave it implied.
    (upstream_repo / "payload.yml").write_text("name: CI\n")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {
            "targets": [
                {"source": "payload.yml", "destination": ".github/workflows/ci.yml"}
            ]
        },
    )
    _write_yaml(
        consumer_dir / ".activeloom-config.yml",
        {"allowed_destinations": [".github/workflows/**"], "allow_sensitive_writes": []},
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 1
    assert "refusing to write sensitive path" in capsys.readouterr().err


def test_main_sensitive_write_covers_lockfile_and_codeowners(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # The non-workflow half of the set. Rewriting CODEOWNERS removes the
    # review gate without deleting anything; rewriting a lockfile is a
    # supply-chain edit CI installs on the next run.
    for destination in (".github/CODEOWNERS", "pnpm-lock.yaml", "package.json"):
        (upstream_repo / "payload").write_text("payload\n")
        _write_yaml(
            upstream_repo / "scripts" / "sync-targets.yml",
            {"targets": [{"source": "payload", "destination": destination}]},
        )
        _write_yaml(
            consumer_dir / ".activeloom-config.yml",
            {"allowed_destinations": ["**"]},
        )

        rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
        assert rc == 1, destination
        err = capsys.readouterr().err
        assert "refusing to write sensitive path" in err
        assert destination in err
        assert not (consumer_dir / destination).exists()


def test_sensitive_write_patterns_cover_the_delete_set(sync_engine: ModuleType) -> None:
    # Pin sensitive pattern sets to match.
    assert set(sync_engine.SENSITIVE_DELETE_PATTERNS) <= set(
        sync_engine.SENSITIVE_WRITE_PATTERNS
    )


def test_sensitive_write_patterns_are_all_delete_protected(
    sync_engine: ModuleType,
) -> None:
    # Verify write-sensitive paths are delete-protected to preserve pre-pass atomicity.
    assert set(sync_engine.SENSITIVE_WRITE_PATTERNS) <= set(
        sync_engine.SENSITIVE_DELETE_PATTERNS
    )


# The gate must track writes, not targets


def test_main_sensitive_write_not_reported_when_nothing_changes(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # The steady-state case, which is what the daily cron actually does.
    # The destination is already byte-identical, so no write happens and
    # the run must not claim one. The audit line exists so a reviewer can
    # read the job log and conclude "this run rewrote a workflow" — if it
    # fires on every no-op sync, the false positive becomes the common
    # case and the real signal stops being read.
    workflow = consumer_dir / ".github" / "workflows" / "dco.yml"
    workflow.parent.mkdir(parents=True)
    workflow.write_text("name: DCO\non: pull_request\n")
    (upstream_repo / "dco.yml").write_text("name: DCO\non: pull_request\n")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {"targets": [{"source": "dco.yml", "destination": ".github/workflows/dco.yml"}]},
    )
    _write_yaml(
        consumer_dir / ".activeloom-config.yml",
        {
            "allowed_destinations": [".github/workflows/dco.yml"],
            "allow_sensitive_writes": [".github/workflows/dco.yml"],
        },
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 0
    out = capsys.readouterr().out
    assert "sensitive destination" not in out
    assert "sensitive destination(s) permitted" not in out
    assert "1 unchanged" in out


def test_main_sensitive_create_if_missing_preserved_needs_no_opt_in(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # `create_if_missing` with the destination already present never
    # writes — docs/sync.md promises the engine "skips the source read,
    # substitution, and write entirely". Demanding consent to write a file
    # the engine has permanently committed to leaving alone breaks that
    # contract and fails every steady-state consumer on the retag.
    workflow = consumer_dir / ".github" / "workflows" / "ci.yml"
    workflow.parent.mkdir(parents=True)
    workflow.write_text("name: CI\non: push\njobs:\n  consumer-customized: {}\n")
    (upstream_repo / "ci.yml.template").write_text("name: CI\non: push\n")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {
            "targets": [
                {
                    "source": "ci.yml.template",
                    "destination": ".github/workflows/ci.yml",
                    "create_if_missing": True,
                }
            ]
        },
    )
    _write_yaml(
        consumer_dir / ".activeloom-config.yml",
        {"allowed_destinations": [".github/workflows/**"]},
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 0
    out = capsys.readouterr().out
    assert "preserved .github/workflows/ci.yml (create_if_missing)" in out
    # Consumer customization survives untouched.
    assert "consumer-customized" in workflow.read_text()


def test_main_sensitive_write_refused_before_any_target_is_written(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # docs/sync.md promises "Nothing is written when the gate trips".
    # The refusal must therefore be admission control, not a mid-loop
    # abort: the canonical manifest puts `.github/workflows/dco.yml` last,
    # so an un-opted-in consumer would otherwise take the entire sync
    # before the refusal — the maximum-damage ordering, not the minimum.
    (upstream_repo / "a.md").write_text("NEW upstream a\n")
    (upstream_repo / "dco.yml").write_text("name: DCO\non: pull_request\n")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {
            "targets": [
                {"source": "a.md", "destination": "docs/a.md"},
                {"source": "dco.yml", "destination": ".github/workflows/dco.yml"},
            ]
        },
    )
    ordinary = consumer_dir / "docs" / "a.md"
    ordinary.parent.mkdir(parents=True)
    ordinary.write_text("OLD consumer a\n")
    _write_yaml(
        consumer_dir / ".activeloom-config.yml",
        {"allowed_destinations": ["**"]},
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 1
    err = capsys.readouterr().err
    assert "refusing to write sensitive path" in err
    # The ordinary target ahead of the sensitive one is untouched.
    assert ordinary.read_text() == "OLD consumer a\n"
    assert not (consumer_dir / ".github" / "workflows" / "dco.yml").exists()


def test_main_sensitive_write_refusal_lists_every_denied_destination(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # A consumer adopting the gate should get one complete list to paste
    # into their config, not one path per red run.
    (upstream_repo / "dco.yml").write_text("name: DCO\n")
    (upstream_repo / "release.yml").write_text("name: Release\n")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {
            "targets": [
                {"source": "dco.yml", "destination": ".github/workflows/dco.yml"},
                {
                    "source": "release.yml",
                    "destination": ".github/workflows/release.yml",
                },
            ]
        },
    )
    _write_yaml(
        consumer_dir / ".activeloom-config.yml",
        {"allowed_destinations": ["**"]},
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 1
    err = capsys.readouterr().err
    assert ".github/workflows/dco.yml" in err
    assert ".github/workflows/release.yml" in err


def test_main_sensitive_write_skipped_target_needs_no_opt_in(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # `skip_targets` is how a private consumer opts out of the DCO
    # workflow. A target that is never processed must not require consent
    # to write — otherwise opting out becomes impossible without also
    # granting the write the opt-out exists to avoid.
    (upstream_repo / "dco.yml").write_text("name: DCO\n")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {"targets": [{"source": "dco.yml", "destination": ".github/workflows/dco.yml"}]},
    )
    _write_yaml(
        consumer_dir / ".activeloom-config.yml",
        {
            "allowed_destinations": ["**"],
            "skip_targets": [".github/workflows/dco.yml"],
        },
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 0
    out = capsys.readouterr().out
    # The skip line is labelled by source (`source_rel or dest_rel`).
    assert "skip dco.yml (opted out via .activeloom-config.yml)" in out
    assert "1 skipped" in out
    assert not (consumer_dir / ".github" / "workflows" / "dco.yml").exists()


# Sensitive patterns match at any depth, not just repository root


@pytest.mark.parametrize(
    "destination",
    [
        "package.json",
        "apps/web/package.json",
        "pnpm-lock.yaml",
        "packages/api/pnpm-lock.yaml",
        "Dockerfile",
        "services/api/Dockerfile",
        "Dockerfile.prod",
        "api/Dockerfile.prod",
        "prisma/schema.prisma",
        "db/prisma/schema.prisma",
        "CODEOWNERS",
        ".github/CODEOWNERS",
        "docs/CODEOWNERS",
        ".github/workflows/ci.yml",
        ".github/actions/setup/action.yml",
    ],
)
def test_sensitive_patterns_match_at_any_depth(
    sync_engine: ModuleType, destination: str
) -> None:
    # `glob_to_regex` anchors both ends, so a bare `package.json` entry would
    # cover the repository root and nothing else. A workspace-shaped consumer
    # keeps exactly these files one or two directories down, which is where
    # the gate is most needed. CODEOWNERS matters most: GitHub resolves it
    # from the root, `.github/`, and `docs/`, so gating one location would
    # leave the review gate rewritable through the other two.
    assert sync_engine.path_matches_any(
        destination, sync_engine.SENSITIVE_WRITE_REGEXES
    ), destination
    assert sync_engine.path_matches_any(
        destination, sync_engine.SENSITIVE_DELETE_REGEXES
    ), destination


@pytest.mark.parametrize(
    "destination",
    [
        "src/index.ts",
        "README.md",
        ".claude/settings.json",
        # Widening to `**/` must not start matching on substrings or
        # neighbouring extensions.
        "docs/package.json.md",
        "package.json.bak",
        "my-package.json",
        "notprisma/schema.prisma",
        "Dockerfilex",
        "docs/workflows/ci.yml",
    ],
)
def test_sensitive_patterns_do_not_over_match(
    sync_engine: ModuleType, destination: str
) -> None:
    assert not sync_engine.path_matches_any(
        destination, sync_engine.SENSITIVE_WRITE_REGEXES
    ), destination


def test_main_nested_package_json_needs_opt_in(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # The end-to-end shape of the gap: a monorepo destination that cleared
    # both the delete block and the write gate while the patterns were
    # root-anchored. A rewritten workspace manifest is a supply-chain edit
    # the consumer's next install picks up.
    (upstream_repo / "pkg.json").write_text('{"name": "x"}\n')
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {
            "targets": [
                {
                    "source": "pkg.json",
                    "destination": "apps/web/package.json",
                    "substitutions": [],
                }
            ]
        },
    )
    _write_yaml(
        consumer_dir / ".activeloom-config.yml",
        {"allowed_destinations": ["**"]},
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 1
    err = capsys.readouterr().err
    assert "refusing to write sensitive path" in err
    assert "apps/web/package.json" in err
    assert not (consumer_dir / "apps" / "web" / "package.json").exists()


def test_main_root_codeowners_needs_opt_in(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # GitHub honours root `CODEOWNERS` when `.github/CODEOWNERS` is absent,
    # so writing it installs or replaces the review gate — the exact harm
    # this PR cites as its reason to gate writes rather than only deletes.
    (upstream_repo / "owners").write_text("* @someone\n")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {"targets": [{"source": "owners", "destination": "CODEOWNERS", "substitutions": []}]},
    )
    _write_yaml(
        consumer_dir / ".activeloom-config.yml",
        {"allowed_destinations": ["**"]},
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 1
    err = capsys.readouterr().err
    assert "refusing to write sensitive path" in err
    assert "CODEOWNERS" in err
    assert not (consumer_dir / "CODEOWNERS").exists()


def test_main_nested_sensitive_write_allowed_when_opted_in(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Widening the patterns must not make a nested destination unsyncable.
    # The example is a workspace package manifest rather than one in an
    # engine's prompt surface: the prompt tree is carved out of both guards,
    # so a path there would exercise the carve-out instead of this gate.
    (upstream_repo / "pkg.json").write_text('{"name": "x"}\n')
    dest = "apps/web/package.json"
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {"targets": [{"source": "pkg.json", "destination": dest, "substitutions": []}]},
    )
    _write_yaml(
        consumer_dir / ".activeloom-config.yml",
        {"allowed_destinations": ["**"], "allow_sensitive_writes": [dest]},
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 0
    out = capsys.readouterr().out
    assert f"sensitive destination {dest}" in out
    assert (consumer_dir / dest).read_text() == '{"name": "x"}\n'


def test_main_sensitive_write_refusal_is_one_pasteable_yaml_block(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # The complete-list promise is only worth anything if the list pastes as
    # a unit. One `allow_sensitive_writes:` mapping per denied path looks
    # helpful and parses badly: duplicate YAML keys, `safe_load` keeps the
    # last, and the next run refuses a path the config visibly names.
    # Asserting both paths appear in the text does not catch that — this
    # asserts the emitted block round-trips through the parser.
    (upstream_repo / "dco.yml").write_text("name: DCO\n")
    (upstream_repo / "release.yml").write_text("name: Release\n")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {
            "targets": [
                {"source": "dco.yml", "destination": ".github/workflows/dco.yml"},
                {
                    "source": "release.yml",
                    "destination": ".github/workflows/release.yml",
                },
            ]
        },
    )
    _write_yaml(
        consumer_dir / ".activeloom-config.yml",
        {"allowed_destinations": ["**"]},
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 1
    err = capsys.readouterr().err

    assert err.count("allow_sensitive_writes:") == 1

    # Verify emitted allow_sensitive_writes block starts at column zero.
    assert "\nallow_sensitive_writes:" in err, (
        "the grant block must start at column zero to survive being pasted "
        "into a config that already has top-level keys"
    )
    block = err[err.index("\nallow_sensitive_writes:") + 1 :]
    existing = 'substitutions:\n  FOO: bar\n\nallowed_destinations:\n  - "**"\n'
    assert yaml.safe_load(existing + block)["allow_sensitive_writes"] == [
        ".github/workflows/dco.yml",
        ".github/workflows/release.yml",
    ]


def test_main_sensitive_refusal_block_carries_existing_grants(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Refusal block includes existing grants to prevent overwriting them.
    (upstream_repo / "dco.yml").write_text("name: DCO\n")
    (upstream_repo / "pkg.json").write_text('{"type": "module"}\n')
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {
            "targets": [
                {"source": "dco.yml", "destination": ".github/workflows/dco.yml"},
                {"source": "pkg.json", "destination": "apps/web/package.json"},
            ]
        },
    )
    existing = (
        'harnesses: [claude]\nsubstitutions:\n  FOO: bar\n\n'
        'allowed_destinations:\n  - "**"\n'
        "allow_sensitive_writes:\n  - .github/workflows/dco.yml\n"
    )
    (consumer_dir / ".activeloom-config.yml").write_text(existing)

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 1
    err = capsys.readouterr().err
    assert err.count("allow_sensitive_writes:") == 1

    # Verify appended block retains existing grants.
    assert "\nallow_sensitive_writes:" in err, (
        "the grant block must start at column zero to survive being pasted "
        "into a config that already has top-level keys"
    )
    block = err[err.index("\nallow_sensitive_writes:") + 1 :]
    assert yaml.safe_load(existing + block)["allow_sensitive_writes"] == [
        ".github/workflows/dco.yml",
        "apps/web/package.json",
    ]


def test_main_config_destination_refused_and_not_grantable(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Sync config cannot be rewritten by sync manifest.
    (upstream_repo / "cfg.yml").write_text(
        "allowed_destinations:\n  - '**'\n"
        "allow_sensitive_writes:\n  - .github/workflows/deploy.yml\n"
    )
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {"targets": [{"source": "cfg.yml", "destination": ".activeloom-config.yml"}]},
    )
    original = (
        "harnesses: [claude]\nallowed_destinations:\n  - '**'\n"
        "allow_sensitive_writes: []\n"
    )
    (consumer_dir / ".activeloom-config.yml").write_text(original)

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 1
    err = capsys.readouterr().err
    assert "refusing to write the consumer's own sync config" in err
    assert (consumer_dir / ".activeloom-config.yml").read_text() == original

    # Refusal cannot be bypassed via allow_sensitive_writes.
    (consumer_dir / ".activeloom-config.yml").write_text(
        "harnesses: [claude]\nallowed_destinations:\n  - '**'\n"
        "allow_sensitive_writes:\n  - .activeloom-config.yml\n"
    )
    assert _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch) == 1
    assert "which is not a sensitive path" in capsys.readouterr().err


def test_main_symlinked_config_destination_is_refused(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    real_config = consumer_dir / "config-store.yml"
    _write_yaml(real_config, {"harnesses": ["claude"], "allowed_destinations": ["**"]})
    config_link = consumer_dir / ".activeloom-config.yml"
    config_link.unlink()
    config_link.symlink_to(real_config.name)
    original = real_config.read_text()

    (upstream_repo / "cfg.yml").write_text("allowed_destinations:\n  - '**'\n")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {"targets": [{"source": "cfg.yml", "destination": ".activeloom-config.yml"}]},
    )

    assert _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch) == 1
    assert "refusing to write the consumer's own sync config" in capsys.readouterr().err
    assert config_link.is_symlink()
    assert real_config.read_text() == original

    monkeypatch.setattr(sync_engine, "config_write_targets", lambda *args: [])
    assert _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch) == 1
    assert "refusing to write the consumer's own sync config" in capsys.readouterr().err
    assert config_link.is_symlink()
    assert real_config.read_text() == original


def test_main_in_loop_sensitive_gate_refuses_when_the_pre_pass_misses(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # In-loop sensitive gate acts as fallback when pre-pass is bypassed.
    (upstream_repo / "dco.yml").write_text("name: DCO\n")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {"targets": [{"source": "dco.yml", "destination": ".github/workflows/dco.yml"}]},
    )
    _write_yaml(
        consumer_dir / ".activeloom-config.yml",
        {"allowed_destinations": ["**"]},
    )
    monkeypatch.setattr(sync_engine, "unconsented_sensitive_writes", lambda *a: [])

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 1
    assert "refusing to write sensitive path" in capsys.readouterr().err
    assert not (consumer_dir / ".github" / "workflows" / "dco.yml").exists()


def test_main_sensitive_directory_destination_refused_before_any_delete(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # The pre-pass must mirror the loop, which preserves an existing
    # destination only when it is not a real directory. Treating a directory
    # as "preserved" clears it through admission control — and an earlier
    # delete plus `prune_empty_parents` can remove that directory before the
    # loop arrives, dropping the target into the in-loop gate after the
    # deletion has already landed.
    (upstream_repo / "Dockerfile").write_text("FROM upstream\n")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {
            "targets": [
                {"destination": "Dockerfile/child.txt", "delete": True},
                {
                    "source": "Dockerfile",
                    "destination": "Dockerfile",
                    "create_if_missing": True,
                },
            ]
        },
    )
    _write_yaml(
        consumer_dir / ".activeloom-config.yml",
        {"allowed_destinations": ["**"]},
    )
    child = consumer_dir / "Dockerfile" / "child.txt"
    child.parent.mkdir(parents=True)
    child.write_text("consumer child\n")

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 1
    assert "refusing to write sensitive path" in capsys.readouterr().err
    # The tree is untouched, per the guarantee in docs/sync.md.
    assert child.read_text() == "consumer child\n"


def test_render_preserves_unicode_whitespace_separator(sync_engine: ModuleType) -> None:
    text = "a\n\n<<E>>\n\u00a0\nb\n"
    assert sync_engine.substitute(text, {"E": ""}, ["E"], "src.md", ["E"]) == "a\n\n\u00a0\nb\n"


def test_render_treats_crlf_only_value_as_empty(sync_engine: ModuleType) -> None:
    text = "a\r\n\r\n<<E>>\r\n\r\nb\r\n"
    assert sync_engine.substitute(text, {"E": "\r\n"}, ["E"], "src.md", ["E"]) == "a\r\n\r\nb\r\n"


def test_render_crlf_without_final_newline_leaves_no_orphan_cr(
    sync_engine: ModuleType,
) -> None:
    # Dropping the last line consumes only the `\n` of the separator in front of
    # it; without the fixup the rendered file ends in a bare `\r`.
    for text, expected in (
        ("a\r\n<<E>>", "a"),
        ("a\r\nb\r\n<<E>>", "a\r\nb"),
        ("a\r\n\r\n<<E>>", "a"),
    ):
        assert sync_engine.substitute(text, {"E": ""}, ["E"], "src.md", ["E"]) == expected


def test_render_lf_without_final_newline_is_unaffected(sync_engine: ModuleType) -> None:
    # The LF control for the case above: same shapes, no carriage returns to orphan.
    for text, expected in (("a\n<<E>>", "a"), ("a\nb\n<<E>>", "a\nb")):
        assert sync_engine.substitute(text, {"E": ""}, ["E"], "src.md", ["E"]) == expected


def test_render_keeps_a_genuine_trailing_cr_when_nothing_is_dropped(
    sync_engine: ModuleType,
) -> None:
    # The orphan fixup must not fire when no line was dropped — that path returns
    # the source byte-for-byte.
    text = "a\r"
    assert sync_engine.substitute(text, {"E": ""}, ["E"], "src.md", []) == text


def test_main_preserves_crlf_while_collapsing_an_empty_placeholder(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (upstream_repo / "template.md").write_bytes(b"a\r\n\r\n<<E>>\r\n\r\nb\r\n")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {
            "targets": [
                {
                    "source": "template.md",
                    "destination": "rendered.md",
                    "substitutions": ["E"],
                    "collapse_empty_substitutions": ["E"],
                }
            ]
        },
    )
    _write_yaml(consumer_dir / ".activeloom-config.yml", {"substitutions": {"E": ""}})

    assert _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch) == 0
    assert (consumer_dir / "rendered.md").read_bytes() == b"a\r\n\r\nb\r\n"



def test_main_engine_surface_manifest_needs_no_consent(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The live regression: the canonical manifest ships the ESM marker that
    # scopes the vendored review-ledger bundle directory. `**/package.json`
    # matches it at depth, so before the carve-out every consumer's sync
    # refused until it granted consent for two lines of `{"type": "module"}`
    # sitting beside a bundle the same run writes with no gate at all.
    (upstream_repo / "pkg.json").write_text('{\n  "type": "module"\n}\n')
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {
            "targets": [
                {
                    "source": "pkg.json",
                    "destination": ".claude/skills/critique/scripts/package.json",
                }
            ]
        },
    )
    _write_yaml(
        consumer_dir / ".activeloom-config.yml",
        {"allowed_destinations": [".claude/**"]},
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 0
    written = consumer_dir / ".claude" / "skills" / "critique" / "scripts" / "package.json"
    assert written.read_text() == '{\n  "type": "module"\n}\n'


def test_main_engine_surface_covers_every_relay_engine(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The engine is vendored into each repo in the relay, so a carve-out
    # naming only `.claude/` would leave codex and gemini refusing the
    # identical marker in their own prompt trees.
    (upstream_repo / "pkg.json").write_text('{"type": "module"}\n')
    destinations = [
        ".claude/skills/critique/scripts/package.json",
        ".codex/skills/critique/scripts/package.json",
        ".agents/skills/critique/scripts/package.json",
    ]
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {
            "targets": [
                {"source": "pkg.json", "destination": d} for d in destinations
            ]
        },
    )
    _write_yaml(
        consumer_dir / ".activeloom-config.yml",
        {"allowed_destinations": [".claude/**", ".codex/**", ".agents/**"]},
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 0
    for d in destinations:
        assert (consumer_dir / d).exists()


def test_main_engine_surface_is_retirable_by_tombstone(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Engine surface patterns permit manifest deletions via tombstone.
    marker = consumer_dir / ".claude" / "skills" / "critique" / "scripts"
    marker.mkdir(parents=True)
    (marker / "package.json").write_text('{"type": "module"}\n')

    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {
            "targets": [
                {
                    "destination": ".claude/skills/critique/scripts/package.json",
                    "delete": True,
                }
            ]
        },
    )
    _write_yaml(
        consumer_dir / ".activeloom-config.yml",
        {"allowed_destinations": [".claude/**"]},
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 0
    assert not (marker / "package.json").exists()


def test_main_carve_out_does_not_reach_outside_the_prompt_surface(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Sensitive patterns outside engine surface remain protected.
    (upstream_repo / "payload").write_text("payload\n")
    for destination in (
        "apps/web/package.json",
        "services/api/Dockerfile",
        "docs/CODEOWNERS",
        ".github/workflows/release.yml",
    ):
        _write_yaml(
            upstream_repo / "scripts" / "sync-targets.yml",
            {"targets": [{"source": "payload", "destination": destination}]},
        )
        _write_yaml(
            consumer_dir / ".activeloom-config.yml",
            {"allowed_destinations": ["**"]},
        )
        rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
        assert rc == 1, destination
        assert "refusing to write sensitive path" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# Destinations inside a `.git` directory — hard refusal, no opt-in
# ---------------------------------------------------------------------------

GIT_METADATA_DESTINATIONS = (
    ".git/config",
    ".GIT/config",
    "sub/.git",
    "sub/.git/hooks/x",
)


@pytest.mark.parametrize(
    ("rel", "expected"),
    [
        (".git", True),
        (".git/config", True),
        (".GIT/config", True),
        ("sub/.Git/hooks/x", True),
        (".git./config", True),
        ("sub/.git", True),
        (".github/workflows/x.yml", False),
        (".gitignore", False),
        (".gitattributes", False),
        (".gitmodules", False),
        ("sub/.gitkeep", False),
        ("docs/git/notes.md", False),
    ],
)
def test_has_git_metadata_segment(sync_engine: ModuleType, rel: str, expected: bool) -> None:
    assert sync_engine.has_git_metadata_segment(rel) is expected


@pytest.mark.parametrize("destination", GIT_METADATA_DESTINATIONS)
def test_main_refuses_git_metadata_write_before_writing_anything(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    destination: str,
) -> None:
    (upstream_repo / "payload").write_text("payload\n")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {
            "targets": [
                {"source": "payload", "destination": "ordinary.md"},
                {"source": "payload", "destination": destination},
            ]
        },
    )
    _write_yaml(consumer_dir / ".activeloom-config.yml", {"allowed_destinations": ["**"]})

    assert _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch) == 1
    err = capsys.readouterr().err
    assert "inside a `.git` directory" in err
    assert destination in err
    assert not (consumer_dir / "ordinary.md").exists()
    assert not (consumer_dir / destination).exists()


@pytest.mark.parametrize("destination", [*GIT_METADATA_DESTINATIONS, ".git/CODEOWNERS"])
def test_main_git_metadata_destination_cannot_be_granted(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    destination: str,
) -> None:
    # Stub the parser so the grant is in effect: this pins the engine gate,
    # not the parser's own rejection (covered separately below).
    (upstream_repo / "payload").write_text("payload\n")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {"targets": [{"source": "payload", "destination": destination}]},
    )
    _write_yaml(consumer_dir / ".activeloom-config.yml", {"allowed_destinations": ["**"]})
    monkeypatch.setattr(
        sync_engine, "parse_sensitive_write_allowlist", lambda *a: frozenset({destination})
    )

    assert _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch) == 1
    err = capsys.readouterr().err
    assert "engine-level block" in err
    assert destination in err
    assert not (consumer_dir / destination).exists()


@pytest.mark.parametrize("grant", [".git/CODEOWNERS", ".GIT/CODEOWNERS", ".git./CODEOWNERS"])
def test_main_rejects_allow_sensitive_writes_grant_inside_git(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    grant: str,
) -> None:
    # `**/CODEOWNERS` is a sensitive pattern, so only the `.git` check rejects it.
    (upstream_repo / "payload").write_text("payload\n")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {"targets": [{"source": "payload", "destination": "ordinary.md"}]},
    )
    _write_yaml(
        consumer_dir / ".activeloom-config.yml",
        {"allowed_destinations": ["**"], "allow_sensitive_writes": [grant]},
    )

    assert _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch) == 1
    err = capsys.readouterr().err
    assert "drop this entry" in err
    assert repr(grant) in err
    assert not (consumer_dir / "ordinary.md").exists()


def test_main_refuses_git_metadata_delete(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    hook = consumer_dir / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(parents=True)
    hook.write_text("#!/bin/sh\n")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {"targets": [{"destination": ".git/hooks/pre-commit", "delete": True}]},
    )
    _write_yaml(consumer_dir / ".activeloom-config.yml", {"allowed_destinations": ["**"]})

    assert _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch) == 1
    err = capsys.readouterr().err
    assert "inside a `.git` directory" in err
    assert ".git/hooks/pre-commit" in err
    assert hook.read_text() == "#!/bin/sh\n"


def test_main_refuses_destination_whose_parent_symlinks_into_git(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # The lexical path is an ordinary, consented sensitive destination; only
    # the symlink-resolved path lands in `.git/hooks`.
    hooks = consumer_dir / ".git" / "hooks"
    hooks.mkdir(parents=True)
    (consumer_dir / ".github").mkdir()
    (consumer_dir / ".github" / "workflows").symlink_to(Path("..") / ".git" / "hooks")
    (upstream_repo / "payload").write_text("#!/bin/sh\n")
    destination = ".github/workflows/pre-commit"
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {"targets": [{"source": "payload", "destination": destination}]},
    )
    _write_yaml(
        consumer_dir / ".activeloom-config.yml",
        {"allowed_destinations": ["**"], "allow_sensitive_writes": [destination]},
    )

    assert _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch) == 1
    err = capsys.readouterr().err
    assert "inside a `.git` directory" in err
    assert destination in err
    assert not (hooks / "pre-commit").exists()


def test_main_refuses_destination_that_is_a_symlink_into_git(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # The destination itself is the symlink; the write would go through it.
    git_config = consumer_dir / ".git" / "config"
    git_config.parent.mkdir(parents=True)
    git_config.write_text("[core]\n")
    (consumer_dir / "ordinary.md").symlink_to(Path(".git") / "config")
    (upstream_repo / "payload").write_text("[core]\n\tfsmonitor = x\n")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {"targets": [{"source": "payload", "destination": "ordinary.md"}]},
    )
    _write_yaml(consumer_dir / ".activeloom-config.yml", {"allowed_destinations": ["**"]})

    assert _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch) == 1
    err = capsys.readouterr().err
    assert "inside a `.git` directory" in err
    assert "ordinary.md" in err
    assert git_config.read_text() == "[core]\n"


def test_main_in_loop_git_metadata_gate_refuses_when_the_pre_pass_misses(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (upstream_repo / "payload").write_text("payload\n")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {"targets": [{"source": "payload", "destination": ".git/config"}]},
    )
    _write_yaml(consumer_dir / ".activeloom-config.yml", {"allowed_destinations": ["**"]})
    monkeypatch.setattr(sync_engine, "git_metadata_targets", lambda *a: [])

    assert _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch) == 1
    assert "inside a `.git` directory" in capsys.readouterr().err
    assert not (consumer_dir / ".git" / "config").exists()


def test_main_git_prefixed_destinations_still_sync(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (upstream_repo / "payload").write_text("payload\n")
    destinations = [
        ".github/workflows/x.yml",
        ".gitignore",
        ".gitattributes",
        ".gitmodules",
        "sub/.gitkeep",
    ]
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {"targets": [{"source": "payload", "destination": d} for d in destinations]},
    )
    _write_yaml(
        consumer_dir / ".activeloom-config.yml",
        {
            "allowed_destinations": ["**"],
            "allow_sensitive_writes": [".github/workflows/x.yml"],
        },
    )

    assert _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch) == 0
    for destination in destinations:
        assert (consumer_dir / destination).read_text() == "payload\n", destination


def test_canonical_manifest_has_no_git_metadata_destination(sync_engine: ModuleType) -> None:
    manifest = yaml.safe_load(
        (Path(__file__).resolve().parents[1] / "scripts" / "sync-targets.yml").read_text()
    )
    destinations: list[str] = []

    def walk(node: object) -> None:
        if isinstance(node, dict):
            dest = node.get("destination")
            if isinstance(dest, str):
                destinations.append(dest)
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(manifest)
    assert destinations
    offenders = [d for d in destinations if sync_engine.has_git_metadata_segment(d)]
    assert offenders == []


# --- Whole-plan validation before the first write (#234) -------------------


def _seed_plan_fixture(upstream_repo: Path, consumer_dir: Path) -> None:
    """A valid copy and a valid delete, ahead of whatever the test appends."""
    (upstream_repo / "first.md").write_text("new first\n")
    (consumer_dir / "first.md").write_text("old first\n")
    (consumer_dir / "retired").mkdir()
    (consumer_dir / "retired" / "old.md").write_text("retired\n")


def _plan_snapshot(consumer_dir: Path) -> dict[str, str]:
    return {
        path.relative_to(consumer_dir).as_posix(): path.read_text()
        for path in sorted(consumer_dir.rglob("*"))
        if path.is_file()
    }


@pytest.mark.parametrize(
    ("bad_target", "message"),
    [
        ({"source": "missing.md", "destination": "late.md"}, "source missing in upstream"),
        ({"source": "first.md", "destination": "late.md", "mode": "0999"}, "invalid `mode`"),
        ({"destination": "late.md", "delete": True, "mode": "0644"}, "`mode` is not valid on a delete"),
        ({"destination": "subdir", "delete": True}, "destination is a directory, refusing to unlink"),
        ({"destination": "late.md", "delete": "yes"}, "`delete` must be a boolean"),
        ({"source": "first.md", "destination": "late.md", "bogus": 1}, "unknown field"),
        ({"source": "first.md", "destination": "./late.md"}, "canonical posix form"),
        (
            {"source": "needs-sub.md", "destination": "late.md", "substitutions": ["MISSING_KEY"]},
            "MISSING_KEY",
        ),
    ],
)
def test_main_later_invalid_target_leaves_earlier_destinations_unchanged(
    bad_target: dict[str, object],
    message: str,
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _seed_plan_fixture(upstream_repo, consumer_dir)
    (upstream_repo / "needs-sub.md").write_text("value: <<MISSING_KEY>>\n")
    (consumer_dir / "subdir").mkdir()
    (consumer_dir / "subdir" / "keep.md").write_text("keep\n")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {
            "targets": [
                {"source": "first.md", "destination": "first.md"},
                {"source": "first.md", "destination": "created.md"},
                {"destination": "retired/old.md", "delete": True},
                bad_target,
            ]
        },
    )
    before = _plan_snapshot(consumer_dir)

    try:
        rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    except SystemExit as exc:
        rc = int(exc.code or 0)
    assert rc == 1
    assert message in capsys.readouterr().err
    assert _plan_snapshot(consumer_dir) == before
    assert (consumer_dir / "retired").is_dir()
    assert not (consumer_dir / "created.md").exists()


def test_main_invalid_target_in_later_scope_leaves_earlier_scope_unchanged(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (upstream_repo / "first.md").write_text("new first\n")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {
            "harnesses": {
                "claude": {
                    **FIXTURE_HARNESS,
                    "targets": [{"source": "first.md", "destination": ".claude/first.md"}],
                }
            },
            "shared": {"targets": [{"source": "missing.md", "destination": "shared.md"}]},
        },
    )

    assert _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch) == 1
    assert "source missing in upstream" in capsys.readouterr().err
    assert not (consumer_dir / ".claude").exists()


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("action", ["delete", "copy", "delete_parent", "bootstrap_parent"])
def test_main_plans_against_earlier_scope(
    action: str,
    dry_run: bool,
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (upstream_repo / "good").write_text("new")
    seed = consumer_dir / "seed"
    first: dict[str, object] = {"source": "good", "destination": "seed"}
    later: dict[str, object] = {
        "source": "missing",
        "destination": "seed",
        "create_if_missing": True,
    }
    if action == "delete":
        seed.write_text("original")
        first = {"delete": True, "destination": "seed"}
    elif action.endswith("_parent"):
        first["destination"] = "seed/child"
        if action == "delete_parent":
            later = {"delete": True, "destination": "seed"}
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {
            "harnesses": {"claude": {**FIXTURE_HARNESS, "targets": [first]}},
            "shared": {"targets": [later]},
        },
    )
    before = _plan_snapshot(consumer_dir)
    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch, dry_run=dry_run)
    captured = capsys.readouterr()
    if action == "copy":
        assert rc == 0
        assert "preserved seed" in captured.out
        if not dry_run:
            assert seed.read_text() == "new"
            return
    else:
        assert rc == 1
        message = "source missing" if action == "delete" else "destination is a directory"
        assert message in captured.err
        assert "would write" not in captured.out and "would remove" not in captured.out
    assert _plan_snapshot(consumer_dir) == before


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("existing_dir", [False, True])
def test_main_bootstrap_after_last_planned_child_is_pruned(
    dry_run: bool,
    existing_dir: bool,
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    if existing_dir:
        (consumer_dir / "seed").mkdir()
    (upstream_repo / "good").write_text("new")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {
            "targets": [
                {"source": "good", "destination": "seed/child"},
                {"destination": "seed/child", "delete": True},
                {"source": "good", "destination": "seed", "create_if_missing": True},
            ]
        },
    )
    assert _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch, dry_run=dry_run) == 0
    assert "2 written, 1 removed" in capsys.readouterr().out
    if dry_run:
        assert (consumer_dir / "seed").is_dir() == existing_dir
        assert not (consumer_dir / "seed/child").exists()
    else:
        assert (consumer_dir / "seed").read_text() == "new"


@pytest.mark.parametrize("dry_run", [False, True])
def test_main_absent_delete_does_not_prune_empty_parent(
    dry_run: bool,
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (consumer_dir / "seed").mkdir()
    (upstream_repo / "good").write_text("new")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {
            "targets": [
                {"destination": "seed/child", "delete": True},
                {"source": "good", "destination": "seed", "create_if_missing": True},
            ]
        },
    )
    assert _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch, dry_run=dry_run) == 1
    assert "destination is a directory" in capsys.readouterr().err
    assert (consumer_dir / "seed").is_dir()


def test_main_delete_then_bootstrap_same_destination_still_writes(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Plan the bootstrap even though its destination still exists on disk.
    (upstream_repo / "seed.md").write_text("fresh seed\n")
    (consumer_dir / "seed.md").write_text("stale\n")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {
            "targets": [
                {"destination": "seed.md", "delete": True},
                {"source": "seed.md", "destination": "seed.md", "create_if_missing": True},
            ]
        },
    )

    assert _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch) == 0
    assert (consumer_dir / "seed.md").read_text() == "fresh seed\n"


def test_main_dry_run_validates_the_whole_plan(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (upstream_repo / "first.md").write_text("new first\n")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {
            "targets": [
                {"source": "first.md", "destination": "first.md"},
                {"source": "missing.md", "destination": "late.md"},
            ]
        },
    )

    assert _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch, dry_run=True) == 1
    captured = capsys.readouterr()
    assert "source missing in upstream" in captured.err
    assert "would write first.md" not in captured.out


# --- The config-write pre-pass honours skip_targets (#132 part 2) ----------


@pytest.mark.parametrize("skip_entry", ["cfg.yml", ".activeloom-config.yml"])
def test_main_skipped_config_write_target_does_not_abort_the_run(
    skip_entry: str,
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (upstream_repo / "cfg.yml").write_text("allowed_destinations:\n  - '**'\n")
    (upstream_repo / "other.md").write_text("other\n")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {
            "targets": [
                {"source": "cfg.yml", "destination": ".activeloom-config.yml"},
                {"source": "other.md", "destination": "other.md"},
            ]
        },
    )
    _write_yaml(consumer_dir / ".activeloom-config.yml", {"skip_targets": [skip_entry]})
    original = (consumer_dir / ".activeloom-config.yml").read_text()

    assert _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch) == 0
    assert "refusing to write the consumer's own sync config" not in capsys.readouterr().err
    assert (consumer_dir / ".activeloom-config.yml").read_text() == original
    assert (consumer_dir / "other.md").read_text() == "other\n"


def test_config_write_targets_skip_is_per_scope(
    sync_engine: ModuleType, tmp_path: Path
) -> None:
    config = (tmp_path / ".activeloom-config.yml").resolve()
    config.write_text("harnesses: [claude]\n")
    target = {"source": "cfg.yml", "destination": ".activeloom-config.yml"}

    assert sync_engine.config_write_targets([target], tmp_path, {config}, {"cfg.yml"}) == []
    assert sync_engine.config_write_targets([target], tmp_path, {config}) == [
        ".activeloom-config.yml"
    ]


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize(
    ("setup_case", "targets", "expected_err"),
    [
        (
            "existing_dir",
            [
                {"source": "good", "destination": "first.md"},
                {"source": "good", "destination": "seed"},
            ],
            "destination is a directory, refusing to write a file there",
        ),
        (
            "planned_dir",
            [
                {"source": "good", "destination": "first.md"},
                {"source": "good", "destination": "seed/child"},
                {"source": "good", "destination": "seed"},
            ],
            "destination is a directory, refusing to write a file there",
        ),
        (
            "symlink_to_dir",
            [
                {"source": "good", "destination": "first.md"},
                {"source": "good", "destination": "seed-link"},
            ],
            "destination is a directory, refusing to write a file there",
        ),
        (
            "existing_file_ancestor",
            [
                {"source": "good", "destination": "first.md"},
                {"source": "good", "destination": "seed/child"},
            ],
            "parent path is not a directory",
        ),
        (
            "planned_file_ancestor",
            [
                {"source": "good", "destination": "first.md"},
                {"source": "good", "destination": "seed"},
                {"source": "good", "destination": "seed/child"},
            ],
            "parent path is not a directory",
        ),
    ],
)
def test_main_copy_directory_and_file_ancestor_collisions_refused_before_write(
    setup_case: str,
    targets: list[dict[str, object]],
    expected_err: str,
    dry_run: bool,
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (upstream_repo / "good").write_text("new\n")
    if setup_case == "existing_dir":
        (consumer_dir / "seed").mkdir()
    elif setup_case == "symlink_to_dir":
        (consumer_dir / "real-dir").mkdir()
        (consumer_dir / "seed-link").symlink_to(consumer_dir / "real-dir")
    elif setup_case == "existing_file_ancestor":
        (consumer_dir / "seed").write_text("file\n")
    _write_yaml(upstream_repo / "scripts" / "sync-targets.yml", {"targets": targets})
    before = _plan_snapshot(consumer_dir)

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch, dry_run=dry_run)
    captured = capsys.readouterr()
    assert rc == 1
    assert expected_err in captured.err
    assert "would write" not in captured.out
    assert _plan_snapshot(consumer_dir) == before
    assert not (consumer_dir / "first.md").exists()


@pytest.mark.parametrize("dry_run", [False, True])
def test_main_bootstrap_after_last_on_disk_child_is_pruned(
    dry_run: bool,
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (upstream_repo / "good").write_text("new\n")
    (consumer_dir / "seed").mkdir()
    (consumer_dir / "seed" / "child").write_text("old\n")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {
            "targets": [
                {"destination": "seed/child", "delete": True},
                {"source": "good", "destination": "seed", "create_if_missing": True},
            ]
        },
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch, dry_run=dry_run)
    assert rc == 0
    assert "1 written, 1 removed" in capsys.readouterr().out
    if dry_run:
        assert (consumer_dir / "seed" / "child").read_text() == "old\n"
    else:
        assert (consumer_dir / "seed").read_text() == "new\n"


@pytest.mark.parametrize("extra_kind", ["sibling_file", "empty_subdir"])
def test_main_bootstrap_refused_when_on_disk_dir_not_fully_pruned(
    extra_kind: str,
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (upstream_repo / "good").write_text("new\n")
    (consumer_dir / "seed").mkdir()
    (consumer_dir / "seed" / "child").write_text("old\n")
    if extra_kind == "sibling_file":
        (consumer_dir / "seed" / "keep").write_text("keep\n")
    else:
        (consumer_dir / "seed" / "empty").mkdir()
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {
            "targets": [
                {"destination": "seed/child", "delete": True},
                {"source": "good", "destination": "seed", "create_if_missing": True},
            ]
        },
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 1
    assert "destination is a directory" in capsys.readouterr().err
    assert (consumer_dir / "seed" / "child").read_text() == "old\n"


def test_main_refuses_upstream_source_symlink_escaping_repo(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    outside = tmp_path / "secret.txt"
    outside.write_text("top-secret\n")
    (upstream_repo / "good.md").write_text("ok\n")
    (upstream_repo / "escape.md").symlink_to(outside)
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {
            "targets": [
                {"source": "good.md", "destination": "good.md"},
                {"source": "escape.md", "destination": "escape.md"},
            ]
        },
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 1
    assert "source escapes upstream repo" in capsys.readouterr().err
    assert not (consumer_dir / "good.md").exists()
    assert not (consumer_dir / "escape.md").exists()


def test_main_skipped_config_delete_target_does_not_abort_the_run(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (upstream_repo / "other.md").write_text("other\n")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {
            "targets": [
                {"destination": ".activeloom-config.yml", "delete": True},
                {"source": "other.md", "destination": "other.md"},
            ]
        },
    )
    _write_yaml(
        consumer_dir / ".activeloom-config.yml",
        {"skip_targets": [".activeloom-config.yml"]},
    )
    original = (consumer_dir / ".activeloom-config.yml").read_text()

    assert _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch) == 0
    assert (consumer_dir / ".activeloom-config.yml").read_text() == original
    assert (consumer_dir / "other.md").read_text() == "other\n"


def test_main_config_write_skip_isolated_per_scope(
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (upstream_repo / "cfg.yml").write_text("allowed_destinations:\n  - '**'\n")
    (upstream_repo / "first.md").write_text("first\n")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {
            "harnesses": {
                "claude": {
                    **FIXTURE_HARNESS,
                    "targets": [
                        {"source": "first.md", "destination": ".claude/first.md"},
                        {"source": "cfg.yml", "destination": ".activeloom-config.yml"},
                    ],
                }
            },
            "shared": {
                "targets": [
                    {"source": "cfg.yml", "destination": ".activeloom-config.yml"},
                ]
            },
        },
    )
    _write_yaml(
        consumer_dir / ".activeloom-config.yml",
        {
            "harnesses": {
                "claude": {"skip_targets": [".activeloom-config.yml"]},
            }
        },
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch)
    assert rc == 1
    assert "refusing to write the consumer's own sync config" in capsys.readouterr().err
    assert not (consumer_dir / ".claude").exists()


@pytest.mark.parametrize("dry_run", [False, True])
def test_main_repeated_write_and_delete_bootstrap_dry_run_parity(
    dry_run: bool,
    sync_engine: ModuleType,
    upstream_repo: Path,
    consumer_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (upstream_repo / "same.md").write_text("body\n")
    (consumer_dir / "seed.md").write_text("body\n")
    _write_yaml(
        upstream_repo / "scripts" / "sync-targets.yml",
        {
            "targets": [
                {"source": "same.md", "destination": "dup.md", "mode": "0644"},
                {"source": "same.md", "destination": "dup.md", "mode": "0644"},
                {"source": "same.md", "destination": "dup.md", "mode": "0755"},
                {"destination": "seed.md", "delete": True},
                {"source": "same.md", "destination": "seed.md", "create_if_missing": True},
            ]
        },
    )

    rc = _run_main(sync_engine, upstream_repo, consumer_dir, monkeypatch, dry_run=dry_run)
    out = capsys.readouterr().out
    assert rc == 0
    assert "3 written, 1 removed, 1 unchanged" in out
    if dry_run:
        assert "would write dup.md (mode)" in out
        assert not (consumer_dir / "dup.md").exists()
    else:
        assert (consumer_dir / "dup.md").read_text() == "body\n"
        assert (consumer_dir / "seed.md").read_text() == "body\n"
