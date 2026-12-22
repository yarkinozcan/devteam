# devteam

A manager, engineers who each own one module, and a reviewer, working on your code through a coding agent you already have (Claude Code by default). What they learn is kept in your repository, so a new session knows what earlier ones decided and what failed.

## Current status

**Version 0.3.0, early and experimental.** Last updated 22 December 2026.

| Part | Status |
|---|---|
| Manager, engineers, reviewer, hiring, memory, handovers | Built. Tested with scripted model answers |
| Claude Code plugin | Built. Installed and run in the real Claude Code, with scripted model answers |
| Ponytail rules for engineers and the reviewer | Built. Tested that they reach the right agents |
| A full task with a real model | **Not confirmed yet** |
| Linux | All 28 tests pass |
| Windows | Installs and starts. A full task has not been tested |
| macOS | Not tested |
| Other coding agents, such as Codex | Can be configured. Not tested |

Not built yet: removing or merging engineers, a maximum team size, and context and spending limits for agents other than Claude Code.

Next steps: finish a few small real tasks, compare tokens and cost with one plain session, then fix what comes up.

Until then, use it on a copy of a project without real passwords, API keys or live accounts.

## Install

You need Python 3.10+, git, and [Claude Code](https://code.claude.com/docs) installed and signed in. Use it as a Claude Code plugin, as a terminal program, or both. They share the same team and memory.

### As a Claude Code plugin

From GitHub, in a terminal:

```
claude plugin marketplace add yarkinozcan/devteam
claude plugin install devteam@devteam-local
```

Or download this folder and use its path in place of `yarkinozcan/devteam`. Keep the folder where it is afterwards, because the plugin runs from there.

Start Claude Code in your project:

| Command | What it does |
|---|---|
| `/devteam:setup` | Create the team, survey the project, check the result with you |
| `/devteam:do orders are sometimes sent twice` | Give the team work or ask a question |
| `/devteam:finish` | Accept, continue or throw away the result |
| `/devteam:status` | The team and its cost, or what it remembers about a file |
| `/devteam:rules ponytail` | Make engineers and the reviewer follow the Ponytail rules |

It runs on your own computer. It does not work in the Claude app or on claude.ai, which cannot start Claude Code sessions on your computer.

### As a terminal program

```
cd devteam
pip install .
```

## Start

```
cd your-project          # a git repository with at least one commit
devteam init
devteam survey           # existing project: reads it once and proposes the team
```

For a new project, skip `survey` and describe the idea in `.devteam/product.md`. The manager hires as work comes in.

Check two things before you commit:

- `.devteam/config.json`: `test_command` and `format_command` run on your computer after every change.
- `.devteam/modules/`: who owns which folders.

```
git add .devteam && git commit -m "Add dev team"
```

## Use

| Command | What it does |
|---|---|
| `devteam do "orders are sometimes sent twice"` | The manager plans, engineers work, the reviewer checks |
| `devteam do "what does the orders part do?"` | The manager answers without starting work |
| `devteam merge` | Accept the result into your branch |
| `devteam discard` | Throw it away, with its lessons |
| `devteam resume` | Continue after an error, a limit or Ctrl+C |
| `devteam team` | Who owns what, and which modules need splitting |
| `devteam recall src/orders/send.py` | What the team remembers about a file |
| `devteam remember FILE --what "..." --why "..."` | Add a record yourself |
| `devteam rules ponytail` | Follow the Ponytail rules (`devteam rules off` to stop) |
| `devteam stats` | Context size, tokens and cost per module |

Work happens in a separate copy on its own branch. Your files don't change until you run `devteam merge`.

## How it works

1. **Manager.** Sees the product description and module summaries, never code. Splits a request into one task per module and hires if nobody covers the work.
2. **Engineer.** A fresh session per task. It loads its task, an index of its records, what others changed in its module since it last worked there, and how to call the other modules. A file's full records appear when it opens that file.
3. **Checks.** Your format and test commands. Only failing lines go back to the engineer; full logs stay in `.devteam/local/logs/`.
4. **Reviewer.** A session that sees only the standards, the change and the new records, not the engineer's explanation.
5. **Save.** Code and memory are committed together.

Rules the tool enforces, whatever the model says:

- An engineer cannot change files outside its module. It asks the owner instead.
- Changed code without a record that explains why is sent back.
- After two failed attempts, the stronger model takes over. After five, the task stops, the code is set aside and the lessons are kept.
- At 60% of the context window the engineer is asked to hand over to a fresh session. At 85% the session is stopped.
- One request is open at a time, so two engineers never write at once.
- Records are only added, never deleted. A newer one can replace an older one.

## Settings (`.devteam/config.json`)

- `roles`: model and `context_window` for each role. `engineer` does most of the work; `specialist` takes over after two failures. Set the real window of the model you use, for example `250000`.
- `limits.max_usd_per_request`: stops at this estimated cost (default 5).
- `hiring`: `auto`, or `ask` to approve each hire. Outside an interactive terminal, agree with `devteam do --approve`.
- `setup_command`: prepares the separate copy, for example `npm ci`. Needed when dependencies live in an ignored folder.
- `shared_paths`: files every engineer may edit, such as `package.json`.

### Coding standards and extra rules

- `.devteam/standards.md`: your project's own standards. Engineers and the reviewer both get them, and they win over any extra rules.
- `.devteam/rules/engineer.md` and `reviewer.md`: how to work and what to send back. `devteam rules ponytail` fills them with rules adapted from [Ponytail](https://github.com/DietrichGebert/ponytail) (MIT License): write the least code that fully solves the task, and review for that. You can edit them, or write your own.

Changes take effect with the next request after you commit `.devteam`. You don't need the Ponytail plugin for this. If you have it installed too, its own rules may also load in the team's sessions; that combination is untested.

### Another coding agent

Any program that takes a prompt on standard input can fill a role. For example, Codex for engineers (this example is untested):

```json
"engines": {
  "codex": {"type": "command", "command": ["codex", "exec", "--skip-git-repo-check", "--sandbox", "workspace-write", "-m", "{model}", "-"]}
},
"roles": {
  "engineer": {"engine": "codex", "model": "MODEL-NAME", "context_window": 250000}
}
```

With other agents some protections are weaker: edits outside the module are undone afterwards rather than blocked, records are loaded at the start rather than when a file opens, and context size and cost are not measured, so the handover, stop and spending limits do not apply.

## Know before you use it

- **Tests run model-written code on your computer** with your permissions. Your own Claude Code settings also apply to these sessions, including commands you have allowed there.
- **Cost figures are Claude Code's estimates** and can differ from your bill. A session can go slightly over the limit.
- **It may cost more than one plain session.** The reviewer and manager are extra. Compare with `devteam stats` on the same few tasks.
- **A record is only as good as what the model writes.** The tool checks that a reason exists; the reviewer judges whether it is useful.

## What's in this repository

| Path | What it is |
|---|---|
| `devteam.py` | The whole program. It only needs Python's standard library |
| `skills/` | The plugin's `/devteam:` commands |
| `rules/ponytail/` | Rules adapted from Ponytail, with its license |
| `.claude-plugin/` | Plugin information for Claude Code |
| `tests/` | The tests |

## Tests

```
python -m unittest discover -s tests
```

With Claude Code installed, some tests run the real program against a fake model on your own computer. They use no account and cost nothing.

## License

No license has been chosen for this project yet. The files in `rules/ponytail/` are adapted from [Ponytail](https://github.com/DietrichGebert/ponytail) by Dietrich Gebert and stay under its MIT License.
