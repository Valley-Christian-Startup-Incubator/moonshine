"""Train/eval grading methods: exact final answer (strict data) vs Teacher rubric (quality/off data).
Fake Teacher, no Ollama. Run: python -m unittest tests/test_grading_modes.py"""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
import train_eval as te  # noqa: E402

MATH = ["Area = 6 * 4 = 24.\nFinal Answer: 24", "So x = 3.\nFinal Answer: B) 3", "\\boxed{7}"]
COACH = ["Great question! Start by breathing slowly and naming what you feel.",
         "Try breaking the essay into three parts: claim, evidence, and why it matters.",
         "It is normal to feel nervous before a game. Focus on your first touch."]


def fake_chat(replies, calls=None):
    it = iter(replies)

    def chat(model, messages, **kw):
        if calls is not None:
            calls.append({"model": model, "messages": messages, **kw})
        return {"message": {"content": next(it)}}
    return chat


class Decide(unittest.TestCase):
    def test_final_answer_share(self):
        self.assertEqual(te.final_answer_share(MATH), 1.0)
        self.assertEqual(te.final_answer_share(COACH), 0.0)
        self.assertIsNone(te.final_answer_share([]))

    def test_order(self):
        # explicit param beats everything
        self.assertEqual(te.decide_grading("rubric", "strict", None, MATH)["method"], "rubric")
        # dataset metadata beats the source job and auto-detect
        g = te.decide_grading(None, "quality", {"job": "J", "mode": "strict"}, MATH)
        self.assertEqual((g["method"], g["source"], g["check_mode"]), ("rubric", "dataset", "quality"))
        self.assertEqual(te.decide_grading(None, "strict", None, COACH)["method"], "exact")
        # source generate job
        g = te.decide_grading(None, None, {"job": "J1", "mode": "off", "via": "upload"}, MATH)
        self.assertEqual((g["method"], g["source"], g["source_job"]), ("rubric", "source_job", "J1"))
        # auto-detect
        self.assertEqual(te.decide_grading(None, None, None, COACH)["method"], "rubric")
        self.assertEqual(te.decide_grading(None, None, None, MATH)["method"], "exact")
        self.assertEqual(te.decide_grading(None, None, None, MATH[:1] + COACH)["method"], "rubric")  # 1/4 < 50%

    def test_dataset_check_mode(self):
        d = tempfile.mkdtemp()
        p = os.path.join(d, "x.jsonl")
        with open(p, "w") as f:
            for c in COACH:
                f.write(json.dumps({"prompt": "q" + c[:5], "completion": c, "check_mode": "quality"}) + "\n")
            f.write(json.dumps({"prompt": "z", "completion": "y"}) + "\n")
        self.assertEqual(te.dataset_check_mode(p), "quality")
        with open(p, "w") as f:
            f.write(json.dumps({"prompt": "a", "completion": "b"}) + "\n")
        self.assertIsNone(te.dataset_check_mode(p))


class Rubric(unittest.TestCase):
    row = {"prompt": "I'm nervous about my game tomorrow.", "completion": COACH[2]}

    def test_pass_fail_and_cheap_call(self):
        calls = []
        chat = fake_chat(['{"pass": true, "score": 5, "explanation": "warm and specific"}',
                          '```json\n{"pass": false, "score": 2, "explanation": "off topic"}\n```'], calls)
        g1 = te.rubric_grade("teacher", self.row, "Focus on breathing and your first touch.", "Be kind.", chat=chat)
        g2 = te.rubric_grade("teacher", self.row, "Cars need oil changes.", "Be kind.", chat=chat)
        self.assertEqual((g1["correct"], g1["reasoning_score"], g1["rubric"]), (True, 5, True))
        self.assertEqual((g2["correct"], g2["reasoning_score"]), (False, 2))
        self.assertFalse(calls[0]["think"])
        self.assertLessEqual(calls[0]["num_predict"], 150)
        self.assertIn("Be kind.", calls[0]["messages"][0]["content"])
        self.assertIn("REFERENCE ANSWER", calls[0]["messages"][1]["content"])

    def test_pass_follows_score(self):
        g = te.rubric_grade("t", self.row, "ok", None, chat=fake_chat(['{"pass": true, "score": 3, "explanation": "meh"}']))
        self.assertFalse(g["correct"])
        self.assertTrue(g["pass_disagreed"])
        self.assertIn(te.RUBRIC_NO_RULES, te.rubric_message(self.row, "a", None)[1])

    def test_retry_then_fail(self):
        with mock.patch.object(te.time, "sleep"):
            g = te.rubric_grade("t", self.row, "a", None, chat=fake_chat(["nonsense", "{}", "still bad"]))
        self.assertIsNone(g)


class JobFlow(unittest.TestCase):
    """grading() and phase_report() on a fake job directory."""

    def make_job(self, completions, grades_exist=False, params=None):
        root = tempfile.mkdtemp()
        rd = os.path.join(root, "results", "T")
        os.makedirs(os.path.join(rd, "data"))
        os.makedirs(os.path.join(rd, "eval"))
        with open(os.path.join(rd, "data", "valid.jsonl"), "w") as f:
            for i, c in enumerate(completions):
                f.write(json.dumps({"prompt": f"q{i}", "completion": c}) + "\n")
        if grades_exist:
            open(os.path.join(rd, "eval", "grades_base.jsonl"), "w").close()
        j = te.Job.__new__(te.Job)
        j.id, j.rd = "T", rd
        j.meta, j.p = {"inputFile": os.path.join(rd, "data", "valid.jsonl"), "ownerName": "Test"}, dict(params or {})
        j.state_path = os.path.join(rd, "state.json")
        j.state = {"done_phases": [], "rates": {}}
        j.data_dir, j.eval_dir = os.path.join(rd, "data"), os.path.join(rd, "eval")
        j.student = "qwen3-0.6b"
        j.model_path = "x"
        j.prog = te.Job._no_progress()
        return j, root

    def test_grading_decisions(self):
        with mock.patch.object(te, "match_generate_job", return_value=None):
            j, _ = self.make_job(COACH)
            self.assertEqual(j.grading()["method"], "rubric")
            self.assertEqual(j.state["grading"]["label"], "Answer quality (Teacher-graded)")
            j, _ = self.make_job(COACH, grades_exist=True)   # old job with no info keeps exact grading
            self.assertEqual(j.grading()["source"], "legacy")
            self.assertEqual(j.grading()["method"], "exact")
            j, _ = self.make_job(MATH)
            self.assertEqual(j.grading()["method"], "exact")

    def test_source_job_param(self):
        with mock.patch.object(te, "match_generate_job", return_value=None), \
                mock.patch.object(te, "generate_job_mode", return_value=None):
            j, _ = self.make_job(MATH, params={"SOURCE_JOB": "G1", "SOURCE_CHECK_MODE": "quality"})
            g = j.grading()
            self.assertEqual((g["method"], g["source"], g["source_job"]), ("rubric", "source_job", "G1"))

    def test_rubric_report(self):
        with mock.patch.object(te, "match_generate_job", return_value=None), \
                mock.patch.object(te, "program_rules", return_value="Be kind."), \
                mock.patch.object(te.mc, "STUDENTS", {"qwen3-0.6b": {"label": "Qwen3 0.6B"}}):
            j, _ = self.make_job(COACH)
            j.grading()
            j.state["teacher"] = "t"
            for w, scores in (("base", [2, 4, 1]), ("trained", [5, 4, 3])):
                with open(os.path.join(j.eval_dir, f"answers_{w}.jsonl"), "w") as f:
                    for i in range(3):
                        f.write(json.dumps({"i": i, "answer": "a"}) + "\n")
                with mock.patch.object(te, "rubric_grade", side_effect=[
                        {"correct": s >= 4, "reasoning_score": s, "rubric": True, "explanation": ""} for s in scores]):
                    j.phase_grade = te.Job.phase_grade.__get__(j)
                    j.grounding = lambda rows: [None] * len(rows)
                    j.all_docs = lambda rows: [None] * len(rows)
                    j.update = lambda *a, **k: None
                    j.phase_grade(w)
            j.phase_report()
            rep = json.load(open(os.path.join(j.rd, "eval_report.json")))
            self.assertEqual(rep["grading"]["method"], "rubric")
            self.assertAlmostEqual(rep["untrained"]["accuracy"], 1 / 3, places=3)
            self.assertAlmostEqual(rep["trained"]["accuracy"], 2 / 3, places=3)
            self.assertEqual(rep["trained"]["metric"], "rubric")
            md = open(os.path.join(j.rd, "eval_report.md")).read()
            self.assertIn("Answer quality (Teacher-graded) (pass rate)", md)
            self.assertNotIn("Accuracy (final answer correct)", md)


if __name__ == "__main__":
    unittest.main()
