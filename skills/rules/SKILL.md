---
name: rules
description: Choose extra working rules for the engineers and the reviewer, such as Ponytail
argument-hint: "[ponytail | off]"
disable-model-invocation: true
allowed-tools: 'Bash(python3 "${CLAUDE_PLUGIN_ROOT}/devteam.py" *)'
---

Set the dev team's extra working rules. Choice, if given: $ARGUMENTS

The team is a separate program. Run it from the project folder with:

    python3 "${CLAUDE_PLUGIN_ROOT}/devteam.py" COMMAND

If `python3` does not exist, use `python` or `py -3`. Do not do the team's work yourself, do not edit code, and do not edit files under `.devteam/memory`. Report what the program printed in plain words, including any error, and do not claim more than it says.

- No choice: run `rules` and explain the options: `ponytail` (write the least code that fully works, and review for that) or `off`.
- `ponytail`: run `rules ponytail`.
- `off`: check `git status` and `git log` for edits to `.devteam/rules`. If someone changed those files, say what would be lost and ask first. Then run `rules off`.
- After a change, ask whether to commit only the `.devteam` folder. The rules take effect with the next request after that commit.
