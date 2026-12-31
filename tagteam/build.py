"""Build together: one agent builds a project, the other tests it from the outside, round after round.

The builder (Claude by default) builds what the project description asks for, tests it itself and
writes build notes: how to build, run and use it. The tester (Codex by default) is an expert who
knows nothing about how it was built: it gets the project description and the build notes, never
the builder's conversation, tests the result the way a demanding user and a QA expert would, and
writes a report that ends with a verdict. The builder fixes what the report found, the tester checks
again, and so on, until the tester passes it or the round limit is reached.

Each agent keeps its own session, so the builder remembers its code and the tester remembers its
earlier findings. Each builder round is committed. The tester must not change the project: whatever
it changes anyway is put aside with `git stash` before the builder's next round, and the builder is
told. Everything is saved under .tagteam/build/<run>/: the project, the notes and every report.
"""

import json
import os
import re
import subprocess
import time
from typing import List, Optional

from . import gitops, registry
from .agents import make_agent
from .config import ConfigError
from .keepawake import keep_awake
from .lock import LockHeld, project_lock
from .sessions import clip
from .supervisor import EXIT_BLOCKED, EXIT_DONE, EXIT_ERROR, EXIT_INTERRUPTED, EXIT_MAX_ITER, write_json
from .textparse import fmt_dur, fmt_time

VERDICT_RE = re.compile(r"VERDICT:\s*\**\s*(PASS|FAIL)", re.I)
NO_NOTES = "(The builder wrote no notes. Find out from the files in this folder how to build and run it.)"

BUILD = """\
You are building a project together with {tester}, an expert tester. After each of your rounds \
{tester} tests your work from the outside: it reads only the project description and your build \
notes, never this conversation, and reports what fails. You then fix what it found.

## The project
{project}

Build it in this folder. Work in steps, run what you build and test it yourself before you hand it \
over. When this round's work is ready to test, write the build notes for {tester}: how to install \
or build it, how to run and use it, what is done and what is not done yet, and anything a tester \
needs (test data, accounts, ports). Write about using it, not about how the code works. The \
tester may have no network access, so leave the project ready to run without downloading anything.
The build notes file: {notes}
Then reply with a short summary of this round."""

FIX = """\
{tester} tested round {prev} from the outside. Its report:

<<<
{report}
>>>
{stray}
Fix every real problem it found, most serious first. If a finding is wrong (it misread the project \
or your notes), do not change the code for it: explain it in the build notes under "Not a bug", so \
the tester sees why. Run and test your fixes, then update the build notes for round {n}.
The build notes file: {notes}
Then reply with a short summary of what you changed."""

STRAY = """
While testing, {tester} changed or created these files in the project: {files}. tagteam put them \
aside with `git stash` (stash message "{label}"), so the folder is as you left it. If they are build \
output, add them to .gitignore; if one was a real fix, make it yourself.
"""

TEST = """\
You are an expert software tester. Another AI agent built the project below. You know nothing \
about how it was built, and you should not need to: test it from the outside, the way a demanding \
user and a QA expert would.

## The project (what it should do)
{project}

## The builder's notes (how to build, run and use it)
{notes}

{rules}"""

RETEST = """\
The builder has a new version ready for round {n}. Its updated notes:

{notes}

Test it again from the outside: check every finding of your last report (fixed or not), test what \
the changes could have broken, and keep looking for new problems.

{rules}"""

RULES = """\
Build and run it as the notes say, then test it: the main uses the project description asks for, \
edge cases, bad input, error messages, and anything the description asks for that is missing. Do \
not fix or change the project's files. Put any test scripts or data you need in {scratch}. Read \
the code only to find out how to run it, not to review it.

Then write your report:
1. Summary: does it do what the project asks?
2. Findings, most serious first. For each: severity (blocker, major or minor), what you did, what \
you expected, what happened, and how to reproduce it (exact commands and input).
3. What works: what you tested that passed.
End with exactly one line: "VERDICT: PASS" if it does what the project asks and has no blocker or \
major finding, otherwise "VERDICT: FAIL"."""


class _Stop(Exception):
    def __init__(self, code, msg):
        super().__init__(msg)
        self.code = code


def verdict(text: str) -> Optional[bool]:
    """True for PASS, False for FAIL, None when the report has no verdict line."""
    found = VERDICT_RE.findall(text or "")
    return (found[-1].upper() == "PASS") if found else None


def working_cfg(cfg: dict) -> dict:
    """Both sides must run what they build and test. Claude in print mode refuses shell commands
    that no rule allows, so allow its Bash tool unless the config already says what is allowed.
    Codex keeps its sandbox (workspace-write by default)."""
    c = dict(cfg)
    args = [str(a) for a in (cfg.get("args") or [])]
    if cfg.get("type") == "claude":
        chosen = ("--allowedTools", "--allowed-tools", "--dangerously-skip-permissions")
        if not any(a in chosen or a.startswith(("--allowedTools=", "--allowed-tools=")) for a in args) and \
                "bypassPermissions" not in args:
            args += ["--allowedTools", "Bash"]
    c["args"] = args
    return c


def _git(root: str, *args) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True,
                          encoding="utf-8", errors="replace")


def commit_round(root: str, message: str) -> bool:
    """Commit what changed inside this folder only, even when it sits inside a bigger repository."""
    _git(root, "add", "-A", "--", ".")
    if _git(root, "diff", "--cached", "--quiet", "--", ".").returncode == 0:
        return False
    return _git(root, *gitops._identity(root), "commit", "-q", "-m", message, "--", ".").returncode == 0


def stash_stray(root: str, label: str) -> List[str]:
    """Put aside what the tester changed in the project (the builder committed just before)."""
    r = _git(root, "status", "--porcelain", "--untracked-files=all", "--", ".")
    if r.returncode != 0:
        return []
    files = [line[3:].strip().strip('"') for line in r.stdout.splitlines() if len(line) > 3]
    files = [f for f in files if not f.replace("\\", "/").startswith(".tagteam/")]
    if not files:
        return []
    if _git(root, *gitops._identity(root), "stash", "push", "-u", "-m", label, "--", ".").returncode != 0:
        return []
    return files


def agents_for(cfg: dict, builder: Optional[str] = None, tester: Optional[str] = None):
    """([builder, tester], their agents), or ConfigError saying what is missing."""
    builder = builder or cfg["main"]
    tester = tester or cfg.get("secondary") or ""
    if not tester:
        raise ConfigError("building together needs a second agent to test; install Codex or name one with --tester")
    for n in (builder, tester):
        if n not in cfg["agents"]:
            raise ConfigError(f"no agent called '{n}' in the config")
    if builder == tester:
        raise ConfigError("the builder and the tester must be different agents")
    names = [builder, tester]
    ags = [make_agent(n, working_cfg(cfg["agents"][n])) for n in names]
    for n, ag in zip(names, ags):
        if not ag.available():
            raise ConfigError(f"agent '{n}': command '{ag.base[0]}' was not found")
    return names, ags


def run_build(root: str, cfg: dict, project: str, builder: Optional[str] = None, tester: Optional[str] = None,
              rounds: int = 5, wait: Optional[bool] = None, commit: Optional[bool] = None, echo=print) -> int:
    root = os.path.abspath(root)
    names, ags = agents_for(cfg, builder, tester)
    builder, tester = names
    wait = cfg["wait_for_reset"] if wait is None else wait
    commit = cfg.get("git_commit", True) if commit is None else commit
    state_dir = os.path.join(root, ".tagteam")
    logs = os.path.join(state_dir, "logs")
    stamp = time.strftime("%Y%m%d-%H%M%S")
    slug = re.sub(r"[^a-z0-9]+", "-", project.lower()).strip("-")[:40] or "project"
    bdir = os.path.join(state_dir, "build", f"{stamp}-{slug}")
    scratch = os.path.join(bdir, "tester")
    notes_path = os.path.join(bdir, "notes.md")
    os.makedirs(logs, exist_ok=True)
    os.makedirs(scratch, exist_ok=True)
    with open(os.path.join(bdir, "project.md"), "w", encoding="utf-8") as f:
        f.write(project.rstrip() + "\n")
    stop_path = os.path.join(state_dir, "stop")
    timeout = float(cfg.get("build_timeout_minutes") or 240) * 60
    sids: List[Optional[str]] = [None, None]
    log_md = [f"# Build together\n\n{project}\n\nBuilder: {builder}. Tester: {tester}.\n"]
    status = {"dir": bdir, "pid": os.getpid(), "project": clip(project, 100), "builder": builder,
              "tester": tester, "rounds": rounds, "round": 0, "phase": "starting", "verdicts": [],
              "started": time.time()}
    step = [0]

    def save():
        with open(os.path.join(bdir, "build.md"), "w", encoding="utf-8") as f:
            f.write("\n".join(log_md))
        status["updated"] = time.time()
        write_json(os.path.join(bdir, "status.json"), status, required=False)
        write_json(os.path.join(state_dir, "build", "latest.json"), status, required=False)

    def live(phase, **info):
        data = {"phase": phase, "pid": os.getpid(), "updated": time.time(), "switch": None, "order": names}
        data.update(info)
        write_json(os.path.join(state_dir, "live.json"), data, required=False)

    def stopped():
        return os.path.exists(stop_path)

    def ask(i: int, prompt: str, title: str) -> str:
        failures = 0
        while True:
            if stopped():
                raise KeyboardInterrupt
            step[0] += 1
            echo(f"[{time.strftime('%H:%M:%S')}] {names[i]}: {title}")
            live("working", agent=names[i], task=f"build: {title}", since=time.time())
            log = os.path.join(logs, f"build-{stamp}-{step[0]:02d}-{names[i]}.jsonl")
            res = ags[i].run(prompt, root, timeout, log, resume=sids[i], stop=stopped)
            sids[i] = res.session_id or sids[i]
            if res.ok and res.text.strip():
                log_md.append(f"\n## {names[i]}: {title}\n\n{res.text.strip()}\n")
                save()
                return res.text.strip()
            if res.limited:
                if not wait:
                    raise _Stop(EXIT_BLOCKED, f"{names[i]} is at its usage limit"
                                + (f" until {fmt_time(res.resets_at)}" if res.resets_at else ""))
                until = (res.resets_at if res.resets_at and res.resets_at > time.time()
                         else time.time() + float(cfg["unknown_reset_retry_minutes"]) * 60)
                until += float(cfg["reset_buffer_seconds"])
                echo(f"{names[i]} is at its usage limit; waiting until {fmt_time(until)} "
                     f"({fmt_dur(until - time.time())}).")
                live("sleeping", until=until)
                while time.time() < until:
                    if stopped():
                        raise KeyboardInterrupt
                    time.sleep(min(2.0, max(0.05, until - time.time())))
                continue
            failures += 1
            if failures >= 2:
                raise _Stop(EXIT_ERROR, f"{names[i]} failed twice: {res.message[:200] or 'no answer'} (log: {log})")

    def notes_text() -> str:
        try:
            with open(notes_path, encoding="utf-8", errors="replace") as f:
                text = f.read().strip()
        except OSError:
            text = ""
        return text or NO_NOTES

    def finish(outcome: str, code: int) -> int:
        status.update(phase="done" if code == EXIT_DONE else "stopped", outcome=outcome)
        lines = [f"# Build together: {clip(project, 100)}", "", f"Outcome: {outcome}.", "",
                 f"Builder: {builder}. Tester: {tester}.", ""]
        for k, v in enumerate(status["verdicts"], 1):
            word = {True: "PASS", False: "FAIL", None: "no verdict"}[v]
            lines.append(f"- Round {k}: {word} (report: {os.path.join(bdir, f'report-{k}.md')})")
        lines += ["", f"Build notes: {notes_path}", f"Everything both agents said: {os.path.join(bdir, 'build.md')}"]
        with open(os.path.join(bdir, "summary.md"), "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        save()
        live("done" if code == EXIT_DONE else "stopped", message=outcome)
        echo(f"Build together: {outcome}.\nSummary: {os.path.join(bdir, 'summary.md')}")
        return code

    try:
        with project_lock(state_dir), registry.registered("build", root, clip(project, 80)), \
                keep_awake(bool(cfg.get("keep_awake", True))):
            try:
                os.remove(stop_path)
            except OSError:
                pass
            if commit:
                if not gitops.available():
                    echo("git was not found, so the rounds are not committed and the tester's changes "
                         "are not put aside.")
                    commit = False
                else:
                    if not gitops.is_repo(root):
                        gitops.init(root)
                        echo(f"Started a git repository in {root}, so each round is saved as a commit.")
                    gitops.exclude(root)
            save()
            report, stray = "", ""
            for n in range(1, rounds + 1):
                status.update(round=n, phase="building")
                save()
                if n == 1:
                    prompt = BUILD.format(tester=tester, project=project, notes=notes_path)
                else:
                    prompt = FIX.format(tester=tester, prev=n - 1, n=n, report=report, stray=stray, notes=notes_path)
                ask(0, prompt, f"building (round {n})")
                if commit:
                    commit_round(root, f"tagteam build round {n}: {builder}")
                status["phase"] = "testing"
                save()
                rules = RULES.format(scratch=scratch)
                if n == 1:
                    prompt = TEST.format(project=project, notes=notes_text(), rules=rules)
                else:
                    prompt = RETEST.format(n=n, notes=notes_text(), rules=rules)
                report = ask(1, prompt, f"testing (round {n})")
                with open(os.path.join(bdir, f"report-{n}.md"), "w", encoding="utf-8") as f:
                    f.write(report + "\n")
                v = verdict(report)
                status["verdicts"].append(v)
                save()
                echo(f"Round {n}: {tester} says " + {True: "PASS", False: "FAIL", None: "nothing clear"}[v] + ".")
                stray = ""
                if commit:
                    label = f"tagteam build round {n}: {tester}'s changes"
                    files = stash_stray(root, label)
                    if files:
                        shown = ", ".join(files[:20]) + (f" and {len(files) - 20} more" if len(files) > 20 else "")
                        stray = STRAY.format(tester=tester, files=shown, label=label)
                        echo(f"{tester} changed {len(files)} project file(s) while testing; put aside with git stash.")
                if v:
                    return finish(f"{tester} passed it in round {n}", EXIT_DONE)
            return finish(f"{tester} did not pass it within {rounds} rounds", EXIT_MAX_ITER)
    except LockHeld as e:
        echo(f"{e} Building together would run a second agent at the same time, so it did not start.")
        return EXIT_ERROR
    except _Stop as e:
        return finish(f"stopped: {e}", e.code)
    except KeyboardInterrupt:
        try:
            os.remove(stop_path)
        except OSError:
            pass
        return finish("stopped by the user", EXIT_INTERRUPTED)


def status_lines(root: str) -> List[str]:
    """What /tagteam:status shows about the newest build in this folder."""
    path = os.path.join(root, ".tagteam", "build", "latest.json")
    try:
        with open(path, encoding="utf-8") as f:
            st = json.load(f)
    except (OSError, ValueError):
        return []
    from .lock import pid_alive

    words = {True: "PASS", False: "FAIL", None: "no verdict"}
    rounds = ", ".join(f"round {k}: {words[v]}" for k, v in enumerate(st.get("verdicts") or [], 1))
    if st.get("phase") in ("building", "testing", "starting") and pid_alive(int(st.get("pid") or 0)):
        who = st.get("builder") if st.get("phase") == "building" else st.get("tester")
        head = f"Build together: round {st.get('round')} of {st.get('rounds')}, {who} is {st.get('phase')}"
    else:
        head = f"Last build together: {st.get('outcome') or 'ended'}"
    return [head + (f" ({rounds})" if rounds else "") + ".", f"Reports: {st.get('dir')}"]
