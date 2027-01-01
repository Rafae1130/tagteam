"""Wakeup: after a usage limit resets, prompt the same Claude Code chat to carry on.

`/tagteam:wakeup` turns this on for one chat (a small file under ~/.tagteam/wake). Nothing runs until
the chat hits its limit. Then the plugin's StopFailure hook (bin/wake.py) starts inside that chat,
sleeps until five minutes after the reset and ends with exit code 2, which makes Claude Code start the
chat's next turn with the hook's text. No second Claude process, and no model is needed to wait.
"""

import json
import os
import re
import time
from datetime import datetime
from typing import List, Optional

from . import registry, watch
from .textparse import fmt_time, parse_reset_text

GRACE_S = 300.0     # prompt the chat this long after the reset
POLL_S = 15.0       # how soon a waiting script notices `off`, or that the chat is already working again
FULL = 99.0         # a window at this % is the one the chat ran into
STALE_S = 10 * 86400  # a chat untouched for longer than a weekly window is gone
PROMPT_RE = re.compile(r"^\s*/tagteam:wakeup\b\s*(.*)", re.I | re.S)
OFF_RE = re.compile(r"^off\b", re.I)


def wake_dir() -> str:
    return os.path.join(registry.home(), "wake")


def wake_path(sid: str) -> str:
    return os.path.join(wake_dir(), f"{sid}.json")


def load(sid: str) -> Optional[dict]:
    return watch._read(wake_path(sid)) if sid else None


def save(w: dict) -> None:
    watch._write(wake_path(w["session"]), w)


def arm(sid: str, root: str, instruction: Optional[str] = None, **extra) -> dict:
    w = load(sid) or {"armed_at": time.time()}
    w.update(session=sid, root=root, **extra)
    if instruction:
        w["instruction"] = instruction
    save(w)
    return w


def disarm(sid: str) -> str:
    if not load(sid):
        return "Wakeup is not on for this chat."
    watch._remove(wake_path(sid))  # a waiting script notices within POLL_S and ends
    return "Wakeup is off for this chat."


def all_wakes(root: Optional[str] = None) -> List[dict]:
    out = []
    try:
        names = sorted(os.listdir(wake_dir()))
    except OSError:
        return out
    for n in names:
        w = watch._read(os.path.join(wake_dir(), n)) if n.endswith(".json") else None
        if not w or not w.get("session"):
            continue
        try:
            last = max(float(w.get("armed_at") or 0), os.path.getmtime(w["transcript"]))
        except (KeyError, OSError):
            last = float(w.get("armed_at") or 0)
        if time.time() - last > STALE_S:
            watch._remove(wake_path(w["session"]))
        elif not root or _same_dir(w.get("root"), root):
            out.append(w)
    return out


def _same_dir(a, b) -> bool:
    return os.path.normcase(os.path.abspath(a or "")) == os.path.normcase(os.path.abspath(b))


def waiting_until(w: dict) -> Optional[float]:
    """When the chat gets its prompt, if a script is waiting for that right now."""
    from .lock import pid_alive

    return w.get("until") if w.get("until") and pid_alive(int(w.get("pid") or -1)) else None


def describe(w: dict) -> str:
    until = waiting_until(w)
    if until:
        return f"waiting for the usage limit to reset; prompts the chat at {fmt_time(until)}"
    return "on: prompts the chat 5 minutes after its next usage limit resets"


def status_lines(root: Optional[str] = None) -> List[str]:
    return [f"Wakeup is on for chat {w['session'][:8]}: {describe(w).replace('on: ', '')}." for w in all_wakes(root)]


# ---- inside the chat -------------------------------------------------------------

def on_prompt(ev: dict) -> Optional[dict]:
    """`/tagteam:wakeup` was sent. The hook turns it on, so it also works when the limit is already hit."""
    m = PROMPT_RE.match(ev.get("prompt") or "")
    if not m:
        return None
    sid, args = ev["session_id"], m.group(1).strip()
    if OFF_RE.match(args):
        return {"decision": "block", "reason": "tagteam: " + disarm(sid)}
    arm(sid, ev.get("cwd") or os.getcwd(), args, transcript=ev.get("transcript_path"), hook=True)
    return None


def reset_time(ev: dict, now: float, refresh=None) -> Optional[float]:
    """When the limit this chat ran into ends: from Claude's own usage numbers, else from the error text."""
    wins = ((refresh or watch.refresh_usage)().get("windows") or {}).values()
    full = [x["resets_at"] for x in wins if (x.get("used") or 0) >= FULL and (x.get("resets_at") or 0) > now]
    if full:
        return max(full)
    t = parse_reset_text(" ".join(str(ev.get(k) or "") for k in ("last_assistant_message", "error_details")), now)
    if t and t - now > 86400 - 900:
        t -= 86400  # "resets 3am", read moments after 3am
    return t


def working_again(transcript: Optional[str], offset: int, since: float) -> bool:
    """Whether the chat got an answer after `since`: the user or Claude Code itself already went on."""
    try:
        with open(transcript or "", "rb") as f:
            f.seek(offset)
            lines = f.read().splitlines()
    except OSError:
        return False
    for raw in lines:
        try:
            e = json.loads(raw)
            if e.get("type") != "assistant" or e.get("isApiErrorMessage") or e.get("isSidechain"):
                continue
            if datetime.fromisoformat(e["timestamp"].replace("Z", "+00:00")).timestamp() > since:
                return True
        except (ValueError, KeyError, AttributeError):
            continue
    return False


def wait(ev: dict, grace: float = GRACE_S, poll: float = POLL_S, refresh=None, chat_open=lambda: True) -> Optional[str]:
    """Sleep until the limit this chat ran into has reset. Returns the prompt for the chat, or None."""
    sid = ev.get("session_id") or ""
    w = load(sid)
    if not w or ev.get("error") != "rate_limit":
        return None
    start = time.time()
    transcript = ev.get("transcript_path")
    try:
        offset = os.path.getsize(transcript or "")
    except OSError:
        offset = 0
    # Several failures can arrive for one limit (the chat, then each of its agents): the newest script waits.
    me = {"pid": os.getpid(), "token": f"{os.getpid()}-{start}"}
    w.update(me, until=None, transcript=transcript)
    save(w)
    resets = reset_time(ev, start, refresh)
    w = load(sid)
    if not w or w.get("token") != me["token"]:
        return None
    # No reset time (the servers were busy, say): try again after 5, 10, 20, 40, then every 60 minutes.
    recent = start - float(w.get("last_wake") or 0) < 3 * 3600
    blind = 0 if resets else (int(w.get("blind") or 0) if recent else 0) + 1
    until = resets + grace if resets else start + min(grace * 2 ** (blind - 1), 3600)
    w.update(until=until, resets=resets, blind=blind)
    save(w)
    while True:
        left = until - time.time()
        if left <= 0:
            break
        time.sleep(min(poll, left))
        w = load(sid)
        if not w or w.get("token") != me["token"]:
            return None  # turned off, or a newer script waits
        if not chat_open() or working_again(transcript, offset, start):
            _done(w)
            return None
    handed = (watch.load(sid) or {}).get("state") == "handed"  # handover gave the session to the other agent
    _done(w, woke=not handed)
    return None if handed else prompt_text(w, resets)


def _done(w: dict, woke: bool = False) -> None:
    for k in ("until", "token", "pid", "resets"):
        w.pop(k, None)
    if woke:
        w.update(wakes=int(w.get("wakes") or 0) + 1, last_wake=time.time())
    save(w)


def prompt_text(w: dict, resets: Optional[float]) -> str:
    what = f"The usage limit reset at {fmt_time(resets)}." if resets else "The usage limit may be over now."
    text = (f"[tagteam wakeup] {what} The user turned wakeup on for this chat, so continue the work where it "
            "stopped. Agents and background commands that ended at the limit do not come back by themselves: "
            "check each one and continue or restart it. If nothing is left to do, say so in one line.")
    if w.get("instruction"):
        text += f" The user's instruction with /tagteam:wakeup was: {w['instruction']}"
    return text
