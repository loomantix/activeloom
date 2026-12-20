"""Composition must preserve engine text and the renderer's exact ownership."""

from pathlib import Path
from types import ModuleType

import pytest

from tests.test_render_prompts import Harness


def write(root: Path, path: str, content: str) -> Path:
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return target


@pytest.fixture
def composed(
    render_prompts: ModuleType,
    sync_engine: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Harness:
    harness = Harness(render_prompts, sync_engine, tmp_path, monkeypatch)
    outputs = frozenset(
        f".{engine}/skills/critique/SKILL.md" for engine in ("claude", "codex")
    )
    monkeypatch.setattr(render_prompts, "COMPOSED_DOCUMENTS", outputs)
    # Forge variants have their own tests below; keep these single-forge.
    monkeypatch.setattr(render_prompts, "FORGE_VARIANT_DOCUMENTS", frozenset())
    harness.write_profiles(
        {
            engine: f"root: .{engine}\nvalues:\n  ENGINE: {engine}\n"
            for engine in ("claude", "codex")
        }
    )
    for engine in ("claude", "codex"):
        write(
            tmp_path,
            f"prompts/review/{engine}/skills/critique/SKILL.md.hbs",
            f"# {engine}\n\n{{{{> review/gate}}}}\n\n{engine} instructions.\n",
        )
    write(tmp_path, "prompts/partials/review/gate.hbs", "Policy for <<ENGINE>>.\n")
    return harness


def test_policy_edit_reaches_engines_preserving_their_body(composed: Harness) -> None:
    before, _ = composed.render()
    write(
        composed.root,
        "prompts/partials/review/gate.hbs",
        "New policy for <<ENGINE>>.\n",
    )
    after, written = composed.render()
    assert len(written) == 2
    for engine in ("claude", "codex"):
        path = Path(f".{engine}/skills/critique/SKILL.md")
        assert (
            (before / path).read_text()
            == f"# {engine}\n\nPolicy for {engine}.\n\n{engine} instructions.\n"
        )
        assert (after / path).read_text() == (before / path).read_text().replace(
            "Policy", "New policy"
        )


def test_owns_only_the_declared_markdown_file(
    composed: Harness,
    render_prompts: ModuleType,
) -> None:
    sibling = write(
        composed.root, ".codex/skills/critique/scripts/hand-maintained.py", "keep\n"
    )
    out, written = composed.render()
    render_prompts._publish_outputs(
        out, written, [], render_prompts.load_profiles(), []
    )
    assert sibling.read_text() == "keep\n"
    assert composed.report_drift(out, written) == 0
    with pytest.raises(ValueError, match="ownership domain"):
        render_prompts._validate_generated_path(sibling.relative_to(composed.root))


def test_modified_output_is_reported_and_restored(composed: Harness) -> None:
    out, written = composed.render()
    composed.publish(out, written)
    output = composed.root / ".codex/skills/critique/SKILL.md"
    output.write_text("Hand edit\n")
    assert composed.report_drift(out, written) == 1
    composed.publish(out, written)
    assert composed.report_drift(out, written) == 0


@pytest.mark.parametrize(
    "path",
    [
        "prompts/partials/review/gate.hbs",
        "prompts/review/codex/skills/critique/SKILL.md.hbs",
    ],
)
def test_missing_source_fails(composed: Harness, path: str) -> None:
    (composed.root / path).unlink()
    with pytest.raises(
        (RuntimeError, ValueError), match="Missing partial|does not exist"
    ):
        composed.render()


@pytest.mark.parametrize(
    "path",
    [
        "prompts",
        "prompts/partials",
        "prompts/partials/review",
        "prompts/review",
        "prompts/review/codex",
        "prompts/review/codex/skills/critique/SKILL.md.hbs",
        "prompts/partials/review/gate.hbs",
    ],
)
def test_symlinked_source_components_fail(composed: Harness, path: str) -> None:
    target = composed.root / path
    moved = composed.root / "external"
    target.rename(moved)
    target.symlink_to(moved, target_is_directory=moved.is_dir())
    with pytest.raises(ValueError, match="must not (contain|be) symlinks"):
        composed.render()


def test_authoring_error_names_the_template_without_install_hint(
    composed: Harness,
) -> None:
    write(
        composed.root,
        "prompts/review/codex/skills/critique/SKILL.md.hbs",
        "{{#if engine}}hidden{{/if}}\n",
    )
    with pytest.raises(RuntimeError) as excinfo:
        composed.render()
    assert ".codex/skills/critique/SKILL.md: only static partial" in str(excinfo.value)
    assert "npm ci" not in str(excinfo.value)


def test_missing_dependency_names_the_install_command(
    composed: Harness,
    render_prompts: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    composer = write(composed.root, "compose.cjs", "require('./absent-module');\n")
    monkeypatch.setattr(render_prompts, "COMPOSER_PATH", composer)
    with pytest.raises(RuntimeError, match="npm ci --prefix prompts --ignore-scripts"):
        composed.render()


def test_unregistered_template_fails(composed: Harness) -> None:
    write(composed.root, "prompts/review/codex/EXTRA.md.hbs", "unowned\n")
    with pytest.raises(ValueError, match="no declared destination"):
        composed.render()


def test_destination_symlink_does_not_write_outside_repo(
    composed: Harness,
    render_prompts: ModuleType,
) -> None:
    out, written = composed.render()
    outside = write(composed.root, "outside", "untouched\n")
    target = composed.root / ".codex/skills/critique/SKILL.md"
    target.parent.mkdir(parents=True)
    target.symlink_to(outside)
    with pytest.raises(ValueError, match="must not contain symlinks"):
        render_prompts._publish_outputs(
            out, written, [], render_prompts.load_profiles(), []
        )
    assert outside.read_text() == "untouched\n"


@pytest.mark.parametrize(
    "path",
    [
        "../outside.md",
        ".other/REVIEW_WORKFLOW.md",
        ".codex/../outside.md",
        ".codex/skills/critique/scripts/tool.py",
        ".codex//REVIEW_WORKFLOW.md",
    ],
)
def test_invalid_output_declaration_fails(
    render_prompts: ModuleType, path: str
) -> None:
    with pytest.raises(ValueError, match="invalid composed document destination"):
        render_prompts.composed_source_path(path)


def test_ownership_collision_fails(composed: Harness) -> None:
    composed.write_source("critique/SKILL.md", "shared skill\n")
    with pytest.raises(ValueError, match="multiple prompt sources"):
        composed.render()


def test_missing_vocabulary_fails(composed: Harness) -> None:
    write(composed.root, "prompts/partials/review/gate.hbs", "<<UNDEFINED>>\n")
    with pytest.raises(ValueError, match="no value"):
        composed.render()


def test_retiring_a_document_preserves_its_siblings(
    composed: Harness,
    render_prompts: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out, written = composed.render()
    composed.publish(out, written)
    retired = ".codex/skills/critique/SKILL.md"
    sibling = write(composed.root, ".codex/skills/critique/scripts/helper.py", "keep\n")
    (composed.root / render_prompts.composed_source_path(retired)).unlink()
    monkeypatch.setattr(
        render_prompts,
        "COMPOSED_DOCUMENTS",
        render_prompts.COMPOSED_DOCUMENTS - {retired},
    )
    monkeypatch.setattr(
        render_prompts, "RETIRED_COMPOSED_DOCUMENTS", frozenset({retired})
    )
    out, current = composed.render()
    profiles = render_prompts.load_profiles()
    previous = render_prompts._load_manifest(profiles)
    render_prompts._publish_outputs(out, current, previous, profiles, [])
    assert not (composed.root / retired).exists()
    assert sibling.read_text() == "keep\n"


@pytest.fixture
def forged(
    composed: Harness, render_prompts: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> Harness:
    variants = frozenset({".claude/skills/critique/SKILL.md"})
    monkeypatch.setattr(render_prompts, "FORGE_VARIANT_DOCUMENTS", variants)
    monkeypatch.setattr(
        render_prompts,
        "FORGE_VARIANT_DESTINATIONS",
        frozenset({".claude/forges/gitlab/skills/critique/SKILL.md"}),
    )
    write(
        composed.root,
        "prompts/review/claude/skills/critique/SKILL.md.hbs",
        "# claude\n\n{{> review/gate}}\n\n{{> forge/critique}}\nclaude instructions.\n",
    )
    write(composed.root, "prompts/partials/forge/github/critique.hbs", "")
    write(
        composed.root,
        "prompts/partials/forge/gitlab/critique.hbs",
        "On GitLab for <<ENGINE>>.\n\n",
    )
    return composed


def test_forge_variant_renders_per_forge(forged: Harness) -> None:
    output, written = forged.render()
    assert Path(".claude/forges/gitlab/skills/critique/SKILL.md") in written
    assert (output / ".claude/skills/critique/SKILL.md").read_text() == (
        "# claude\n\nPolicy for claude.\n\nclaude instructions.\n"
    )
    assert (output / ".claude/forges/gitlab/skills/critique/SKILL.md").read_text() == (
        "# claude\n\nPolicy for claude.\n\nOn GitLab for claude.\n\nclaude instructions.\n"
    )
    assert not (output / ".codex/forges").exists()


def test_forges_must_supply_the_same_partials(forged: Harness) -> None:
    (forged.root / "prompts/partials/forge/gitlab/critique.hbs").unlink()
    with pytest.raises(ValueError, match="forge partials differ"):
        forged.render()


def test_forge_partial_outside_a_forge_directory_fails(forged: Harness) -> None:
    write(forged.root, "prompts/partials/forge/critique.hbs", "")
    with pytest.raises(ValueError, match="forge partial must be"):
        forged.render()


def test_only_forge_variant_templates_may_include_forge_prose(forged: Harness) -> None:
    write(
        forged.root,
        "prompts/review/codex/skills/critique/SKILL.md.hbs",
        "# codex\n\n{{> forge/critique}}\ncodex.\n",
    )
    with pytest.raises(ValueError, match="not a forge-variant document"):
        forged.render()


def test_shared_partials_may_not_include_forge_prose(forged: Harness) -> None:
    write(forged.root, "prompts/partials/review/gate.hbs", "{{> forge/critique}}\n")
    with pytest.raises(ValueError, match="only a forge-variant template"):
        forged.render()


def test_real_forge_variants_are_composed_and_synced(render_prompts: ModuleType) -> None:
    assert render_prompts.FORGE_VARIANT_DOCUMENTS <= render_prompts.COMPOSED_DOCUMENTS
    root = Path(__file__).resolve().parent.parent
    for document in render_prompts.FORGE_VARIANT_DOCUMENTS:
        default = (root / document).read_text(encoding="utf-8")
        variant_path = render_prompts.forge_variant_destination(document, "gitlab")
        variant = (root / variant_path).read_text(encoding="utf-8")
        assert "GitLab" not in default
        assert "## GitLab merge requests" in variant
        assert variant.splitlines()[:4] == default.splitlines()[:4]


@pytest.fixture
def appended(
    composed: Harness, render_prompts: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> Harness:
    monkeypatch.setattr(
        render_prompts,
        "FORGE_APPENDIX_DOCUMENTS",
        {"skills/demo/SKILL.md": ("demo", "demo"), "references/doc.md": ("doc", "")},
    )
    composed.write_source("demo/SKILL.md", "# demo for <<ENGINE>>\n\nBody.\n")
    composed.vendor_document("prompts/references/doc.md", "references/doc.md", "# doc\n")
    for forge, demo, doc in (
        ("github", "", ""),
        ("gitlab", "\n## On GitLab\n\nUse glab for <<ENGINE>>.\n", "## GitLab\n\nPlain.\n"),
    ):
        write(composed.root, f"prompts/partials/forge/{forge}/demo.hbs", demo)
        write(composed.root, f"prompts/partials/forge/{forge}/doc.hbs", doc)
    write(composed.root, "prompts/partials/forge/github/critique.hbs", "")
    write(composed.root, "prompts/partials/forge/gitlab/critique.hbs", "")
    return composed


def test_forge_appendix_extends_the_default_render(appended: Harness) -> None:
    output, written = appended.render()
    for engine in ("claude", "codex"):
        default = output / f".{engine}/skills/demo/SKILL.md"
        variant = output / f".{engine}/forges/gitlab/skills/demo/SKILL.md"
        assert default.read_text() == f"# demo for {engine}\n\nBody.\n"
        assert variant.read_text() == (
            f"# demo for {engine}\n\nBody.\n\n## On GitLab\n\nUse glab for {engine}.\n"
        )
        assert Path(f".{engine}/forges/gitlab/skills/demo/SKILL.md") in written
        assert (output / f".{engine}/forges/gitlab/references/doc.md").read_text() == (
            "# doc\n\n## GitLab\n\nPlain.\n"
        )


def test_default_forge_appendix_must_be_empty(appended: Harness) -> None:
    write(appended.root, "prompts/partials/forge/github/demo.hbs", "GitHub text\n")
    with pytest.raises(ValueError, match="github forge appendix 'demo' must be empty"):
        appended.render()


def test_vendored_document_appendix_refuses_placeholders(appended: Harness) -> None:
    write(appended.root, "prompts/partials/forge/gitlab/doc.hbs", "For <<ENGINE>>.\n")
    with pytest.raises(ValueError, match="may hold no placeholders"):
        appended.render()


def test_forge_appendix_needs_a_rendered_target(
    appended: Harness, render_prompts: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(
        render_prompts.FORGE_APPENDIX_DOCUMENTS, "skills/missing/SKILL.md", ("demo", "demo")
    )
    with pytest.raises(ValueError, match="forge appendix target was not rendered"):
        appended.render()


def test_real_forge_appendices_extend_their_default_and_are_synced(
    render_prompts: ModuleType,
) -> None:
    root = Path(__file__).resolve().parent.parent
    targets = (root / "scripts/sync-targets.yml").read_text(encoding="utf-8")
    for relative in render_prompts.FORGE_APPENDIX_DOCUMENTS:
        for profile_root in (".claude", ".codex", ".agents"):
            document = f"{profile_root}/{relative}"
            variant_path = render_prompts.forge_variant_destination(document, "gitlab")
            default = (root / document).read_text(encoding="utf-8")
            variant = (root / variant_path).read_text(encoding="utf-8")
            assert variant.startswith(default.rstrip("\n") + "\n\n## GitLab ")
            assert f"gitlab: {variant_path}\n" in targets
            assert variant_path in render_prompts.FORGE_VARIANT_DESTINATIONS
