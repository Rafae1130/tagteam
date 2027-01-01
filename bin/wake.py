#!/usr/bin/env python3
"""StopFailure hook for /tagteam:wakeup. In a chat where wakeup is not on, it checks one file and ends.
Where it is on, it sleeps until the usage limit has reset and ends with exit code 2, which makes
Claude Code prompt the same chat with the text printed here."""

import json
import os
import sys


def chat_open() -> bool:
    """Claude Code reads this script's output. Once the chat is closed, nobody does, and writing fails."""
    try:
        os.write(1, b"\n")
        return True
    except OSError:
        return False


def main() -> int:
    if os.environ.get("TAGTEAM_AGENT"):
        return 0  # one of tagteam's own agent turns
    try:
        ev = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        return 0
    sid = str(ev.get("session_id") or "")
    home = os.environ.get("TAGTEAM_HOME") or os.path.join(os.path.expanduser("~"), ".tagteam")
    if not sid or "/" in sid or "\\" in sid or not os.path.isfile(os.path.join(home, "wake", sid + ".json")):
        return 0
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from tagteam import wake
    from tagteam.keepawake import keep_awake

    with keep_awake():
        text = wake.wait(ev, grace=float(os.environ.get("TAGTEAM_WAKE_GRACE") or wake.GRACE_S),  # seconds
                         chat_open=chat_open)
    if not text:
        return 0
    sys.stderr.write(text)
    return 2


if __name__ == "__main__":
    try:
        code = main()
    except Exception as e:  # a broken hook must never break the chat
        sys.stderr.write(f"tagteam wakeup: {e}\n")
        code = 0
    sys.exit(code)
