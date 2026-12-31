---
description: Like /tagteam:handover, but Codex works in the Codex app where you can watch it. Keep working here; at 95% of a usage window tagteam stops the chat and Codex continues. Stays on until /tagteam:handover_gui off.
argument-hint: "[off] [codex|claude] [what the other agent should do]"
allowed-tools: Bash(python3:*), Bash(python:*), Bash(py:*)
---
The user wants handover mode for this chat, with Codex working in the Codex desktop app where they can watch it.

Arguments from the user: $ARGUMENTS

From the project folder, run:

   python3 "${CLAUDE_PLUGIN_ROOT}/bin/tagteam.py" handover -C . --session "${CLAUDE_SESSION_ID}" --codex-gui

If the arguments say `off`, put `off` right after `handover`. Otherwise add `--to codex` or `--to claude` if they name an agent, and `--instruction "<text>"` for any other text. If `python3` is not found or fails, use `python` or `py -3` instead.

Tell the user in one or two short sentences what tagteam printed, then end your turn. Do not write a handoff note now: when handover is on, the user keeps working in this chat as usual, and tagteam stops this chat and has the note written only when Claude reaches the threshold.
