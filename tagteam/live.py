"""The live view: a window that shows what the agents of a tagteam run are doing right now.

tagteam runs Claude without a window (Claude Code has no way for another program to drive a chat
you can see), so this window follows the log of the turn that is running in .tagteam/logs and shows
it as text: what the agent says, the commands it runs, the files it edits, and failures. It only
reads the log, so it cannot disturb the run. One window per folder.
"""

import json
import os
import time
from typing import List, Optional, Tuple

from .lock import pid_alive

Line = Tuple[str, str]  # (style, text); style is one of: say, cmd, edit, tool, error, dim, head
MAX_LINES = 4000


def _clip(text: str, n: int) -> str:
    text = " ".join(str(text or "").split()) if n < 400 else str(text or "").strip()
    return text if len(text) <= n else text[: n - 1] + "…"


def _tool_line(name: str, inp: dict) -> Line:
    inp = inp if isinstance(inp, dict) else {}
    if name in ("Bash", "PowerShell"):
        desc = inp.get("description")
        return "cmd", "$ " + _clip(inp.get("command"), 300) + (f"    # {_clip(desc, 80)}" if desc else "")
    if name in ("Edit", "MultiEdit", "Write", "NotebookEdit"):
        verb = "Write" if name == "Write" else "Edit"
        return "edit", f"{verb} {inp.get('file_path') or inp.get('notebook_path') or ''}"
    if name == "Read":
        return "tool", f"Read {inp.get('file_path') or ''}"
    if name in ("Grep", "Glob"):
        return "tool", f"Search {_clip(inp.get('pattern'), 120)}" + (f" in {inp['path']}" if inp.get("path") else "")
    if name in ("WebFetch", "WebSearch"):
        return "tool", f"Web {_clip(inp.get('url') or inp.get('query'), 160)}"
    if name in ("Task", "Agent"):
        return "tool", f"Subagent: {_clip(inp.get('description') or inp.get('prompt'), 160)}"
    if name == "TodoWrite":
        return "tool", "Updated its task list"
    return "tool", name


def render(obj, agent: str = "") -> List[Line]:
    """What one log line shows. obj is a parsed JSON event (Claude stream-json or `codex exec --json`)
    or a plain text line (tagteam's own notes in the log)."""
    who = (agent or "agent").capitalize()
    if not isinstance(obj, dict):
        text = str(obj or "").strip()
        return [("dim", text)] if text else []
    t = obj.get("type")
    out: List[Line] = []
    if t == "assistant":  # Claude
        for b in (obj.get("message") or {}).get("content") or []:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "text" and str(b.get("text") or "").strip():
                out.append(("say", f"{who}: {_clip(b['text'], 4000)}"))
            elif b.get("type") == "tool_use":
                out.append(_tool_line(str(b.get("name") or "tool"), b.get("input")))
    elif t == "user":
        for b in (obj.get("message") or {}).get("content") or []:
            if isinstance(b, dict) and b.get("type") == "tool_result" and b.get("is_error"):
                c = b.get("content")
                if isinstance(c, list):
                    c = " ".join(str(x.get("text") or "") for x in c if isinstance(x, dict))
                out.append(("error", "  ! " + _clip(c, 300)))
    elif t == "result":
        out.append(("dim", f"— {who} finished this turn —" if not obj.get("is_error")
                    else f"— {who} stopped: {_clip(obj.get('result'), 200)} —"))
    elif t in ("item.started", "item.completed") and isinstance(obj.get("item"), dict):  # Codex
        it = obj["item"]
        kind = it.get("type")
        if kind == "agent_message" and t == "item.completed" and it.get("text"):
            out.append(("say", f"{who}: {_clip(it['text'], 4000)}"))
        elif kind == "command_execution" and t == "item.started":
            out.append(("cmd", "$ " + _clip(it.get("command"), 300)))
        elif kind == "command_execution" and t == "item.completed" and it.get("exit_code") not in (0, None):
            out.append(("error", f"  ! exit code {it.get('exit_code')}"))
        elif kind == "file_change" and t == "item.completed":
            for ch in it.get("changes") or []:
                if isinstance(ch, dict):
                    out.append(("edit", f"{str(ch.get('kind') or 'edit').capitalize()} {ch.get('path') or ''}"))
    elif t in ("turn.failed", "error"):
        err = obj.get("error")
        msg = obj.get("message") or (err.get("message") if isinstance(err, dict) else err)
        out.append(("error", f"  ! {_clip(msg, 300)}"))
    return out


def turn_logs(root: str) -> List[str]:
    """The agent logs of this folder, oldest first (tagteam writes one per turn)."""
    d = os.path.join(root, ".tagteam", "logs")
    try:
        names = [n for n in os.listdir(d) if n.endswith(".jsonl") and not n.endswith(".intro.jsonl")]
    except OSError:
        return []
    paths = [os.path.join(d, n) for n in names]
    return sorted(paths, key=lambda p: (os.path.getmtime(p), p))


def agent_of(path: str) -> str:
    """The agent's name from a log file name, e.g. build-20261231-172351-03-codex.jsonl -> codex."""
    stem = os.path.basename(path)[: -len(".jsonl")]
    return stem.rsplit("-", 1)[-1] if "-" in stem else ""


class Follower:
    """Reads the newest turn log as it grows; yields new lines to show."""

    def __init__(self, root: str):
        self.root = root
        self.path: Optional[str] = None
        self.pos = 0
        self.rest = b""

    def poll(self) -> List[Line]:
        out: List[Line] = []
        logs = turn_logs(self.root)
        if logs and logs[-1] != self.path:
            self.path, self.pos, self.rest = logs[-1], 0, b""
            live = _read_json(os.path.join(self.root, ".tagteam", "live.json")) or {}
            task = str(live.get("task") or "").split(": ", 1)[-1]
            out.append(("head", f"{agent_of(self.path).capitalize()}" + (f": {task}" if task else "")
                        + f"   ({time.strftime('%H:%M', time.localtime(os.path.getmtime(self.path)))})"))
        if not self.path:
            return out
        try:
            with open(self.path, "rb") as f:
                f.seek(self.pos)
                data = f.read()
                self.pos = f.tell()
        except OSError:
            return out
        data = self.rest + data
        lines = data.split(b"\n")
        self.rest = lines.pop()  # an unfinished last line waits for the rest
        agent = agent_of(self.path)
        for raw in lines:
            text = raw.decode("utf-8", errors="replace").strip()
            if not text:
                continue
            try:
                obj = json.loads(text)
            except ValueError:
                obj = text
            out += render(obj, agent)
        return out


def _read_json(path: str) -> Optional[dict]:
    try:
        with open(path, encoding="utf-8-sig") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else None
    except (OSError, ValueError):
        return None


def _lock(root: str):
    """One live window per folder: an OS file lock, released even when the window is killed."""
    try:
        os.makedirs(os.path.join(root, ".tagteam"), exist_ok=True)
        f = open(os.path.join(root, ".tagteam", "live-view.lock"), "a+")
    except OSError:
        return True
    try:
        if os.name == "nt":
            import msvcrt

            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return None
    return f


COLORS = {"say": "#f1f1f1", "cmd": "#8FD3FF", "edit": "#F5C451", "tool": "#a7a7ad", "error": "#FF7B72",
          "dim": "#6d7078", "head": "#F472B6"}


def run_live(root: str) -> int:
    from .pet import check_available

    ok, why = check_available()
    if not ok:
        print(why.replace("pet", "live view"))
        return 1
    hold = _lock(root)
    if hold is None:
        print("The live view of this folder is already open.")
        return 0
    import tkinter as tk
    import tkinter.font as tkfont

    if os.name == "nt":
        try:
            import ctypes

            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass
    win = tk.Tk()
    win.title(f"tagteam live: {os.path.basename(root.rstrip(chr(92) + '/')) or root}")
    win.configure(bg="#18191d")
    win.geometry("900x560")
    mono = tkfont.nametofont("TkFixedFont").copy()
    mono.configure(size=10)
    status = tk.Label(win, anchor="w", bg="#18191d", fg="#a7a7ad", padx=10, pady=6)
    status.pack(fill="x")
    frame = tk.Frame(win, bg="#18191d")
    frame.pack(fill="both", expand=True)
    bar = tk.Scrollbar(frame)
    bar.pack(side="right", fill="y")
    text = tk.Text(frame, bg="#1f2023", fg="#f1f1f1", insertbackground="#f1f1f1", font=mono, wrap="word",
                   bd=0, padx=10, pady=8, yscrollcommand=bar.set)
    text.pack(side="left", fill="both", expand=True)
    bar.config(command=text.yview)
    for style, color in COLORS.items():
        text.tag_configure(style, foreground=color)
    text.tag_configure("head", spacing1=10, spacing3=4)
    text.insert("end", "Showing the newest turn of the tagteam run in this folder. Reading only: closing this "
                       "window does not stop anything.\n", "dim")
    text.configure(state="disabled")
    follow = Follower(root)

    def run_state() -> str:
        live = _read_json(os.path.join(root, ".tagteam", "live.json")) or {}
        if not live or not pid_alive(int(live.get("pid") or 0)):
            return "No tagteam run is active in this folder."
        phase, agent = live.get("phase"), str(live.get("agent") or "").capitalize()
        if phase == "working":
            task = str(live.get("task") or "").split(": ", 1)[-1]
            return f"{agent} is working" + (f": {task}" if task else "")
        if phase == "sleeping":
            from .textparse import fmt_time

            return f"Sleeping until {fmt_time(live.get('until'))} (usage limit)"
        return str(phase or "starting").capitalize()

    def tick():
        try:
            new = follow.poll()
        except Exception as e:  # a half-written file must never close the window
            new = [("error", f"  ! could not read the log: {e}")]
        if new:
            at_end = text.yview()[1] > 0.995
            text.configure(state="normal")
            for style, line in new:
                text.insert("end", line + "\n", style)
            extra = int(text.index("end-1c").split(".")[0]) - MAX_LINES
            if extra > 0:
                text.delete("1.0", f"{extra + 1}.0")
            text.configure(state="disabled")
            if at_end:
                text.see("end")
        status.configure(text=run_state())
        win.after(1000, tick)

    win.after(0, tick)
    try:
        win.mainloop()
    except KeyboardInterrupt:
        pass
    return 0


def spawn(root: str) -> None:
    """Open the live view as its own process. Never raises."""
    from . import proc
    from .pet import check_available

    ok, why = check_available()
    if not ok:
        print(why.replace("pet", "live view"))
        return
    try:
        proc.spawn_detached([proc.python_exe(), "-m", "tagteam", "live", "-C", root],
                            os.path.join(root, ".tagteam", "live-view.log"), cwd=root, env=proc.module_env())
        print("The live view is open: it shows what the agents are doing as they work.")
    except OSError as e:
        print(f"The live view could not open ({e}); the run goes on without it.")
