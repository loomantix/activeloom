#!/usr/bin/env python3
"""Render the single-sourced skills in `prompts/skills/` into each harness root.

Shared skills use one source per skill and `<<KEY>>` vocabulary substitution.
Review documents compose shared policy partials with Handlebars while retaining
separate templates per harness. The rendered outputs (`.claude/skills/<skill>/…`,
`.codex/skills/…`, `.agents/skills/…`) are committed, so a reader of any
harness root sees the real prompt rather than a template, and consumers keep
receiving the harness-specific distribution artifacts they select.

A second, smaller class of output is rendered here too: the *vendored
documents* in `VENDORED_DOCUMENTS`, copied byte-for-byte from a single source
elsewhere in the repository into the same relative path under every harness
root. They carry no vocabulary and take no substitution — the point is that all
three roots hold the same bytes as the source — but they are generated files
with one writer, so the same `--check` that catches a hand-edited skill catches
a hand-edited copy.

**Zero conditionals.** Composition accepts static partial includes only.
Engine-specific structure stays in separate templates, tracked by a
`docs/decisions/` record. See `docs/prompt-rendering.md`.

Markdown is normalized with Prettier after substitution. This is not cosmetic:
substituting a value of a different width into a Markdown table changes the
column alignment Prettier enforces, so a render that skipped the formatter
would fail the repo's own `Prettier --check` on its own output. The formatter
therefore belongs *inside* the render step, and the pinned version below is the
one the CI `Prettier --check` step uses.

Usage:
    python3 scripts/render-prompts.py            # write the harness roots
    python3 scripts/render-prompts.py --check    # verify committed == rendered

Exit codes: 0 clean, 1 drift (`--check`) or render error, 2 usage error.
"""

from __future__ import annotations

import argparse
import filecmp
import importlib.util
import json
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from typing import cast

import yaml

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
PROMPTS_DIR = REPO_ROOT / "prompts"
SKILLS_SRC = PROMPTS_DIR / "skills"
PROFILES_DIR = PROMPTS_DIR / "profiles"
MANIFEST_PATH = PROMPTS_DIR / "rendered-files.txt"
GITATTRIBUTES_PATH = REPO_ROOT / ".gitattributes"
GITATTRIBUTES_BEGIN = (
    "# BEGIN render-prompts: generated Markdown, collapsed in PR diffs. "
    "Edit prompts/, not this block.\n"
)
GITATTRIBUTES_END = "# END render-prompts\n"

VERSION_PATH = REPO_ROOT / "PROMPT_STACK_VERSION"

VERSION_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+$")

STACK_MANIFEST_NAME = "prompt-stack.json"

STACK_MANIFEST_SCHEMA_VERSION = 1

PRETTIER = "prettier@3.8.3"

FORMATTED_SUFFIXES = (".md",)

COLLAPSE_KEYS = ("FM_EXTRAS",)

SUPPORTED_PROFILE_ROOTS = frozenset({".agents", ".claude", ".codex"})

RETIRED_SKILLS: frozenset[str] = frozenset()

# Documents single-sourced and vendored verbatim into each harness root.
VENDORED_DOCUMENTS: dict[str, str] = {
    "packages/review-ledger/protocol/local-review-ledger.md": (
        "references/local-review-ledger.md"
    ),
    # The run controller is protocol, not a launcher: it owns the
    # `local-review-run:v1` markers every engine's passes are numbered inside.
    # One implementation, vendored into each root so a harness resolves it under
    # its own root and a repository that selected one harness still gets it.
    "packages/review-ledger/protocol/local-review-handoff.py": (
        "skills/critique/scripts/local-review-handoff.py"
    ),
    "prompts/references/herdr.md": "references/herdr.md",
    # ship-staging's durable notification outbox. The skill itself is
    # hand-maintained in the Codex and Gemini roots; the helper is single-sourced
    # so every root, including Claude's, carries the same delivery code.
    "scripts/ship-notification-outbox.py": (
        "skills/ship-staging/scripts/notification-outbox.py"
    ),
}

RETIRED_DOCUMENTS: frozenset[str] = frozenset()

# Exact file ownership: sibling scripts and references stay hand-maintained.
COMPOSED_DOCUMENTS: frozenset[str] = frozenset(
    f"{root}/{relative}"
    for root, skills in {
        ".claude": (
            "critique",
            "deepcritique",
            "refactorpass",
            "reviewit",
            "codex-review",
        ),
        ".codex": (
            "critique",
            "deepcritique",
            "refactorpass",
            "reviewit",
            "pr-critique",
        ),
        ".agents": (
            "critique",
            "deepcritique",
            "refactorpass",
            "reviewit",
            "pr-critique",
        ),
    }.items()
    for relative in (
        "REVIEW_WORKFLOW.md",
        *(f"skills/{skill}/SKILL.md" for skill in skills),
    )
)
RETIRED_COMPOSED_DOCUMENTS: frozenset[str] = frozenset()

# Forge rendering (ADR 0022). A composed document listed here is composed once
# per forge: the default forge's render is the document itself, and every other
# forge's render goes to `<root>/forges/<forge>/<rest>`, which the sync manifest
# selects for a consumer whose config names that forge. Templates address forge
# prose as `{{> forge/<name>}}`; each forge supplies it from
# `prompts/partials/forge/<forge>/<name>.hbs`, and every forge must supply the
# same names. Only templates listed here may include a forge partial.
FORGES: tuple[str, ...] = ("github", "gitlab")
DEFAULT_FORGE = "github"
FORGE_VARIANT_DOCUMENTS: frozenset[str] = frozenset(
    f"{root}/skills/critique/SKILL.md" for root in (".claude", ".codex", ".agents")
)
# Forge appendices: a rendered skill or vendored document that is not a composed
# template gets its non-default forge variant by appending that forge's partial
# to the default render. The default forge's partial must be empty, so the
# default render is unchanged. Keys are root-relative outputs; values name the
# partial and the rendered skill whose vocabulary it uses ("" for a vendored
# document, whose appendix may hold no placeholders).
FORGE_APPENDIX_DOCUMENTS: dict[str, tuple[str, str]] = {
    "skills/hreview/SKILL.md": ("hreview", "hreview"),
    "references/herdr.md": ("herdr", ""),
}
FORGE_PARTIAL_PREFIX = "forge/"
FORGE_INCLUDE_RE = re.compile(r"\{\{>\s*forge/")


def forge_variant_destination(relative: str, forge: str) -> str:
    """Where a non-default forge's render of a composed document is written."""
    root, rest = relative.split("/", 1)
    return f"{root}/forges/{forge}/{rest}"


FORGE_VARIANT_DESTINATIONS: frozenset[str] = frozenset(
    forge_variant_destination(document, forge)
    for document in FORGE_VARIANT_DOCUMENTS
    | {
        f"{root}/{relative}"
        for root in SUPPORTED_PROFILE_ROOTS
        for relative in FORGE_APPENDIX_DOCUMENTS
    }
    for forge in FORGES
    if forge != DEFAULT_FORGE
)
COMPOSER_PATH = PROMPTS_DIR / "compose.cjs"

IGNORED_DIR_NAMES = frozenset({"__pycache__"})
IGNORED_SUFFIXES = (".pyc", ".pyo")

# Matches placeholder residue while avoiding shell heredocs.
RESIDUE_RE = re.compile(r"""<<[^<>\s'"]{1,80}>>""")


def _load_sync_engine() -> ModuleType:
    """Import `scripts/sync-engine.py` for its substitution primitives.

    The renderer deliberately does not carry its own `<<KEY>>` implementation.
    Two substitution engines in one repo drift, and this one is already the
    audited path every consumer sync runs through — including the empty-line
    collapse contract and the fail-closed check for a placeholder with no
    configured value. The filename is hyphenated and so not importable, hence
    `spec_from_file_location` (`tests/conftest.py` loads it the same way).
    """
    path = SCRIPT_DIR / "sync-engine.py"
    spec = importlib.util.spec_from_file_location("sync_engine", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"could not load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules["sync_engine"] = module
    spec.loader.exec_module(module)
    return module


class Profile:
    """One harness: the root it renders into and the values it substitutes."""

    def __init__(self, path: Path) -> None:
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        if not isinstance(doc, dict):
            raise ValueError(f"{path}: profile must be a mapping")

        root = doc.get("root")
        if not isinstance(root, str) or not root:
            raise ValueError(f"{path}: `root` must be a non-empty string")
        root_path = Path(root)
        if root.startswith("~") or root_path.is_absolute() or ".." in root_path.parts:
            raise ValueError(
                f"{path}: `root` must be a relative path inside the repo: {root!r}"
            )
        normalized_root = root_path.as_posix()
        if normalized_root == ".":
            raise ValueError(
                f"{path}: `root` must name a prompt root below the repo: {root!r}"
            )
        if normalized_root not in SUPPORTED_PROFILE_ROOTS:
            raise ValueError(
                f"{path}: `root` must be one of the supported harness roots: "
                f"{sorted(SUPPORTED_PROFILE_ROOTS)}; got {root!r}"
            )

        values = doc.get("values")
        if values is None:
            values = {}
        if not isinstance(values, dict):
            raise ValueError(f"{path}: `values` must be a mapping")
        values = _validated_values(values, path, "values")

        skills = doc.get("skills")
        if skills is None:
            skills = {}
        if not isinstance(skills, dict):
            raise ValueError(f"{path}: `skills` must be a mapping")
        for skill, overrides in skills.items():
            if not isinstance(skill, str):
                raise ValueError(f"{path}: skill names must be strings")
            if overrides is not None and not isinstance(overrides, dict):
                raise ValueError(f"{path}: `skills.{skill}` must be a mapping")
            if overrides is not None:
                skills[skill] = _validated_values(overrides, path, f"skills.{skill}")

        self.path = path
        self.name = path.stem
        self.root = normalized_root
        self.values = values
        self.skills = cast(dict[str, dict[str, object] | None], skills)
        self.prompt_stack = _validated_prompt_stack(
            doc.get("prompt_stack"), path, normalized_root
        )

    def values_for(self, skill: str) -> dict[str, object]:
        """Profile-wide values, with this skill's per-skill values layered on.

        Per-skill values win. They exist for vocabulary that is genuinely
        per-skill *and* per-harness — frontmatter only one harness understands,
        and the trigger prose whose presence depends on that frontmatter.
        """
        merged = dict(self.values)
        merged.update(self.skills.get(skill) or {})
        return merged


def _validated_values(
    values: dict[object, object], path: Path, label: str
) -> dict[str, object]:
    """Require substitution vocabulary to be strings, except collapse-key nulls."""
    validated: dict[str, object] = {}
    for key, value in values.items():
        if not isinstance(key, str):
            raise ValueError(f"{path}: `{label}` keys must be strings")
        if value is None:
            if key not in COLLAPSE_KEYS:
                raise ValueError(f"{path}: `{label}.{key}` must be a string")
        elif not isinstance(value, str):
            raise ValueError(f"{path}: `{label}.{key}` must be a string")
        validated[key] = value
    return validated


def _validated_prompt_stack(
    declared: object, path: Path, root: str
) -> list[str] | None:
    """Validate a profile's declared prompt stack, or return None if it has none.

    Absent and empty are different profiles. A harness with no hasher declares
    nothing and gets no manifest; a harness that declared an empty list would be
    claiming its review runs on no prompts at all, which is never true and would
    ship a manifest whose digest is null by construction.

    Paths are repo-root-relative and must sit inside the profile's own root.
    That is what keeps one harness's manifest from naming another's files: the
    digest is supposed to identify *this* engine's prompt generation, and a
    cross-root entry would fold a sibling's edits into it.
    """
    if declared is None:
        return None
    if not isinstance(declared, list) or not declared:
        raise ValueError(f"{path}: `prompt_stack` must be a non-empty list of paths")
    prefix = f"{root}/"
    stack: list[str] = []
    for entry in declared:
        if not isinstance(entry, str) or not entry:
            raise ValueError(
                f"{path}: `prompt_stack` entries must be non-empty strings"
            )
        entry_path = Path(entry)
        if (
            entry.startswith("~")
            or entry_path.is_absolute()
            or ".." in entry_path.parts
            or entry_path.as_posix() != entry
        ):
            raise ValueError(
                f"{path}: `prompt_stack` entries must be plain relative paths: {entry!r}"
            )
        if not entry.startswith(prefix):
            raise ValueError(
                f"{path}: `prompt_stack` entries must sit inside {root!r}: {entry!r}"
            )
        if entry == f"{root}/{STACK_MANIFEST_NAME}":
            raise ValueError(
                f"{path}: `prompt_stack` must not include its own generated "
                f"{STACK_MANIFEST_NAME!r}"
            )
        stack.append(entry)
    if len(stack) != len(set(stack)):
        raise ValueError(f"{path}: `prompt_stack` contains duplicate paths")
    return stack


def load_prompt_stack_version() -> str:
    """Read and validate the single-sourced prompt-stack version."""
    if VERSION_PATH.is_symlink():
        raise ValueError(
            f"prompt-stack version file must not be a symlink: {VERSION_PATH}"
        )
    try:
        raw = VERSION_PATH.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ValueError(
            f"missing {VERSION_PATH.name}: the prompt stack has no semantic version to stamp"
        ) from None
    version = raw.strip()
    if not VERSION_RE.match(version):
        raise ValueError(
            f"{VERSION_PATH}: version must be MAJOR.MINOR.PATCH; got {raw.strip()!r}"
        )
    return version


def _version_tuple(version: str, label: str) -> tuple[int, int, int]:
    """Parse the canonical stack version for an ordering comparison."""
    if not VERSION_RE.fullmatch(version):
        raise ValueError(f"{label}: version must be MAJOR.MINOR.PATCH; got {version!r}")
    return cast(tuple[int, int, int], tuple(int(part) for part in version.split(".")))


def _git_file_at(revision: str, relative: str) -> str | None:
    """Read one UTF-8 file from an already-verified Git revision."""
    result = subprocess.run(
        ["git", "show", f"{revision}:{relative}"],
        check=False,
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )
    if result.returncode == 0:
        return result.stdout
    if result.returncode == 128:
        return None
    raise RuntimeError(
        f"could not read {relative!r} at {revision}: {result.stderr.strip()}"
    )


def _manifest_files_at(revision: str, root: str) -> set[str]:
    """Read the declared stack from one generated manifest at a Git revision."""
    relative = f"{root}/{STACK_MANIFEST_NAME}"
    raw = _git_file_at(revision, relative)
    if raw is None:
        return set()
    try:
        doc = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{revision}:{relative} is not valid JSON") from exc
    files = doc.get("files") if isinstance(doc, dict) else None
    if not isinstance(files, list) or any(not isinstance(item, str) for item in files):
        raise ValueError(f"{revision}:{relative} declares an invalid file list")
    return set(files)


def verify_prompt_stack_version(
    base_revision: str, profiles: list[Profile], current_version: str
) -> None:
    """Require the stack version to advance whenever a declared input changes."""
    verified = subprocess.run(
        ["git", "rev-parse", "--verify", f"{base_revision}^{{commit}}"],
        check=False,
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )
    if verified.returncode != 0:
        raise ValueError(
            f"could not resolve prompt-stack comparison base {base_revision!r}"
        )
    # Compare against merge base to isolate branch changes.
    merged = subprocess.run(
        ["git", "merge-base", verified.stdout.strip(), "HEAD"],
        check=False,
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )
    if merged.returncode != 0:
        raise ValueError(
            f"could not find a merge base with {base_revision!r}: "
            f"{merged.stderr.strip()}"
        )
    base = merged.stdout.strip()
    base_version_raw = _git_file_at(base, VERSION_PATH.name)
    # The first commit that introduces the version has no earlier ordering value.
    if base_version_raw is None:
        return
    base_version = base_version_raw.strip()
    base_order = _version_tuple(base_version, f"{base}:{VERSION_PATH.name}")
    current_order = _version_tuple(current_version, str(VERSION_PATH))

    current_files = {
        entry for profile in profiles for entry in (profile.prompt_stack or [])
    }
    base_files: set[str] = set()
    manifest_paths: set[str] = set()
    for root in sorted(SUPPORTED_PROFILE_ROOTS):
        relative = f"{root}/{STACK_MANIFEST_NAME}"
        old_files = _manifest_files_at(base, root)
        base_files.update(old_files)
        if old_files or any(
            profile.root == root and profile.prompt_stack for profile in profiles
        ):
            manifest_paths.add(relative)

    tracked = sorted(base_files | current_files | manifest_paths)
    changed = subprocess.run(
        ["git", "diff", "--quiet", f"{base}..HEAD", "--", *tracked],
        check=False,
        cwd=REPO_ROOT,
    )
    if changed.returncode not in (0, 1):
        raise RuntimeError("could not compare prompt-stack inputs against the base")
    if current_order < base_order:
        raise ValueError(
            f"{VERSION_PATH.name} regressed from {base_version} to {current_version}"
        )
    if changed.returncode == 1 and current_order <= base_order:
        raise ValueError(
            "declared prompt-stack inputs changed without advancing "
            f"{VERSION_PATH.name} beyond {base_version}"
        )


def load_profiles() -> list[Profile]:
    paths = sorted(PROFILES_DIR.glob("*.yml"))
    if not paths:
        raise ValueError(f"no profiles found in {PROFILES_DIR}")
    profiles = [Profile(p) for p in paths]

    roots = [p.root for p in profiles]
    duplicates = {r for r in roots if roots.count(r) > 1}
    if duplicates:
        raise ValueError(
            f"profiles share a root, so one would overwrite the other: {sorted(duplicates)}"
        )

    for outer in profiles:
        for inner in profiles:
            if outer is inner:
                continue
            if _is_within(Path(inner.root), Path(outer.root)):
                raise ValueError(
                    f"profile roots must not nest, so one would render inside the "
                    f"other: {outer.root!r} contains {inner.root!r}"
                )
    return profiles


def _is_within(child: Path, parent: Path) -> bool:
    """True when `child` is `parent` or sits beneath it, comparing path parts.

    Lexical on purpose: these are relative repo paths that need not exist yet,
    so `resolve()` would be both unnecessary and filesystem-dependent.
    """
    return child.parts[: len(parent.parts)] == parent.parts


def rendered_roster() -> list[str]:
    """Skill names to render — every directory under `prompts/skills/`.

    Derived from the filesystem rather than a manifest so that adding a
    rendered skill is one source directory plus whatever profile values it
    needs, with no third place to forget.
    """
    if not SKILLS_SRC.is_dir():
        return []
    roster: list[str] = []
    for entry in SKILLS_SRC.iterdir():
        if entry.is_symlink() and entry.is_dir():
            raise ValueError(f"skill source directories must not be symlinks: {entry}")
        if entry.is_dir():
            roster.append(entry.name)
    return sorted(roster)


def render_tree(
    engine: ModuleType, profiles: list[Profile], destination: Path, version: str
) -> list[Path]:
    """Render every skill, composed and vendored document under `destination`.

    Returns the written paths, relative to `destination`.
    """
    written: list[Path] = []
    for skill in rendered_roster():
        source_dir = SKILLS_SRC / skill
        for source in sorted(_source_files(source_dir)):
            relative = source.relative_to(source_dir)
            raw = source.read_bytes()
            for profile in profiles:
                target = destination / profile.root / "skills" / skill / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                _render_file(engine, raw, source, profile, skill, target)
                shutil.copymode(source, target)
                written.append(target.relative_to(destination))
    written.extend(render_composed_documents(engine, profiles, destination))
    written.extend(render_documents(profiles, destination))
    written.extend(render_forge_appendices(engine, profiles, destination))
    written.extend(write_stack_manifests(profiles, destination, version))
    if len(written) != len(set(written)):
        raise ValueError("multiple prompt sources own the same destination")
    return written


def _composition_source(relative: Path) -> Path:
    """Read only regular, non-symlink sources inside the authoring tree."""
    if (
        relative.is_absolute()
        or ".." in relative.parts
        or relative.parts[:1] != ("prompts",)
    ):
        raise ValueError(f"composition source must be inside prompts/: {relative}")
    current = REPO_ROOT
    for part in relative.parts:
        current /= part
        if current.is_symlink():
            raise ValueError(
                f"composition sources must not contain symlinks: {current}"
            )
    if not current.is_file():
        raise ValueError(f"composition source does not exist: {current}")
    return current


def composed_source_path(relative: str) -> Path:
    """Map an explicitly owned output to its engine's authoring template."""
    path = Path(relative)
    if (
        len(path.parts) < 2
        or path.parts[0] not in SUPPORTED_PROFILE_ROOTS
        or ".." in path.parts
        or path.as_posix() != relative
        or path.suffix != ".md"
    ):
        raise ValueError(f"invalid composed document destination: {relative!r}")
    return (
        Path("prompts/review") / path.parts[0][1:] / ("/".join(path.parts[1:]) + ".hbs")
    )


def render_composed_documents(
    engine: ModuleType, profiles: list[Profile], destination: Path
) -> list[Path]:
    """Compose all engine templates once, then substitute profile vocabulary."""
    if not COMPOSED_DOCUMENTS:
        return []
    variant_documents = FORGE_VARIANT_DOCUMENTS & COMPOSED_DOCUMENTS
    sources = {
        relative: _composition_source(composed_source_path(relative))
        for relative in sorted(COMPOSED_DOCUMENTS)
    }
    base_partials, forge_partials = _load_partials()
    expected = set(sources.values())
    for source in _source_files(REPO_ROOT / "prompts/review"):
        if source not in expected:
            raise ValueError(f"review template has no declared destination: {source}")
    templates = {
        name: source.read_text(encoding="utf-8") for name, source in sources.items()
    }
    for name, text in templates.items():
        if name not in variant_documents and FORGE_INCLUDE_RE.search(text):
            raise ValueError(
                f"{sources[name]} includes a forge partial but is not a "
                "forge-variant document"
            )

    def with_forge(forge: str) -> dict[str, str]:
        return base_partials | {
            f"{FORGE_PARTIAL_PREFIX}{name}": text
            for name, text in forge_partials[forge].items()
        }

    rendered = _compose(with_forge(DEFAULT_FORGE), templates)
    origin = {name: name for name in templates}
    for forge in FORGES:
        if forge == DEFAULT_FORGE:
            continue
        variants = {
            forge_variant_destination(name, forge): templates[name]
            for name in sorted(variant_documents)
        }
        rendered |= _compose(with_forge(forge), variants)
        origin |= {
            forge_variant_destination(name, forge): name
            for name in variant_documents
        }
    written: list[Path] = []
    profiles_by_root = {profile.root: profile for profile in profiles}
    for name in sorted(rendered):
        document = origin[name]
        source = sources[document]
        relative = Path(name)
        profile = profiles_by_root.get(relative.parts[0])
        if profile is None:
            continue
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        parts = Path(document).parts
        skill = parts[2] if parts[1] == "skills" else ""
        _render_file(
            engine, rendered[name].encode("utf-8"), source, profile, skill, target
        )
        shutil.copymode(source, target)
        written.append(relative)
    return written


def render_forge_appendices(
    engine: ModuleType, profiles: list[Profile], destination: Path
) -> list[Path]:
    """Write each non-default forge's variant of a `FORGE_APPENDIX_DOCUMENTS` output.

    Runs after the skill and vendored-document renders, so the default render it
    appends to is this render's own output.
    """
    if not FORGE_APPENDIX_DOCUMENTS:
        return []
    _, forge_partials = _load_partials()
    written: list[Path] = []
    for relative, (partial, skill) in sorted(FORGE_APPENDIX_DOCUMENTS.items()):
        if forge_partials[DEFAULT_FORGE].get(partial, "").strip():
            raise ValueError(
                f"the {DEFAULT_FORGE} forge appendix {partial!r} must be empty: "
                "the default render is the document itself"
            )
        for profile in profiles:
            base = destination / profile.root / relative
            if not base.is_file():
                raise ValueError(
                    f"forge appendix target was not rendered: {profile.root}/{relative}"
                )
            for forge in FORGES:
                if forge == DEFAULT_FORGE:
                    continue
                if partial not in forge_partials[forge]:
                    raise ValueError(f"forge {forge} has no {partial!r} partial")
                source = REPO_ROOT / "prompts/partials/forge" / forge / f"{partial}.hbs"
                out = Path(forge_variant_destination(f"{profile.root}/{relative}", forge))
                target = destination / out
                target.parent.mkdir(parents=True, exist_ok=True)
                text = forge_partials[forge][partial]
                if skill:
                    _render_file(
                        engine, text.encode("utf-8"), source, profile, skill, target
                    )
                    text = target.read_text(encoding="utf-8")
                elif _delimiter_residue(text):
                    raise ValueError(
                        f"{source} appends to a vendored document and may hold no placeholders"
                    )
                document = base.read_text(encoding="utf-8").rstrip("\n")
                target.write_text(
                    f"{document}\n\n{text.strip()}\n", encoding="utf-8"
                )
                shutil.copymode(base, target)
                written.append(out)
    return written


def _load_partials() -> tuple[dict[str, str], dict[str, dict[str, str]]]:
    """Read shared partials and each forge's partials, refusing an uneven set."""
    partial_root = REPO_ROOT / "prompts/partials"
    if partial_root.is_symlink():
        raise ValueError(
            f"composition sources must not contain symlinks: {partial_root}"
        )
    base: dict[str, str] = {}
    forges: dict[str, dict[str, str]] = {forge: {} for forge in FORGES}
    for source in sorted(_source_files(partial_root)):
        if source.suffix != ".hbs":
            raise ValueError(f"partial source must end in .hbs: {source}")
        name = source.relative_to(partial_root).with_suffix("").as_posix()
        text = source.read_text(encoding="utf-8")
        if not name.startswith(FORGE_PARTIAL_PREFIX):
            if FORGE_INCLUDE_RE.search(text):
                raise ValueError(
                    f"{source}: only a forge-variant template may include a forge partial"
                )
            base[name] = text
            continue
        parts = name.split("/")
        if len(parts) != 3 or parts[1] not in forges:
            raise ValueError(
                f"forge partial must be prompts/partials/forge/<forge>/<name>.hbs "
                f"with a forge in {', '.join(FORGES)}: {source}"
            )
        forges[parts[1]][parts[2]] = text
    names = {forge: set(found) for forge, found in forges.items()}
    reference = names[DEFAULT_FORGE]
    for forge, found in names.items():
        if found != reference:
            raise ValueError(
                f"forge partials differ: {forge} has {sorted(found)}, "
                f"{DEFAULT_FORGE} has {sorted(reference)}"
            )
    return base, forges


def _compose(partials: dict[str, str], templates: dict[str, str]) -> dict[str, str]:
    """Run the Handlebars composer over one partial set."""
    payload = {"partials": partials, "templates": templates}
    try:
        result = subprocess.run(
            ["node", str(COMPOSER_PATH)],
            input=json.dumps(payload),
            text=True,
            encoding="utf-8",
            capture_output=True,
            check=True,
        )
    except FileNotFoundError:
        raise RuntimeError("Node is required for prompt composition") from None
    except subprocess.CalledProcessError as exc:
        message = exc.stderr.strip()
        if "Cannot find module" in message:
            message += (
                "\nInstall authoring dependencies with "
                "`npm ci --prefix prompts --ignore-scripts`."
            )
        raise RuntimeError(message) from exc
    rendered = json.loads(result.stdout)
    if (
        not isinstance(rendered, dict)
        or rendered.keys() != templates.keys()
        or not all(isinstance(value, str) for value in rendered.values())
    ):
        raise ValueError("composer returned an invalid document set")
    return rendered


def render_documents(profiles: list[Profile], destination: Path) -> list[Path]:
    """Copy each `VENDORED_DOCUMENTS` source into every profile root, verbatim.

    One read per source, one write per root, no substitution: every copy is the
    source's bytes. That is what makes "the harness copy is the package's
    protocol document" a fact about the render rather than a claim in a README,
    and it is why a document does not go through `_render_file` — a placeholder
    that resolved differently per profile would be three documents wearing one
    name.
    """
    written: list[Path] = []
    for source_relative, root_relative in sorted(VENDORED_DOCUMENTS.items()):
        source = _document_source(source_relative, root_relative)
        raw = source.read_bytes()
        for profile in profiles:
            relative = Path(profile.root) / root_relative
            target = destination / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(raw)
            shutil.copymode(source, target)
            written.append(relative)
    return written


def _document_source(source_relative: str, root_relative: str) -> Path:
    """Resolve one vendored document source after rejecting a malformed entry.

    `VENDORED_DOCUMENTS` is a checked-in constant rather than user input, but it
    names both a file to read and a path to write under three roots, so a typo
    is validated here instead of being discovered as a confusing write.
    """
    source_path = Path(source_relative)
    root_path = Path(root_relative)
    for label, raw, candidate in (
        ("source", source_relative, source_path),
        ("destination", root_relative, root_path),
    ):
        if (
            not candidate.parts
            or raw.startswith("~")
            or candidate.is_absolute()
            or ".." in candidate.parts
            or candidate.as_posix() != raw
        ):
            raise ValueError(
                f"vendored document {label} must be a plain relative path: {raw!r}"
            )
    if root_path.as_posix() == STACK_MANIFEST_NAME:
        raise ValueError(
            f"vendored document destination must not collide with "
            f"{STACK_MANIFEST_NAME!r}: {root_relative!r}"
        )
    if root_path.parts[0] == "skills":
        # A *rendered* skill's directory is wholly owned by the skill render, and
        # `render_documents` runs after it, so a colliding vendored destination
        # would overwrite a rendered file with the source bytes and nothing would
        # say so: the path is in `written`, so `unowned_files` skips it,
        # `_manifest_text` dedupes the double entry, and `--check` compares
        # staging against a repo already holding those bytes. An unrendered skill
        # has no render to collide with, so the guard rejects the rendered
        # roster's directories rather than all of `skills/`.
        owned_skills = set(rendered_roster()) | set(RETIRED_SKILLS)
        if len(root_path.parts) < 2 or root_path.parts[1] in owned_skills:
            raise ValueError(
                f"vendored document destination must not sit inside a rendered "
                f"skill directory: {root_relative!r}"
            )
    source = REPO_ROOT / source_path
    current = REPO_ROOT
    for part in source_path.parts:
        current /= part
        if current.is_symlink():
            raise ValueError(
                f"vendored document sources must not contain symlinks: {current}"
            )
    if not source.is_file():
        raise ValueError(f"vendored document source does not exist: {source}")
    return source


def vendored_document_destinations() -> frozenset[str]:
    """Every repo-relative path the vendored-document render may write.

    Derived from the supported roots rather than the loaded profiles, matching
    how `_validate_generated_path` admits `<root>/prompt-stack.json`: the
    ownership domain is a property of this repository's harness set, so a path
    stays removable after the profile that produced it is deleted.
    """
    return frozenset(
        f"{root}/{relative}"
        for root in SUPPORTED_PROFILE_ROOTS
        for relative in set(VENDORED_DOCUMENTS.values()) | set(RETIRED_DOCUMENTS)
    )


def write_stack_manifests(
    profiles: list[Profile], destination: Path, version: str
) -> list[Path]:
    """Emit `<root>/prompt-stack.json` for every profile that declares a stack.

    The manifest is a build output for the same reason the rendered skills are:
    the prompt stack's identity stops depending on two copies of a hasher
    holding the same hard-coded list in the same order, and starts depending on
    one declaration that a render either satisfies or fails on.
    """
    written: list[Path] = []
    for profile in profiles:
        if profile.prompt_stack is None:
            continue
        engine_id = profile.values.get("ENGINE_ID")
        if not isinstance(engine_id, str) or not engine_id:
            raise ValueError(
                f"{profile.path}: a profile declaring `prompt_stack` must define "
                "`ENGINE_ID`, which names the engine the manifest identifies"
            )
        relative = Path(profile.root) / STACK_MANIFEST_NAME
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            _stack_manifest_text(engine_id, profile, version), encoding="utf-8"
        )
        written.append(relative)
    return written


def _stack_manifest_text(engine_id: str, profile: Profile, version: str) -> str:
    """Serialise one stack manifest.

    Two-space JSON with a trailing newline, which is what the repo's pinned
    Prettier produces — the emitted file sits inside a harness root the
    repo-wide `Prettier --check` covers, so a hand-rolled shape would fail the
    build on the renderer's own output.

    Paths are sorted here so the shipped artifact is the ordered one. The
    consumer sorts again rather than trusting this, because a manifest is a file
    that can be edited in a consumer checkout and the hash-input definition must
    not be one of the things such an edit can change.
    """
    payload = {
        "manifestVersion": STACK_MANIFEST_SCHEMA_VERSION,
        "promptStackVersion": version,
        "engine": engine_id,
        "root": profile.root,
        "files": sorted(profile.prompt_stack or []),
    }
    return f"{json.dumps(payload, indent=2, ensure_ascii=False)}\n"


def verify_stack_declarations(profiles: list[Profile], written: list[Path]) -> None:
    """Fail the render when a declared prompt-stack file does not exist.

    Without this the declaration degrades silently: the hasher reports a missing
    file as `absent`, which is the honest answer for a consumer that never
    received it and the wrong one for a file this repository renamed. Absence
    would move every digest at once and read downstream as a real
    prompt-generation change, with nothing anywhere saying a path went stale.
    """
    generated = {path.as_posix() for path in written}
    for profile in profiles:
        for entry in profile.prompt_stack or []:
            relative = Path(entry)
            try:
                _validate_generated_path(relative)
            except ValueError:
                renderer_owned = False
            else:
                renderer_owned = True
            if renderer_owned and entry in generated:
                continue
            if not renderer_owned and _regular_file_without_symlinks(relative):
                continue
            raise ValueError(
                f"{profile.path}: `prompt_stack` names a file that does not exist: "
                f"{entry!r}. Update the declaration when a prompt file is renamed "
                "or retired — a stack entry that silently reads as absent moves "
                "every digest at once."
            )


def _regular_file_without_symlinks(relative: Path) -> bool:
    """Return true only for an in-repo regular file with no symlink component."""
    current = REPO_ROOT
    for part in relative.parts:
        current /= part
        if current.is_symlink():
            return False
    return current.is_file()


def _source_files(source_dir: Path) -> Iterator[Path]:
    """Every renderable file under a skill source directory.

    Skips build artifacts — see `IGNORED_DIR_NAMES` / `IGNORED_SUFFIXES`. They
    are gitignored, so a reviewer never sees them, which is exactly why the
    renderer has to exclude them rather than rely on the tree being clean.
    """
    for path in source_dir.rglob("*"):
        if path.is_symlink():
            raise ValueError(f"skill source entries must not be symlinks: {path}")
        if not path.is_file():
            continue
        relative = path.relative_to(source_dir)
        if IGNORED_DIR_NAMES.intersection(relative.parts):
            continue
        if path.suffix in IGNORED_SUFFIXES:
            continue
        yield path


def _validate_generated_path(path: Path) -> None:
    """Prove a generated path belongs to an explicit root and rendered skill."""
    owned_skills = set(rendered_roster()) | set(RETIRED_SKILLS)
    if path.is_absolute() or ".." in path.parts:
        raise ValueError(
            f"path is outside the renderer ownership domain: {path.as_posix()!r}"
        )
    if (
        len(path.parts) == 2
        and path.parts[0] in SUPPORTED_PROFILE_ROOTS
        and path.parts[1] == STACK_MANIFEST_NAME
    ):
        return
    if path.as_posix() in vendored_document_destinations():
        return
    if path.as_posix() in COMPOSED_DOCUMENTS | RETIRED_COMPOSED_DOCUMENTS:
        composed_source_path(path.as_posix())
        return
    if path.as_posix() in FORGE_VARIANT_DESTINATIONS:
        return
    if (
        len(path.parts) < 4
        or path.parts[0] not in SUPPORTED_PROFILE_ROOTS
        or path.parts[1] != "skills"
        or path.parts[2] not in owned_skills
    ):
        raise ValueError(
            f"path is outside the renderer ownership domain: {path.as_posix()!r}"
        )


def _destination_path(relative: Path) -> Path:
    """Return a repository destination after rejecting every symlink component."""
    _validate_generated_path(relative)
    current = REPO_ROOT
    for part in relative.parts:
        current /= part
        if current.is_symlink():
            raise ValueError(
                f"generated destinations must not contain symlinks: {current}"
            )
    return current


def _manifest_text(written: list[Path]) -> str:
    """Canonical generated-path ownership record."""
    return "".join(f"{path.as_posix()}\n" for path in sorted(set(written)))


def _gitattributes_text(current: str, written: list[Path]) -> str:
    """`current` with its generated block replaced, or appended if absent.

    Only rendered Markdown is marked: GitHub then collapses those copies in PR
    diffs, while rendered scripts stay visible for review. Lines outside the
    block are left alone.
    """
    block = (
        GITATTRIBUTES_BEGIN
        + "".join(
            f"/{path.as_posix()} linguist-generated=true\n"
            for path in sorted(set(written))
            if path.suffix == ".md"
        )
        + GITATTRIBUTES_END
    )
    begins = current.count(GITATTRIBUTES_BEGIN)
    ends = current.count(GITATTRIBUTES_END)
    if begins == 0 and ends == 0:
        separator = "" if not current or current.endswith("\n") else "\n"
        return current + separator + block
    begin = current.find(GITATTRIBUTES_BEGIN)
    end = current.find(GITATTRIBUTES_END)
    if begins != 1 or ends != 1 or end < begin:
        raise ValueError(f"{GITATTRIBUTES_PATH}: malformed render-prompts block")
    return current[:begin] + block + current[end + len(GITATTRIBUTES_END) :]


def _read_gitattributes() -> str:
    if not GITATTRIBUTES_PATH.exists():
        return ""
    return GITATTRIBUTES_PATH.read_text(encoding="utf-8")


def _load_manifest(profiles: list[Profile]) -> list[Path]:
    """Read and validate the previously generated path set.

    Every entry is a path `_publish_outputs` may delete, which makes this the
    one input in the renderer that authorizes destruction. It is therefore
    constrained to the domain the renderer actually owns — `<declared profile
    root>/skills/...` — and not merely to "some directory named `skills`".

    Without the root check, `prompts/skills/<skill>/SKILL.md` satisfies every
    other condition, so a hand-edited or badly-merged line deletes a rendered
    skill's single source on the next write-mode run and reports success.
    """
    if MANIFEST_PATH.is_symlink():
        raise ValueError(
            f"generated-path manifest must not be a symlink: {MANIFEST_PATH}"
        )
    if not MANIFEST_PATH.exists():
        return []
    paths: list[Path] = []
    for raw in MANIFEST_PATH.read_text(encoding="utf-8").splitlines():
        path = Path(raw)
        try:
            if not raw:
                raise ValueError
            _validate_generated_path(path)
        except ValueError:
            raise ValueError(f"{MANIFEST_PATH}: invalid generated path: {raw!r}")
        paths.append(path)
    if len(paths) != len(set(paths)):
        raise ValueError(f"{MANIFEST_PATH}: duplicate generated paths")
    return paths


def unowned_files(profiles: list[Profile], written: list[Path]) -> list[Path]:
    """Return files sitting inside a rendered skill directory that no render wrote.

    The generated-path inventory answers "did every file we produced survive?".
    It cannot answer "is there anything else in there?", because a file the
    renderer never emitted is in neither the inventory nor the written set and
    so is reported by nothing — a hand-added `EXTRA.md`, or a `scripts/exfil.py`
    that a `SKILL.md` sources, sat in a tree the drift gate called clean.

    The ownership rule this closes the gap with: a rendered skill's directory in
    a harness root is **wholly** owned by the renderer. Everything in it comes
    from `prompts/skills/<skill>/`, so anything else is drift regardless of who
    put it there — which is the only rule that does not require the gate to
    guess at intent. The single exception is the build artifacts the render step
    already excludes at the source (`__pycache__`, `.pyc`, `.pyo`), because CI's own
    compile step drops those next to the rendered issue scripts and failing on
    them would turn the gate red for something no PR did.

    Retired skills are swept too, so retiring a skill empties its directory
    rather than leaving whatever the inventory did not happen to name.
    """
    owned_skills = sorted(set(rendered_roster()) | set(RETIRED_SKILLS))
    generated = set(written)
    found: list[Path] = []
    for profile in profiles:
        for skill in owned_skills:
            skill_dir = REPO_ROOT / profile.root / "skills" / skill
            for path in _existing_files(skill_dir):
                relative = path.relative_to(REPO_ROOT)
                if relative in generated:
                    continue
                found.append(relative)
    return sorted(set(found))


def _existing_files(directory: Path) -> Iterator[Path]:
    """Walk a rendered skill directory without following symlinked directories.

    A symlink is yielded as a file so it is reported and removed like any other
    unowned entry, and never descended into: a link to `/` inside a harness root
    would otherwise turn a drift check into a filesystem-wide walk, and the
    thing being defended against here is a hostile addition to that directory.
    """
    if directory.is_symlink() or not directory.is_dir():
        return
    for entry in sorted(directory.iterdir()):
        if entry.is_symlink():
            yield entry
        elif entry.is_dir():
            if entry.name in IGNORED_DIR_NAMES:
                continue
            yield from _existing_files(entry)
        elif entry.is_file():
            if entry.suffix in IGNORED_SUFFIXES:
                continue
            yield entry


def _remove_unowned(relative: Path) -> None:
    """Delete one unowned file after re-proving it is inside a skill we own."""
    _validate_generated_path(relative)
    if len(relative.parts) < 4 or relative.parts[1] != "skills":
        raise ValueError(
            f"refusing to remove a path outside a rendered skill directory: "
            f"{relative.as_posix()!r}"
        )
    target = REPO_ROOT / relative
    if target.is_file() or target.is_symlink():
        target.unlink()


def _publish_outputs(
    staging: Path,
    written: list[Path],
    previously_owned: list[Path],
    profiles: list[Profile],
    unowned: list[Path],
) -> None:
    """Replace the generated path set and remove outputs retired from source."""
    current = set(written)
    for relative in unowned:
        _remove_unowned(relative)
    for relative in sorted(set(previously_owned) - current):
        target = _destination_path(relative)
        if target.is_file() or target.is_symlink():
            target.unlink()
    for relative in written:
        target = _destination_path(relative)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(staging / relative, target)
    MANIFEST_PATH.parent.mkdir(parents=True, exist_ok=True)
    MANIFEST_PATH.write_text(_manifest_text(written), encoding="utf-8")
    GITATTRIBUTES_PATH.write_text(
        _gitattributes_text(_read_gitattributes(), written), encoding="utf-8"
    )


def _render_file(
    engine: ModuleType,
    raw: bytes,
    source: Path,
    profile: Profile,
    skill: str,
    target: Path,
) -> None:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        # Pass binary files through, but reject invalid UTF-8 with delimiters.
        if _delimiter_residue(raw.decode("utf-8", "replace")):
            raise ValueError(
                f"{source} is not valid UTF-8 but contains placeholder delimiters. "
                "Re-save it as UTF-8; byte-passthrough is for binary assets only."
            )
        target.write_bytes(raw)
        return

    values = profile.values_for(skill)
    found = sorted(set(engine.PLACEHOLDER_RE.findall(text)))

    undefined = [
        key
        for key in found
        if key not in values or (values[key] is None and key not in COLLAPSE_KEYS)
    ]
    if undefined:
        raise ValueError(
            f"{source} uses placeholders with no value in {profile.path.name}: "
            f"{', '.join(undefined)}"
        )

    # Pass only placeholders found in this file to avoid unused key warnings.
    rendered = engine.substitute(
        text,
        values,
        target_keys=found,
        source=str(source.relative_to(REPO_ROOT)),
        collapse_empty_substitutions=[k for k in COLLAPSE_KEYS if k in found],
    )
    residue = _delimiter_residue(rendered)
    if residue:
        raise ValueError(
            f"{source} rendered for {profile.name} still contains placeholder "
            f"delimiters: {', '.join(residue)}. A placeholder that survives "
            f"substitution is usually mangled — check that the source is "
            f"excluded from Prettier and that the key matches "
            f"{engine.PLACEHOLDER_RE.pattern}."
        )
    target.write_text(rendered, encoding="utf-8")


def _delimiter_residue(text: str) -> list[str]:
    """Return the distinct `<<…>>`-ish fragments left in rendered output."""
    return sorted({match.group(0) for match in RESIDUE_RE.finditer(text)})


def format_markdown(destination: Path, written: list[Path]) -> None:
    """Run Prettier over the rendered Markdown, in place."""
    # Vendored documents are already Prettier-checked at their source.
    vendored = vendored_document_destinations()
    targets = [
        str(destination / p)
        for p in written
        if p.suffix in FORMATTED_SUFFIXES and p.as_posix() not in vendored
    ]
    if not targets:
        return
    try:
        subprocess.run(
            [
                "npx",
                "--yes",
                PRETTIER,
                # Name config explicitly for staging trees outside repo root.
                "--config",
                str(REPO_ROOT / ".prettierrc"),
                "--log-level",
                "warn",
                "--write",
                *targets,
            ],
            check=True,
            cwd=REPO_ROOT,
        )
    except FileNotFoundError:
        raise RuntimeError(
            "npx not found. The renderer normalizes Markdown with "
            f"{PRETTIER}; install Node 20+ or run this in CI."
        ) from None


def render_budget_regions(*, check: bool) -> bool:
    """Keep the budget protocol identical inside otherwise distinct engines.

    Inline regions preserve the controllers' existing pinned-file trust boundary;
    consumers need no additional runtime import or executable dependency.
    """
    clean = True
    for suffix, name, region in (
        ("py", "agent-loop-state.py", "budget"),
        ("sh", "agent-loop.sh", "budget"),
        ("sh", "agent-loop.sh", "publication"),
    ):
        source = (SCRIPT_DIR / f"agent-loop-{region}.{suffix}.inc").read_text()
        for root in sorted(SUPPORTED_PROFILE_ROOTS):
            target = REPO_ROOT / root / "skills/agent-loop/scripts" / name
            text = target.read_text()
            begin, end = f"# agent-loop-{region}:begin\n", f"# agent-loop-{region}:end"
            if text.count(begin) != 1 or text.count(end) != 1:
                raise ValueError(f"{target}: expected exactly one {region} region")
            prefix, rest = text.split(begin)
            old, tail = rest.split(end)
            if old == source:
                continue
            if check:
                sys.stderr.write(f"{region} region drift: {target}\n")
                clean = False
            else:
                target.write_text(prefix + begin + source + end + tail)
    return clean


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check",
        action="store_true",
        help="verify the committed harness roots match a fresh render; write nothing",
    )
    parser.add_argument(
        "--check-version-against",
        metavar="REVISION",
        help="require the stack version to advance when declared inputs changed",
    )
    args = parser.parse_args(argv)

    if args.check_version_against and not args.check:
        parser.error("--check-version-against requires --check")

    engine = _load_sync_engine()
    profiles = load_profiles()
    version = load_prompt_stack_version()
    if args.check_version_against:
        verify_prompt_stack_version(args.check_version_against, profiles, version)
    roster = rendered_roster()
    if not roster:
        sys.stderr.write(f"no skill sources found under {SKILLS_SRC}\n")
        return 1

    with tempfile.TemporaryDirectory() as tmp:
        staging = Path(tmp)
        written = render_tree(engine, profiles, staging, version)
        verify_stack_declarations(profiles, written)
        format_markdown(staging, written)
        previously_owned = _load_manifest(profiles)
        unowned = unowned_files(profiles, written)

        if args.check:
            budget_clean = render_budget_regions(check=True)
            drift = _report_drift(staging, written, previously_owned, unowned)
            return drift if budget_clean else 1

        render_budget_regions(check=False)
        _publish_outputs(staging, written, previously_owned, profiles, unowned)

    print(
        f"rendered {len(roster)} skill(s) into {len(profiles)} harness root(s): "
        f"{', '.join(p.root for p in profiles)} at prompt stack version {version}"
    )
    return 0


def _report_drift(
    staging: Path,
    written: list[Path],
    previously_owned: list[Path],
    unowned: list[Path],
) -> int:
    missing: list[Path] = []
    differing: list[Path] = []
    stale = sorted(set(previously_owned) - set(written))
    # Exclude stale paths from unowned list to avoid duplicate reporting.
    unowned = [path for path in unowned if path not in set(stale)]
    for relative in written:
        committed = _destination_path(relative)
        if not committed.exists():
            missing.append(relative)
        elif not filecmp.cmp(staging / relative, committed, shallow=False):
            differing.append(relative)
        elif (
            staging / relative
        ).stat().st_mode & 0o111 != committed.stat().st_mode & 0o111:
            differing.append(relative)

    manifest_drift = not MANIFEST_PATH.exists() or MANIFEST_PATH.read_text(
        encoding="utf-8"
    ) != _manifest_text(written)

    committed_attributes = _read_gitattributes()
    attributes_drift = committed_attributes != _gitattributes_text(
        committed_attributes, written
    )

    if (
        not missing
        and not differing
        and not stale
        and not unowned
        and not manifest_drift
        and not attributes_drift
    ):
        print(f"rendered output matches all {len(written)} committed file(s)")
        return 0

    sys.stderr.write("rendered output does not match the committed harness roots.\n")
    for relative in missing:
        sys.stderr.write(f"  missing:   {relative}\n")
    for relative in differing:
        sys.stderr.write(f"  differs:   {relative}\n")
    for relative in stale:
        sys.stderr.write(f"  stale:     {relative}\n")
    for relative in unowned:
        sys.stderr.write(f"  unowned:   {relative}\n")
    if manifest_drift:
        sys.stderr.write(f"  differs:   {MANIFEST_PATH.relative_to(REPO_ROOT)}\n")
    if attributes_drift:
        sys.stderr.write(f"  differs:   {GITATTRIBUTES_PATH.relative_to(REPO_ROOT)}\n")
    sys.stderr.write(
        "\nThe harness roots are generated. Edit the source in `prompts/skills/`, "
        "`prompts/review/`, or `prompts/partials/` "
        "(or the value in `prompts/profiles/`, or the vendored document source "
        "named in `VENDORED_DOCUMENTS`), then run:\n"
        "  python3 scripts/render-prompts.py\n"
    )
    if unowned:
        sys.stderr.write(
            "\nA rendered skill directory is wholly owned by the renderer, so a "
            "file it did not emit is drift whoever added it. Move it into "
            "`prompts/skills/<skill>/` if it belongs in the prompt, or delete "
            "it; a write-mode render removes it.\n"
        )
    for relative in differing:
        sys.stderr.write(f"\n--- diff: {relative} ---\n")
        # Capture and re-emit diff output to avoid fileno issues under pytest.
        diff = subprocess.run(
            ["diff", "-u", str(REPO_ROOT / relative), str(staging / relative)],
            check=False,
            capture_output=True,
            text=True,
        )
        sys.stderr.write(diff.stdout)
    return 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, RuntimeError) as exc:
        sys.stderr.write(f"❌ {exc}\n")
        sys.exit(1)
