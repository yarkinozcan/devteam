---
name: finish
description: Accept, continue or throw away what the dev team did
argument-hint: "[merge | resume | discard]"
disable-model-invocation: true
allowed-tools: 'Bash(python3 "${CLAUDE_PLUGIN_ROOT}/devteam.py" *) Bash(git diff *) Bash(git branch *)'
---

Finish the open request. The user's choice, if given: $ARGUMENTS

The team is a separate program. Run it from the project folder with:

    python3 "${CLAUDE_PLUGIN_ROOT}/devteam.py" COMMAND

If `python3` does not exist, use `python` or `py -3`. Do not do the team's work yourself, do not edit code, and do not edit files under `.devteam/memory`. Report what the program printed in plain words, including any error, and do not claim more than it says.

- No choice given: show a short summary of the change on the open `devteam/` branch compared with the current branch, then ask which they want.
- `merge`: run `merge`.
- `resume`: run `resume` in the background and wait. It uses more of their Claude usage.
- `discard`: explain that this permanently deletes the code and the lessons of this request, and that merging a failed request keeps the lessons without the broken code. Only after the user confirms, run `discard --yes`.
