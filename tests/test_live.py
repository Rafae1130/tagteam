"""The live view turns the agents' logs into readable lines and follows the newest turn."""

import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tagteam import agents, live  # noqa: E402
from tagteam.agents import RunResult  # noqa: E402


class Render(unittest.TestCase):
    def test_claude_events(self):
        say = {"type": "assistant", "message": {"content": [
            {"type": "thinking", "thinking": "hidden"},
            {"type": "text", "text": "Now the tests."},
            {"type": "tool_use", "name": "Bash", "input": {"command": "flutter test", "description": "Run tests"}},
            {"type": "tool_use", "name": "Edit", "input": {"file_path": "lib/main.dart"}}]}}
        self.assertEqual(live.render(say, "claude"), [
            ("say", "Claude: Now the tests."), ("cmd", "$ flutter test    # Run tests"),
            ("edit", "Edit lib/main.dart")])
        err = {"type": "user", "message": {"content": [
            {"type": "tool_result", "is_error": True, "content": [{"type": "text", "text": "exit 1\nboom"}]},
            {"type": "tool_result", "content": "fine"}]}}
        self.assertEqual(live.render(err, "claude"), [("error", "  ! exit 1 boom")])
        self.assertEqual(live.render({"type": "result", "is_error": False}, "claude")[0][0], "dim")
        self.assertEqual(live.render({"type": "system", "subtype": "init"}, "claude"), [])

    def test_codex_events(self):
        self.assertEqual(live.render({"type": "item.started", "item": {"type": "command_execution",
                                                                       "command": "pytest -q"}}, "codex"),
                         [("cmd", "$ pytest -q")])
        self.assertEqual(live.render({"type": "item.completed", "item": {"type": "command_execution",
                                                                         "exit_code": 2}}, "codex"),
                         [("error", "  ! exit code 2")])
        self.assertEqual(live.render({"type": "item.completed", "item": {"type": "agent_message",
                                                                         "text": "VERDICT: PASS"}}, "codex"),
                         [("say", "Codex: VERDICT: PASS")])
        fc = {"type": "item.completed", "item": {"type": "file_change", "changes": [{"path": "t/qa.py", "kind": "add"}]}}
        self.assertEqual(live.render(fc, "codex"), [("edit", "Add t/qa.py")])

    def test_plain_lines(self):
        self.assertEqual(live.render("[19:13:55] opened codex://threads/x in the Codex app"),
                         [("dim", "[19:13:55] opened codex://threads/x in the Codex app")])


class Follow(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="tt-live-")
        self.logs = os.path.join(self.root, ".tagteam", "logs")
        os.makedirs(self.logs)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def write(self, name, text, mode="a", age=0.0):
        path = os.path.join(self.logs, name)
        with open(path, mode, encoding="utf-8") as f:
            f.write(text)
        t = time.time() - age
        os.utime(path, (t, t))
        return path

    def test_follows_the_newest_turn_and_waits_for_whole_lines(self):
        line = json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Hi"}]}})
        self.write("build-1-01-claude.jsonl", line + "\n", age=60)
        self.write("build-1-01-claude.jsonl.stderr", "noise", age=0)
        f = live.Follower(self.root)
        out = f.poll()
        self.assertEqual(out[0][0], "head")
        self.assertIn("Claude", out[0][1])
        self.assertEqual(out[1:], [("say", "Claude: Hi")])
        cmd = json.dumps({"type": "item.started", "item": {"type": "command_execution", "command": "ls"}})
        self.write("build-1-02-codex.jsonl", cmd[:10], age=0)
        self.assertEqual([s for s, _ in f.poll()], ["head"])  # half a line: nothing yet
        self.write("build-1-02-codex.jsonl", cmd[10:] + "\n")
        self.assertEqual(f.poll(), [("cmd", "$ ls")])
        self.write("build-1-03-codex.jsonl.intro.jsonl", cmd + "\n")  # the app warm-up turn is not shown
        self.assertEqual(f.poll(), [])

    def test_agent_from_the_file_name(self):
        self.assertEqual(live.agent_of("x/build-20261231-172351-03-codex.jsonl"), "codex")
        self.assertEqual(live.agent_of("x/turn-0007-claude.jsonl"), "claude")


class CodexAppFirstTurn(unittest.TestCase):
    def test_a_new_thread_runs_its_task_in_the_app(self):
        """The app cannot start a thread with a prompt: a one-word turn makes the thread, then the
        real task runs in the app, where it can be watched."""
        ag = agents.CodexAgent("codex", {"gui": True})
        with mock.patch.object(agents.Agent, "run", return_value=RunResult(ok=True, session_id="t1")) as head, \
                mock.patch.object(ag, "_show", return_value=True) as show, \
                mock.patch.object(ag, "_gui_turn", return_value=RunResult(ok=True, text="report")) as app, \
                mock.patch.object(agents.time, "sleep"):
            res = ag.run("Test the project", "C:/p", 600, "C:/p/log.jsonl")
        self.assertEqual(res.text, "report")
        self.assertEqual(head.call_args[0][0], agents.CodexAgent.GUI_INTRO)
        show.assert_called_once_with("t1", "C:/p/log.jsonl")
        self.assertEqual(app.call_args[0][0], "Test the project")
        self.assertEqual(app.call_args[0][4], "t1")

    def test_limited_before_the_thread_exists(self):
        ag = agents.CodexAgent("codex", {"gui": True})
        with mock.patch.object(agents.Agent, "run", return_value=RunResult(limited=True)), \
                mock.patch.object(ag, "_gui_turn") as app:
            res = ag.run("Test the project", "C:/p", 600, "C:/p/log.jsonl")
        self.assertTrue(res.limited)
        app.assert_not_called()


if __name__ == "__main__":
    unittest.main()
