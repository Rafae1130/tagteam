---
description: Open the live view, a window that shows what the agents of the tagteam run in this folder are doing right now - what they say, the commands they run, the files they edit.
allowed-tools: Bash(python3:*), Bash(python:*), Bash(py:*)
---
From the project folder, run:

   python3 "${CLAUDE_PLUGIN_ROOT}/bin/tagteam.py" live -C . --detach

If `python3` is not found or fails, use `python` or `py -3` instead. Tell the user in one sentence what it printed.
