"""Frontmatter invariants for every `.claude/skills/*/SKILL.md`.

Three things these guard, in increasing order of how expensive the
failure is:

1. The frontmatter parses as YAML at all. `argument-hint` values are
   full of `[`, `|`, and `<...>`, and an unquoted value starting with
   `[` is read as a flow sequence rather than a string — which is how
   `pr-stats` shipped with unparseable frontmatter that nothing caught.
2. `name` matches the directory, so `/name` resolves to the skill a
   reader expects to find at that path.
3. **A skill that another skill invokes via the `Skill()` tool is not
   user-invoked.** `disable-model-invocation: true` removes a skill from
   the model's reach; whether a user-invoked skill stays reachable from
   another skill's body is undocumented, so the chain steps
   (`/refactorpass`, `/critique`, `/deepcritique`) have to stay model-invoked.
   Flipping one is a silent break — the chain simply stops running its
   tail, with no error — so it is worth a test rather than a comment.
   The same holds for prose that tells the model, not the human, to start
   a skill ("Run `/auto-glance <n>` yourself"): Claude Code refuses that
   Skill call when the target is user-invoked.

The tests at the end check the run controller's documented commands, flags
and paths against its parser, and markdown anchor links against headings.
"""

from __future__ import annotations

import argparse
import functools
import importlib.util
import os
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
SKILLS_DIR = REPO_ROOT / ".claude" / "skills"

# `Skill(skill="foo")` / `Skill(skill='foo')` — a programmatic invocation
# of one skill from another skill's body. Prose mentions of `/foo` are
# deliberately not matched: they instruct the human, not the model, so
# they survive a skill becoming user-invoked.
SKILL_TOOL_CALL = re.compile(r"""Skill\(\s*skill\s*=\s*["']([a-z0-9-]+)["']""")

# "Run `/foo <args>` yourself" — prose telling this session to start
# another skill rather than asking the human to type it. Bounded to one
# clause so a later, unrelated "yourself" does not match.
PROSE_SELF_INVOCATION = re.compile(
    r"""\b[Rr]un `/([a-z0-9-]+)[^`]*`[^.;`]{0,80}?\byourself\b"""
)

SKILL_FILES = sorted(SKILLS_DIR.glob("*/SKILL.md"))


def _split_frontmatter(path: Path) -> tuple[str, str]:
    text = path.read_text()
    if not text.startswith("---\n"):
        raise AssertionError(f"{path} does not open with a `---` frontmatter fence")
    try:
        end = text.index("\n---\n", 3)
    except ValueError as exc:  # pragma: no cover - defensive
        raise AssertionError(f"{path} has an unterminated frontmatter block") from exc
    return text[4 : end + 1], text[end + 5 :]


def _frontmatter(path: Path) -> dict[str, Any]:
    raw, _ = _split_frontmatter(path)
    loaded = yaml.safe_load(raw)
    assert isinstance(loaded, dict), f"{path} frontmatter is not a mapping"
    return loaded


def test_skill_files_found() -> None:
    """Guard the glob itself — an empty list would pass every test below."""
    assert len(SKILL_FILES) >= 10


@pytest.mark.parametrize("path", SKILL_FILES, ids=lambda p: p.parent.name)
def test_frontmatter_parses_as_yaml(path: Path) -> None:
    """A value like `argument-hint: [--months N | ...]` is a YAML flow
    sequence, not a string, and fails to parse. Quote it."""
    _frontmatter(path)


@pytest.mark.parametrize("path", SKILL_FILES, ids=lambda p: p.parent.name)
def test_name_matches_directory(path: Path) -> None:
    assert _frontmatter(path).get("name") == path.parent.name


@pytest.mark.parametrize("path", SKILL_FILES, ids=lambda p: p.parent.name)
def test_invocation_fields_are_booleans(path: Path) -> None:
    fm = _frontmatter(path)
    for field in ("disable-model-invocation", "user-invocable"):
        if field in fm:
            assert isinstance(fm[field], bool), (
                f"{path.parent.name}: `{field}` is {fm[field]!r}; "
                f"an unquoted YAML string like `\"true\"` will not gate invocation"
            )


@pytest.mark.parametrize("path", SKILL_FILES, ids=lambda p: p.parent.name)
def test_user_invoked_skills_keep_a_description(path: Path) -> None:
    """The description is dropped from model context when a skill is
    user-invoked, but it still names the skill in the human's picker."""
    fm = _frontmatter(path)
    if fm.get("disable-model-invocation"):
        assert str(fm.get("description", "")).strip(), (
            f"{path.parent.name}: user-invoked skills still need a "
            f"human-facing description"
        )


def test_skill_tool_targets_remain_model_invoked() -> None:
    """Any skill reached via `Skill(skill=...)` from another skill must
    stay model-invoked, or that call silently stops firing."""
    user_invoked = {
        p.parent.name for p in SKILL_FILES if _frontmatter(p).get("disable-model-invocation")
    }
    local_skills = {p.parent.name for p in SKILL_FILES}

    violations: list[str] = []
    for path in SKILL_FILES:
        _, body = _split_frontmatter(path)
        for target in SKILL_TOOL_CALL.findall(body):
            # Built-ins such as `Skill(skill="simplify")` live outside this
            # repo and carry no frontmatter here to check.
            if target in local_skills and target in user_invoked:
                violations.append(f"{path.parent.name} -> Skill(skill=\"{target}\")")

    assert not violations, (
        "these skills invoke a user-invoked skill via the Skill tool, which "
        "will not fire: " + "; ".join(sorted(violations))
    )


def _user_invoked_targets(body: str, user_invoked: set[str]) -> list[str]:
    targets = SKILL_TOOL_CALL.findall(body) + PROSE_SELF_INVOCATION.findall(body)
    return sorted({t for t in targets if t in user_invoked})


def test_prose_self_invocation_pattern() -> None:
    """Pin what the prose pattern does and does not treat as a model call."""
    user_invoked = {"auto-glance", "hreview"}
    assert _user_invoked_targets(
        "Run `/auto-glance <n> --author <author>` yourself in this herder session.",
        user_invoked,
    ) == ["auto-glance"]
    assert _user_invoked_targets(
        'then Skill(skill="hreview") to continue', user_invoked
    ) == ["hreview"]
    # Instructions to the human, or "yourself" in a later sentence, are not calls.
    assert _user_invoked_targets("Type `/hreview <n>` to start it.", user_invoked) == []
    assert (
        _user_invoked_targets(
            "Run `/hreview <n>` in a new tab. Check it yourself.", user_invoked
        )
        == []
    )


def test_skills_run_by_another_skill_stay_model_invoked() -> None:
    """A skill body that tells the session to run another skill itself —
    by the Skill tool or in prose — needs that skill model-invoked."""
    user_invoked = {
        p.parent.name
        for p in SKILL_FILES
        if _frontmatter(p).get("disable-model-invocation")
    }
    violations = [
        f"{path.parent.name} -> {target}"
        for path in SKILL_FILES
        for target in _user_invoked_targets(_split_frontmatter(path)[1], user_invoked)
    ]
    assert not violations, (
        "these skills tell the model to run a user-invoked skill, which "
        "Claude Code refuses: " + "; ".join(violations)
    )


def test_auto_glance_is_model_invoked_for_the_herder() -> None:
    """hreview runs auto-glance in the herder session at the glance gate."""
    assert not _frontmatter(SKILLS_DIR / "auto-glance" / "SKILL.md").get(
        "disable-model-invocation"
    )


def _manifest_targets() -> list[dict[str, Any]]:
    """Every target in the manifest, harness sets then the shared set.

    Flattened in the order the engine walks them, so an ordering question
    asked of this list is the same question the sync answers.
    """
    manifest = yaml.safe_load((REPO_ROOT / "scripts" / "sync-targets.yml").read_text())
    collected: list[dict[str, Any]] = []
    for harness in (manifest.get("harnesses") or {}).values():
        collected.extend((harness or {}).get("targets") or [])
    collected.extend((manifest.get("shared") or {}).get("targets") or [])
    return collected


def test_reissued_destinations_are_deleted_before_they_are_written() -> None:
    """A destination that is both retired and reissued must have its
    `delete: true` entry BEFORE its copy entry in the manifest.

    `sync-engine.py` walks targets in list order and does not dedup by
    destination, so a copy placed before the delete is written and then
    unlinked in the same run — the consumer silently never receives the
    file, and the sync log reads as a success. `/grill` is the live case:
    the old review skill is retired at the same path the new pre-code
    interview skill is written to.
    """
    first_copy: dict[str, int] = {}
    last_delete: dict[str, int] = {}
    for index, target in enumerate(_manifest_targets()):
        dest = target.get("destination")
        if not dest:
            continue
        if target.get("delete"):
            last_delete[dest] = index
        elif dest not in first_copy:
            first_copy[dest] = index

    clobbered = sorted(
        dest
        for dest, copy_index in first_copy.items()
        if dest in last_delete and last_delete[dest] > copy_index
    )

    assert not clobbered, (
        "these destinations are written and then deleted in the same sync run, "
        "so consumers never receive them — move the copy entry below the "
        "`delete: true` entry: " + "; ".join(clobbered)
    )


def test_review_skills_define_wrapper_and_standalone_v3_finalization() -> None:
    """The wrapper-versus-standalone finalization rule decides who owns a pass
    attestation, and it is carried only by prose in four synced files. This
    test moved here when `tests/test_review_ledger.py` was retired alongside
    the Python ledger: every other test in that file exercised the ledger's
    internals and now lives with the implementation upstream, but this one
    asserts *this* repository's skill prompts, which no upstream package can
    see. Without it, an edit that drops the rule from one of these files ships
    to every consumer with nothing failing.
    """
    ledger = (REPO_ROOT / ".claude/references/local-review-ledger.md").read_text(
        encoding="utf-8"
    )
    deepcritique = (REPO_ROOT / ".claude/skills/deepcritique/SKILL.md").read_text(
        encoding="utf-8"
    )
    critique = (REPO_ROOT / ".claude/skills/critique/SKILL.md").read_text(
        encoding="utf-8"
    )
    codex_review = (REPO_ROOT / ".claude/skills/codex-review/SKILL.md").read_text(
        encoding="utf-8"
    )

    assert "Finalize wrapper and standalone results" in ledger
    assert "helper returns `verified: true`" in ledger
    assert "Do not emit `clean` for a cleanup-moved enclosing hook" in deepcritique
    assert "the enclosing review hook did not move" in critique
    for skill in (deepcritique, critique, codex_review):
        # deepcritique spells the rule out rather than naming it, because its
        # final critique lane is the one that finalizes the result.
        assert "standalone pass" in skill
    for skill in (critique, codex_review):
        assert "wrapper/standalone" in skill


def test_review_tier_contract_is_consistent_across_review_skills() -> None:
    """Tier control flow is prompt-level behavior synced to every consumer."""

    def normalized(path: str) -> str:
        return " ".join((REPO_ROOT / path).read_text(encoding="utf-8").split())

    workflow = normalized(".claude/REVIEW_WORKFLOW.md")
    ledger = normalized(".claude/references/local-review-ledger.md")
    reviewit = normalized(".claude/skills/reviewit/SKILL.md")
    critique = normalized(".claude/skills/critique/SKILL.md")
    deepcritique = normalized(".claude/skills/deepcritique/SKILL.md")
    codex_review = normalized(".claude/skills/codex-review/SKILL.md")

    assert "authenticated GitHub actor" in ledger
    assert "latest accepted comment" in ledger
    assert "Prompt surface — source, whatever the extension" in ledger
    assert "direct human `deep` request is trigger 6" in reviewit
    assert "direct human `deep` request is trigger 6" in critique
    assert "all owning lenses for every recorded trigger" in deepcritique
    assert "any round whose resolved stance is convergence" in codex_review
    assert (
        "`codex-review` cross-check is the documented vendor-specific exception"
        in workflow
    )


def test_telemetry_snapshot_follows_mandatory_review_identity() -> None:
    """Blocked telemetry is possible only after every required identity exists."""

    critique = (REPO_ROOT / ".claude/skills/critique/SKILL.md").read_text(
        encoding="utf-8"
    )
    refactorpass = (REPO_ROOT / ".claude/skills/refactorpass/SKILL.md").read_text(
        encoding="utf-8"
    )

    assert critique.index("Resolve the round and stance now") < critique.index(
        "Take the pass telemetry snapshot now"
    )
    assert critique.index("Take the pass telemetry snapshot now") < critique.index(
        "Read every prior review thread"
    )
    assert refactorpass.index(
        "Resolve the enclosing review round and stance"
    ) < refactorpass.index("Take the pass telemetry snapshot now")
    for skill in (critique, refactorpass):
        assert "telemetry not emitted: boundary unresolved" in skill


# --- Documented controller commands and anchors agree with the code ----------
#
# The review workflow and the review skills carry the run controller's command
# contract only as prose, in every harness root. These tests read that prose
# for relationships the code can confirm, not for its wording.

HARNESS_ROOTS = (".claude", ".codex", ".agents")
CONTROLLER = "local-review-handoff.py"
CONTROLLER_PATH = f"skills/critique/scripts/{CONTROLLER}"

_FENCE_OPEN = re.compile(r"^ {0,3}(`{3,}|~{3,})")
_INLINE_CODE = re.compile(r"(`+)(.+?)\1", re.S)
_SHELL_SEPARATORS = frozenset({"&&", "||", "|", ";"})
_QUOTES = "\"'"
_QUALIFIED_CONTROLLER = re.compile(rf"[\w.-]+(?:/[\w.-]+)*/{re.escape(CONTROLLER)}")
# Any path into a harness root's skill scripts, read to its end, so a misspelled
# file name (in an alias definition or anywhere else) is caught, not skipped.
_SKILL_SCRIPT_PATH = re.compile(
    r"(?<![\w.-])(?:\.claude|\.codex|\.agents)/skills/[\w.-]+/scripts/[^\s`'\"()\[\],;:]+"
)
_CONTROLLER_ALIAS = re.compile(
    rf"`(\w+)`\s*=\s*`(?:[^`\s]*/)?{re.escape(CONTROLLER)}`"
)
_HEADING = re.compile(r"^ {0,3}#{1,6}[ \t]+(.*?)(?:[ \t]+#+)?[ \t]*$")
_HTML_ANCHOR = re.compile(r"""<a\s+(?:id|name)=["']([^"']+)["']""")
_INLINE_LINK = re.compile(r"\[[^\]]*\]\(<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\)")
_REFERENCE_LINK = re.compile(r"^ {0,3}\[[^\]]+\]:\s*<?([^\s>]+)")


def _harness_markdown() -> list[Path]:
    return sorted(
        path for root in HARNESS_ROOTS for path in (REPO_ROOT / root).rglob("*.md")
    )


def _split_fences(text: str) -> tuple[list[str], list[str]]:
    """Return (prose lines, fenced code block bodies) of a markdown document."""
    prose: list[str] = []
    blocks: list[str] = []
    fence: str | None = None
    body: list[str] = []
    for line in text.splitlines():
        if fence is None:
            opened = _FENCE_OPEN.match(line)
            if opened:
                fence, body = opened.group(1), []
            else:
                prose.append(line)
            continue
        closing = line.strip()
        if closing and set(closing) == {fence[0]} and len(closing) >= len(fence):
            blocks.append("\n".join(body))
            fence = None
        else:
            body.append(line)
    if fence is not None:
        blocks.append("\n".join(body))
    return prose, blocks


def _code_text(text: str) -> list[str]:
    """Every fenced block and inline code span of a markdown document.

    A newline inside a code span renders as a space, so a wrapped span is one line.
    """
    prose, blocks = _split_fences(text)
    spans = [
        match.group(2).replace("\n", " ")
        for match in _INLINE_CODE.finditer("\n".join(prose))
    ]
    return blocks + spans


@functools.cache
def _controller_commands() -> dict[str, frozenset[str]]:
    """Each controller subcommand mapped to its long flags, from the real parser."""
    path = REPO_ROOT / ".claude" / CONTROLLER_PATH
    spec = importlib.util.spec_from_file_location("documented_controller", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    parser: argparse.ArgumentParser = module._parser()
    subparsers = next(
        action
        for action in parser._actions
        if isinstance(action, argparse._SubParsersAction)
    )
    return {
        name: frozenset(
            option for option in sub._option_string_actions if option.startswith("--")
        )
        for name, sub in subparsers.choices.items()
    }


def _documented_invocations(path: Path) -> Iterator[tuple[str, list[str]]]:
    """Yield (subcommand, flags) for each documented controller invocation.

    A documented invocation is a word naming the controller followed by more
    words, inside a fenced block or an inline code span. A word names the
    controller when, without its quotes, it is `local-review-handoff.py`, ends
    in `/local-review-handoff.py`, or is `$X` or `${X}` where the document
    defines `` `X` = `<path>/local-review-handoff.py` ``. The next word is the
    subcommand, whatever it is. Its flags are every word after it that starts
    with `-` (read up to any `=value`), up to the end of the shell command or the
    next invocation; a trailing backslash continues the command on the next line.
    """
    text = path.read_text(encoding="utf-8")
    aliases = _CONTROLLER_ALIAS.findall(text)
    names = {f"${alias}" for alias in aliases} | {f"${{{alias}}}" for alias in aliases}

    def names_controller(word: str) -> bool:
        word = word.strip(_QUOTES)
        return word in names or word == CONTROLLER or word.endswith(f"/{CONTROLLER}")

    for code in _code_text(text):
        for line in code.replace("\\\n", " ").splitlines():
            words = line.split()
            starts = [i for i, word in enumerate(words) if names_controller(word)]
            for start, end in zip(starts, starts[1:] + [len(words)]):
                if start + 1 == end:
                    continue  # the bare name, as prose mentions it
                flags: list[str] = []
                for word in words[start + 2 : end]:
                    if word in _SHELL_SEPARATORS:
                        break
                    bare = word.strip(_QUOTES).rstrip(";")
                    if bare.startswith("-"):
                        flags.append(bare.partition("=")[0])
                    if word.endswith(";"):
                        break
                yield words[start + 1].strip(_QUOTES), flags


def test_documented_controller_invocations_match_its_parser() -> None:
    """Every documented controller subcommand and long flag exists in the parser.

    See `_documented_invocations` for what counts as one; prose that names a
    command without the controller's name or alias is not read. A misspelled
    flag or a removed subcommand otherwise ships to every consumer with CI green.
    """
    commands = _controller_commands()
    problems: list[str] = []
    seen = 0
    for path in _harness_markdown():
        for subcommand, flags in _documented_invocations(path):
            seen += 1
            where = path.relative_to(REPO_ROOT)
            if subcommand not in commands:
                problems.append(f"{where}: unknown subcommand `{subcommand}`")
                continue
            problems.extend(
                f"{where}: `{subcommand}` has no option `{flag}`"
                for flag in flags
                if flag not in commands[subcommand]
            )
    assert seen, "no documented controller invocation was found"
    assert not problems, "\n".join(problems)


def test_documented_controller_paths_name_their_own_root() -> None:
    """A path to the controller names this harness root's copy, which exists.

    Each root installs its own copy, and a consumer may install only one root,
    so `.codex` prose pointing at `.claude/...` names a file that may not be there.
    Every path to a skill script under a harness root must also exist, so a
    misspelled controller name in an alias definition fails here instead of
    silently dropping that alias's invocations from the parser check.
    """
    problems: list[str] = []
    for path in _harness_markdown():
        where = path.relative_to(REPO_ROOT)
        root = where.parts[0]
        text = path.read_text(encoding="utf-8")
        expected = f"{root}/{CONTROLLER_PATH}"
        problems.extend(
            f"{where}: `{named}` is not `{expected}`"
            for named in _QUALIFIED_CONTROLLER.findall(text)
            if named != expected
        )
        problems.extend(
            f"{where}: `{named}` does not exist"
            for named in _SKILL_SCRIPT_PATH.findall(text)
            if not (REPO_ROOT / named.rstrip(".")).exists()
        )
    for root in HARNESS_ROOTS:
        assert (REPO_ROOT / root / CONTROLLER_PATH).is_file()
    assert not problems, "\n".join(problems)


def _command_inventory(root: str) -> tuple[set[str], set[str]]:
    """The review workflow's listed controller commands and its disclaimed ones.

    The disclaimer is the sentence naming "neither `a` nor `b`"; the inventory
    is the sentence before it, and every backticked span in it is listed.
    """
    text = " ".join(
        (REPO_ROOT / root / "REVIEW_WORKFLOW.md").read_text(encoding="utf-8").split()
    )
    sentences = re.split(r"(?<=[.!?])\s+", text)
    for index, sentence in enumerate(sentences[1:], start=1):
        disclaimed = re.search(r"neither `([^`]+)` nor `([^`]+)`", sentence)
        if disclaimed:
            listed = re.findall(r"`([^`]+)`", sentences[index - 1])
            return set(listed), set(disclaimed.groups())
    raise AssertionError(f"{root}/REVIEW_WORKFLOW.md no longer disclaims two commands")


# `.codex/REVIEW_WORKFLOW.md` documents each command where it is used and has no
# inventory sentence.
INVENTORY_ROOTS = (".claude", ".agents")

# Subcommands the inventory sentence is known to leave out, though it calls the
# list complete. Remove a name once the sentence lists it; any other omission fails.
INVENTORY_KNOWN_OMISSIONS = frozenset(
    {"authorize-fix", "recover-pass", "transition-run", "user-handoff"}
)


@pytest.mark.parametrize("root", INVENTORY_ROOTS)
def test_review_workflow_command_inventory_names_real_commands(root: str) -> None:
    """Each listed command exists, and each disclaimed one does not."""
    listed, disclaimed = _command_inventory(root)
    commands = set(_controller_commands())
    assert listed - commands == set()
    assert disclaimed & commands == set()


@pytest.mark.parametrize("root", INVENTORY_ROOTS)
def test_review_workflow_command_inventory_is_complete(root: str) -> None:
    """The inventory lists every controller subcommand but the known omissions."""
    listed, _ = _command_inventory(root)
    assert set(_controller_commands()) - listed == INVENTORY_KNOWN_OMISSIONS


def _github_slug(heading: str) -> str:
    """The fragment GitHub generates for a heading's text, before deduplication."""
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", heading)
    # An HTML tag drops out of the rendered text; inside a code span it is literal.
    text = "".join(
        part if part.startswith("`") else re.sub(r"<[^>]+>", "", part)
        for part in re.split(r"(`[^`]*`)", text)
    )
    return re.sub(r"[^\w\- ]", "", text.strip().lower()).replace(" ", "-")


@functools.cache
def _anchors(path: Path) -> frozenset[str]:
    prose, _ = _split_fences(path.read_text(encoding="utf-8"))
    # GitHub's slugger: a taken slug gets the next free `-N` of its base slug.
    taken: dict[str, int] = {}
    anchors: set[str] = set()
    for line in prose:
        heading = _HEADING.match(line)
        if heading:
            base = slug = _github_slug(heading.group(1))
            while slug in taken:
                taken[base] += 1
                slug = f"{base}-{taken[base]}"
            taken[slug] = 0
            anchors.add(slug)
        # An `<a id>` inside a code span is a literal example, not an anchor.
        anchors.update(_HTML_ANCHOR.findall(_INLINE_CODE.sub("", line)))
    return frozenset(anchors)


def _link_targets(path: Path) -> Iterator[str]:
    prose, _ = _split_fences(path.read_text(encoding="utf-8"))
    for line in prose:
        line = _INLINE_CODE.sub("", line)
        yield from _INLINE_LINK.findall(line)
        yield from _REFERENCE_LINK.findall(line)


# A consumer without a forge overlay is on GitHub.
DEFAULT_FORGE = "github"


@functools.cache
def _skill_forges() -> dict[str, frozenset[str]]:
    """`scripts/skill-forges.txt`: each skill installed only for the forges named."""
    forges: dict[str, frozenset[str]] = {}
    text = (REPO_ROOT / "scripts/skill-forges.txt").read_text(encoding="utf-8")
    for line in text.splitlines():
        entry = line.partition("#")[0].strip()
        if entry:
            skill, _, names = entry.partition(":")
            forges[skill.strip()] = frozenset(names.split())
    return forges


def _ships_to(rest: tuple[str, ...], forge: str) -> bool:
    """Whether a shared file at `<root>/<rest>` is installed for `forge`."""
    if len(rest) > 2 and rest[0] == "skills":
        return forge in _skill_forges().get(rest[1], frozenset({forge}))
    return True


def _installs(path: Path) -> Iterator[tuple[Path, Path | None]]:
    """Each place a consumer receives this file, with that consumer's overlay.

    `<root>/forges/<forge>/<rest>` replaces `<root>/<rest>` for a consumer of
    that forge, so its relative links resolve from there. A shared file ships
    to consumers without an overlay, and to each forge whose overlay does not
    replace it, unless `scripts/skill-forges.txt` keeps its skill from that
    forge. Under an overlay, a link target the overlay replaces resolves to the
    overlay's copy.
    """
    parts = path.relative_to(REPO_ROOT).parts
    root = REPO_ROOT / parts[0]
    if len(parts) > 3 and parts[1] == "forges":
        yield root.joinpath(*parts[3:]), root / "forges" / parts[2]
        return
    if _ships_to(parts[1:], DEFAULT_FORGE):
        yield path, None
    forges = root / "forges"
    for forge in sorted(forges.iterdir()) if forges.is_dir() else ():
        if not forge.joinpath(*parts[1:]).is_file() and _ships_to(
            parts[1:], forge.name
        ):
            yield path, forge


def test_markdown_anchor_links_resolve() -> None:
    """Every relative markdown link with a `#fragment` lands on a real anchor.

    Covers inline and reference links outside code in every harness root's
    markdown, whose target is a `.md` file inside this repository (a bare
    `#fragment` targets the same file), as each forge's consumer receives it;
    the target must be installed for that forge too.
    The target must exist, and one of its headings must GitHub-slugify to the
    fragment, or an `<a id>`/`<a name>` must carry it. A heading rename
    otherwise breaks these links silently.
    """
    problems: list[str] = []
    checked: set[tuple[Path, str, Path]] = set()
    absent: set[tuple[Path, str, str]] = set()
    for path in _harness_markdown():
        for installed, overlay in _installs(path):
            for target in _link_targets(path):
                link, hashed, fragment = target.partition("#")
                if not hashed or re.match(r"[a-z][a-z0-9+.-]*:", link):
                    continue
                if not link:
                    resolved = path
                else:
                    resolved = Path(os.path.normpath(installed.parent / unquote(link)))
                    if not resolved.is_relative_to(REPO_ROOT):
                        continue
                    rel = resolved.relative_to(REPO_ROOT).parts
                    forge = DEFAULT_FORGE if overlay is None else overlay.name
                    if overlay is not None and rel[0] == overlay.parts[-3]:
                        candidate = overlay.joinpath(*rel[1:])
                        if candidate.is_file():
                            resolved = candidate
                    if rel[0] in HARNESS_ROOTS and not _ships_to(rel[1:], forge):
                        absent.add((path, target, forge))
                if resolved.suffix != ".md" or (path, target, resolved) in checked:
                    continue
                checked.add((path, target, resolved))
                where = f"{path.relative_to(REPO_ROOT)}: `{target}`"
                if overlay is not None:
                    where += f" ({overlay.name})"
                if not resolved.is_file():
                    problems.append(f"{where} names a missing file")
                elif unquote(fragment) not in _anchors(resolved):
                    problems.append(f"{where} matches no heading")
    problems.extend(
        f"{path.relative_to(REPO_ROOT)}: `{target}` names a file {forge} "
        "consumers do not receive"
        for path, target, forge in sorted(absent)
    )
    assert checked, "no anchored markdown link was found"
    assert not problems, "\n".join(problems)
