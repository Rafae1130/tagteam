"""Handover mode: watch a live Claude Code chat and hand its session over at the threshold.

`/tagteam:handover` turns the mode on for one chat and it stays on until `/tagteam:handover off`.
The plugin's hooks (bin/hook.py) run inside that chat on every prompt, tool call and turn end.
They compare Claude's usage with the threshold (95% by default). The usage comes from a free
`get_usage` request to the claude program (no model call, no quota), cached in
~/.tagteam/claude_usage.json and refreshed in the background so the chat never waits for it.

When a usage window reaches the threshold, the hooks stop the chat's turn and block its prompts.
Only then does tagteam start: Claude writes the handoff note from a copy of the session (the chat's
own file stays the chat's alone), the other agent continues, and Claude gets the work back after
its reset. When that run ends, the chat
works normally again and its next prompt is told what happened in the meantime.
"""

import json
import os
import re
import subprocess
import tempfile
import threading
import time
from datetime import datetime
from typing import List, Optional

from . import proc, registry
from .lock import pid_alive
from .textparse import fmt_time

WINDOWS = {"five_hour": ("5h", "5-hour"), "seven_day": ("7d", "weekly")}
OFF_RE = re.compile(r"^\s*/tagteam:handover(?:_gui)?\s+off\b", re.I)
STATUS_RE = re.compile(r"^\s*/tagteam:status\b", re.I)
AGENT_ENV = "TAGTEAM_AGENT"  # set in every agent tagteam starts, so its hooks leave tagteam's own turns alone
SETTLE_S = 3.0               # the stopped chat's last lines land within milliseconds; wait this long for them
REFRESH_LOCK_S = 90.0


# ---- files ------------------------------------------------------------------

def watch_dir() -> str:
    return os.path.join(registry.home(), "watch")


def watch_path(sid: str) -> str:
    return os.path.join(watch_dir(), f"{sid}.json")


def usage_path() -> str:
    return os.path.join(registry.home(), "claude_usage.json")


def _read(path: str) -> Optional[dict]:
    for i in range(10):  # Windows refuses it at the moment another process replaces the file
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else None
        except PermissionError:
            time.sleep(0.02 * (i + 1))
        except (OSError, ValueError):
            return None
    return None


def _write(path: str, data: dict) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}-{threading.get_ident()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1)
    for i in range(20):  # Windows refuses the rename while another hook is reading the file
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            time.sleep(0.05 * (i + 1))
    os.replace(tmp, path)


def _remove(path: str) -> None:
    for i in range(20):  # Windows refuses it while another process is reading the file
        try:
            os.remove(path)
            return
        except PermissionError:
            time.sleep(0.02 * (i + 1))
        except OSError:
            return


def load(sid: str) -> Optional[dict]:
    return _read(watch_path(sid)) if sid else None


def save(w: dict) -> None:
    _write(watch_path(w["session"]), w)


def all_watches() -> List[dict]:
    out = []
    try:
        names = sorted(os.listdir(watch_dir()))
    except OSError:
        return out
    for n in names:
        if n.endswith(".json"):
            w = _read(os.path.join(watch_dir(), n))
            if w and w.get("state") != "off":
                out.append(w)
    return out


# ---- Claude's usage -------------------------------------------------------------

def _epoch(v) -> Optional[float]:
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str) and v:
        try:
            return datetime.fromisoformat(v.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    return None


def parse_usage(resp: dict, now: Optional[float] = None) -> dict:
    """The answer to a get_usage request -> {"fetched", "windows": {"5h": {"used", "resets_at"}}}."""
    out = {"fetched": now or time.time(), "windows": {}}
    if not resp.get("rate_limits_available") or not isinstance(resp.get("rate_limits"), dict):
        out["error"] = "unavailable"
        return out
    for key, (short, _) in WINDOWS.items():
        w = resp["rate_limits"].get(key)
        if not isinstance(w, dict):
            continue
        used = w.get("utilization_precise", w.get("utilization"))
        if isinstance(used, (int, float)):
            out["windows"][short] = {"used": float(used), "resets_at": _epoch(w.get("resets_at"))}
    return out


def fetch_usage(exe: List[str], timeout: float = 45.0) -> dict:
    """Ask the claude program for the account's usage. It reads it from Anthropic without running a
    model, the same request the VS Code extension makes for its usage panel. Experimental there,
    so any surprise comes back as {"error": ...} instead of an exception."""
    cmd = list(exe) + ["-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
                       "--no-session-persistence", "--strict-mcp-config"]
    env = dict(os.environ)
    env.pop("CLAUDECODE", None)
    env[AGENT_ENV] = "usage"
    kw = {"creationflags": proc.CREATE_NO_WINDOW} if os.name == "nt" else {}
    try:
        p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             cwd=tempfile.gettempdir(), env=env, text=True, encoding="utf-8", errors="replace", **kw)
    except OSError as e:
        return {"fetched": time.time(), "windows": {}, "error": f"cannot start claude: {e}"}
    timer = threading.Timer(timeout, p.kill)
    timer.start()
    result = {"fetched": time.time(), "windows": {}, "error": "no answer from claude"}
    try:
        p.stdin.write(json.dumps({"type": "control_request", "request_id": "tagteam-usage",
                                  "request": {"subtype": "get_usage"}}) + "\n")
        p.stdin.flush()
        for line in p.stdout:
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if msg.get("type") != "control_response":
                continue
            r = msg.get("response") or {}
            if r.get("subtype") == "success" and isinstance(r.get("response"), dict):
                result = parse_usage(r["response"])
            else:
                result["error"] = str(r.get("error") or "claude refused the usage request")[:200]
            break
    except (OSError, ValueError) as e:
        result["error"] = str(e)[:200]
    finally:
        timer.cancel()
        try:
            p.stdin.close()
        except OSError:
            pass
        try:
            p.wait(10)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait()
        p.stdout.close()
    return result


def claude_exe() -> List[str]:
    from .agents import find_claude

    return [find_claude() or "claude"]


def refresh_usage(exe: Optional[List[str]] = None) -> dict:
    u = fetch_usage(exe or claude_exe())
    old = cached_usage()
    if u.get("error") and old and old.get("windows") and u["error"] != "unavailable":
        old["error"], old["error_at"] = u["error"], u["fetched"]  # keep the last good numbers
        u = old
    _write(usage_path(), u)
    _remove(usage_path() + ".refreshing")
    return u


def cached_usage() -> Optional[dict]:
    return _read(usage_path())


def peak(u: Optional[dict], now: Optional[float] = None):
    """(percent, window name, resets_at) of the fullest window that has not reset yet."""
    now = now or time.time()
    best = (None, None, None)
    for short, w in ((u or {}).get("windows") or {}).items():
        ra = w.get("resets_at")
        if ra and ra <= now:
            continue
        if w.get("used") is not None and (best[0] is None or w["used"] > best[0]):
            best = (w["used"], short, ra)
    return best


def refresh_interval(u: Optional[dict], at: float) -> float:
    pct = peak(u)[0]
    if pct is None:
        return 60.0
    gap = at - pct
    return 15.0 if gap <= 10 else 45.0 if gap <= 25 else 120.0


def spawn_refresh() -> None:
    """Refresh the usage cache in the background, at most one refresh at a time."""
    flag = usage_path() + ".refreshing"
    try:
        if time.time() - os.path.getmtime(flag) < REFRESH_LOCK_S:
            return
    except OSError:
        pass
    os.makedirs(os.path.dirname(flag), exist_ok=True)
    with open(flag, "w", encoding="utf-8") as f:
        f.write(str(time.time()))
    proc.spawn_detached([proc.python_exe(), "-m", "tagteam", "usage", "--refresh"],
                        os.path.join(registry.home(), "usage.log"), cwd=tempfile.gettempdir(), env=proc.module_env())


def window_name(short: Optional[str]) -> str:
    return next((long for s, long in WINDOWS.values() if s == short), short or "usage")


def usage_text(u: Optional[dict]) -> str:
    wins = (u or {}).get("windows") or {}
    parts = []
    for short, long in WINDOWS.values():
        w = wins.get(short)
        if w and w.get("used") is not None:
            parts.append(f"{long} {w['used']:.0f}%")
    return " and ".join(parts) if parts else "unknown"


# ---- turning it on and off -------------------------------------------------------

def arm(sid: str, root: str, to: str, at: float, codex_gui: bool = False,
        instruction: Optional[str] = None, no_commit: bool = False, handoff_file: str = "HANDOFF.md") -> dict:
    w = load(sid) or {}
    if w.get("state") == "off":
        w = {}
    w.pop("paused", None)
    w.pop("paused_told", None)
    w.update(session=sid, root=root, to=to, at=float(at), codex_gui=bool(codex_gui), instruction=instruction,
             no_commit=bool(no_commit), handoff_file=handoff_file, armed_at=w.get("armed_at") or time.time())
    w.setdefault("state", "watching")
    save(w)
    return w


def run_alive(w: dict) -> bool:
    return w.get("state") == "handed" and bool(w.get("run_pid")) and pid_alive(int(w["run_pid"]))


def disarm(sid: str, wait_s: float = 25.0) -> str:
    w = load(sid)
    if not w or w.get("state") == "off":
        return "Handover is not on for this chat."
    msg = "Handover is off for this chat."
    if run_alive(w):
        stop = os.path.join(w["root"], ".tagteam", "stop")
        os.makedirs(os.path.dirname(stop), exist_ok=True)
        with open(stop, "w", encoding="utf-8") as f:
            f.write(str(time.time()))
        end = time.time() + wait_s
        while pid_alive(int(w["run_pid"])) and time.time() < end:
            time.sleep(0.5)
        if pid_alive(int(w["run_pid"])):
            proc.kill_pid(int(w["run_pid"]))
        msg += (f" tagteam stopped {w.get('to') or 'the other agent'}; this chat has the session again."
                " Its next message is told what happened meanwhile.")
        w = load(sid) or w  # the run's own ending may have left a notice
        w["notice"] = w.get("notice") or _notice(w, "it was stopped with /tagteam:handover off")
    _remove(watch_path(sid) + ".trip")
    if w.get("notice"):
        w.update(state="off", run_pid=None)  # kept only to hand the notice to the next prompt
        save(w)
    else:
        _remove(watch_path(sid))
    return msg


# ---- the handover itself --------------------------------------------------------

def _notice(w: dict, ending: str) -> str:
    who = w.get("to") or "the other agent"
    why = w.get("why") or "Claude had reached its threshold"
    head = w.get("head")
    since = f"`git log --stat {head[:12]}..HEAD` and " if head else ""
    hf = w.get("handoff_file") or "HANDOFF.md"
    return (f"[tagteam handover] While this chat was stopped, tagteam continued the session: {why}, so {who} "
            f"took over at {fmt_time(w.get('since') or time.time())}; {ending}. Before you continue, look at "
            f"what changed: read {hf} and run {since}`git status`.")


def run_ended(sid: str, outcome: str, failed: bool = False) -> None:
    """Called by the handover run as it exits: the chat may work again. After a failed run the
    hooks stop handing over (each new run would fail the same way) until handover is turned on again."""
    w = load(sid)
    if not w:
        return
    if w.get("state") == "handed":
        w.update(state="watching", run_pid=None, ended=time.time(), notice=_notice(w, outcome))
        if failed:
            w["paused"] = outcome
        save(w)
    _remove(watch_path(sid) + ".trip")


def _check_dead_run(w: dict) -> dict:
    if w.get("state") == "handed" and not run_alive(w):
        ending = "the tagteam run has ended (see .tagteam/handoff.log)"
        w.update(state="watching", run_pid=None, ended=time.time(), notice=w.get("notice") or _notice(w, ending))
        if time.time() - float(w.get("since") or 0) < 120:
            w["paused"] = ending  # died at once: most likely a setup problem that would repeat
        save(w)
        _remove(watch_path(w["session"]) + ".trip")
    return w


def _spawn_run(argv: List[str], root: str) -> int:
    log = os.path.join(root, ".tagteam", "handoff.log")
    env = proc.module_env()
    env.pop(AGENT_ENV, None)
    return proc.spawn_detached([proc.python_exe(), "-m", "tagteam"] + argv, log, cwd=root, env=env).pid


def trip(w: dict, why: str, instruction: Optional[str] = None, spawn=_spawn_run) -> Optional[str]:
    """Start the handover run, once. Returns an error message, or None when it started (or another
    hook of the same moment already started it)."""
    sid, root = w["session"], w["root"]
    lock = watch_path(sid) + ".trip"
    try:
        os.close(os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
    except FileExistsError:
        return None
    from .cli import active_run  # here, so the hook's quiet path never imports the CLI

    other = active_run(root)
    if other and int(other.get("pid") or 0) != int(w.get("run_pid") or -1):
        _remove(lock)
        return f"a tagteam run (pid {other.get('pid')}) is already active in {root}"
    argv = ["run", "-C", root, "--session", sid, "--kind", "handover", "--watch", sid,
            "--wait-quiet", "--quiet-seconds", str(SETTLE_S), "--handoff-at", str(w.get("at", 95))]
    if w.get("to"):
        argv += ["--secondary", w["to"], "--first", w["to"]]
    if w.get("codex_gui"):
        argv.append("--codex-gui")
    if w.get("no_commit"):
        argv.append("--no-commit")
    text = instruction or w.get("instruction")
    if text:
        argv += ["--instruction", text]
    if instruction and (w.get("chat_turn_at") or 0) <= (w.get("ended") or 0):
        argv.append("--note-written")  # nothing happened in the chat since the last handover's note
    try:
        from . import gitops

        head = gitops.head(root)
    except Exception:
        head = None
    w.update(state="handed", since=time.time(), why=why, head=head, notice=None)
    save(w)
    try:
        pid = spawn(argv, root)
    except Exception as e:
        w.update(state="watching")
        save(w)
        _remove(lock)
        return f"could not start tagteam: {e}"
    w["run_pid"] = pid
    save(w)
    return None


def _handed_text(w: dict) -> str:
    who = w.get("to") or "the other agent"
    since = fmt_time(w.get("since") or time.time())
    return (f"tagteam: {who} has this session since {since} ({w.get('why') or 'Claude reached its threshold'}). "
            f"This chat stays stopped until that run ends. Take the session back now with /tagteam:handover off. "
            f"Log: {os.path.join(w['root'], '.tagteam', 'handoff.log')}")


def _stopped_text(w: dict, why: str) -> str:
    who = w.get("to") or "the other agent"
    return (f"tagteam: {why}, so this chat stops here. Claude writes the handoff note from a copy of this session and "
            f"{who} continues it in the background; Claude gets it back after the reset. "
            "Take it back sooner with /tagteam:handover off.")


def _block(reason: str) -> dict:
    return {"decision": "block", "reason": reason}


def _stop_tool(reason: str) -> dict:
    return {"continue": False, "stopReason": reason,
            "hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                   "permissionDecisionReason": reason}}


def handle(ev: dict, spawn=_spawn_run, refresh=None) -> Optional[dict]:
    """One hook call from a chat. Returns the JSON to print, or None to let the chat carry on."""
    sid = ev.get("session_id") or ""
    event = ev.get("hook_event_name") or ""
    prompt = ev.get("prompt") or ""
    w = load(sid)
    if not w:
        return None
    if w.get("state") == "off":  # turned off while tagteam had the session: pass on what happened
        if event != "UserPromptSubmit" or OFF_RE.match(prompt):
            return None
        _remove(watch_path(sid))
        return {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": w["notice"]}}
    if event == "UserPromptSubmit" and OFF_RE.match(prompt):
        return _block(disarm(sid))
    w = _check_dead_run(w)
    if w.get("state") == "handed":
        text = _handed_text(w)
        if event == "UserPromptSubmit":
            return _block(text)
        if event == "PreToolUse":
            return _stop_tool(text)
        return None
    # Watching: the chat works normally until Claude reaches the threshold.
    if event == "Stop":
        w["chat_turn_at"] = time.time()
        save(w)
    at = float(w.get("at", 95))
    u = cached_usage()
    age = time.time() - float((u or {}).get("fetched") or 0)
    if event in ("UserPromptSubmit", "StopFailure") and age > 120:
        u = (refresh or refresh_usage)()  # about a second; prompts are rare enough to wait for it
    elif age > refresh_interval(u, at):
        try:
            spawn_refresh()
        except OSError:
            pass
    pct, short, resets = peak(u)
    why = None
    if pct is not None and pct >= at:
        why = f"Claude reached {pct:.0f}% of its {window_name(short)} window" + (
            f" (resets {fmt_time(resets)})" if resets else "")
    elif event == "StopFailure" and ev.get("error") == "rate_limit":
        why = "Claude hit its usage limit"
    if why and event == "UserPromptSubmit" and prompt.lstrip().startswith("/"):
        why = None  # let slash commands (/tagteam:status, ...) through; the next tool call or turn end decides
    if why and w.get("paused"):
        if w.get("paused_told"):
            return None
        w["paused_told"] = True
        save(w)
        msg = (f"tagteam: {why}, but the last handover run failed ({w['paused']}), so this chat carries on. "
               "Fix the problem and turn handover on again with /tagteam:handover.")
        return {"systemMessage": msg}
    if why:
        instruction = prompt if event == "UserPromptSubmit" else None
        err = trip(w, why, instruction=instruction, spawn=spawn)
        if err:
            msg = f"tagteam could not hand this session over: {err}."
            return _block(msg) if event == "UserPromptSubmit" else {"systemMessage": msg}
        w = load(sid) or w
        text = _stopped_text(w, why)
        if event == "UserPromptSubmit":
            return _block(text + " Your message goes to " + (w.get("to") or "the other agent") + ".")
        if event == "PreToolUse":
            return _stop_tool(text)
        return {"systemMessage": text}
    if event == "UserPromptSubmit" and w.get("notice"):
        notice = w.pop("notice")
        save(w)
        return {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": notice}}
    return None


def status_lines(root: Optional[str] = None) -> List[str]:
    out = []
    u = cached_usage()
    for w in all_watches():
        if root and os.path.normcase(os.path.abspath(w.get("root") or "")) != os.path.normcase(os.path.abspath(root)):
            continue
        w = _check_dead_run(w)
        if w.get("state") == "handed":
            state = f"{w.get('to')} has the session since {fmt_time(w.get('since') or 0)} ({w.get('why')})"
        else:
            state = f"watching; Claude is at {usage_text(u)}, hands over at {w.get('at', 95):.0f}%"
        out.append(f"Handover is on for chat {w['session'][:8]}: {state}.")
    return out
