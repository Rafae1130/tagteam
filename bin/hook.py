#!/usr/bin/env python3
"""Claude Code hook for /tagteam:handover, which also turns /tagteam:wakeup on and off. It runs on every prompt, tool call and turn end of every
chat, so the common case (handover is not on for this chat) costs one file check and nothing else.
It always exits 0; decisions go out as JSON on stdout."""

import json
import os
import sys


def main() -> None:
    if os.environ.get("TAGTEAM_AGENT"):
        return  # one of tagteam's own agent turns: never stop those
    try:
        ev = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        return
    sid = str(ev.get("session_id") or "")
    if not sid or "/" in sid or "\\" in sid:
        return
    if str(ev.get("prompt") or "").lstrip().lower().startswith("/tagteam:wakeup"):
        sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        from tagteam import wake

        out = wake.on_prompt(ev)
        if out:
            sys.stdout.write(json.dumps(out))
        return
    home = os.environ.get("TAGTEAM_HOME") or os.path.join(os.path.expanduser("~"), ".tagteam")
    if not os.path.isfile(os.path.join(home, "watch", sid + ".json")):
        return
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from tagteam import watch

    out = watch.handle(ev)
    if out:
        sys.stdout.write(json.dumps(out))


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # a broken hook must never break the chat
        sys.stderr.write(f"tagteam hook: {e}\n")
    sys.exit(0)
