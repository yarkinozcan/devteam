---
name: setup
description: Create the dev team for this project
disable-model-invocation: true
allowed-tools: 'Bash(python3 "${CLAUDE_PLUGIN_ROOT}/devteam.py" *)'
---

Set up the dev team for this project.

The team is a separate program. Run it from the project folder with:

    python3 "${CLAUDE_PLUGIN_ROOT}/devteam.py" COMMAND

If `python3` does not exist, use `python` or `py -3`. Do not do the team's work yourself, do not edit code, and do not edit files under `.devteam/memory`. Report what the program printed in plain words, including any error, and do not claim more than it says.

1. Run `init`. If a team already exists, say so, show it with the `team` command and stop.
2. If the project already has code, tell the user that the survey reads the project once and uses their Claude usage, then run `survey` in the background and wait for it. It can take several minutes. If the project is new, skip the survey and help the user describe the product in `.devteam/product.md`.
3. Show the user the modules, who owns what, and the `test_command` and `format_command` in `.devteam/config.json`. Point out that these commands run on their computer after every change. If dependencies live in a folder git ignores, suggest a `setup_command`.
4. Ask what to correct and make those corrections in `.devteam/config.json`, `product.md`, `standards.md` or `modules/`.
5. When the user agrees, commit only the `.devteam` folder.
