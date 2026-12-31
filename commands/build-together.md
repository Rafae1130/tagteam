---
description: Build a project together: Claude builds what you describe, Codex tests it from the outside like an expert who knows nothing about how it was built and reports back, Claude fixes what it found, and so on until Codex passes it.
argument-hint: "<what to build>"
allowed-tools: Bash(python3:*), Bash(python:*), Bash(py:*), Read, Write
---
Project from the user: $ARGUMENTS

If it is empty, ask the user what to build, and stop.

Otherwise:

1. Write the project description to `.tagteam/build-project.md` in the project folder, exactly as the user gave it. If earlier parts of this conversation hold requirements the builder and the tester need (features, constraints, file names, how it will be used), add them below the description under a heading "Context from the conversation". Do not start building it yourself.
2. From the project folder, run:

   python3 "${CLAUDE_PLUGIN_ROOT}/bin/tagteam.py" build-together -C . --file .tagteam/build-project.md

   Add `--rounds N` if the user gives a number of rounds. If `python3` is not found or fails, use `python` or `py -3` instead.
3. Tell the user in one or two short sentences what tagteam printed: it runs in the background, /tagteam:status shows the round and the verdicts, and /tagteam:stop stops it. Then end your turn.
