"""Build together: the builder builds, the tester tests from the outside, round after round."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from tagteam import build  # noqa: E402
from tagteam.config import ConfigError, build_config  # noqa: E402
from tagteam.supervisor import EXIT_DONE, EXIT_MAX_ITER  # noqa: E402

PROJECT = "A tool that prints the contents of app.txt."


class BuildTogether(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tt-build-")
        self.saved = dict(os.environ)
        self.proj = os.path.join(self.tmp, "proj")
        os.makedirs(self.proj)
        self.log = os.path.join(self.tmp, "prompts.jsonl")
        os.environ.update({
            "CLAUDE_CONFIG_DIR": os.path.join(self.tmp, "claude-home"),
            "CODEX_HOME": os.path.join(self.tmp, "codex-home"), "FAKE_PROMPT_LOG": self.log,
            "FAKE_CLAUDE_STATE": os.path.join(self.tmp, "claude.json"),
            "FAKE_CODEX_STATE": os.path.join(self.tmp, "codex.json"),
            "FAKE_TESTER_STATE": os.path.join(self.tmp, "tester.json"),
            "TAGTEAM_HOME": os.path.join(self.tmp, "tagteam-home"), "FAKE_STEP": "0.01", "FAKE_RESET": "3600"})
        os.environ.pop("FAKE_TESTER_STRAY", None)
        os.environ.pop("FAKE_TEST_VERDICTS", None)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.saved)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def config(self):
        cfg = build_config(None, {})
        cfg["agents"]["claude"].update(command=[sys.executable, os.path.join(HERE, "fake_claude.py")], args=[])
        cfg["agents"]["codex"].update(command=[sys.executable, os.path.join(HERE, "fake_codex.py")], args=[])
        cfg.update(reset_buffer_seconds=0, keep_awake=False, unknown_reset_retry_minutes=0.05)
        return cfg

    def calls(self):
        with open(self.log, encoding="utf-8") as f:
            return [json.loads(line) for line in f]

    def run_build(self, rounds=5, **kw):
        out = []
        code = build.run_build(self.proj, self.config(), PROJECT, rounds=rounds, echo=out.append, **kw)
        return code, "\n".join(out)

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.proj, capture_output=True, text=True).stdout

    def latest(self):
        with open(os.path.join(self.proj, ".tagteam", "build", "latest.json"), encoding="utf-8") as f:
            return json.load(f)

    def test_fail_then_pass(self):
        os.environ["FAKE_TEST_VERDICTS"] = "FAIL,PASS"
        code, out = self.run_build()
        self.assertEqual(code, EXIT_DONE, out)
        calls = self.calls()
        self.assertEqual([c["agent"] for c in calls], ["claude", "codex", "claude", "codex"], out)
        test1, fix, test2 = calls[1]["prompt"], calls[2]["prompt"], calls[3]["prompt"]
        # The tester gets the project and the builder's notes, never the builder's own words.
        self.assertIn(PROJECT, test1)
        self.assertIn("claude notes, round 1", test1)
        self.assertNotIn("BUILDER-ONLY-DETAIL", test1 + test2)
        self.assertIn("claude notes, round 2", test2)
        # The builder gets the tester's report and works on in its own session; so does the tester.
        self.assertIn("Report 1 by codex: found bug B1", fix)
        self.assertEqual(calls[2]["resume"], calls[0]["session"])
        self.assertEqual(calls[3]["resume"], calls[1]["session"])
        st = self.latest()
        self.assertEqual((st["verdicts"], st["phase"]), ([False, True], "done"))
        for name in ("project.md", "notes.md", "report-1.md", "report-2.md", "summary.md", "build.md"):
            self.assertTrue(os.path.isfile(os.path.join(st["dir"], name)), name)
        log = self.git("log", "--format=%s")
        self.assertIn("tagteam build round 1: claude", log)
        self.assertIn("tagteam build round 2: claude", log)
        self.assertNotIn(".tagteam", self.git("ls-files"))
        self.assertIn("passed it in round 2", out)
        lines = build.status_lines(self.proj)
        self.assertIn("codex passed it in round 2", lines[0])
        self.assertIn("round 1: FAIL, round 2: PASS", lines[0])

    def test_round_limit(self):
        os.environ["FAKE_TEST_VERDICTS"] = "FAIL"
        code, out = self.run_build(rounds=2)
        self.assertEqual(code, EXIT_MAX_ITER, out)
        self.assertEqual(len(self.calls()), 4)
        self.assertIn("did not pass it within 2 rounds", out)

    def test_testers_changes_are_put_aside(self):
        os.environ.update(FAKE_TEST_VERDICTS="FAIL,PASS", FAKE_TESTER_STRAY="1")
        code, out = self.run_build()
        self.assertEqual(code, EXIT_DONE, out)
        with open(os.path.join(self.proj, "app.txt"), encoding="utf-8") as f:
            self.assertNotIn("tester was here", f.read())
        self.assertFalse(os.path.exists(os.path.join(self.proj, "tester-fix.txt")))
        self.assertIn("tagteam build round 1: codex's changes", self.git("stash", "list"))
        fix = self.calls()[2]["prompt"]
        self.assertIn("app.txt", fix)
        self.assertIn("tester-fix.txt", fix)
        self.assertIn("git stash", fix)

    def test_commits_stay_inside_the_folder(self):
        """A project folder inside a bigger repository: nothing outside it is committed or stashed."""
        outer = os.path.join(self.tmp, "outer")
        self.proj = os.path.join(outer, "proj")
        os.makedirs(self.proj)
        subprocess.run(["git", "init", "-q"], cwd=outer, check=True)
        with open(os.path.join(outer, "mine.txt"), "w") as f:
            f.write("user work in progress\n")
        os.environ.update(FAKE_TEST_VERDICTS="FAIL,PASS", FAKE_TESTER_STRAY="1")
        code, out = self.run_build()
        self.assertEqual(code, EXIT_DONE, out)
        self.assertTrue(os.path.exists(os.path.join(outer, "mine.txt")))
        self.assertNotIn("mine.txt", self.git("log", "--name-only", "--format="))
        self.assertIn("?? mine.txt", subprocess.run(["git", "status", "--porcelain"], cwd=outer,
                                                    capture_output=True, text=True).stdout)

    def test_needs_two_agents(self):
        cfg = self.config()
        cfg["secondary"] = ""
        with self.assertRaises(ConfigError):
            build.run_build(self.proj, cfg, PROJECT, echo=lambda _: None)
        with self.assertRaises(ConfigError):
            build.agents_for(self.config(), "claude", "claude")

    def test_both_sides_may_run_commands(self):
        c = build.working_cfg({"type": "claude", "args": ["--permission-mode", "acceptEdits"]})
        self.assertEqual(c["args"][-2:], ["--allowedTools", "Bash"])
        mine = ["--allowedTools", "Bash(npm:*)"]
        self.assertEqual(build.working_cfg({"type": "claude", "args": mine})["args"], mine)
        self.assertEqual(build.working_cfg({"type": "codex", "args": ["--sandbox", "workspace-write"]})["args"],
                         ["--sandbox", "workspace-write"])

    def test_verdict(self):
        self.assertTrue(build.verdict("...\nVERDICT: **PASS**"))
        self.assertFalse(build.verdict("VERDICT: PASS\nlater\nVERDICT: FAIL"))
        self.assertIsNone(build.verdict("no verdict here"))

    def test_cli_needs_a_project(self):
        r = subprocess.run([sys.executable, "-m", "tagteam", "build-together", "-C", self.proj],
                           capture_output=True, text=True, env=dict(os.environ, PYTHONPATH=ROOT), timeout=60)
        self.assertEqual(r.returncode, 1)
        self.assertIn("say what to build", r.stderr)


if __name__ == "__main__":
    unittest.main()
