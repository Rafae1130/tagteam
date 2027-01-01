"""Wakeup: a script waits inside the chat and prompts that same chat after the limit has reset."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from tagteam import pet, wake, watch  # noqa: E402

SID = "11111111-2222-3333-4444-555555555555"
NO_USAGE = {"windows": {}, "error": "unavailable"}


class Wake(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tt-wake-")
        self.root = os.path.join(self.tmp, "proj")
        os.makedirs(self.root)
        self.env = mock.patch.dict(os.environ, {"TAGTEAM_HOME": os.path.join(self.tmp, "home")})
        self.env.start()
        os.environ.pop("TAGTEAM_AGENT", None)
        self.transcript = os.path.join(self.tmp, "chat.jsonl")
        self.line(type="user", message={"content": "hello"})

    def tearDown(self):
        self.env.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def line(self, **e):
        e.setdefault("timestamp", datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"))
        with open(self.transcript, "a", encoding="utf-8") as f:
            f.write(json.dumps(e) + "\n")

    def limit(self, text="You've hit your limit", **kw):
        return {"session_id": SID, "hook_event_name": "StopFailure", "error": "rate_limit", "cwd": self.root,
                "transcript_path": self.transcript, "last_assistant_message": text, **kw}

    def waiting(self, usage=NO_USAGE, **kw):
        """Run the wait in the background, as the hook does; returns (thread, results)."""
        out = []
        opts = {"grace": 0.0, "poll": 0.02, **kw}
        t = threading.Thread(target=lambda: out.append(wake.wait(self.limit(), refresh=lambda: usage, **opts)),
                             daemon=True)
        t.start()
        end = time.time() + 5
        while not (wake.load(SID) or {}).get("until") and t.is_alive() and time.time() < end:
            time.sleep(0.01)
        return t, out

    def soon(self, s):
        return {"windows": {"5h": {"used": 100.0, "resets_at": time.time() + s}, "7d": {"used": 40.0, "resets_at": time.time() + 9e5}}}

    def test_only_waits_where_it_is_on_and_only_for_limits(self):
        self.assertIsNone(wake.wait(self.limit(), refresh=lambda: self.fail("must not ask")))
        wake.arm(SID, self.root)
        self.assertIsNone(wake.wait(self.limit(error="server_error"), refresh=lambda: self.fail("must not ask")))

    def test_prompts_after_the_reset_and_stays_on(self):
        wake.arm(SID, self.root, "finish the tests")
        start = time.time()
        text = wake.wait(self.limit(), grace=0.3, poll=0.05, refresh=lambda: self.soon(0.3))
        self.assertGreaterEqual(time.time() - start, 0.59)
        self.assertIn("limit reset at", text)
        self.assertIn("finish the tests", text)
        w = wake.load(SID)
        self.assertEqual((w["wakes"], w.get("until"), w.get("token")), (1, None, None))

    def test_default_is_five_minutes_after_the_reset(self):
        wake.arm(SID, self.root)
        usage = self.soon(3600)
        t, _ = self.waiting(usage, grace=wake.GRACE_S)
        self.assertEqual(wake.load(SID)["until"], usage["windows"]["5h"]["resets_at"] + 300)
        wake.disarm(SID)
        t.join(5)

    def test_reset_time(self):
        now = time.time()
        both = {"windows": {"5h": {"used": 100, "resets_at": now + 60}, "7d": {"used": 99.6, "resets_at": now + 5000}}}
        self.assertEqual(wake.reset_time(self.limit(), now, lambda: both), now + 5000)
        low = {"windows": {"5h": {"used": 30, "resets_at": now + 60}}}
        self.assertEqual(wake.reset_time(self.limit("limit, resets in 2 hours"), now, lambda: low), now + 7200)
        self.assertIsNone(wake.reset_time(self.limit("server is busy"), now, lambda: low))
        # "resets 3am" read a few seconds after 3am means today, not tomorrow
        at3 = datetime.now().replace(hour=3, minute=0, second=0, microsecond=0).timestamp()
        self.assertEqual(wake.reset_time(self.limit("resets 3am"), at3 + 10, lambda: NO_USAGE), at3)

    def test_unknown_reset_time_tries_again_later_each_time(self):
        for expect in (300, 600, 1200, 2400, 3600, 3600):
            w = wake.arm(SID, self.root)
            start = time.time()
            t, _ = self.waiting(grace=300)
            self.assertAlmostEqual(wake.load(SID)["until"] - start, expect, delta=2)
            w = wake.load(SID)
            wake.disarm(SID)
            t.join(5)
            w["last_wake"] = time.time()
            wake._done(w, woke=True)

    def test_off_ends_the_waiting_script(self):
        wake.arm(SID, self.root)
        t, out = self.waiting(self.soon(60))
        wake.disarm(SID)
        t.join(5)
        self.assertEqual(out, [None])
        self.assertIsNone(wake.load(SID))

    def test_one_prompt_however_many_failures(self):
        wake.arm(SID, self.root)
        usage = self.soon(4)  # long enough for all four to start before the reset, also on a busy computer
        runs = [self.waiting(usage) for _ in range(4)]
        for t, _ in runs:
            t.join(15)
        self.assertEqual(sum(bool(o[0]) for _, o in runs), 1)

    def test_silent_when_the_chat_already_went_on(self):
        wake.arm(SID, self.root)
        t, out = self.waiting(self.soon(60))
        self.line(type="assistant", isApiErrorMessage=True)
        self.line(type="assistant", timestamp="2020-01-01T00:00:00Z")  # written late, said before the limit
        self.line(type="user")
        time.sleep(0.2)
        self.assertTrue(t.is_alive())
        self.line(type="assistant")
        t.join(5)
        self.assertEqual(out, [None])
        self.assertIsNotNone(wake.load(SID))  # still on for the next limit

    def test_ends_when_the_chat_is_closed(self):
        wake.arm(SID, self.root)
        code = ("import importlib.util as u, json, sys; from tagteam import wake, watch; "
                "s = u.spec_from_file_location('hook', sys.argv[1]); h = u.module_from_spec(s); s.loader.exec_module(h); "
                "watch.refresh_usage = lambda: {}; "
                "print(wake.wait(json.loads(sys.argv[2]), poll=0.1, chat_open=h.chat_open), file=sys.stderr)")
        p = subprocess.Popen([sys.executable, "-c", code, os.path.join(ROOT, "bin", "wake.py"), json.dumps(self.limit())],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=ROOT)
        try:
            self.assertEqual(p.stdout.read(3), "\n\n\n")
            self.assertIsNone(p.poll())
            p.stdout.close()  # what happens to the pipe when the chat's process ends
            self.assertEqual(p.stderr.read().strip(), "None")
            p.wait(10)
        finally:
            p.kill()
            p.wait()
            p.stderr.close()

    def test_silent_while_handover_gave_the_session_away(self):
        wake.arm(SID, self.root)
        watch._write(watch.watch_path(SID), {"session": SID, "root": self.root, "state": "handed"})
        self.assertIsNone(wake.wait(self.limit(), grace=0, poll=0.02, refresh=lambda: self.soon(0.1)))

    def test_status_and_pet(self):
        wake.arm(SID, self.root)
        self.assertIn("next usage limit", wake.status_lines(self.root)[0])
        self.assertEqual(wake.status_lines(self.tmp), [])
        self.assertEqual(pet.overview()["wakeup"][0]["state"], "waiting")
        t, _ = self.waiting(self.soon(60))
        self.assertIn("prompts the chat at", wake.status_lines(self.root)[0])
        self.assertEqual(pet.overview()["wakeup"][0]["state"], "sleeping")
        wake.disarm(SID)
        t.join(5)
        self.assertEqual(pet.overview()["wakeup"], [])

    def test_forgets_chats_that_are_long_gone(self):
        wake.arm(SID, self.root, armed_at=time.time() - 11 * 86400, transcript=self.transcript)
        self.assertEqual(len(wake.all_wakes()), 1)  # old, but still in use
        os.utime(self.transcript, (1, 1))
        self.assertEqual(wake.all_wakes(), [])
        self.assertIsNone(wake.load(SID))

    def hook(self, script, ev, **env):
        return subprocess.run([sys.executable, os.path.join(ROOT, "bin", script)], input=json.dumps(ev), text=True,
                              capture_output=True, timeout=60, env={**os.environ, **env})

    def prompt(self, text):
        return self.hook("hook.py", {"session_id": SID, "hook_event_name": "UserPromptSubmit", "prompt": text,
                                     "cwd": self.root, "transcript_path": self.transcript})

    def test_the_command_turns_it_on_without_the_model(self):
        r = self.prompt("/tagteam:wakeup run the last step")
        self.assertEqual((r.returncode, r.stdout), (0, ""), r.stderr)
        w = wake.load(SID)
        self.assertEqual((w["instruction"], w["hook"], w["root"]), ("run the last step", True, self.root))
        out = json.loads(self.prompt("/tagteam:wakeup off").stdout)
        self.assertEqual(out["decision"], "block")
        self.assertIsNone(wake.load(SID))

    def test_the_hook_script(self):
        # no claude program to be found, so the reset time comes from the error text
        no_claude = {"PATH": self.tmp, "HOME": self.tmp, "USERPROFILE": self.tmp, "CLAUDE_CODE_EXECPATH": "",
                     "TAGTEAM_WAKE_GRACE": "1"}
        r = self.hook("wake.py", self.limit("resets in 1 second"), **no_claude)
        self.assertEqual((r.returncode, r.stderr), (0, ""))  # not on in this chat
        wake.arm(SID, self.root)
        r = self.hook("wake.py", self.limit("resets in 1 second"), **no_claude)
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("[tagteam wakeup]", r.stderr)
        self.assertEqual(self.hook("wake.py", self.limit(), TAGTEAM_AGENT="usage").returncode, 0)


if __name__ == "__main__":
    unittest.main()
