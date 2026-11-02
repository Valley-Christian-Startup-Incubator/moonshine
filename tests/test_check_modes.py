"""CHECK_MODE: strict default, quality rubric judge (mocked Teacher), off keeps all. Run: python -m unittest tests/test_check_modes.py"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
import gen_questions as gq  # noqa: E402


class CheckModes(unittest.TestCase):
    def test_mode_default(self):
        self.assertEqual(gq.check_mode(None), "strict")
        self.assertEqual(gq.check_mode("bogus"), "strict")
        self.assertEqual(gq.check_mode("Quality"), "quality")

    def test_quality_verdicts(self):
        d = tempfile.mkdtemp()
        c = gq.QualityChecker("t", d, "quality", "Be kind. Never give medical advice.")
        replies = iter(["KEEP", "DROP unsafe: medical dosing", "DROP off-topic: about cars", "DROP rules: gave a diagnosis",
                        "DROP poor: incoherent", "something odd"])
        c._chat = lambda *a, **k: next(replies)
        items = [{"prompt": f"p{i}", "completion": "c"} for i in range(6)]
        kept = c.check_batch(items, None, {"batch": 1})
        self.assertEqual(len(kept), 2)  # KEEP + unparseable
        self.assertEqual(c.s["reasons"], {"quality_unsafe": 1, "quality_off_topic": 1, "quality_rules": 1, "quality_poor": 1})
        self.assertEqual(c.summary(6, 2)["mode"], "quality")
        self.assertTrue(os.path.exists(c.rej_path))

    def test_off_keeps_all(self):
        c = gq.QualityChecker("t", tempfile.mkdtemp(), "off", "")
        c._chat = lambda *a, **k: self.fail("off mode must not call the Teacher")
        kept = c.check_batch([{"prompt": "a", "completion": "b"}] * 3, None, {})
        self.assertEqual(len(kept), 3)
        self.assertEqual(c.summary(3, 3)["mode"], "off")

    def test_strict_summary_mode(self):
        self.assertEqual(gq.AnswerChecker("t", tempfile.mkdtemp()).summary(1, 0)["mode"], "strict")

    def test_rules_excerpt(self):
        p = "PROMPT\nROLE\n- coach\n\nNOTATION\n" + "x " * 5000 + "\n\nSCOPE AND EXCLUSIONS\n- never unsafe\n"
        ex = gq.rules_excerpt(p, 500)
        self.assertIn("never unsafe", ex)
        self.assertNotIn("x x x", ex)


if __name__ == "__main__":
    unittest.main()
