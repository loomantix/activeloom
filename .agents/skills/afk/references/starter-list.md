# Starter list

What commonly stops unattended work. During `plan`, go through every row for every item, and turn each one that applies into a fix, a question or a sign-in.

## Ask the owner

- **Decisions inside the work.** Read each item as if building it now. Ask every question that turns up, including wording and what happens when something fails.
- **Hard-to-undo steps.** Schema or data changes, deletions and public posts each need their own yes.
- **Files that need extra care.** Name any workflow, dependency, security or generated file an item will change.
- **Conditions in the repository's docs.** A required sign-off, backup or announcement, each with "do now" or "waive".
- **Someone else's yes.** Who gives it, and whether they will be there.

## Check now

- **Sign-ins:** source hosting, cloud, package registry, commit signing. Use each one for real; a stored session may already be dead.
- **Facts the plan rests on:** dates, counts, limits, files or keys that must exist, and how an outside service behaves. Look each one up today, because an issue or note may be out of date.
- **Prompts:** anything that opens a browser, asks for a password or waits for a key touch. Settle it now or leave that work out.
- **Tool permissions:** the session can do each kind of step the list needs without asking.
- **Review and shipping,** when the plan approves them: go through what the installed `hreview` requires of this session, including a complete review profile; shipping also needs a `ship` section and the `status: on-staging` label, and works only into `staging`.
- **Quotas:** API calls, build minutes and model usage, shared with anything else running.
- **The machine:** sleep setting, power, disk space, and other work that will compete with it.
- **The starting point:** the main branch is green and the checks pass here before any change.
- **Test services:** databases and containers start, and each run gets its own.

## Watch for during the run

- **Two items in the same files.** Do them one after the other, the second from the first one's result.
- **A failure that was already there.** Compare with the main branch before fixing it.
- **CI after a push.** Local checks can pass where CI fails. Read its result; a check that is missing or still running has not passed.
- **A command that never returns.** Give every wait a time limit.
- **A temporary refusal.** Slow down and retry a few times, then park.
- **An empty result.** Check that the command worked before believing it.
- **An issue number beside "fixes" or "closes".** Use those words only for an issue the PR should close.
- **Cleaning up.** Remove only what this run created.
