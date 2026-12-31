"""Handover mode: the hooks stop a chat at the threshold, start one run, and give the chat back."""

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from tagteam import watch  # noqa: E402

SID = "11111111-2222-3333-4444-555555555555"

FAKE_CLAUDE = r'''
import json, sys
mode = sys.argv[1]
req = json.loads(sys.stdin.readline())
print(json.dumps({"type": "system", "subtype": "init"}), flush=True)
rid = req["request_id"]
if mode == "refuse":
    print(json.dumps({"type": "control_response", "response": {"subtype": "error", "request_id": rid,
                                                               "error": "unknown request"}}), flush=True)
else:
    limits = None if mode == "apikey" else {
        "five_hour": {"utilization": 97, "utilization_precise": 96.6, "resets_at": "2030-01-01T05:00:00.5+00:00"},
        "seven_day": {"utilization": 18, "utilization_precise": 18, "resets_at": "2030-01-05T08:00:00+00:00"},
        "seven_day_opus": None}
    print(json.dumps({"type": "control_response", "response": {"subtype": "success", "request_id": rid,
        "response": {"rate_limits_available": mode != "apikey", "rate_limits": limits}}}), flush=True)
sys.stdin.read()
'''


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tt-watch-")
        self.home = os.path.join(self.tmp, "home")
        self.root = os.path.join(self.tmp, "proj")
        os.makedirs(self.root)
        self.env = mock.patch.dict(os.environ, {"TAGTEAM_HOME": self.home})
        self.env.start()
        self.no_refresh = mock.patch.object(watch, "spawn_refresh")
        self.no_refresh.start()
        self.spawned = []
        self.children = []

    def tearDown(self):
        for c in self.children:
            c.kill()
            c.wait()
        self.no_refresh.stop()
        self.env.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def spawn(self, argv, root):
        """Stands in for the handover run: a live process that does nothing."""
        self.spawned.append(argv)
        c = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
        self.children.append(c)
        return c.pid

    def usage(self, pct, age=0.0):
        watch._write(watch.usage_path(), {"fetched": time.time() - age, "windows": {
            "5h": {"used": pct, "resets_at": time.time() + 3600},
            "7d": {"used": 10.0, "resets_at": time.time() + 86400}}})

    def arm(self, **kw):
        return watch.arm(SID, self.root, "codex", kw.pop("at", 95), **kw)

    def ev(self, event, **kw):
        return dict(session_id=SID, hook_event_name=event, **kw)

    def hook(self, event, refresh=None, **kw):
        return watch.handle(self.ev(event, **kw), spawn=self.spawn, refresh=refresh)


class FetchUsage(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tt-usage-")
        self.script = os.path.join(self.tmp, "fake_claude.py")
        with open(self.script, "w", encoding="utf-8") as f:
            f.write(FAKE_CLAUDE)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_reads_both_windows(self):
        u = watch.fetch_usage([sys.executable, self.script, "ok"], timeout=30)
        self.assertNotIn("error", u)
        self.assertAlmostEqual(u["windows"]["5h"]["used"], 96.6)
        self.assertEqual(u["windows"]["7d"]["used"], 18.0)
        self.assertAlmostEqual(u["windows"]["5h"]["resets_at"], 1893474000.5, places=1)
        self.assertEqual(watch.peak(u, now=0)[:2], (96.6, "5h"))

    def test_account_without_usage(self):
        u = watch.fetch_usage([sys.executable, self.script, "apikey"], timeout=30)
        self.assertEqual(u["error"], "unavailable")
        self.assertEqual(watch.peak(u)[0], None)

    def test_refused_request_is_an_error_not_an_exception(self):
        u = watch.fetch_usage([sys.executable, self.script, "refuse"], timeout=30)
        self.assertIn("unknown request", u["error"])

    def test_missing_program(self):
        u = watch.fetch_usage([os.path.join(self.tmp, "no-such-claude")], timeout=5)
        self.assertIn("cannot start claude", u["error"])


class Hooks(Base):
    def test_not_on_means_nothing(self):
        self.usage(99)
        self.assertIsNone(self.hook("PreToolUse", tool_name="Bash"))
        self.assertEqual(self.spawned, [])

    def test_below_threshold_the_chat_works(self):
        self.arm()
        self.usage(80)
        self.assertIsNone(self.hook("UserPromptSubmit", prompt="fix the bug"))
        self.assertIsNone(self.hook("PreToolUse", tool_name="Bash"))
        self.assertIsNone(self.hook("Stop"))
        self.assertEqual(self.spawned, [])
        self.assertEqual(watch.load(SID)["state"], "watching")

    def test_threshold_stops_the_tool_call_and_starts_one_run(self):
        self.arm(codex_gui=True)
        self.usage(95.2)
        out = self.hook("PreToolUse", tool_name="Bash")
        self.assertIs(out["continue"], False)
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn("95% of its 5-hour window", out["stopReason"])
        out2 = self.hook("PreToolUse", tool_name="Write")  # a parallel tool call of the same turn
        self.assertIs(out2["continue"], False)
        self.assertEqual(len(self.spawned), 1)
        argv = self.spawned[0]
        for part in (["--session", SID], ["--watch", SID], ["--secondary", "codex"], ["--first", "codex"],
                     ["--quiet-seconds", str(watch.SETTLE_S)]):
            i = argv.index(part[0])
            self.assertEqual(argv[i:i + 2], part)
        self.assertIn("--wait-quiet", argv)
        self.assertIn("--codex-gui", argv)
        self.assertNotIn("--note-written", argv)  # Claude writes the note, after the chat has stopped
        w = watch.load(SID)
        self.assertEqual((w["state"], w["run_pid"]), ("handed", self.children[0].pid))

    def test_turn_end_at_threshold_starts_the_run(self):
        self.arm()
        self.usage(96)
        out = self.hook("Stop")
        self.assertIn("this chat stops here", out["systemMessage"])
        self.assertEqual(len(self.spawned), 1)

    def test_prompt_at_threshold_goes_to_the_other_agent(self):
        self.arm()
        w = watch.load(SID)
        w.update(ended=time.time(), chat_turn_at=time.time() - 60)
        watch.save(w)
        self.usage(97)
        out = self.hook("UserPromptSubmit", prompt="now add tests")
        self.assertEqual(out["decision"], "block")
        self.assertIn("Your message goes to codex", out["reason"])
        argv = self.spawned[0]
        self.assertEqual(argv[argv.index("--instruction") + 1], "now add tests")
        self.assertIn("--note-written", argv)  # the chat did nothing since the last note

    def test_slash_commands_pass_at_threshold(self):
        self.arm()
        self.usage(97)
        self.assertIsNone(self.hook("UserPromptSubmit", prompt="/tagteam:status"))
        self.assertEqual(self.spawned, [])

    def test_usage_limit_error_hands_over(self):
        self.arm()
        self.usage(40, age=600)
        fresh = {"fetched": time.time(), "windows": {"5h": {"used": 41.0, "resets_at": time.time() + 99}}}
        out = self.hook("StopFailure", error="rate_limit", refresh=lambda: fresh)
        self.assertIn("hit its usage limit", out["systemMessage"])
        self.assertEqual(len(self.spawned), 1)

    def test_while_handed_the_chat_stays_stopped(self):
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        try:
            self.arm()
            w = watch.load(SID)
            w.update(state="handed", run_pid=child.pid, since=time.time(), why="Claude reached 96%")
            watch.save(w)
            self.usage(10)  # even after a reset, the run owns the session until it ends
            out = self.hook("UserPromptSubmit", prompt="hello?")
            self.assertEqual(out["decision"], "block")
            self.assertIn("codex has this session", out["reason"])
            self.assertIs(self.hook("PreToolUse", tool_name="Bash")["continue"], False)
            self.assertEqual(self.spawned, [])
        finally:
            child.kill()
            child.wait()

    def test_off_stops_the_run_and_the_next_prompt_hears_about_it(self):
        stop = os.path.join(self.root, ".tagteam", "stop")
        child = subprocess.Popen([sys.executable, "-c",
                                  "import os, sys, time\nwhile not os.path.exists(sys.argv[1]): time.sleep(0.05)",
                                  stop])
        try:
            self.arm()
            w = watch.load(SID)
            w.update(state="handed", run_pid=child.pid, since=time.time(), why="Claude reached 96%", head="abc123")
            watch.save(w)
            out = self.hook("UserPromptSubmit", prompt="/tagteam:handover off")
            self.assertEqual(out["decision"], "block")
            self.assertIn("Handover is off", out["reason"])
            self.assertIn("stopped codex", out["reason"])
            child.wait(10)
        finally:
            if child.poll() is None:
                child.kill()
                child.wait()
        out = self.hook("UserPromptSubmit", prompt="where were we?")
        ctx = out["hookSpecificOutput"]["additionalContext"]
        self.assertIn("codex took over", ctx)
        self.assertIn("git log --stat abc123..HEAD", ctx)
        self.assertIsNone(watch.load(SID))
        self.assertIsNone(self.hook("UserPromptSubmit", prompt="and now?"))

    def test_off_when_watching(self):
        self.arm()
        out = self.hook("UserPromptSubmit", prompt="/tagteam:handover_gui OFF")
        self.assertIn("Handover is off", out["reason"])
        self.assertIsNone(watch.load(SID))
        self.assertEqual(watch.disarm(SID), "Handover is not on for this chat.")

    def test_run_end_gives_the_chat_back_with_a_notice(self):
        self.arm()
        self.usage(96)
        self.hook("PreToolUse", tool_name="Bash")
        watch.run_ended(SID, "it reported the work finished")
        self.usage(5)  # Claude's window has reset
        out = self.hook("UserPromptSubmit", prompt="thanks, continue")
        self.assertIn("it reported the work finished", out["hookSpecificOutput"]["additionalContext"])
        self.assertIsNone(self.hook("UserPromptSubmit", prompt="next"))
        self.assertEqual(watch.load(SID)["state"], "watching")  # still on until turned off
        self.assertFalse(os.path.exists(watch.watch_path(SID) + ".trip"))

    def test_killed_run_counts_as_ended(self):
        self.arm()
        w = watch.load(SID)
        w.update(state="handed", run_pid=999999, since=time.time() - 3600)
        watch.save(w)
        self.usage(5)
        out = self.hook("UserPromptSubmit", prompt="hi")
        self.assertIn("has ended", out["hookSpecificOutput"]["additionalContext"])
        self.assertNotIn("paused", watch.load(SID))

    def test_failed_run_pauses_instead_of_looping(self):
        self.arm()
        self.usage(96)
        self.hook("PreToolUse", tool_name="Bash")
        watch.run_ended(SID, "the tagteam run failed (exit 1)", failed=True)
        out = self.hook("PreToolUse", tool_name="Bash")
        self.assertIn("last handover run failed", out["systemMessage"])
        self.assertIsNone(self.hook("PreToolUse", tool_name="Bash"))  # said once, then quiet
        self.assertEqual(len(self.spawned), 1)
        self.arm()  # turning it on again retries
        self.assertIs(self.hook("PreToolUse", tool_name="Bash")["continue"], False)
        self.assertEqual(len(self.spawned), 2)

    def test_no_second_run_next_to_an_active_one(self):
        os.makedirs(os.path.join(self.root, ".tagteam"))
        with open(os.path.join(self.root, ".tagteam", "run.lock"), "w") as f:
            json.dump({"pid": os.getpid(), "host": socket.gethostname()}, f)
        self.arm()
        self.usage(99)
        out = self.hook("PreToolUse", tool_name="Bash")
        self.assertIn("already active", out["systemMessage"])
        self.assertEqual(self.spawned, [])
        self.assertEqual(watch.load(SID)["state"], "watching")


class HookScript(Base):
    def run_hook(self, ev, **env):
        e = {k: v for k, v in os.environ.items() if k != "TAGTEAM_AGENT"}
        e.update(env)
        r = subprocess.run([sys.executable, os.path.join(ROOT, "bin", "hook.py")], input=json.dumps(ev),
                           capture_output=True, text=True, env=e, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def test_quiet_when_not_on(self):
        self.assertEqual(self.run_hook(self.ev("PreToolUse", tool_name="Bash")), "")

    def test_never_touches_tagteams_own_turns(self):
        self.arm()
        self.usage(99)
        self.assertEqual(self.run_hook(self.ev("PreToolUse", tool_name="Bash"), TAGTEAM_AGENT="claude"), "")
        self.assertEqual(watch.load(SID)["state"], "watching")

    def test_passes_the_notice(self):
        self.arm()
        w = watch.load(SID)
        w["notice"] = "codex did things"
        watch.save(w)
        self.usage(10)
        out = json.loads(self.run_hook(self.ev("UserPromptSubmit", prompt="hi")))
        self.assertEqual(out["hookSpecificOutput"]["additionalContext"], "codex did things")

    def test_bad_input_is_ignored(self):
        r = subprocess.run([sys.executable, os.path.join(ROOT, "bin", "hook.py")], input="not json",
                           capture_output=True, text=True, timeout=60)
        self.assertEqual((r.returncode, r.stdout), (0, ""))


if __name__ == "__main__":
    unittest.main()
