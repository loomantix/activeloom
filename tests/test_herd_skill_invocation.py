"""Herd dispatch templates keep Claude/agy skill invocations single-line.

Claude and agy parse a slash command only when it arrives as typed input. A
prompt that carries a brief after the command arrives as pasted text, and a
skill that only the user may invoke refuses to start. The herd skills must send
the bare `/<skill> <args>` alone and deliver any brief as a separate prompt.
"""
import re
from pathlib import Path

import pytest

from tests.conftest import REPO_ROOT

HERD_SKILLS = ("hgrill", "horch", "hloop", "hpromote", "hreview", "hred-team", "auto-glance")
ROOTS = ("prompts", ".claude", ".agents", ".codex")
# Templates whose pass prompt carries a brief alongside a skill invocation.
BRIEF_TEMPLATES = ("hgrill", "hred-team", "horch")
REFUSAL = "Claude couldn't run /<skill>. It runs only when you type it at the prompt."

# The indent excludes newlines so each opening fence pairs with its own close.
FENCE = re.compile(r"^([ \t]*)```[^\n]*\n(.*?)^\1```[ \t]*$", re.M | re.S)


def _herd_sources() -> list[Path]:
    paths = []
    for root in ROOTS:
        base = REPO_ROOT / root
        paths.append(base / "references/herdr.md")
        paths.extend(base / "skills" / s / "SKILL.md" for s in HERD_SKILLS)
    return paths


def _engines_row(text: str, engine: str) -> list[str]:
    section = text.split("## Engines\n", 1)[1].split("\n## ", 1)[0]
    row = next(line for line in section.splitlines() if line.startswith(f"| `{engine}`"))
    return [cell.strip() for cell in row.strip("|").split("|")]


@pytest.mark.parametrize("path", _herd_sources(), ids=lambda p: str(p.relative_to(REPO_ROOT)))
def test_no_fenced_prompt_appends_a_brief_to_a_slash_command(path: Path) -> None:
    for match in FENCE.finditer(path.read_text()):
        lines = [ln.strip() for ln in match.group(2).splitlines() if ln.strip()]
        if lines and re.match(r"^(?:/|<<INVOKE>>)[a-z<]", lines[0]):
            assert len(lines) == 1, f"{path}: slash command followed by a brief:\n{match.group(2)}"


@pytest.mark.parametrize("root", ROOTS)
def test_herdr_reference_states_the_invocation_contract(root: str) -> None:
    text = (REPO_ROOT / root / "references/herdr.md").read_text()
    for engine in ("claude", "gemini"):
        invoke = _engines_row(text, engine)[4]
        assert invoke == "`/<skill> <args>`"
    assert "is the whole prompt: one short line" in text
    assert "Codex takes its invocation and brief in one prompt." in text
    assert "Send it first as its own plain prompt" in text
    assert "Do not act on it yet" in text
    assert "reply to this brief must be exactly `BRIEF-READY`" in text
    assert "Any other reply is a block." in text
    assert "Then send `/<skill> <args>` alone." in text
    assert "Before each send, including a retry, record the end of the pane output" in text
    assert "An earlier copy of the same command or brief header cannot confirm this send." in text
    assert REFUSAL in text
    assert "on any `idle`/`done` read before sending a continue or finish nudge" in text
    assert "resend the bare `/<skill> <args>` once" in text
    assert "fresh refusal following the retry" in text
    assert "A second refusal is a block; never record it as a failed pass." in text
    assert "the recovery line joins the brief, never the slash-command line" in text


@pytest.mark.parametrize("root", ROOTS)
@pytest.mark.parametrize("skill", BRIEF_TEMPLATES)
def test_brief_templates_deliver_the_brief_separately(root: str, skill: str) -> None:
    text = (REPO_ROOT / root / "skills" / skill / "SKILL.md").read_text()
    assert "herdr.md's Prompting gives" in text
    assert "then the bare" in text
    for stale in (
        "First line: the `<kind>` skill",
        "Text: the skill line, then",
        "addressed the way its engine expects, then:",
        "prompt its `skill` with the issue, the `brief` to read first",
    ):
        assert stale not in text


@pytest.mark.parametrize("root", ROOTS)
def test_secondary_brief_paths_use_the_brief_protocol(root: str) -> None:
    hgrill = (REPO_ROOT / root / "skills/hgrill/SKILL.md").read_text()
    assert "with this appended to the brief:" in hgrill

    hreview = (REPO_ROOT / root / "skills/hreview/SKILL.md").read_text()
    # hreview dispatches the verified `enter` command, not a slash command, so
    # its whole pass prompt is one plain prompt with no separate brief step.
    assert "one plain prompt with no slash command" in hreview
    assert "Text: the skill line, then" not in hreview
    assert "pass `silent` to the skill" not in hreview
    assert "Send each prompt with `herdr agent prompt" in hreview
    assert "Its brief carries one extra line naming the earlier blocked result" in hreview

    horch = (REPO_ROOT / root / "skills/horch/SKILL.md").read_text()
    assert "delivered through herdr.md's Prompting brief protocol, never on the slash-command line." in horch


@pytest.mark.parametrize("root", ROOTS)
def test_promotion_resume_preserves_dry_run(root: str) -> None:
    text = (REPO_ROOT / root / "skills/hpromote/SKILL.md").read_text()
    blocks = text.split("## Blocks\n", 1)[1]
    assert "`run --dry-run` for a dry run" in blocks
    assert "`merged` for Post-merge" in blocks
    assert "`deployed` for Post-deploy" in blocks
    assert "Supply the requested phase and context as the brief for that invocation" in blocks


def _section(text: str, heading: str) -> str:
    return text.split(f"\n{heading}\n", 1)[1].split("\n## ", 1)[0]


@pytest.mark.parametrize("root", ROOTS)
def test_herdr_reference_checks_agy_in_the_pane_and_gates_every_input(root: str) -> None:
    text = (REPO_ROOT / root / "references/herdr.md").read_text()
    agy = _section(text, "## agy panes")
    # The pane check: in the target pane, with the final arguments, just before agent start.
    check = agy.index("herd-config.py agy-pane-check --launch-args-file <args>")
    assert "`herdr pane run <pane> python3 -I" in agy
    assert "exactly what will follow `--` in `agent start`" in agy
    start = agy.index("`herdr agent start <name> --kind agy")
    assert check < start
    assert "Then, with nothing in between:" in agy[check:start]
    assert "`blocked`, or no marker, starts nothing" in agy
    # A fresh checked launch, recorded before the first input.
    record = agy.index("herd-config.py agy-session")
    assert start < record
    assert "before any dialog is answered" in agy
    assert "one unused pane check from the last 10 minutes, for this pane and these arguments" in agy
    assert "records the foreground agy process ID, pane, terminal and agy session herdr reports with the plan and route" in agy
    assert "addresses the verified pane ID when forwarding input" in agy
    # Every prompt and key, live permission and continuity.
    assert "Every prompt and key to an agy pane goes through the gate" in agy
    assert "the `/exit` that ends a session" in agy
    assert "agy-input --record <record> -- prompt <name>" in agy
    assert "reads the policy live" in agy
    assert "same pane, terminal and agy session" in agy
    for reason in ("route-changed", "identity-lost", "no-checked-launch"):
        assert reason in agy
    assert "Leave the session as it is, `/exit` included, and keep the run, roster, round, lock and state." in agy
    assert "handoff or a fresh checked launch" in agy
    assert "human-operated through completion" in agy
    # Which checks are code and which rely on instructions.
    limits = agy.split("**What is code and what is instruction.**", 1)[1]
    assert "are code" in limits and "are instructions in this page" in limits
    assert "not a security boundary" in limits
    assert "run pins set model and effort, never permission" in limits
    # The shared steps point at the agy rules where an agy pane is driven.
    assert "For `--kind agy`, follow [agy panes](#agy-panes) around this step." in text
    assert "for an agy pane, the same through `agy-input`" in text
    assert "`agy.launch_permitted` is false" in text
    assert "`user-args --for-user`, the only use of that flag" in text


@pytest.mark.parametrize("root", ROOTS)
def test_hreview_routes_manual_gemini_to_the_user_pass(root: str) -> None:
    text = (REPO_ROOT / root / "skills/hreview/SKILL.md").read_text()
    assert "over `launch=pane` set globally or for this repository" in text
    assert "Gemini keeps its place in the order and roster" in text
    # --for-user appears only in the User pass.
    user_pass = _section(text, "## User pass")
    assert text.count("--for-user") == user_pass.count("--for-user") == 2
    assert "`python3 -IB $C user-args --engine <engine> --for-user`" in user_pass
    assert "the herder sends it no prompt or key" in user_pass
    loop = _section(text, "## The loop (per PR, strictly sequential)")
    assert "run `python3 -IB $C user-args --engine gemini` first" in loop
    assert "first for both placements" in loop
    assert "exit 6 with reason `manual`" in loop and "follow User pass" in loop
    assert "[Agy setup wait](#agy-setup-wait)" in loop
    assert "every prompt and key in steps 3–5 goes through its `agy-input`" in loop
    wait = _section(text, "## Agy setup wait")
    assert "no other engine takes the pass" in wait
    assert "re-reads the placement and reruns `user-args --engine gemini`" in wait
    assert "Every other policy refusal keeps the pass waiting, including with user placement" in wait
    assert "repeat the loop’s Gemini check" in user_pass
    stopped = _section(text, "## Agy input stopped")
    assert "Send that session nothing more and keep the run." in stopped
    assert "no agy row for that pane" in stopped
    assert "a fresh checked session with the crash recovery line" in stopped


@pytest.mark.parametrize("root", ROOTS)
@pytest.mark.parametrize("skill", [s for s in HERD_SKILLS if s != "hreview"])
def test_only_hreview_renders_user_passes(root: str, skill: str) -> None:
    assert "--for-user" not in (REPO_ROOT / root / "skills" / skill / "SKILL.md").read_text()
