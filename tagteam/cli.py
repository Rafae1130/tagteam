"""Command line: tagteam init | run | sessions | handover | wakeup | discuss | gui | pet | status | stop | check."""

import argparse
import os
import signal
import socket
import sys
import time
from typing import Optional

from . import __version__, gitops, proc, sessions, tasks
from .config import ConfigError, build_config, find_config, write_default_config
from .lock import LOCK_NAME, _read, pid_alive
from .supervisor import EXIT_ERROR, EXIT_INTERRUPTED, Supervisor


def _as_interrupt(*_):
    raise KeyboardInterrupt


def graceful_signals() -> None:
    """A plain kill (SIGTERM), a closed terminal or SSH session (SIGHUP) and Ctrl+Break stop tagteam
    the way Ctrl+C does: the running agent is stopped with it and the state is saved. SIGHUP is
    left alone when it is ignored, so `nohup tagteam run &` keeps working."""
    for name in ("SIGTERM", "SIGHUP", "SIGBREAK"):
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        try:
            if name == "SIGHUP" and signal.getsignal(sig) == signal.SIG_IGN:
                continue
            signal.signal(sig, _as_interrupt)
        except (OSError, ValueError):
            pass


def active_run(root: str):
    """The lock of a tagteam run that is alive in this folder, or None."""
    data = _read(os.path.join(root, ".tagteam", LOCK_NAME))
    if data and data.get("host") == socket.gethostname() and pid_alive(int(data.get("pid") or 0)):
        return data
    return None


def cmd_init(root: str, args) -> int:
    os.makedirs(root, exist_ok=True)
    secondary = "" if args.solo else args.secondary
    if find_config(root):
        print(f"Config already exists: {find_config(root)}")
    else:
        print(f"Wrote {write_default_config(root, args.main, secondary)}")
    tpath = os.path.join(root, "TASKS.md")
    if os.path.exists(tpath):
        print(f"Kept existing {tpath}")
    else:
        with open(tpath, "w", encoding="utf-8") as f:
            f.write(tasks.TEMPLATE)
        print(f"Wrote {tpath}")
    if gitops.available() and not gitops.is_repo(root):
        if gitops.init(root):
            print(f"Initialised a git repository in {root}")
    if gitops.available() and gitops.is_repo(root):
        gitops.exclude(root)
    print("Edit TASKS.md, then run: tagteam run")
    return 0


def cmd_sessions(root: str, args) -> int:
    if args.all:
        folders = sessions.known_folders()
        print("\n".join(folders) if folders else "No folders with Claude Code or Codex sessions found.")
        return 0
    found = sessions.list_sessions(root)
    if not found:
        print(f"No Claude Code or Codex sessions found for {root}")
        return 0
    now = time.time()
    print(f"{'#':>2}  {'agent':6}  {'last active':11}  {'prompts':>7}  {'state':24}  {'id':8}  title")
    for i, s in enumerate(found, 1):
        where = "" if sessions.norm(s.cwd or root) == sessions.norm(root) else f"  [{os.path.relpath(s.cwd, root)}]"
        print(f"{i:>2}  {s.agent:6}  {sessions.ago(s.updated, now):11}  {s.prompts:>7}  "
              f"{sessions.state_text(s, now):24}  {s.short}  {s.title}{where}")
    print("\nContinue one: tagteam run --session <id>    Pick one in a window: tagteam gui")
    return 0


def _find(root: str, spec):
    try:
        return sessions.find_session(root, spec)
    except LookupError as e:
        print(f"tagteam: {e}", file=sys.stderr)
        return None


def codex_gui(cfg: dict) -> Optional[str]:
    """Run Codex turns in the Codex desktop app. Returns an error text when that cannot work here."""
    from . import codexdb

    if not codexdb.app_installed():
        return "the Codex desktop app is not installed here (it exists for Windows and macOS); drop the GUI option"
    for a in cfg["agents"].values():
        if a.get("type") == "codex":
            a["gui"] = True
    return None


def cmd_handover_watch(root: str, args) -> int:
    """/tagteam:handover: watch this chat and hand its session over at the threshold, until turned off."""
    from . import watch

    s = _find(root, args.session)
    if not s:
        return EXIT_ERROR
    if args.action == "off":
        print(watch.disarm(s.id))
        return 0
    if s.agent != "claude":
        print("tagteam: handover mode watches a Claude Code chat. To hand this Codex session over now, "
              "add --now.", file=sys.stderr)
        return EXIT_ERROR
    work = s.cwd if s.cwd and os.path.isdir(s.cwd) else root
    at = args.handoff_at if args.handoff_at is not None else 95.0
    try:
        cfg = build_config(work, {"secondary": args.to, "git_commit": False if args.no_commit else None})
        err = codex_gui(cfg) if args.codex_gui else None
        sup = Supervisor(work, cfg, echo=lambda _: None, session=s, handoff_at=at)
        err = err or sup.check_setup()
        if not err and args.to and args.to != sup.secondary:
            err = f"this session already runs on {args.to}; name the agent that should take over"
        if not err and not sup.secondary:
            err = "no other agent is configured to take over; install Codex, or use /tagteam:wakeup"
    except ConfigError as e:
        err = str(e)
    if err:
        print(f"tagteam: {err}", file=sys.stderr)
        return EXIT_ERROR
    u = watch.refresh_usage(sup.agents[sup.main]._exe())
    w = watch.arm(s.id, work, sup.secondary, at, codex_gui=args.codex_gui, instruction=args.instruction,
                  no_commit=args.no_commit, handoff_file=cfg["handoff_file"])
    print(f'Handover is on for this chat (session {s.short} "{s.title}"). Keep working here as usual.')
    pct = watch.peak(u)[0]
    if u.get("error") == "unavailable" or pct is None:
        print("tagteam cannot read this account's usage (only claude.ai Pro and Max logins report it), so it "
              f"hands over when Claude hits its limit instead of at {at:.0f}%.")
    else:
        print(f"Claude is at {watch.usage_text(u)}.")
    print(f"When a usage window reaches {at:.0f}%, tagteam stops this chat, Claude writes {cfg['handoff_file']} from "
          f"a copy of this session, and {sup.secondary} continues it in the background"
          + (" in the Codex app, where you can watch it" if args.codex_gui else "")
          + f"; Claude gets the session back after the reset. It stays on until /tagteam:handover off.")
    if pct is not None and pct >= at:
        print(f"Claude is already past {at:.0f}%, so the handover starts at the end of this turn.")
    if args.pet:
        cmd_pet_detached(work)
    return 0


def cmd_wakeup(root: str, args) -> int:
    """Turn wakeup on or off for one chat. The plugin's hooks do the rest inside that chat (see wake.py)."""
    from . import wake

    s = _find(root, args.session)
    if not s:
        return EXIT_ERROR
    if args.action == "off":
        print(wake.disarm(s.id))
        return 0
    if s.agent != "claude":
        print(f"tagteam: wakeup prompts Claude Code chats; this is a {s.agent} session. To keep it going from "
              f"here instead: tagteam run --solo --session {s.short}", file=sys.stderr)
        return EXIT_ERROR
    work = s.cwd if s.cwd and os.path.isdir(s.cwd) else root
    w = wake.arm(s.id, work, args.instruction)
    print(f'Wakeup is on for this chat (session {s.short} "{s.title}"). Keep working here as usual.')
    print("When the chat hits a usage limit, a small script waits and prompts this same chat to continue "
          "5 minutes after the reset. It stays on until /tagteam:wakeup off.")
    print("The chat has to stay open and the computer on.")
    if not w.get("hook"):
        print("tagteam's hook did not answer in this chat, so the prompt could not reach it yet. Run "
              "/reload-plugins in the chat (or reopen it), then send /tagteam:wakeup again.")
    if args.pet:
        cmd_pet_detached(work)
    return 0


def cmd_handoff(root: str, args) -> int:
    """Called from inside a chat: tagteam takes over that chat's session once the chat goes quiet."""
    if not args.now:
        return cmd_handover_watch(root, args)
    s = _find(root, args.session)
    if not s:
        return EXIT_ERROR
    work = s.cwd if s.cwd and os.path.isdir(s.cwd) else root
    solo = args.solo
    to = args.to  # who takes over at the limit; never an instant switch
    at = None if solo else args.handoff_at
    argv = ["run", "-C", work, "--session", s.spec, "--wait-quiet", "--quiet-seconds", str(args.quiet_seconds)]
    if solo:
        argv.append("--solo")
    argv += ["--kind", "wakeup" if solo else "handover"]
    if to:
        argv += ["--secondary", to]
    if at is not None:
        argv += ["--handoff-at", str(at)]
    argv.append("--note-written")
    if args.instruction:
        argv += ["--instruction", args.instruction]
    if args.no_commit:
        argv.append("--no-commit")
    if args.codex_gui:
        argv.append("--codex-gui")
    # Check the setup here, where someone reads the answer, not later in the background.
    try:
        cfg = build_config(work, {"secondary": "" if solo else to, "git_commit": False if args.no_commit else None})
        err = codex_gui(cfg) if args.codex_gui else None
        sup = Supervisor(work, cfg, echo=lambda _: None, session=s, handoff_at=at)
        err = err or sup.check_setup()
        if not err and to and to != sup.secondary:
            err = f"this session already runs on {to}; name the agent that should take over at the limit"
    except ConfigError as e:
        err = str(e)
    if err:
        print(f"tagteam: {err}", file=sys.stderr)
        return EXIT_ERROR
    if active_run(work):
        print(f"tagteam: a tagteam run is already active in {work}. Stop it first: tagteam stop -C \"{work}\"",
              file=sys.stderr)
        return EXIT_ERROR
    print(f'Session: {s.agent} {s.short} "{s.title}"')
    if args.foreground:
        return main(argv)
    log = os.path.join(work, ".tagteam", "handoff.log")
    p = proc.spawn_detached([proc.python_exe(), "-m", "tagteam"] + argv, log, cwd=work, env=proc.module_env())
    lead, other = sup.main, sup.secondary
    if other:
        plan = (f"{lead} continues this session; when one of its usage windows reaches "
                f"{sup.max_usage(lead):.0f}%, {other} takes over, and {lead} gets the session back after its reset")
    else:
        plan = f"{lead} continues this session and sleeps through its usage limits"
    print(f"tagteam (pid {p.pid}) starts once this chat has been quiet for {args.quiet_seconds:.0f} s: {plan}.")
    print(f"Before this chat stops: overwrite {cfg['handoff_file']} with a handoff note (goal, done, in progress, "
          "next steps). Then stop working in this chat; tagteam continues the session.")
    if args.codex_gui:
        print("Codex works in the Codex app: its thread opens there, so you can watch it and type into it.")
    print(f'Watch: tagteam pet -C "{work}"   Stop: tagteam stop -C "{work}"   Log: {log}')
    if args.pet:
        cmd_pet_detached(work)
    return 0


def cmd_build(root: str, args) -> int:
    """One agent builds the project, the other tests it from the outside, round after round."""
    from .build import agents_for, run_build

    project = " ".join(args.project).strip()
    if args.file:
        try:
            with open(args.file, encoding="utf-8-sig") as f:
                project = (project + "\n\n" + f.read()).strip()
        except OSError as e:
            print(f"tagteam: cannot read {args.file}: {e}", file=sys.stderr)
            return EXIT_ERROR
    if not project:
        print('tagteam: say what to build, e.g. tagteam build-together "a CLI that converts CSV to JSON"',
              file=sys.stderr)
        return EXIT_ERROR
    try:
        cfg = build_config(root, {"wait_for_reset": args.wait, "git_commit": False if args.no_commit else None})
        err = codex_gui(cfg) if args.codex_gui else None
        if err:
            raise ConfigError(err)
        (builder, tester), _ = agents_for(cfg, args.builder, args.tester)
    except ConfigError as e:
        print(f"tagteam: {e}", file=sys.stderr)
        return EXIT_ERROR
    rounds = max(1, args.rounds)
    if args.foreground:
        graceful_signals()
        if args.pet:
            from .pet import spawn

            spawn(root)
        # flush: in the background this goes to build.log, which people read while it runs
        return run_build(root, cfg, project, builder=builder, tester=tester, rounds=rounds,
                         echo=lambda m: print(m, flush=True))
    if active_run(root):
        print(f"tagteam: a tagteam run is already active in {root}. Stop it first: tagteam stop -C \"{root}\"",
              file=sys.stderr)
        return EXIT_ERROR
    req = os.path.join(root, ".tagteam", "build-request.md")
    os.makedirs(os.path.dirname(req), exist_ok=True)
    with open(req, "w", encoding="utf-8") as f:
        f.write(project + "\n")
    argv = ["build-together", "-C", root, "--foreground", "--file", req, "--rounds", str(rounds),
            "--builder", builder, "--tester", tester]
    if args.no_commit:
        argv.append("--no-commit")
    if args.wait is False:
        argv.append("--no-wait")
    if args.codex_gui:
        argv.append("--codex-gui")
    log = os.path.join(root, ".tagteam", "build.log")
    p = proc.spawn_detached([proc.python_exe(), "-m", "tagteam"] + argv, log, cwd=root, env=proc.module_env())
    print(f"tagteam (pid {p.pid}) is building this in the background: {builder} builds it, {tester} tests it "
          f"from the outside and reports back, {builder} fixes what it found, and so on until {tester} passes "
          f"it (at most {rounds} rounds).")
    if args.codex_gui:
        print(f"{tester} tests in the Codex app, where you can watch it: its thread opens there when "
              f"{builder}'s first round is ready to test.")
        from . import live

        live.spawn(root)  # and Claude, which has no app to watch it in, shows its work in the live view
    print(f"Reports: {os.path.join(root, '.tagteam', 'build')}   Progress: tagteam status -C \"{root}\"   "
          f"Stop: tagteam stop -C \"{root}\"   Log: {log}")
    if args.pet:
        cmd_pet_detached(root)
    return 0


def cmd_stop(root: str) -> int:
    from . import wake

    for w in wake.all_wakes(root):
        print(f"Chat {w['session'][:8]}: {wake.disarm(w['session'])}")
    data = active_run(root)
    if not data:
        print(f"No tagteam run is active in {root}.")
        return 0
    with open(os.path.join(root, ".tagteam", "stop"), "w", encoding="utf-8") as f:
        f.write(str(time.time()))
    print(f"Asked tagteam (pid {data.get('pid')}) to stop; it stops its agent and exits within a few seconds.")
    return 0


def cmd_pet_detached(root: str) -> int:
    from .pet import check_available

    ok, why = check_available()
    if not ok:
        print(why)
        return 0
    proc.spawn_detached([proc.python_exe(), "-m", "tagteam", "pet", "-C", root],
                        os.path.join(root, ".tagteam", "pet.log"), cwd=root, env=proc.module_env())
    print("The tagteam pet is open (bottom right of the screen).")
    return 0


def cmd_gui(root: str, args) -> int:
    from .gui import check_gui, run_gui

    ok, why = check_gui()
    if not ok:
        print(why)
        return EXIT_ERROR
    if args.detach:
        log = os.path.join(os.path.expanduser("~"), ".tagteam-gui.log")
        proc.spawn_detached([proc.python_exe(), "-m", "tagteam", "gui", "-C", root], log, env=proc.module_env())
        print("The tagteam window is open.")
        return 0
    return run_gui(root)


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
    p = argparse.ArgumentParser(
        prog="tagteam",
        description="Run coding agents in shifts around their usage limits: hand work to a second "
                    "agent before the main one runs out, take it back when the limit resets, or "
                    "sleep until the reset with a single agent.")
    p.add_argument("--version", action="version", version=f"tagteam {__version__}")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("-C", "--dir", default=".", help="project directory (default: current directory)")
    sub = p.add_subparsers(dest="cmd")

    pi = sub.add_parser("init", parents=[common], help="create tagteam.json and TASKS.md")
    pi.add_argument("--main", default="claude")
    pi.add_argument("--secondary", default="codex")
    pi.add_argument("--solo", action="store_true", help="single agent: no secondary")

    pr = sub.add_parser("run", parents=[common], help="work through TASKS.md, or continue a session")
    pr.add_argument("--main", help="override the main agent")
    pr.add_argument("--secondary", help="override the secondary agent")
    pr.add_argument("--solo", action="store_true", help="single agent: wait for resets instead of handing off")
    g = pr.add_mutually_exclusive_group()
    g.add_argument("--wait", dest="wait", action="store_true", default=None,
                   help="sleep until a limit resets and continue (default)")
    g.add_argument("--no-wait", dest="wait", action="store_false", help="exit when every agent is limited")
    pr.add_argument("--max-iterations", type=int)
    pr.add_argument("--pet", action="store_true", help="also open the floating status window")
    pr.add_argument("--session", help="continue this Claude/Codex session instead of TASKS.md: an id (or its "
                                      "start), 'latest', 'claude' or 'codex' (see: tagteam sessions)")
    pr.add_argument("--instruction", help="what the session should do (default: continue where it left off)")
    pr.add_argument("--handoff-at", type=float, help="hand over at this %% of a usage window (default 95)")
    pr.add_argument("--no-commit", action="store_true", help="do not commit after each turn")
    pr.add_argument("--wait-quiet", action="store_true", help="first wait until the session's chat goes quiet")
    pr.add_argument("--quiet-seconds", type=float, default=30, help=argparse.SUPPRESS)
    pr.add_argument("--first", help="agent for the first turn")
    pr.add_argument("--kind", choices=["handover", "wakeup"], help=argparse.SUPPRESS)
    pr.add_argument("--note-written", action="store_true", help=argparse.SUPPRESS)
    pr.add_argument("--dry-run", action="store_true", help="check the setup and exit")
    pr.add_argument("--codex-gui", action="store_true", help="run Codex in the Codex desktop app (Windows/macOS) so you can watch it, instead of headless")
    pr.add_argument("--watch", help=argparse.SUPPRESS)  # started by the handover hooks of this chat session

    ps = sub.add_parser("sessions", parents=[common], help="list the Claude Code and Codex sessions of a folder")
    ps.add_argument("--all", action="store_true", help="list the folders that have sessions instead")

    ph = sub.add_parser("handover", parents=[common], aliases=["handoff"],
                        help="hand this chat's session over when Claude reaches 95%% of a usage window")
    ph.add_argument("action", nargs="?", choices=["on", "off"], default="on",
                    help="on (default): watch this chat and hand it over at the threshold, until "
                         "turned off; off: stop watching, and stop the other agent if it has the session")
    ph.add_argument("--now", action="store_true",
                    help="hand the session over now instead, once the chat has been quiet for 30 s")
    ph.add_argument("--to", help="agent that takes over when this session's agent reaches the "
                                 "threshold (default: the other configured agent); it does not switch now")
    ph.add_argument("--handoff-at", type=float, help="hand over at this %% of a usage window (default 95)")
    ph.add_argument("--solo", action="store_true", help="no second agent: sleep through limits")
    ph.add_argument("--no-commit", action="store_true", help="do not commit after each turn")
    ph.add_argument("--foreground", action="store_true", help="run here instead of in the background")
    ph.add_argument("--quiet-seconds", type=float, default=30, help=argparse.SUPPRESS)
    ph.add_argument("--codex-gui", action="store_true", help="run Codex in the Codex desktop app (Windows/macOS) so you can watch it, instead of headless")

    pw = sub.add_parser("wakeup", parents=[common],
                        help="prompt this chat to continue 5 minutes after each usage-limit reset")
    pw.add_argument("action", nargs="?", choices=["on", "off"], default="on")
    for q in (ph, pw):
        q.add_argument("--session", default="latest", help="session id (default: the newest one in the folder)")
        q.add_argument("--instruction", help="what to do next (default: continue where it left off)")
        q.add_argument("--pet", action="store_true", help="also open the floating status window")

    pd = sub.add_parser("discuss", parents=[common], help="two agents discuss a question until they agree")
    pd.add_argument("topic", nargs="*", help="the question or task to discuss")
    pd.add_argument("--file", help="read the topic from this file")
    pd.add_argument("--agents", help="the two agents, e.g. claude,codex (default: main and secondary)")
    pd.add_argument("--rounds", type=int, default=4, help="most rounds of replies before the final answer")
    pd.add_argument("--no-wait", dest="wait", action="store_false", default=None,
                    help="stop instead of waiting when an agent hits its usage limit")
    pd.add_argument("--codex-gui", action="store_true", help="run Codex in the Codex desktop app (Windows/macOS) so you can watch it, instead of headless")

    pb = sub.add_parser("build-together", parents=[common], aliases=["build"],
                        help="one agent builds a project, the other tests it from the outside, until it passes")
    pb.add_argument("project", nargs="*", help="what to build")
    pb.add_argument("--file", help="read the project description from this file")
    pb.add_argument("--rounds", type=int, default=5, help="most build-and-test rounds (default 5)")
    pb.add_argument("--builder", help="agent that builds (default: the main agent)")
    pb.add_argument("--tester", help="agent that tests (default: the secondary agent)")
    pb.add_argument("--no-wait", dest="wait", action="store_false", default=None,
                    help="stop instead of waiting when an agent hits its usage limit")
    pb.add_argument("--no-commit", action="store_true", help="do not commit each round")
    pb.add_argument("--foreground", action="store_true", help="run here instead of in the background")
    pb.add_argument("--pet", action="store_true", help="also open the floating status window")
    pb.add_argument("--codex-gui", action="store_true", help="run Codex in the Codex desktop app (Windows/macOS) so you can watch it, instead of headless")

    pg = sub.add_parser("gui", parents=[common], help="open the session picker window")
    pg.add_argument("--detach", action="store_true", help="open it and return at once")
    pp = sub.add_parser("pet", parents=[common], help="open the floating status window")
    pp.add_argument("--details", action="store_true", help=argparse.SUPPRESS)  # kept so old scripts still work
    pp.add_argument("--detach", action="store_true", help="open it and return at once")
    pl = sub.add_parser("live", parents=[common], help="open a window that shows what the agents are doing")
    pl.add_argument("--detach", action="store_true", help="open it and return at once")
    sub.add_parser("status", parents=[common], help="show tasks left and each agent's usage")
    sub.add_parser("stop", parents=[common], help="stop the tagteam run in this folder")
    pc = sub.add_parser("check", parents=[common], help="send one agent a tiny prompt to test the setup")
    pc.add_argument("agent")
    pu = sub.add_parser("usage", parents=[common], help="show Claude's usage, read without running a model")
    pu.add_argument("--refresh", action="store_true", help=argparse.SUPPRESS)

    args = p.parse_args(argv)
    if not args.cmd:
        p.print_help()
        return EXIT_ERROR
    root = os.path.abspath(args.dir)
    if args.cmd == "init":
        return cmd_init(root, args)
    if args.cmd == "sessions":
        return cmd_sessions(root, args)
    if args.cmd in ("handover", "handoff"):
        return cmd_handoff(root, args)
    if args.cmd == "wakeup":
        return cmd_wakeup(root, args)
    if args.cmd == "stop":
        return cmd_stop(root)
    if args.cmd in ("build-together", "build"):
        return cmd_build(root, args)
    if args.cmd == "live":
        from . import live

        if args.detach:
            live.spawn(root)
            return 0
        return live.run_live(root)
    if args.cmd == "usage":
        from . import watch

        u = watch.refresh_usage()
        if args.refresh:
            return 0
        print(f"Claude: {watch.usage_text(u)}" + (f" ({u['error']})" if u.get("error") else ""))
        return 0
    if args.cmd == "gui":
        return cmd_gui(root, args)
    if args.cmd == "pet" and args.detach:
        return cmd_pet_detached(root)
    if args.cmd == "pet":
        from .pet import run_pet

        return run_pet()
    overrides, session = {}, None
    if args.cmd == "run":
        if args.session:
            session = _find(root, args.session)
            if not session:
                return EXIT_ERROR
            if session.cwd and os.path.isdir(session.cwd):
                root = session.cwd  # resume where the session ran, or the agent cannot find it
        overrides = {"main": args.main, "secondary": "" if args.solo else args.secondary,
                     "wait_for_reset": args.wait, "max_iterations": args.max_iterations,
                     "git_commit": False if args.no_commit else None}
    if args.cmd == "discuss":
        overrides = {"wait_for_reset": args.wait}
    try:
        cfg = build_config(root, overrides)
        if getattr(args, "codex_gui", False):
            err = codex_gui(cfg)
            if err:
                raise ConfigError(err)
        if args.cmd == "discuss":
            from .discuss import run_discussion

            topic = " ".join(args.topic).strip()
            if args.file:
                with open(args.file, encoding="utf-8-sig") as f:
                    topic = (topic + "\n\n" + f.read()).strip()
            if not topic:
                print("tagteam: give a topic, e.g. tagteam discuss \"Which database should we use?\"", file=sys.stderr)
                return EXIT_ERROR
            graceful_signals()
            names = [n.strip() for n in args.agents.split(",")] if args.agents else None
            return run_discussion(root, cfg, topic, agents=names, rounds=max(1, args.rounds))
        if args.cmd == "run":
            sup = Supervisor(root, cfg, session=session, instruction=args.instruction, wait_quiet=args.wait_quiet,
                             quiet_s=args.quiet_seconds, first=args.first, note_written=args.note_written,
                             handoff_at=args.handoff_at, kind=args.kind, watch=args.watch)
        else:
            sup = Supervisor(root, cfg)
    except (ConfigError, OSError) as e:
        print(f"tagteam: {e}", file=sys.stderr)
        return EXIT_ERROR
    if args.cmd == "run":
        if args.dry_run:
            err = sup.check_setup()
            print(f"tagteam: {err}" if err else "Setup OK.")
            return EXIT_ERROR if err else 0
        graceful_signals()
        if args.pet:
            from .pet import spawn

            spawn(root)  # prints one line and carries on if the window can't open
        if not args.watch:
            return sup.run()
        from . import watch

        rc = EXIT_INTERRUPTED
        try:
            rc = sup.run()
            return rc
        finally:
            ends = {0: "it reported the work finished", EXIT_INTERRUPTED: "it was stopped"}
            watch.run_ended(args.watch, ends.get(rc, f"the tagteam run failed (exit {rc}, see .tagteam/handoff.log)"),
                            failed=rc not in ends)
    if args.cmd == "status":
        from . import wake, watch

        from .build import status_lines as build_lines

        print(sup.status_text())
        for line in watch.status_lines(root) + wake.status_lines(root) + build_lines(root):
            print(line)
        return 0
    return sup.check_agent(args.agent)
