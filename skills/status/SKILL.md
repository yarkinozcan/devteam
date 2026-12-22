---
name: status
description: Show the dev team, its cost, or what it remembers about a file
argument-hint: "[file]"
disable-model-invocation: true
allowed-tools: 'Bash(python3 "${CLAUDE_PLUGIN_ROOT}/devteam.py" *)'
---

Show the state of the dev team. File, if given: $ARGUMENTS

The team is a separate program. Run it from the project folder with:

    python3 "${CLAUDE_PLUGIN_ROOT}/devteam.py" COMMAND

If `python3` does not exist, use `python` or `py -3`. Do not do the team's work yourself, do not edit code, and do not edit files under `.devteam/memory`. Report what the program printed in plain words, including any error, and do not claim more than it says.

- A file was given: run `recall` with that path in single quotes.
- Otherwise run `team` and `stats`, and mention any module marked as needing a split.
