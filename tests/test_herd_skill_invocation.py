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


@pytest.mark.parametrize("root", ROOTS)
def test_hgrill_archives_before_reporting_success(root: str) -> None:
    skill = (REPO_ROOT / root / "skills/hgrill/SKILL.md").read_text()
    done = skill.split("### Done", 1)[1].split("## Sign-off", 1)[0]
    assert done.index("$C grill-complete") < done.index("release the lock") < done.index("GRILL CHAIN DONE")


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


ENGINE_CHOICE = "## Choosing engines under the agy policy"
ENGINE_CHOICE_LINK = "../../references/herdr.md#choosing-engines-under-the-agy-policy"


@pytest.mark.parametrize("root", ROOTS)
def test_herdr_reference_states_how_herd_skills_choose_engines_under_the_agy_policy(root: str) -> None:
    text = (REPO_ROOT / root / "references/herdr.md").read_text()
    section = _section(text, ENGINE_CHOICE)
    # Policy off: the check permits, so engine choices are unchanged.
    assert "the check reports `policy-inactive`, which permits the launch, so every engine choice stays as it was" in section
    assert "With `allowed` or `policy-inactive`, nothing in this section changes." in section
    # Eligibility comes from the helper, per session kind; only `manual` is manual mode.
    assert "herd-config.py permissions --engine gemini` reports `launch_permitted` true" in section
    assert "under `agy` for an editing session or under `agy_read_only` for a read-only one" in section
    assert "Only `manual` is manual mode." in section
    assert "is an unanswered or failed check" in section
    assert "An eligible Gemini still starts only through [agy panes](#agy-panes)." in section
    # New runs: defaults and lists skip and say why; named choices ask, or block unattended.
    forming = section.split("**Forming a run.**", 1)[1].split("**Pinned runs.**", 1)[0]
    assert "Filter candidates only while a skill forms a run, before it pins an engine, role or pass" in forming
    assert "leave ineligible Gemini out, take the next eligible engine, and say so in one line, `gemini skipped: agy <reason>`" in forming
    assert "falling short of them is that workflow's block" in forming
    assert "keep it, and never replace it on your own" in forming
    assert "Under `manual`, ask the user in this session to pick another engine for this run." in forming
    assert "a peer message, relay or full auto never does" in forming
    assert "A session the user is not driving, one that another session started, blocks with that question instead." in forming
    assert "For an unanswered or failed check, stop that unit and point to the step `message` names." in forming
    # Active runs: keep everything pinned and pause before the blocked launch or input.
    pinned = section.split("**Pinned runs.**", 1)[1].split("**agy as the driver.**", 1)[0]
    assert "keep the assignment, roster, round, evidence requirements and lock" in pinned
    assert "pause that unit before the launch or input" in pinned
    assert "No other engine takes the pass, and a skipped pass earns no credit." in pinned
    # The two driver limits, the notice and the substitution rule.
    driver = section.split("**agy as the driver.**", 1)[1]
    assert "the Google pages ActiveLoom read do not address agy driving other CLIs" in driver
    assert "agy-notice" in driver
    assert "2. Start no agy session." in driver
    assert "use the first engine in `review-profile.py order --tier deep --repo <owner/repo>` that is not `gemini`" in driver
    assert "`review-profile.py show --repo <owner/repo>` does not mark unavailable" in driver
    assert "`using <engine> in place of agy`. With none, block." in driver
    for default in ("a herder", "a build with null `builds.engines`", "an `hgrill` or `hpromote` driver"):
        assert default in driver
    assert "3. Other sessions send it nothing: no prompt, key or relay, from an orchestrator either." in driver
    assert "It still runs its own waits and reads completion events." in driver
    assert "The substitution is for `manual` only." in driver
    # The launch-check bullet points the other skills here.
    assert "the other herd skills follow [Choosing engines under the agy policy](#choosing-engines-under-the-agy-policy)" in text


SKILL_ENGINE_RULES = {
    "horch": (
        "follow the agy driver rule in herdr.md's",
        "leave an ineligible Gemini out of `builds.engines` and say why, and block that build when no engine is left",
        "the null default follows that section's agy driver rule",
        "A build already started keeps its engine, and a refused agy launch or input pauses it there.",
        "A lane that names Gemini while Gemini is not eligible is a named choice",
        "the engine the agy driver rule gives) and prompt it the `hreview` skill",
        "An agy session the user started, an agy driver included, gets no prompt, key or relay from you",
        "never pick the engine for a named choice the agy policy blocks",
    ),
    "hloop": (
        "a Gemini left out of `builds.engines` with its reason",
        "A build with no eligible engine left is blocked: move the issue to the skipped list with the reason",
    ),
    "hgrill": (
        "Gemini when the agy policy does not allow an editing session (`policy-ineligible`",
        "Fewer than two left, or an agy check that fails, is a block.",
        "A `/grill` the user runs in their own agy session is not a pass of any chain.",
        "when that rule leaves none, release the issue's lock with `python3 -I $C unlock --repo $repo --skill hgrill --key issue-<n>`, open no tab, and report the issue as blocked",
        "`order` is the chain's pinned pass order",
        "Every pass, a resumed chain included, uses it even when the configuration or availability has changed since",
        "A refused pass pauses the chain; no other engine takes its slot.",
        "report `pass <k> (gemini) blocked: agy <reason>`",
        "keeping the lock. No other engine takes the pass, and it counts as no pass.",
    ),
    "hpromote": (
        "the first engine in the user's deep review order that is not this session's engine",
        "If the recipe has no `risk_review` step, skip reviewer selection.",
        "Choose it before Phase 1 under herdr.md's",
        "it stays this promotion's risk reviewer, delta reviews included",
        "For the default, leave an ineligible Gemini out, take the next engine and say why; with none left, block.",
        "A step `engine` or `risk_engine` naming an ineligible Gemini is a named choice. Under `manual`, ask in the driver pane",
        "For an unanswered or failed check, block and point to the step the check names.",
        "When either refuses, mark the tab ⚠ for that lane or fix; no other engine takes it.",
        "start the driver as `p<mmdd>-driver` on this session's engine (in an agy session, the engine herdr.md's agy driver rule gives; with none, release the lock with `python3 -I $C unlock --repo <repo> --skill hpromote --key <yyyy-mm-dd>`, open no tab, and report the block with the reason)",
    ),
    "auto-glance": (
        "leaving out Gemini when it is not eligible for a read-only session",
        "No eligible non-author engine: hand back to a human glance, naming the reason, and stop.",
        "no other engine takes this glance",
    ),
    "hred-team": (
        "Choose both now, before the red team starts",
        "with the red team as a read-only session and the fixer as an editing one",
        "A `--engine gemini` that is not eligible is a named choice: under `manual`, ask the user for another engine for this red team",
        "the fixer is the first eligible engine in the deep order other than the red-team engine; say so with the reason",
        "With none, block before the red team starts. Authorship stays `gemini`",
        "step 11's restart line adds `--author gemini`",
        "start an **editing** session for the fixer engine from step 3",
        "they stay pinned for this run",
        "no other engine takes that role",
    ),
}


@pytest.mark.parametrize("root", ROOTS)
@pytest.mark.parametrize("skill", sorted(SKILL_ENGINE_RULES))
def test_herd_skills_choose_engines_under_the_agy_policy(root: str, skill: str) -> None:
    text = " ".join((REPO_ROOT / root / "skills" / skill / "SKILL.md").read_text().split())
    assert ENGINE_CHOICE_LINK in text
    for phrase in SKILL_ENGINE_RULES[skill]:
        assert phrase in text, f"{root}/{skill}: missing {phrase!r}"
    # No herd skill but hreview hands a pass to the user.
    assert "--for-user" not in text


def _hgrill_part(root: str, start: str, end: str) -> str:
    text = (REPO_ROOT / root / "skills/hgrill/SKILL.md").read_text()
    return " ".join(text.split(start, 1)[1].split(end, 1)[0].split())


@pytest.mark.parametrize("root", ROOTS)
def test_hgrill_brief_binds_owner_calls(root: str) -> None:
    driver = _hgrill_part(root, "## The driver's chain", "### Re-entry rules")
    assert "**Owner calls.**" in driver
    assert "when its callout records the owner's acceptance" in driver
    assert "each correction in `<file>`" in driver
    assert "An owner call stays applied for the whole chain" in driver

    brief = _hgrill_part(root, "### Each pass (strictly in order)", "3. **Answer**")
    assert "reopen any call you disagree with, other than an owner call below, and put it in a round." in brief
    assert "reopen any call you disagree with and put it in a round" not in brief
    assert "- Owner calls: <each owner call" in brief
    assert "they are binding inputs, not proposals" in brief
    assert "only on a fact that is new since the owner's call and is not already a reconcile's strongest case" in brief
    assert "A reversal never enters this pass's decision" in brief
    assert "`Owner call kept; reversal proposed: <call> — new fact: <fact> (<source>)`" in brief


@pytest.mark.parametrize("root", ROOTS)
def test_hgrill_preserves_prior_owner_calls_across_block_replacement(root: str) -> None:
    driver = _hgrill_part(root, "## The driver's chain", "### Re-entry rules")
    assert "From a held block, carry forward only entries marked `your call of <yyyy-mm-dd>`" in driver
    assert "use the applied option" in driver
    assert "A newer owner correction supersedes the earlier call" in driver
    assert "A wait lapses when all its blockers close" in driver

    assumptions = _hgrill_part(root, "### Assumptions", "### Correction pass")
    assert "Every active owner call is a mandatory product entry, even without a reversal" in assumptions
    assert "Keep its original `your call of <yyyy-mm-dd>` attribution" in assumptions
    assert "Reserve places for all owner calls and any required re-entry call" in assumptions


@pytest.mark.parametrize("root", ROOTS)
def test_hgrill_driver_never_accepts_an_owner_call_reversal(root: str) -> None:
    auth = _hgrill_part(root, "## Standing authorization", "## Settings")
    assert "accept recommendations that preserve every owner call in the brief" in auth
    assert "confirm challenged summaries and approve handback previews that preserve those calls" in auth
    assert "accept every recommendation in every round" not in auth

    answer = _hgrill_part(root, "3. **Answer**", "4. **Stalls and crashes**")
    assert "A recommendation that would reverse an owner call is never accepted this way" in answer
    assert "In one reply, list every reversal by question number" in answer
    assert "Accept only the remaining recommendations that preserve all owner calls" in answer
    assert "Accept all other recommendations" not in answer
    assert "`Keep the owner's call on <call>; record your disagreement as a note in the decision comment." in answer
    assert "`Keep the owner's call on <call>; record the reversal and its new fact as proposed to the owner" in answer
    assert "Revise the summary without that reversal and show it again." in answer
    assert "only when it preserves every owner call:" in answer
    assert "If the preview reverses an owner call" in answer

    landed = _hgrill_part(root, "5. **Landed**", "6. **Reopen**")
    assert "or if the landed decision reversed an owner call" in landed

    reconcile = _hgrill_part(root, "### Reconcile", "### Assumptions")
    assert "An owner call is not a dispute and stays applied" in reconcile
    assumptions = _hgrill_part(root, "### Assumptions", "### Correction pass")
    assert "Include every proposed owner reversal, including technical calls and proposals from correction passes" in assumptions
    assert "Group proposals by owner call under one `New fact:` label (semicolon-separated)" in assumptions
    assert "Exceed the product-call and word limits only as needed to show all mandatory entries" in assumptions
    assert "For decisions left open by the owner," in assumptions
    assert "Mark an entry ⚠ only when it was a dispute or a proposed reversal of an owner call." in assumptions
    assert "A proposed reversal of an owner call marks the owner's call as applied" in assumptions
    assert (
        "propose reversing it. Options: (a) <your call>; (b) <reversal>. Applied now: (a). New fact: <fact> (<source>)."
        in assumptions
    )

    correction = _hgrill_part(root, "### Correction pass", "### Owner corrections")
    assert (
        "A refuted premise that affects only an active owner call is resolved for the chain by surfacing the proposed reversal"
        in correction
    )


@pytest.mark.parametrize("root", ROOTS)
def test_hgrill_challenges_every_summary_and_stays_finite(root: str) -> None:
    answer = _hgrill_part(root, "3. **Answer**", "4. **Stalls and crashes**")
    challenge = answer.index("`summary` with no challenge open → the **controversy challenge**")
    confirm = answer.index("`summary` while a challenge is open →")
    assert challenge < confirm
    assert "This opens a challenge; count it for the pass." in answer
    # The revised summary is confirmed without a second challenge, so the loop ends.
    assert "Confirm it without another challenge, which closes the challenge" in answer
    assert "This is the only way a summary is confirmed" in answer
    for stale in ("the first time this pass", "after the controversy question", "`round` after that"):
        assert stale not in answer
    assert answer.count("Confirmed: the understanding is shared.") == 1
    assert answer.index("require a confirmed summary for the current decisions and no open challenge") < answer.index(
        "Approved as previewed"
    )


@pytest.mark.parametrize("root", ROOTS)
def test_hgrill_records_the_challenge_and_refuses_a_comment_without_it(root: str) -> None:
    line = "`Controversy challenge: ran <k> time(s), changed <c> call(s)`"
    brief = _hgrill_part(root, "### Each pass (strictly in order)", "3. **Answer**")
    assert f"Your decision comment carries one line: {line}" in brief
    assert "above any re-entry line and the trailing `grill-decision` marker" in brief
    landed = _hgrill_part(root, "5. **Landed**", "6. **Reopen**")
    assert "at least one completed challenge, confirmation of the latest summary and no open challenge" in landed
    assert (
        "For a replacement decision, repeat the owner-call preservation and challenge evidence checks on that comment"
        in landed
    )
    assert f"That comment is complete only when it carries {line}" in landed
    assert "above any re-entry line and the trailing `grill-decision` marker, still ends with `grill-decision kind: <kind>`" in landed
    assert "the number of challenges the driver sent this pass" in landed
    assert "Edit that comment; do not post a new decision." in landed
    assert "still incomplete is a block" in landed
    assert "challenge count and changed count" in landed
