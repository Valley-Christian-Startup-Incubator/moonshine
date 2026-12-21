"""Auto-pause heuristics for scripts/queue_runner.py.

All Ollama (/api/ps) and process-list (ps) access is mocked and DISTILL_HOME
points at a temp dir, so no real processes or services are touched.

Run: python3 -m unittest tests/test_queue_runner_autopause.py
"""
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from contextlib import contextmanager
from types import SimpleNamespace
from unittest import mock

_DISTILL_HOME = tempfile.mkdtemp(prefix="moonshine-autopause-test-")
os.environ["DISTILL_HOME"] = _DISTILL_HOME
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

import moonshine_common as mc  # noqa: E402
import queue_runner as qr  # noqa: E402

TEACHER = "muse-glimmer-1.5:latest"
GB = 1024 ** 3


class _FakeResponse(object):
    def __init__(self, body):
        self._body = body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return self._body


def _model(name, size_gb, size_vram_gb="same", **extra):
    """An /api/ps model entry. By default size_vram == size."""
    model = {"name": name, "size": int(round(size_gb * GB))}
    if size_vram_gb == "same":
        model["size_vram"] = int(round(size_gb * GB))
    elif size_vram_gb is not None:
        model["size_vram"] = int(round(size_vram_gb * GB))
    model.update(extra)
    return model


class AutoPauseTestCase(unittest.TestCase):
    def setUp(self):
        self.assertEqual(mc.DISTILL_HOME, _DISTILL_HOME)
        for d in (mc.JOBS_DIR, mc.RESULTS_DIR, mc.QUEUE_DIR):
            shutil.rmtree(d, ignore_errors=True)
            os.makedirs(d, exist_ok=True)
        self._saved_teacher = os.environ.pop("TEACHER_MODEL", None)
        self._counter = 0

    def tearDown(self):
        if self._saved_teacher is not None:
            os.environ["TEACHER_MODEL"] = self._saved_teacher

    # ---------------------------------------------------------- helpers
    def _write_job(self, job_type="train", phase=None, teacher=None,
                   state_teacher=None, job_id=None):
        self._counter += 1
        job_id = job_id or "job-%d" % self._counter
        meta = {"version": 2, "type": job_type,
                "submittedAt": "2026-01-01T00:00:00+00:00"}
        if teacher:
            meta["teacher"] = teacher
        mc.write_json_atomic(os.path.join(mc.JOBS_DIR, job_id, "meta.json"), meta)
        if state_teacher:
            mc.write_json_atomic(os.path.join(mc.RESULTS_DIR, job_id, "state.json"),
                                 {"teacher": state_teacher})
        if phase is not None:
            mc.write_json_atomic(os.path.join(mc.RESULTS_DIR, job_id, "progress.json"),
                                 {"phase": phase, "done": 0, "total": 1})
        return job_id

    def _make_urlopen(self, models=None, fail=False, invalid=False, calls=None):
        def fake(url, timeout=None, **kwargs):
            if calls is not None:
                calls.append((url, timeout))
            if fail:
                raise OSError("connection refused")
            if not str(url).endswith("/api/ps"):
                raise OSError("unexpected URL: %s" % url)
            if invalid:
                return _FakeResponse(b"not json {")
            return _FakeResponse(json.dumps({"models": models or []}).encode())
        return fake

    def _make_ps_run(self, ps_output):
        def fake(cmd, **kwargs):
            if not cmd or cmd[0] != "ps":
                raise OSError("unexpected command: %r" % (cmd,))
            return SimpleNamespace(stdout=ps_output)
        return fake

    @contextmanager
    def _mocked(self, models=None, ps_output="", fail=False, invalid=False, calls=None):
        with mock.patch.object(qr.urllib.request, "urlopen",
                               self._make_urlopen(models, fail=fail, invalid=invalid,
                                                  calls=calls)), \
             mock.patch.object(qr.subprocess, "run", self._make_ps_run(ps_output)):
            yield

    def _triggers(self, job_id, job_type, models=None, ps_output="", **kwargs):
        with self._mocked(models=models, ps_output=ps_output, **kwargs):
            return qr.active_triggers(job_type, job_id=job_id)


class OllamaMemTriggerTests(AutoPauseTestCase):
    def test_threshold_and_timeout_constants(self):
        self.assertEqual(qr.OLLAMA_MEM_THRESHOLD_BYTES, 8 * 1024 ** 3)
        self.assertGreaterEqual(qr.OLLAMA_PS_TIMEOUT_SEC, 2)
        self.assertLessEqual(qr.OLLAMA_PS_TIMEOUT_SEC, 3)

    def test_non_ollama_phase_large_model_pauses(self):
        for phase in ("train", "gguf", "register"):
            with self.subTest(phase=phase):
                job_id = self._write_job("train", phase=phase, teacher=TEACHER)
                reasons = self._triggers(job_id, "train",
                                         models=[_model(TEACHER, 19.0)])
                self.assertIn("ollama_mem", reasons)

    def test_non_ollama_phase_small_models_do_not_pause(self):
        cases = [
            ("pinned watchdog", [_model("qwen3:0.6b", 0.5,
                                        expires_at="2319-01-01T00:00:00Z")]),
            ("one student", [_model("qwen3-4b:latest", 3.4)]),
            ("student + watchdog", [_model("qwen3-4b:latest", 3.4),
                                    _model("qwen3:0.6b", 0.5)]),
        ]
        for label, models in cases:
            with self.subTest(label=label):
                job_id = self._write_job("train", phase="train")
                self.assertNotIn("ollama_mem", self._triggers(job_id, "train", models=models))

    def test_non_ollama_phase_sum_over_threshold_pauses(self):
        job_id = self._write_job("train", phase="loss")
        models = [_model("a:latest", 5.0), _model("b:latest", 5.0)]
        self.assertIn("ollama_mem", self._triggers(job_id, "train", models=models))

    def test_generate_only_teacher_does_not_pause(self):
        job_id = self._write_job("generate", phase="generate", teacher=TEACHER)
        reasons = self._triggers(job_id, "generate", models=[_model(TEACHER, 19.0)])
        self.assertNotIn("ollama_mem", reasons)

    def test_generate_teacher_plus_other_large_pauses(self):
        job_id = self._write_job("generate", phase="generate", teacher=TEACHER)
        models = [_model(TEACHER, 19.0), _model("qwen4-64k:latest", 35.0)]
        self.assertIn("ollama_mem", self._triggers(job_id, "generate", models=models))

    def test_train_grade_phases_only_teacher_does_not_pause(self):
        for phase in ("grade_base", "grade_trained", "advice"):
            with self.subTest(phase=phase):
                job_id = self._write_job("train", phase=phase, state_teacher=TEACHER)
                reasons = self._triggers(job_id, "train", models=[_model(TEACHER, 19.0)])
                self.assertNotIn("ollama_mem", reasons)

    def test_train_grade_phase_teacher_plus_other_pauses(self):
        job_id = self._write_job("train", phase="grade_base", state_teacher=TEACHER)
        models = [_model(TEACHER, 19.0), _model("qwen4-64k:latest", 35.0)]
        self.assertIn("ollama_mem", self._triggers(job_id, "train", models=models))

    def test_train_advice_phase_teacher_plus_other_pauses(self):
        job_id = self._write_job("train", phase="advice", state_teacher=TEACHER)
        models = [_model(TEACHER, 19.0), _model("qwen4-64k:latest", 35.0)]
        self.assertIn("ollama_mem", self._triggers(job_id, "train", models=models))

    def test_teacher_matched_with_or_without_latest_tag(self):
        cases = [
            ("teacher bare, model tagged", "muse-glimmer-1.5", TEACHER),
            ("teacher tagged, model bare", TEACHER, "muse-glimmer-1.5"),
        ]
        for label, teacher, model_name in cases:
            with self.subTest(label=label):
                job_id = self._write_job("generate", phase="generate", teacher=teacher)
                reasons = self._triggers(job_id, "generate",
                                         models=[_model(model_name, 19.0)])
                self.assertNotIn("ollama_mem", reasons)

    def test_missing_progress_treated_as_non_ollama_phase(self):
        job_id = self._write_job("train", phase=None, state_teacher=TEACHER)
        self.assertIn("ollama_mem",
                      self._triggers(job_id, "train", models=[_model(TEACHER, 19.0)]))

    def test_size_vram_preferred_over_size(self):
        cases = [
            ("vram 19, size 1", _model("big:latest", 1.0, size_vram_gb=19.0), True),
            ("vram 1, size 19", _model("big:latest", 19.0, size_vram_gb=1.0), False),
            ("vram 0 falls back to size", _model("big:latest", 19.0, size_vram_gb=0), True),
        ]
        for label, model, expected in cases:
            with self.subTest(label=label):
                job_id = self._write_job("train", phase="train")
                self.assertEqual(expected,
                                 "ollama_mem" in self._triggers(job_id, "train", models=[model]))

    def test_api_ps_unreachable_fails_open(self):
        job_id = self._write_job("train", phase="train")
        self.assertEqual([], self._triggers(job_id, "train", fail=True))

    def test_api_ps_invalid_json_fails_open(self):
        job_id = self._write_job("train", phase="train")
        self.assertEqual([], self._triggers(job_id, "train", invalid=True))

    def test_api_ps_url_and_timeout(self):
        calls = []
        job_id = self._write_job("train", phase="train")
        self._triggers(job_id, "train", models=[], calls=calls)
        self.assertTrue(calls)
        self.assertTrue(all(url.endswith("/api/ps") for url, _ in calls))
        self.assertTrue(all(2 <= timeout <= 3 for _, timeout in calls))

    def test_ollama_mem_detail_reports_counted_models(self):
        job_id = self._write_job("train", phase="gguf")
        with self._mocked(models=[_model(TEACHER, 19.0)]):
            busy, counted = qr._ollama_mem_detail(job_type="train", job_id=job_id)
        self.assertTrue(busy)
        self.assertEqual([TEACHER], [entry["model"] for entry in counted])
        self.assertAlmostEqual(19.0, counted[0]["gb"], places=6)


class OpencodeTriggerTests(AutoPauseTestCase):
    def test_opencode_run_pauses(self):
        job_id = self._write_job("train", phase="train")
        reasons = self._triggers(job_id, "train", models=[],
                                 ps_output="  4242 /usr/local/bin/opencode run hello\n")
        self.assertIn("opencode", reasons)

    def test_opencode_serve_service_does_not_pause(self):
        job_id = self._write_job("train", phase="train")
        reasons = self._triggers(job_id, "train", models=[],
                                 ps_output="  4242 opencode serve --service\n")
        self.assertNotIn("opencode", reasons)

    def test_opencode_pty_daemon_does_not_pause(self):
        job_id = self._write_job("train", phase="train")
        reasons = self._triggers(job_id, "train", models=[],
                                 ps_output="  4242 /usr/local/bin/opencode-pty --port 1234\n")
        self.assertNotIn("opencode", reasons)

    def test_opencode_check_fails_open_when_ps_fails(self):
        with mock.patch.object(qr.subprocess, "run", side_effect=OSError("ps failed")):
            self.assertFalse(qr._opencode_check())


class RunnerAutoPauseTests(AutoPauseTestCase):
    def _runner_for(self, job_id, job_type="train"):
        runner = qr.Runner()
        runner.cur = job_id
        runner.cur_type = job_type
        runner.proc = SimpleNamespace(pid=987654)
        runner.stop_reason = None
        runner._job_started_at = time.time() - 100
        runner._last_auto_check = 0.0
        runner._ollama_mem_streak = 0
        return runner

    def test_ollama_mem_debounced_two_samples(self):
        job_id = self._write_job("train", phase="train")
        runner = self._runner_for(job_id)
        with self._mocked(models=[_model(TEACHER, 19.0)]):
            with mock.patch.object(runner, "signal_stop") as stop:
                runner.check_auto_pause()
                stop.assert_not_called()
                self.assertEqual(1, runner._ollama_mem_streak)
                runner._last_auto_check = 0.0
                runner.check_auto_pause()
                stop.assert_called_once_with("pause")
        st = qr.read_status(job_id)
        self.assertTrue(st.get("auto_paused"))
        self.assertEqual("ollama_mem", st.get("auto_pause_reason"))

    def test_opencode_pauses_immediately(self):
        job_id = self._write_job("train", phase="train")
        runner = self._runner_for(job_id)
        with self._mocked(models=[], ps_output="  4242 opencode run hello\n"):
            with mock.patch.object(runner, "signal_stop") as stop:
                runner.check_auto_pause()
                stop.assert_called_once_with("pause")

    def test_start_grace_blocks_check(self):
        job_id = self._write_job("train", phase="train")
        runner = self._runner_for(job_id)
        runner._job_started_at = time.time()
        with self._mocked(models=[_model(TEACHER, 19.0)]):
            with mock.patch.object(runner, "signal_stop") as stop:
                runner.check_auto_pause()
                stop.assert_not_called()
        self.assertEqual(0.0, runner._last_auto_check)

    def test_manual_pause_never_auto_resumes(self):
        runner = qr.Runner()
        runner._clear_since["job-x"] = time.time() - 1000
        jobs = [("job-x", {"type": "train"},
                 {"status": "paused", "auto_paused": False})]
        self.assertFalse(runner._maybe_auto_resume(jobs))

    def test_auto_resume_after_clear_period(self):
        runner = qr.Runner()
        runner._clear_since["job-x"] = time.time() - qr.AUTO_RESUME_CLEAR_SEC - 1
        jobs = [("job-x", {"type": "train"},
                 {"status": "paused", "auto_paused": True})]
        with mock.patch.object(qr.Runner, "active_triggers", return_value=[]):
            self.assertTrue(runner._maybe_auto_resume(jobs))
        st = qr.read_status("job-x")
        self.assertEqual("queued", st.get("status"))
        self.assertFalse(st.get("auto_paused"))

    def test_auto_resume_blocked_while_trigger_active(self):
        runner = qr.Runner()
        runner._clear_since["job-x"] = time.time() - qr.AUTO_RESUME_CLEAR_SEC - 1
        jobs = [("job-x", {"type": "train"},
                 {"status": "paused", "auto_paused": True})]
        with mock.patch.object(qr.Runner, "active_triggers", return_value=["ollama_mem"]):
            self.assertFalse(runner._maybe_auto_resume(jobs))
        self.assertNotIn("job-x", runner._clear_since)


if __name__ == "__main__":
    unittest.main()
