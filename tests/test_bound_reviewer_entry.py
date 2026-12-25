"""Exercise the command a herder gives an interactive reviewer with offline forges."""

import base64
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]
HARNESS = Path(".agents")
ENTRY = HARNESS / "skills/hreview/scripts/reviewer-entry.py"
LEDGER = HARNESS / "skills/critique/scripts/review-ledger.js"
LEGACY = "1.9.0"
pytestmark = pytest.mark.regression


def git(tree: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", tree, *args], text=True).strip()


def commit(tree: Path, message: str) -> str:
    git(tree, "add", ".")
    git(tree, "-c", "user.name=Test", "-c", "user.email=test@example.org",
        "-c", "commit.gpgsign=false", "commit", "-qm", message)
    return git(tree, "rev-parse", "HEAD")


def legacy_ledger(tree: Path, version: str = LEGACY) -> None:
    path = tree / LEDGER
    path.write_text("""
const command = process.argv[2];
if (command === '--version') console.log('VERSION');
else if (command === '--protocol-version') console.log('3');
else if (command === 'classify-changeset')
  console.log(JSON.stringify({skip: false, smallChange: false, legacyPolicy: true}));
else { console.error('unknown command: ' + command); process.exit(2); }
""".replace("VERSION", version))
    digest = base64.b64encode(hashlib.sha512(path.read_bytes()).digest()).decode()
    path.with_suffix(".integrity").write_text("sha512-" + digest)
    path.with_suffix(".version").write_text(version)


def fake_github(tmp: Path, head: str, base: str) -> dict[str, str]:
    gh = tmp / "gh"
    gh.write_text("""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
a = sys.argv[1:]
store = Path(os.environ['PUBLIC_STORE'])
rows = json.loads(store.read_text()) if store.exists() else []
head = os.environ['TEST_HEAD']
if a[:2] == ['repo','view']: print('sample/project')
elif a[:2] == ['pr','view'] and 'baseRefName,headRefOid,state' in a:
    print(json.dumps(dict(headRefOid=head, baseRefName='release', state='OPEN')))
elif a[:2] == ['pr','view']: print(head)
elif a[:2] == ['api','repos/sample/project/branches/release']: print(os.environ['TEST_BASE'])
elif a[:2] == ['api','user']:
    actor = os.environ.get('TEST_ACTOR', 'reviewer')
    print(actor if '--jq' in a else json.dumps({'login':actor}))
elif 'graphql' in a and any('issueOrPullRequest' in arg for arg in a):
    nodes = [dict(databaseId=r['id'], body=r['body'], author=r['user'],
                  createdAt=r['created_at'], lastEditedAt=None) for r in rows]
    page = dict(nodes=nodes, totalCount=len(nodes), pageInfo=dict(hasNextPage=False,endCursor=None))
    print(json.dumps([{'data':{'repository':{'issueOrPullRequest':{'comments':page}}}}]))
elif a == ['api','repos/sample/project/pulls/3']:
    print(json.dumps(dict(commits=1, changed_files=1, head=dict(sha=head), base=dict(ref='release'))))
elif any('/commits?' in arg for arg in a):
    print(json.dumps([[dict(sha=head, parents=[{}], commit=dict(message='test', verification=dict(verified=True)))]]))
elif any('/files?' in arg for arg in a):
    print('[[{"filename":"subject.py","status":"modified","additions":1,"deletions":0,"patch":"+x"}]]')
elif any('/rules/branches/' in arg for arg in a): print('[[{"type":"required_signatures"}]]')
elif '--paginate' in a: print(json.dumps([rows]))
elif 'POST' in a:
    row = dict(json.load(sys.stdin), id=len(rows)+1, user={'login':'reviewer'}, created_at='2026-01-01T00:00:00Z')
    store.write_text(json.dumps(rows+[row]))
    print(json.dumps(row))
elif any('/issues/comments/' in arg for arg in a): print(json.dumps(rows[int(a[-1].split('/')[-1])-1]))
else: sys.exit('unexpected synthetic gh request: ' + str(a))
""")
    gh.chmod(0o755)
    return dict(os.environ, PATH=str(tmp) + os.pathsep + os.environ["PATH"], TEST_HEAD=head, TEST_BASE=base,
                ACTIVELOOM_SILENT_ROOT=str(tmp / "state"), ACTIVELOOM_REVIEW_SILENT="0",
                ACTIVELOOM_REVIEW_PROFILE=str(tmp / "profile"), PUBLIC_STORE=str(tmp / "public"))


def test_gitlab_entry_context(tmp_path: Path) -> None:
    tools, policy, candidate = (tmp_path / name for name in ("tools", "policy", "candidate"))
    tools.mkdir()
    git(tools, "init", "-q", "-b", "main")
    shutil.copytree(ROOT / HARNESS, tools / HARNESS)
    (tools / ".activeloom-config.yml").write_text("forge: gitlab\nforge_host: forge.example\n")
    base = commit(tools, "tooling and policy")
    git(tools, "worktree", "add", "--detach", str(policy), base)
    git(tools, "worktree", "add", "--detach", str(candidate), base)
    git(candidate, "remote", "add", "origin", "git@forge.example:example/dogfood.git")
    (candidate / "subject.py").write_text("x = 1\n")
    head = commit(candidate, "candidate")
    fixture = ROOT / "tests/fixtures/forge-contract/gitlab-merge-request-lifecycle.json"
    responses = json.loads(fixture.read_text())["responses"]
    responses["GET projects/example%2Fdogfood/merge_requests/7"]["sha"] = head
    responses["GET user"] = {"username": "review-bot"}
    (tmp_path / "gh").write_text("#!/bin/sh\nexit 99\n")
    (tmp_path / "ssh").write_text('#!/bin/sh\nexec git upload-pack "$TEST_PROJECT"\n')
    (tmp_path / "glab").write_text(
        "#!/usr/bin/env python3\nimport json, sys\n"
        "assert sys.argv[1:5] == ['api', '--hostname', 'forge.example', '-X']\n"
        f"print(json.dumps({responses!r}[' '.join(sys.argv[5:])]))\n"
    )
    for name in ("gh", "ssh", "glab"):
        (tmp_path / name).chmod(0o755)
    env = dict(os.environ, PATH=str(tmp_path) + os.pathsep + os.environ["PATH"],
               GIT_SSH_COMMAND='sh "$TEST_SSH"', TEST_SSH=str(tmp_path / "ssh"),
               GIT_SSH_VARIANT="ssh", TEST_PROJECT=str(tools),
               ACTIVELOOM_SILENT_ROOT=str(tmp_path / "state"), ACTIVELOOM_REVIEW_SILENT="0",
               ACTIVELOOM_REVIEW_PROFILE=str(tmp_path / "profile"))
    result = subprocess.run(
        ["python3", "-IB", str(tools / ENTRY), "context", "--tool-revision", base,
         "--policy-tree", str(policy), "--policy-revision", base, "--head", head,
         "--repo", "example/dogfood", "--pr", "7", "--engine", "gemini"],
        cwd=candidate, env=env, text=True, capture_output=True)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["silent"] is False

    # Candidate tampering with .activeloom-config.yml must be refused against pinned policy.
    (candidate / ".activeloom-config.yml").write_text("forge: github\n")
    tampered = commit(candidate, "tamper forge config")
    tampered_res = subprocess.run(
        ["python3", "-IB", str(tools / ENTRY), "context", "--tool-revision", base,
         "--policy-tree", str(policy), "--policy-revision", base, "--head", tampered,
         "--repo", "example/dogfood", "--pr", "7", "--engine", "gemini"],
        cwd=candidate, env=env, text=True, capture_output=True)
    assert tampered_res.returncode != 0
    assert "candidate forge configuration differs" in tampered_res.stderr


@pytest.mark.parametrize(("legacy", "silent"), [(True, True), (True, False), (False, False)])
def test_bound_pass(tmp_path: Path, legacy: bool, silent: bool) -> None:
    tools, policy, candidate = (tmp_path / name for name in ("tools", "base", "candidate"))
    tools.mkdir()
    git(tools, "init", "-q")
    shutil.copytree(ROOT / HARNESS, tools / HARNESS)
    revision = commit(tools, "installed reviewer")
    git(tools, "worktree", "add", "--detach", str(policy), revision)
    if legacy:
        legacy_ledger(policy)
    skill = HARNESS / "skills/deepcritique/SKILL.md"
    if legacy:
        text = (policy / skill).read_text().replace(
            "## Reviewer environment preflight — hard stop\n",
            "## Reviewer environment preflight — hard stop\n\n"
            "Synthetic custom base preflight note referencing [ledger](../../references/local-review-ledger.md).\n",
            1,
        )
        (policy / skill).write_text(
            text + "\nSynthetic base-only gate.\n"
            "Check .review/addendum.local.md.\n"
            "node .agents/skills/critique/scripts/review-ledger.js classify-changeset --base A --head B\n"
            "node .agents/skills/critique/scripts/review-ledger.js \\\n  classify-changeset --base A --head B\n"
        )
    else:
        with (policy / skill).open("a") as out:
            out.write("\nSynthetic base-only gate.\n")
    base = commit(policy, "trusted target policy")
    git(tools, "worktree", "add", "--detach", str(candidate), base)
    (candidate / skill).write_text("Synthetic candidate-only gate.\n")
    head = commit(candidate, "candidate change")
    env = fake_github(tmp_path, head, base)
    if silent:
        (tmp_path / "profile").write_text('{"silent":{"repos":["sample/project"]}}')

    args = ["python3", "-IB", str(tools / ENTRY), "--tool-revision", revision,
            "--policy-tree", str(policy), "--policy-revision", base, "--head", head,
            "--repo", "sample/project", "--pr", "3", "--engine", "gemini"]
    def invoke(*extra: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        return subprocess.run(args + list(extra), cwd=candidate, env=env, text=True,
                              capture_output=True, check=check)

    if legacy:
        for tree in (policy, candidate):
            assert subprocess.check_output(["node", tree / LEDGER, "--version"], text=True).strip() == LEGACY
            rejected = subprocess.run(["node", tree / LEDGER, "silent-status"], capture_output=True, text=True)
            assert rejected.returncode and "unknown command: silent-status" in rejected.stderr
    env["TEST_BASE"] = head
    stale = invoke("check", check=False)
    assert stale.returncode and "live target branch" in stale.stderr
    env["TEST_BASE"] = base
    checked = json.loads(invoke("check").stdout)
    assert checked["classifier"] == str(policy / LEDGER)
    assert checked["merge_base"] == base
    assert bool(checked["classification"].get("legacyPolicy")) == legacy
    assert not (tmp_path / "state").exists()
    assert not (tmp_path / "public").exists()
    if silent:
        env["AGENT_LOOP_REVIEW_ACTOR"] = "other-reviewer"
        for action in ("check", "context"):
            mismatch = invoke(action, check=False)
            assert mismatch.returncode and "actor" in mismatch.stderr
            assert not (tmp_path / "state").exists()
        del env["AGENT_LOOP_REVIEW_ACTOR"]
    context = json.loads(invoke("context").stdout)
    assert context["silent"] is silent
    authorization = tmp_path / "authorization"
    authorization.write_text("Synthetic local review authorization.")
    run = json.loads(subprocess.check_output(
        ["python3", "-IB", checked["controller"], "start-run", "--head", head, "--base", base,
         "--repo", "sample/project", "--pr", "3", "--tier", "deep", "--order-source", "explicit", "--cycle", "gemini,codex",
         "--authorization-file", authorization], cwd=candidate, env=env, text=True))
    assert run["verified"] and run["first_round"] == 1 and run["max_rounds"] == 4
    enter = ("enter", "--skill", "deepcritique", "--receipt", context["receipt"],
             "--base", base, "--run-id", run["run_id"], "--round", "1")
    wrong_round = invoke(*enter[:-1], "2", check=False)
    assert wrong_round.returncode and "next required pass" in wrong_round.stderr and not wrong_round.stdout
    prompt = invoke(*enter).stdout
    assert "Synthetic base-only gate" in prompt and "Synthetic candidate-only gate" not in prompt
    helper = re.search(r"^node (\S+) --version$", prompt, re.M)
    assert helper and helper[1] == str(tools / LEDGER)
    assert str(tools / ".agents/references/local-review-ledger.md") in prompt
    assert str(policy / ".agents/references/local-review-ledger.md") not in prompt
    assert str(policy / ".agents/REVIEW_WORKFLOW.md") in prompt
    assert str(tools / ".agents/REVIEW_WORKFLOW.md") not in prompt
    for transport in ("review-setup/scripts/review-profile.py", "critique/scripts/local-review-handoff.py"):
        assert str(tools / ".agents/skills" / transport) in prompt
        assert str(policy / ".agents/skills" / transport) not in prompt
    if legacy:
        assert "Synthetic custom base preflight note" in prompt
        assert "../../references/local-review-ledger.md" not in prompt
        assert f"[ledger]({tools / '.agents/references/local-review-ledger.md'})" in prompt
        assert f"Check {policy / '.review/addendum.local.md'}." in prompt
        assert str(tools / ".review/addendum.local.md") not in prompt
        assert f"node {policy / LEDGER} classify-changeset --base A --head B" in prompt
        assert f"node {policy / LEDGER} \\\n  classify-changeset --base A --head B" in prompt
        assert f"node {tools / LEDGER} classify-changeset" not in prompt
        assert f"node {tools / LEDGER} \\\n  classify-changeset" not in prompt
    body = tmp_path / "body"
    body.write_text(f"<!-- local-review-tier:v1 head={head} -->\nSynthetic review tier.\n")
    posted = json.loads(subprocess.check_output(
        ["node", helper[1], "post-pr-comment", "--repo", "sample/project", "--pr", "3",
         "--head", head, "--body-file", body], cwd=candidate, env=env, text=True))
    assert posted["verified"] is True
    assert (posted["comment_id"] > 2**52) is silent
    assert (tmp_path / "public").exists() is not silent

    if silent:
        original = env["ACTIVELOOM_SILENT_ROOT"]
        env["ACTIVELOOM_SILENT_ROOT"] = str(tmp_path / "different-store")
        redirected = invoke(*enter, check=False)
        assert redirected.returncode and not redirected.stdout
        assert not (tmp_path / "different-store").exists()
        env["ACTIVELOOM_SILENT_ROOT"] = "relative-store"
        relative = invoke(*enter, check=False)
        assert relative.returncode and not relative.stdout and "must be absolute" in relative.stderr
        env["ACTIVELOOM_SILENT_ROOT"] = original
        pin_file = tmp_path / "state/sample-project-3/silent/mode.json"
        saved_pin = pin_file.read_bytes()
        pin_file.unlink()
        lost_pin = invoke(*enter, check=False)
        assert lost_pin.returncode and not lost_pin.stdout and "evidence routing inputs changed" in lost_pin.stderr
        assert not (tmp_path / "public").exists()
        pin_file.write_bytes(saved_pin)
        profile_file = tmp_path / "profile"
        saved_profile = profile_file.read_text()
        profile_file.write_text("{}")
        downgraded = invoke(*enter, check=False)
        assert downgraded.returncode and not downgraded.stdout and "evidence routing inputs changed" in downgraded.stderr
        assert not (tmp_path / "public").exists()
        profile_file.write_text(saved_profile)
    if not legacy and not silent:
        # A resumed run follows a target that advances along the pinned policy, never a rewritten one.
        identity = ("-c", "user.name=Test", "-c", "user.email=test@example.org")
        tree_oid = git(candidate, "rev-parse", f"{base}^{{tree}}")
        remote = tmp_path / "origin.git"
        git(candidate, "clone", "--bare", "--no-local", str(candidate), str(remote))
        git(candidate, "remote", "add", "origin", str(remote))
        advanced = git(remote, *identity, "commit-tree", tree_oid, "-p", base, "-m", "target advanced")
        git(remote, "update-ref", "refs/heads/release", advanced)
        rewritten = git(candidate, *identity, "commit-tree", tree_oid, "-m", "target rewritten")
        env["TEST_BASE"] = advanced
        assert subprocess.run(["git", "cat-file", "-e", advanced], cwd=candidate).returncode != 0
        invoke("context", "--receipt", context["receipt"])
        assert git(candidate, "cat-file", "-t", advanced) == "commit"
        env["TEST_BASE"] = rewritten
        refused = invoke("context", "--receipt", context["receipt"], check=False)
        assert refused.returncode and "no longer descends" in refused.stderr
        env["TEST_BASE"] = base
        # The run keeps an earlier base on the policy lineage after the branch merges its target.
        kept = json.loads(invoke("check", "--base", revision).stdout)
        assert kept["merge_base"] == revision
        unrelated = invoke(*enter[:5], "--base", rewritten, *enter[7:], check=False)
        assert unrelated.returncode and "review-range base differs" in unrelated.stderr
    env["TEST_ACTOR"] = "different-reviewer"
    refused = invoke(*enter, check=False)
    assert refused.returncode and not refused.stdout
    assert "actor" in refused.stderr
    if silent:
        # Without a receipt only the destination check can see that another actor owns the pin.
        foreign = invoke("context", check=False)
        assert foreign.returncode and not foreign.stdout
        assert "pin owner differs" in foreign.stderr
    assert git(candidate, "rev-parse", "HEAD") == head
    assert not git(candidate, "status", "--porcelain", "--ignored")
    assert not git(policy, "status", "--porcelain", "--ignored")

    if legacy and not silent:
        # A generic overview cannot satisfy the preflight the reviewer will run.
        cli = tools / LEDGER
        cli.rename(cli.with_name("original.js"))
        cli.write_text("if (process.argv.slice(2).join(' ') === 'silent-status --help') "
                       "process.argv.splice(2, 2, '--help');\nawait import('./original.js');\n")
        digest = base64.b64encode(hashlib.sha512(cli.read_bytes()).digest()).decode()
        cli.with_suffix(".integrity").write_text("sha512-" + digest)
        revision_index = args.index(revision)
        args[revision_index] = commit(tools, "generic subcommand help")
        generic = invoke("check", check=False)
        assert generic.returncode and "command-specific synopsis" in generic.stderr and not generic.stdout
        # A self-consistent but incapable controller must stop even if the candidate matches it.
        legacy_ledger(tools)
        args[revision_index] = commit(tools, "unsupported transport")
        refused = invoke("check", check=False)
        assert refused.returncode and ("unknown command" in refused.stderr or "missing commands" in refused.stderr)



@pytest.mark.parametrize("harness", [".agents", ".claude", ".codex"])
def test_herder_checks_before_restart_and_dispatches_bound_entry(harness: str) -> None:
    skill = (ROOT / harness / "skills/hreview/SKILL.md").read_text()
    assert skill.index('check <binding>') < skill.index('context <binding>') < skill.index('$H start-run')
    assert skill.index('check <binding>') < skill.index('$C record-policy-restart')
    assert 'enter <binding> --receipt <saved receipt> --skill <skill> --base <run base> --run-id <run id> --round <round>' in skill
    converged = skill.split("## End states", 1)[1]
    step3 = converged.split("\n3. ", 1)[1].split("\n4. ", 1)[0]
    assert converged.index(step3) < converged.index("gh pr ready <n>")
    assert "Human glance section defines the mixed range" in step3
    assert "when unsure, treat the gate as required" in step3
    assert step3.index("If it defines no mixed range") < step3.index('node "$classifier" classify-changeset')
    assert "missing or malformed `dependencyPaths` array leaves the PR draft" in step3
    assert "dep-analysis <n>` at `$head`" in step3 and "verdict=clear" in step3
    assert "leaves the PR draft, notifies with the reason or verdict, and stops before `gh pr ready`" in step3
    assert "when step 3 ran `" in converged.split("\n4. ", 1)[1].split("\n5. ", 1)[0]


def installed_version() -> str:
    return (ROOT / LEDGER.with_suffix(".version")).read_text().strip()


def bump(version: str, *, below: bool = False) -> str:
    major, minor, patch = (int(part) for part in version.split("."))
    if below:
        return f"{major}.{minor - 1}.0" if minor else f"{major - 1}.99.0"
    return f"{major}.{minor}.{patch + 1}"


def test_policy_floor_is_the_exercised_legacy_fixture() -> None:
    """Moving the floor must move the legacy fixture the bound-pass test runs."""
    floor = re.search(r'^POLICY_LEDGER_FLOOR = "([\d.]+)"$', (ROOT / ENTRY).read_text(), re.M)
    assert floor and floor[1] == LEGACY
    assert tuple(map(int, floor[1].split("."))) <= tuple(map(int, installed_version().split(".")))


@pytest.mark.parametrize("case", ["floor", "intermediate", "installed", "below", "newer", "malformed", "unicode"])
def test_policy_ledger_range(tmp_path: Path, case: str) -> None:
    installed = installed_version()
    version = {"floor": LEGACY, "intermediate": bump(installed, below=True), "installed": installed,
               "below": bump(LEGACY, below=True), "newer": bump(installed), "malformed": "1.9",
               "unicode": "1.2\uff10.0"}[case]
    tools, policy, candidate = (tmp_path / name for name in ("tools", "base", "candidate"))
    tools.mkdir()
    git(tools, "init", "-q")
    shutil.copytree(ROOT / HARNESS, tools / HARNESS)
    revision = commit(tools, "installed reviewer")
    git(tools, "worktree", "add", "--detach", str(policy), revision)
    if case != "installed":
        legacy_ledger(policy, version)
    base = commit(policy, "target policy") if case != "installed" else revision
    git(tools, "worktree", "add", "--detach", str(candidate), base)
    (candidate / "subject.py").write_text("x = 1\n")
    head = commit(candidate, "candidate change")
    result = subprocess.run(
        ["python3", "-IB", str(tools / ENTRY), "check", "--tool-revision", revision,
         "--policy-tree", str(policy), "--policy-revision", base, "--head", head,
         "--repo", "sample/project", "--pr", "3", "--engine", "gemini"],
        cwd=candidate, env=fake_github(tmp_path, head, base), text=True, capture_output=True)
    if case in ("floor", "intermediate", "installed"):
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout)["classifier"] == str(policy / LEDGER)
        return
    assert result.returncode and not result.stdout
    assert "stop before review writes" in result.stderr
    if case == "below":
        assert f"predates the supported range {LEGACY} through {installed}" in result.stderr
        assert "sync the target branch's review stack" in result.stderr
    elif case == "newer":
        assert f"newer than this controller's ledger {installed}" in result.stderr
        assert f"to ledger {version} or later" in result.stderr and "--tool-revision" in result.stderr
    else:
        assert f"unrecognized ledger version {version!r}" in result.stderr
