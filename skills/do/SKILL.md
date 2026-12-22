---
name: do
description: Give the dev team a feature, a fix or a question
argument-hint: "[what you want]"
disable-model-invocation: true
allowed-tools: 'Bash(python3 "${CLAUDE_PLUGIN_ROOT}/devteam.py" *)'
---

Pass this request to the dev team, word for word:

<request>
$ARGUMENTS
</request>

The team is a separate program. Run it from the project folder with:

    python3 "${CLAUDE_PLUGIN_ROOT}/devteam.py" COMMAND

If `python3` does not exist, use `python` or `py -3`. Do not do the team's work yourself, do not edit code, and do not edit files under `.devteam/memory`. Report what the program printed in plain words, including any error, and do not claim more than it says.

1. If the request is empty, ask the user what they want and stop.
2. Send the request on standard input, so that quotes in it cause no trouble:

       python3 "${CLAUDE_PLUGIN_ROOT}/devteam.py" do - <<'DEVTEAM_REQUEST'
       the request
       DEVTEAM_REQUEST

   Run it in the background, because it often takes longer than ten minutes. Wait for it to finish.
3. If it says a hire needs approval, tell the user who and for which folders. Only if they agree, run `do --approve` in the background.
4. When it finishes, give the report, the cost, and how to see the change. Say that nothing is in their branch until they accept it with `/devteam:finish`. Do not merge, resume or discard on your own.
