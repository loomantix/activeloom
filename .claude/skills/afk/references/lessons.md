# Lessons

Lessons live in `${XDG_CONFIG_HOME:-~/.config}/activeloom/afk/lessons.json`, outside every repository, so a skill update never touches them. They stay on this machine. Sharing one with anyone else needs the owner's approval of the exact wording.

## What a lesson can be

Strongest first. Choose the strongest type that would have stopped the blocker, and give a reason in `skipped` for each stronger one you pass over.

| Type       | What it does                                         | Applies                                                    |
| ---------- | ---------------------------------------------------- | ---------------------------------------------------------- |
| `probe`    | A shipped read-only check, run before the owner goes | At once                                                    |
| `question` | Asked in the next `plan`                             | After the owner accepts it                                 |
| `setting`  | Changes a shipped limit                              | At once when tighter; otherwise after the owner accepts it |
| `rule`     | Something to do, or do differently, during a run     | After the owner accepts it                                 |
| `recovery` | What to try when the blocker appears                 | After the owner accepts it                                 |

`A learn` lists the shipped probes and settings. A lesson cannot add a check of its own, hold a command or link, or grant permission. A new kind of check needs a change to this skill.

## Proposing one

```json
{
  "type": "question",
  "body": { "text": "Which accounts may the import job use?" },
  "selectors": { "repo": "github.com/example/app" },
  "blockers": [12],
  "skipped": { "probe": "no-shipped-probe" }
}
```

- **`body`** is `{"probe": "disk-free", "args": {"gb": 40}}`, `{"setting": "max_parallel_jobs", "value": 1}`, or `{"text": "…"}` for the rest, up to 200 characters.
- **`selectors`** say where it applies: any of `machine`, `repo` and `engine`, taken from `context`. Use the widest place where it is true. Leave all three out for a general lesson.
- **`skipped`** reasons: `no-shipped-probe`, `not-knowable-beforehand`, `no-matching-setting`, `not-run-behaviour`.
- **`replaces`** names a failed lesson this one is stronger than. The old lesson keeps working until the new one is active.
- **`safety: true`** marks a lesson that must never be offered for retirement.

Write causes and actions in your own words. Leave out issue text, command output, names, secrets, and personal or health data.

## Importing lessons the owner already has

Only while the owner is here. Write them to a private temporary file, in your own words and under the same limits as a proposal:

```json
{
  "schema_version": 1,
  "lessons": [
    {
      "type": "rule",
      "cause": "machine-resources",
      "operation": "build",
      "selectors": { "repo": "github.com/example/app" },
      "body": { "text": "Run one build at a time" }
    }
  ]
}
```

1. `A lessons import <file>` checks the file and changes nothing. Reword anything it refuses.
2. Show the owner every lesson in `needs_owner_yes` in full, including where it applies.
3. On their yes, run the same command with `--owner-accepted`, then delete the file. All of the lessons are added or none, and any already here are skipped. If they accept only some, take the others out of the file first.

`A blocker --help` lists the causes and operations. An imported limit replaces an accepted one for the same place, even when it is looser, so say so when you show it.

## How they combine

A lesson applies when all of its selectors match. For settings the tightest matching value wins. Otherwise the most specific lesson wins: `repo` with `machine`, `repo`, `machine`, then general; next `engine`; then the newest.

A run loads at most 40 lessons, 12 rules and 8 KB, and will not start above that. Merge or retire some with the owner first. After ten runs in which a lesson's situation never came up, the preflight lists it in `offer_to_retire`.

A repeat counts as a failure only if the lesson was active and loaded in that run.

## When the file cannot be read

Exit 4 leaves the file as it was. No run starts until it is fixed, because a limit the owner relies on may be missing.

1. Tell the owner which file it is and what the helper said. If it was written by a newer version of this skill, updating the skill is the fix.
2. `A lessons restore --owner-accepted` puts back the copy from before the last change. That change is lost.
3. `A lessons reset --owner-accepted` starts empty. Say first that every lesson, tightened limit and safety rule stops applying. The old file is kept beside the new one.

A run whose own plan or journal cannot be read is not resumed. Make a new plan.
