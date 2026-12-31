"""The pet window draws every bar and every tooltip. Opens the real window for a moment (hidden at
once); skipped where there is no screen."""

import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tagteam import pet  # noqa: E402


class PetWindow(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tagteam-petwin-")
        self.saved = os.environ.get("TAGTEAM_HOME")
        os.environ["TAGTEAM_HOME"] = os.path.join(self.tmp, "home")
        ok, why = pet.check_available()
        if not ok:
            self.skipTest(why)
        try:
            self.p = pet.Pet()
        except Exception as e:  # e.g. a display that refuses connections
            self.skipTest(f"no window here: {e}")
        self.p.root.withdraw()

    def tearDown(self):
        try:
            self.p.root.destroy()
        except Exception:
            pass
        if self.saved is None:
            os.environ.pop("TAGTEAM_HOME", None)
        else:
            os.environ["TAGTEAM_HOME"] = self.saved
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_every_bar_and_tip_draws(self):
        item = {"kind": "build", "folder": "app", "title": "A CSV tool", "state": "working",
                "color": pet.agent_color("codex"), "agent": "codex", "text": "Codex: testing (round 2)",
                "usage": "codex 3%", "usage_list": [("codex", 3.0)]}
        for view in ({k: [] for k, _ in pet.KIND_LABELS},
                     {k: [dict(item, kind=k)] for k, _ in pet.KIND_LABELS}):
            self.p.view = view
            self.p.draw_info()
            for kind, _ in pet.KIND_LABELS:
                self.p.show_tip(kind)
        labels = {self.p.cv.itemcget(i, "text") for i in self.p.cv.find_withtag("info")
                  if self.p.cv.type(i) == "text"}
        for _, label in pet.KIND_LABELS:
            self.assertIn(label, labels)

    def test_every_bar_fits_in_the_window(self):
        last = self.p.row_top(len(pet.KIND_LABELS) - 1) + self.p.ROW_H
        self.assertLessEqual(last, self.p.H)


if __name__ == "__main__":
    unittest.main()
