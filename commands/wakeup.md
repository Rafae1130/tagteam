---
description: Keep this chat going after usage limits. When it hits one, a small script prompts this same chat to continue 5 minutes after the reset. Stays on until /tagteam:wakeup off.
argument-hint: "[off] [what to do after the reset]"
allowed-tools: Bash(python3:*), Bash(python:*), Bash(py:*)
---
The user wants this chat to be prompted to continue after each usage-limit reset.

Arguments from the user: $ARGUMENTS

tagteam's hook has already turned this on. Nothing takes this chat over.

1. From the project folder, run:

   python3 "${CLAUDE_PLUGIN_ROOT}/bin/tagteam.py" wakeup -C . --session "${CLAUDE_SESSION_ID}"

   If `python3` is not found or fails, use `python` or `py -3` instead.
2. Tell the user in one or two short sentences what it printed.
3. Carry on with the work in this chat, if there is any.
