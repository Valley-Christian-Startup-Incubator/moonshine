#!/usr/bin/env python3
"""Moonshine queue runner (launchd: com.distill.queue).

One job at a time, first in first out. The web app never starts processes;
it writes jobs/<id>/meta.json + results/<id>/status.json {"status":"queued"}
and drops control requests in queue/control/<id>.json:
  {"action": "pause" | "resume" | "cancel" | "purge"}

Rules:
- If a job is RUNNING, nothing else starts.
- If any job is PAUSED, the whole queue waits until it is resumed or cancelled.
- PAUSE sends SIGTERM to the job's process group; the job saves progress at a
  safe point and exits with code 75 -> status "paused".
- RESUME puts the paused job back at the head of the queue; it restarts from
  its saved progress.
- CANCEL stops (if running) and marks "cancelled"; the job leaves the queue.
- PURGE = cancel + delete the job's files and the Ollama models it registered
  (used when an admin deletes a user).
This runner is the ONLY writer of status.json for v2 jobs.

GGUF exports ("Build Ollama download" on a finished train job): the web app
drops queue/gguf-requests/<id>.json; the runner starts scripts/export_gguf.py
in the background (one export at a time, independent of the job queue). The
export reports progress in results/<id>/gguf_status.json.
"""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import moonshine_common as mc  # noqa: E402

SCRIPTS = os.path.dirname(os.path.abspath(__file__))
PY = sys.executable
POLL = 1.5
STOP_GRACE_SEC = 90
AUTO_PAUSE_CHECK_SEC = 6
AUTO_PAUSE_START_GRACE_SEC = 6
OLLAMA_MEM_REQUIRED_SAMPLES = 2
OLLAMA_MEM_THRESHOLD_BYTES = 8 * 1024 ** 3
OLLAMA_PS_TIMEOUT_SEC = 3
OLLAMA_USING_TRAIN_PHASES = {"grade_base", "grade_trained", "advice"}
AUTO_RESUME_CLEAR_SEC = 180
TERMINAL = {"completed", "failed", "cancelled"}
JOB_SCRIPTS = {"generate": "gen_questions.py", "train": "train_eval.py"}
GGUF_REQ_DIR = os.path.join(mc.QUEUE_DIR, "gguf-requests")


def status_path(job_id):
    return os.path.join(mc.RESULTS_DIR, job_id, "status.json")


def read_status(job_id):
    return mc.read_json(status_path(job_id), {}) or {}


def write_status(job_id, **fields):
    st = read_status(job_id)
    st.update(fields)
    st["updated_at"] = mc.now_iso()
    mc.write_json_atomic(status_path(job_id), st)
    return st


def v2_jobs():
    out = []
    try:
        ids = os.listdir(mc.JOBS_DIR)
    except OSError:
        return out
    for jid in ids:
        meta = mc.read_json(os.path.join(mc.JOBS_DIR, jid, "meta.json"))
        if not meta or meta.get("version") != 2 or meta.get("type") not in JOB_SCRIPTS:
            continue
        out.append((jid, meta, read_status(jid)))
    return out


def pid_alive(pid):
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # zombie check
    try:
        out = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
        return bool(out) and not out.startswith("Z")
    except Exception:  # noqa: BLE001
        return True


def dagu_busy() -> bool:
    """Avoid overlapping with legacy jobs that the old UI submitted straight to Dagu."""
    env = mc.load_env_file()
    base = env.get("DAGU_BASE_URL", "http://127.0.0.1:8081")
    import base64
    auth = base64.b64encode(f"{env.get('DAGU_USER', 'admin')}:{env.get('DAGU_PASSWORD', '')}".encode()).decode()
    try:
        for status in (1,):  # 1 = running
            req = urllib.request.Request(f"{base}/api/v2/dag-runs?status={status}", headers={"Authorization": f"Basic {auth}"})
            with urllib.request.urlopen(req, timeout=5) as r:
                if (json.loads(r.read().decode()).get("dagRuns") or []):
                    return True
    except Exception:  # noqa: BLE001
        return False
    return False


def delete_ollama_tag(tag):
    try:
        req = urllib.request.Request(f"{mc.OLLAMA_URL}/api/delete", data=json.dumps({"model": tag}).encode(),
                                     method="DELETE", headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=60).read()
        mc.log(f"Deleted Ollama model {tag}")
    except Exception as e:  # noqa: BLE001
        mc.log(f"Could not delete Ollama model {tag}: {e}")


# ---------------------------------------------------------- auto-pause triggers
# Only two triggers remain: an interactive "opencode run" process, and Ollama
# holding more than OLLAMA_MEM_THRESHOLD_BYTES in loaded models the running
# job does not need itself. Both are fail-open: a failed ps or an unreachable
# / invalid /api/ps response never pauses a job.


def _opencode_check():
    """True only for an interactive ``opencode run`` process.

    The ``opencode serve --service`` daemon, bare ``opencode`` invocations,
    and the ``opencode-pty`` daemon (a different executable) are ignored.
    """
    try:
        out = subprocess.run(["ps", "-axo", "pid=,args="], capture_output=True, text=True, timeout=3).stdout
    except Exception:  # noqa: BLE001
        return False
    for line in (out or "").splitlines():
        tokens = line.split()
        if not tokens:
            continue
        # ps output is "<pid> <args...>"; allow a missing pid defensively.
        idx = 1 if tokens[0].isdigit() and len(tokens) > 1 else 0
        if os.path.basename(tokens[idx]) != "opencode":
            continue
        if idx + 1 < len(tokens) and tokens[idx + 1] == "run":
            return True
    return False


def _normalize_model_name(name):
    """Ollama treats a bare name as ``name:latest``; compare case-insensitively."""
    if not isinstance(name, str) or not name.strip():
        return ""
    name = name.strip()
    if ":" not in name.rsplit("/", 1)[-1]:
        name += ":latest"
    return name.lower()


def _teacher_model_for_job(job_id=None, meta=None, teacher_cache=None):
    """The running job's own teacher, or None if it cannot be determined.

    Order: results/<job_id>/state.json (train_eval records ``teacher`` once
    grading starts), results/<job_id>/progress.json (generate jobs record it
    in ``extra.teacher``), then the job's meta.json, then Moonshine's
    configured TEACHER_MODEL, then mc.pick_teacher() (that env setting, else
    the largest Ollama model). The pick_teacher() fallback is cached per
    job_id: it can hit /api/tags and /api/show, while state.json and
    progress.json are re-read every time so a teacher recorded mid-job
    supersedes it.
    """
    if job_id:
        state = mc.read_json(os.path.join(mc.RESULTS_DIR, job_id, "state.json"), {}) or {}
        teacher = state.get("teacher") if isinstance(state, dict) else None
        if isinstance(teacher, str) and teacher.strip():
            return teacher.strip()
        progress = mc.read_json(os.path.join(mc.RESULTS_DIR, job_id, "progress.json"), {}) or {}
        if isinstance(progress, dict):
            for source in (progress, progress.get("extra")):
                if isinstance(source, dict):
                    teacher = source.get("teacher")
                    if isinstance(teacher, str) and teacher.strip():
                        return teacher.strip()
        if meta is None:
            meta = mc.read_json(os.path.join(mc.JOBS_DIR, job_id, "meta.json"), {}) or {}
    if isinstance(meta, dict):
        for source in (meta, meta.get("params")):
            if isinstance(source, dict):
                for key in ("teacher", "TEACHER_MODEL", "teacher_model", "TEACHER"):
                    value = source.get(key)
                    if isinstance(value, str) and value.strip() and value.strip().lower() != "auto":
                        return value.strip()
    try:
        configured = mc.setting("TEACHER_MODEL")
    except Exception:  # noqa: BLE001
        configured = None
    if isinstance(configured, str) and configured.strip() and configured.strip().lower() != "auto":
        return configured.strip()
    if teacher_cache is not None and job_id and job_id in teacher_cache:
        return teacher_cache[job_id]
    try:
        picked = mc.pick_teacher()
    except Exception:  # noqa: BLE001
        return None
    if isinstance(picked, str) and picked.strip():
        if teacher_cache is not None and job_id:
            teacher_cache[job_id] = picked.strip()
        return picked.strip()
    return None


def _current_phase(job_id):
    """The job's current phase from results/<job_id>/progress.json, or None.

    Missing, unreadable, or malformed progress data yields None, which the
    caller treats as a non-Ollama phase (exclude nothing).
    """
    if not job_id:
        return None
    progress = mc.read_json(os.path.join(mc.RESULTS_DIR, job_id, "progress.json"), {}) or {}
    if isinstance(progress, dict):
        phase = progress.get("phase")
        if isinstance(phase, str) and phase.strip():
            return phase.strip()
    return None


def _is_ollama_using_phase(job_type, phase):
    """True when the job itself is expected to be using Ollama.

    Generate jobs always use the teacher. Train jobs only use Ollama while
    grading (grade_base / grade_trained) and advice; every other phase -- train, loss,
    answer_*, report, fuse, register, gguf, advice, split, or unknown --
    does not, so any loaded model there is someone else's.
    """
    if job_type == "generate":
        return True
    return job_type == "train" and phase in OLLAMA_USING_TRAIN_PHASES


def _fetch_ollama_ps_models():
    """Return the ``models`` list from GET /api/ps, or None on any failure.

    Fail-open: unreachable Ollama, a timeout, invalid JSON, or a payload
    without a list under "models" all return None (caller treats that as
    not busy).
    """
    try:
        with urllib.request.urlopen(
                f"{mc.OLLAMA_URL.rstrip('/')}/api/ps", timeout=OLLAMA_PS_TIMEOUT_SEC) as r:
            payload = json.loads(r.read().decode())
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(payload, dict):
        return None
    models = payload.get("models")
    if not isinstance(models, list):
        return None
    return models


def _as_byte_count(value):
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _model_memory_bytes(model):
    """Memory a loaded model occupies: size_vram if > 0, else size (default 0)."""
    vram = _as_byte_count(model.get("size_vram"))
    if vram is not None and vram > 0:
        return vram
    size = _as_byte_count(model.get("size"))
    return size if size is not None and size > 0 else 0


def _ollama_mem_detail(job_type=None, job_id=None, teacher=None, meta=None, teacher_cache=None):
    """Return (busy, counted) for Ollama memory held by other models.

    ``counted`` is a list of {"model", "bytes", "gb"} dicts for every model
    summed (after teacher exclusion, below). In an Ollama-using phase the
    job's own teacher model is ignored (matched normalized, with or without
    ":latest"); in any other phase nothing is excluded. Busy means the sum
    exceeds OLLAMA_MEM_THRESHOLD_BYTES (8 GiB). An unreachable /api/ps is
    fail-open: (False, []).
    """
    models = _fetch_ollama_ps_models()
    if models is None:
        return False, []
    teacher_norm = ""
    if _is_ollama_using_phase(job_type, _current_phase(job_id) if job_id else None):
        if teacher is None:
            teacher = _teacher_model_for_job(job_id, meta, teacher_cache)
        teacher_norm = _normalize_model_name(teacher) if teacher else ""
    counted = []
    for model in models:
        if not isinstance(model, dict):
            continue
        name = model.get("name") or model.get("model")
        if not isinstance(name, str) or not name.strip():
            continue
        if teacher_norm and _normalize_model_name(name) == teacher_norm:
            continue
        nbytes = _model_memory_bytes(model)
        counted.append({"model": name, "bytes": nbytes, "gb": nbytes / float(1024 ** 3)})
    total = sum(entry["bytes"] for entry in counted)
    if total > OLLAMA_MEM_THRESHOLD_BYTES:
        detail = ", ".join(f"{entry['model']} {entry['gb']:.1f} GB" for entry in counted)
        mc.log(f"ollama_mem detected: {detail} (total {total / float(1024 ** 3):.1f} GB)")
        return True, counted
    return False, counted


def _ollama_mem_check(job_type=None, job_id=None, teacher=None, meta=None, teacher_cache=None):
    return _ollama_mem_detail(job_type=job_type, job_id=job_id, teacher=teacher,
                              meta=meta, teacher_cache=teacher_cache)[0]


def _active_triggers_detail(job_type, job_id=None, teacher_cache=None, meta=None):
    """Return (reasons, ollama_models); ollama_models details an ollama_mem hit."""
    reasons = []
    if _opencode_check():
        reasons.append("opencode")
    busy, ollama_models = _ollama_mem_detail(job_type=job_type, job_id=job_id,
                                             teacher_cache=teacher_cache, meta=meta)
    if busy:
        reasons.append("ollama_mem")
    else:
        ollama_models = []
    return reasons, ollama_models


def _active_triggers(job_type, job_id=None, teacher_cache=None, meta=None):
    return _active_triggers_detail(job_type, job_id=job_id,
                                   teacher_cache=teacher_cache, meta=meta)[0]


def opencode_active():
    return _opencode_check()


def ollama_mem_active(job_id=None, job_type=None, teacher=None, meta=None, teacher_cache=None):
    return _ollama_mem_check(job_type=job_type, job_id=job_id, teacher=teacher,
                             meta=meta, teacher_cache=teacher_cache)


def active_triggers(job_type, job_id=None, teacher_cache=None, meta=None):
    return _active_triggers(job_type, job_id=job_id, teacher_cache=teacher_cache, meta=meta)


class Runner:
    def __init__(self):
        self.proc: subprocess.Popen | None = None
        self.cur: str | None = None
        self.stop_reason: str | None = None  # 'pause' | 'cancel' | 'purge'
        self.stop_sent_at = 0.0
        self.cur_type: str | None = None
        self._last_auto_check = 0.0
        self._job_started_at = 0.0
        self._ollama_mem_streak = 0
        self._teacher_cache: dict = {}
        self._clear_since: dict = {}
        self._start_blocked_key: str | None = None
        os.makedirs(mc.CONTROL_DIR, exist_ok=True)
        os.makedirs(GGUF_REQ_DIR, exist_ok=True)
        self.gguf_proc: subprocess.Popen | None = None

    # ---------------------------------------------------------- auto-pause triggers
    def opencode_active(self):
        return _opencode_check()

    def ollama_mem_active(self, job_id=None, job_type=None, teacher=None, meta=None):
        return _ollama_mem_check(job_type=job_type or self.cur_type, job_id=job_id or self.cur,
                                 teacher=teacher, meta=meta, teacher_cache=self._teacher_cache)

    def active_triggers_detail(self, job_type, job_id=None, meta=None):
        return _active_triggers_detail(job_type, job_id=job_id or self.cur,
                                       teacher_cache=self._teacher_cache, meta=meta)

    def active_triggers(self, job_type, job_id=None, meta=None):
        return self.active_triggers_detail(job_type, job_id=job_id, meta=meta)[0]

    # ---------------------------------------------------------- process control
    def start(self, jid, meta):
        rd = mc.results_dir(jid)
        for stale in ("diagnosis.md", "suggested_retry.json", "exit.json"):
            try:
                os.remove(os.path.join(rd, stale))
            except OSError:
                pass
        log = open(os.path.join(rd, "log.txt"), "a")
        st = read_status(jid)
        attempt = int(st.get("attempts", 0)) + 1
        log.write(f"\n===== {mc.now_iso()} start attempt {attempt} ({'resume' if attempt > 1 else 'fresh'}) =====\n")
        log.flush()
        env = {**os.environ, "DISTILL_HOME": mc.DISTILL_HOME, "PYTHONUNBUFFERED": "1",
               "PATH": f"{os.path.dirname(PY)}:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"}
        cmd = ["/usr/bin/nice", "-n", "19", "/usr/sbin/taskpolicy", "-b", PY,
               os.path.join(SCRIPTS, JOB_SCRIPTS[meta["type"]]), "--job-id", jid]
        self.proc = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                     cwd=rd, env=env, start_new_session=True)
        log.close()
        self.cur, self.stop_reason, self.cur_type = jid, None, meta["type"]
        # First auto-pause check only after the start grace: seed the throttle
        # with now (check_auto_pause also enforces _job_started_at explicitly).
        self._job_started_at = time.time()
        self._last_auto_check = self._job_started_at
        self._ollama_mem_streak = 0
        self._teacher_cache.pop(jid, None)
        self._clear_since.pop(jid, None)
        self._start_blocked_key = None
        write_status(jid, status="running", pid=self.proc.pid, attempts=attempt,
                     started_at=st.get("started_at") or mc.now_iso(), last_started_at=mc.now_iso(),
                     error=None, pause_requested=False)
        mc.log(f"Started {meta['type']} job {jid} (pid {self.proc.pid}, attempt {attempt})")

    def signal_stop(self, reason):
        if not self.proc:
            return
        self.stop_reason = reason
        self.stop_sent_at = time.time()
        try:
            os.killpg(self.proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        write_status(self.cur, stopping=reason)
        mc.log(f"Sent stop ({reason}) to job {self.cur}")

    def reap(self):
        """Check the running child; handle exit."""
        if not self.proc:
            return
        rc = self.proc.poll()
        if rc is None:
            if self.stop_reason and time.time() - self.stop_sent_at > STOP_GRACE_SEC:
                mc.log(f"Job {self.cur} ignored SIGTERM for {STOP_GRACE_SEC}s; killing")
                try:
                    os.killpg(self.proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            return
        jid, reason = self.cur, self.stop_reason
        # make sure stray children (mlx_lm.lora etc.) are gone
        try:
            os.killpg(self.proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        self.proc, self.cur, self.stop_reason, self.cur_type = None, None, None, None
        self.finish(jid, rc, reason)

    def finish(self, jid, rc, reason):
        ex = mc.read_json(os.path.join(mc.RESULTS_DIR, jid, "exit.json"), {}) or {}
        common = {"pid": None, "stopping": None, "exit_code": rc}
        # rc 0 means the job finished on its own; a pause stop in flight must not
        # overwrite a successful completion (the job would be re-run after resume).
        if reason == "pause" and rc != 0:
            self._clear_since.pop(jid, None)
            prev = read_status(jid)
            if prev.get("auto_paused") is True:
                write_status(jid, status="paused", paused_at=mc.now_iso(), auto_paused=True,
                             auto_pause_reason=prev.get("auto_pause_reason"), **common)
            else:
                write_status(jid, status="paused", paused_at=mc.now_iso(), auto_paused=False,
                             auto_pause_reason=None, **common)
            mc.log(f"Job {jid} paused (exit {rc})")
        elif reason in ("cancel", "purge"):
            write_status(jid, status="cancelled", completed_at=mc.now_iso(), **common)
            mc.log(f"Job {jid} cancelled")
            if reason == "purge":
                self.purge_files(jid)
        elif rc == 0:
            out = self.output_path(jid)
            write_status(jid, status="completed", completed_at=mc.now_iso(), output_path=out, **common)
            mc.log(f"Job {jid} completed")
        else:
            err = ex.get("reason") or f"exit code {rc}"
            write_status(jid, status="failed", completed_at=mc.now_iso(), error=err, **common)
            mc.log(f"Job {jid} failed: {err}")
            self.diagnose_async(jid)

    @staticmethod
    def output_path(jid):
        rd = os.path.join(mc.RESULTS_DIR, jid)
        for name in ("eval_report.md", "output.jsonl"):
            if os.path.exists(os.path.join(rd, name)):
                return os.path.join(rd, name)
        return None

    @staticmethod
    def diagnose_async(jid):
        script = os.path.join(SCRIPTS, "diagnose_job.py")
        if not os.path.exists(script):
            return

        def go():
            try:
                subprocess.run([PY, script, "--job-id", jid], timeout=180, capture_output=True,
                               env={**os.environ, "DISTILL_HOME": mc.DISTILL_HOME})
            except Exception as e:  # noqa: BLE001
                mc.log(f"diagnosis for {jid} failed: {e}")
        threading.Thread(target=go, daemon=True).start()

    @staticmethod
    def purge_files(jid):
        reg = mc.read_json(mc.OLLAMA_REGISTRY, []) or []
        keep = []
        for r in reg:
            if r.get("jobId") == jid:
                delete_ollama_tag(r["tag"])
            else:
                keep.append(r)
        mc.write_json_atomic(mc.OLLAMA_REGISTRY, keep)
        for d in (os.path.join(mc.JOBS_DIR, jid), os.path.join(mc.RESULTS_DIR, jid)):
            shutil.rmtree(d, ignore_errors=True)
        mc.log(f"Purged job {jid}")

    # ---------------------------------------------------------- control requests
    def handle_controls(self):
        try:
            files = sorted(os.listdir(mc.CONTROL_DIR))
        except OSError:
            return
        for fn in files:
            if not fn.endswith(".json"):
                continue
            path = os.path.join(mc.CONTROL_DIR, fn)
            req = mc.read_json(path, {}) or {}
            jid, action = fn[:-5], req.get("action")
            try:
                os.remove(path)
            except OSError:
                pass
            st = read_status(jid).get("status")
            mc.log(f"Control: {action} {jid} (status {st})")
            if action == "pause":
                if self.cur == jid and self.proc:
                    self._clear_since.pop(jid, None)
                    write_status(jid, pause_requested=True, auto_paused=False, auto_pause_reason=None)
                    self.signal_stop("pause")
            elif action == "resume":
                # paused -> continue; failed -> retry in place from saved progress
                if st in ("paused", "failed") and self.cur != jid:
                    self._clear_since.pop(jid, None)
                    write_status(jid, status="queued", resumed_at=mc.now_iso(), priority=1,
                                 auto_paused=False, auto_pause_reason=None)
            elif action in ("cancel", "purge"):
                self._clear_since.pop(jid, None)
                if self.cur == jid and self.proc:
                    write_status(jid, auto_paused=False, auto_pause_reason=None)
                    self.signal_stop(action)
                elif st not in TERMINAL or action == "purge":
                    if st not in TERMINAL:
                        write_status(jid, status="cancelled", completed_at=mc.now_iso(), pid=None,
                                     auto_paused=False, auto_pause_reason=None)
                    if action == "purge":
                        self.purge_files(jid)

    # ---------------------------------------------------------- GGUF export requests
    def handle_gguf_requests(self):
        if self.gguf_proc and self.gguf_proc.poll() is None:
            return  # one export at a time; later requests wait in the folder
        self.gguf_proc = None
        try:
            files = sorted(f for f in os.listdir(GGUF_REQ_DIR) if f.endswith(".json"))
        except OSError:
            return
        for fn in files:
            jid = fn[:-5]
            try:
                os.remove(os.path.join(GGUF_REQ_DIR, fn))
            except OSError:
                pass
            meta = mc.read_json(os.path.join(mc.JOBS_DIR, jid, "meta.json"), {}) or {}
            rd = os.path.join(mc.RESULTS_DIR, jid)
            if meta.get("type") != "train" or read_status(jid).get("status") != "completed":
                mc.log(f"GGUF request for {jid} ignored (not a completed train job)")
                if os.path.isdir(rd):
                    mc.write_json_atomic(os.path.join(rd, "gguf_status.json"),
                                         {"state": "failed", "message": "Build failed", "pid": None,
                                          "error": "Only finished train jobs can be exported.",
                                          "updated_at": mc.now_iso()})
                continue
            log = open(os.path.join(rd, "gguf_log.txt"), "a")
            log.write(f"\n===== {mc.now_iso()} GGUF export requested from the web page =====\n")
            log.flush()
            env = {**os.environ, "DISTILL_HOME": mc.DISTILL_HOME, "PYTHONUNBUFFERED": "1",
                   "PATH": f"{os.path.dirname(PY)}:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"}
            self.gguf_proc = subprocess.Popen([PY, os.path.join(SCRIPTS, "export_gguf.py"), jid, "--force"],
                                              stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                              cwd=rd, env=env, start_new_session=True)
            log.close()
            mc.log(f"Started GGUF export for {jid} (pid {self.gguf_proc.pid})")
            return

    # ---------------------------------------------------------- recovery / scheduling
    def recover(self):
        """On runner start: jobs marked running without a live runner child."""
        for jid, meta, st in v2_jobs():
            if st.get("status") == "running":
                pid = st.get("pid")
                if pid_alive(pid):
                    mc.log(f"Orphaned job {jid} (pid {pid}) still alive; stopping it and requeueing")
                    try:
                        os.killpg(pid, signal.SIGTERM)
                    except (ProcessLookupError, PermissionError):
                        pass
                    for _ in range(60):
                        if not pid_alive(pid):
                            break
                        time.sleep(1)
                    else:
                        try:
                            os.killpg(pid, signal.SIGKILL)
                        except (ProcessLookupError, PermissionError):
                            pass
                if st.get("pause_requested"):
                    write_status(jid, status="paused", pid=None)
                else:
                    write_status(jid, status="queued", pid=None, priority=1)
                    mc.log(f"Requeued interrupted job {jid} at the head of the queue")

    def _maybe_auto_resume(self, jobs):
        candidates = {jid for jid, _, st in jobs if st.get("status") == "paused" and st.get("auto_paused")}
        for jid in list(self._clear_since):
            if jid not in candidates:
                del self._clear_since[jid]
        if any(st.get("status") == "paused" and not st.get("auto_paused") for _, _, st in jobs):
            return False
        for jid, meta, st in jobs:
            if jid not in candidates:
                continue
            now = time.time()
            if self.active_triggers(meta.get("type"), job_id=jid):
                self._clear_since.pop(jid, None)
                continue
            if jid not in self._clear_since:
                self._clear_since[jid] = now
                continue
            if now - self._clear_since[jid] >= AUTO_RESUME_CLEAR_SEC:
                write_status(jid, status="queued", priority=1, auto_paused=False,
                             auto_pause_reason=None, auto_resumed_at=mc.now_iso())
                self._clear_since.pop(jid, None)
                mc.log(f"Auto-resuming job {jid}")
                return True
        return False

    def check_auto_pause(self):
        if not self.proc or self.stop_reason or not self.cur:
            return
        now = time.time()
        # Start grace: a fresh job (e.g. loading its teacher) must not be
        # checked until AUTO_PAUSE_START_GRACE_SEC after it started.
        if self._job_started_at and now - self._job_started_at < AUTO_PAUSE_START_GRACE_SEC:
            return
        if now - self._last_auto_check < AUTO_PAUSE_CHECK_SEC:
            return
        self._last_auto_check = now
        job_type = self.cur_type
        if not job_type:
            meta = mc.read_json(os.path.join(mc.JOBS_DIR, self.cur, "meta.json"), {}) or {}
            job_type = meta.get("type")
        triggers, ollama_models = self.active_triggers_detail(job_type, job_id=self.cur)
        if not triggers:
            self._ollama_mem_streak = 0
            return
        if set(triggers) == {"ollama_mem"}:
            # Debounce: one over-threshold sample may be transient (a brief
            # other-model load); require consecutive samples.
            self._ollama_mem_streak += 1
            if self._ollama_mem_streak < OLLAMA_MEM_REQUIRED_SAMPLES:
                mc.log(f"ollama_mem for job {self.cur}: sample "
                       f"{self._ollama_mem_streak}/{OLLAMA_MEM_REQUIRED_SAMPLES}, "
                       f"waiting for confirmation before auto-pause")
                return
        else:
            # Any other trigger pauses immediately; ollama_mem alongside
            # one does not need its own confirmation.
            self._ollama_mem_streak = 0
        joined = ", ".join(triggers)
        self._clear_since.pop(self.cur, None)
        write_status(self.cur, auto_paused=True, auto_pause_reason=joined)
        detail = ""
        if ollama_models:
            parts = [f"{o['model']} {o.get('gb', 0.0):.1f} GB" for o in ollama_models
                     if isinstance(o, dict) and o.get("model")]
            if parts:
                total_gb = sum(o.get("bytes", 0) for o in ollama_models) / float(1024 ** 3)
                detail = " (" + ", ".join(parts) + f"; total {total_gb:.1f} GB)"
        mc.log(f"Auto-pausing job {self.cur}: {joined}{detail}")
        self._ollama_mem_streak = 0
        self.signal_stop("pause")

    # Alias matching the watcher description.
    watch_triggers = check_auto_pause

    def schedule(self):
        if self.proc:
            return
        jobs = v2_jobs()
        if self._maybe_auto_resume(jobs):
            jobs = v2_jobs()
        # Manual pauses block everything; an auto-paused job keeps its place,
        # so a different queued job must not start either.
        if any(st.get("status") == "paused" and not st.get("auto_paused") for _, _, st in jobs):
            return
        if any(st.get("status") == "paused" and st.get("auto_paused") for _, _, st in jobs):
            return
        queued = [(jid, meta, st) for jid, meta, st in jobs if st.get("status") == "queued"]
        if not queued:
            return
        if dagu_busy():
            return
        queued.sort(key=lambda x: (-int(x[2].get("priority", 0)), x[1].get("submittedAt", "")))
        jid, meta, _ = queued[0]
        if not os.path.exists(meta.get("inputFile", "")):
            write_status(jid, status="failed", error="Input file is missing", completed_at=mc.now_iso())
            return
        triggers = self.active_triggers(meta.get("type"), job_id=jid)
        if triggers:
            if self._start_blocked_key != jid:
                mc.log(f"Not starting job {jid}: triggers active: {', '.join(triggers)}")
                self._start_blocked_key = jid
            return
        self._start_blocked_key = None
        write_status(jid, priority=0)
        self.start(jid, meta)

    def loop(self):
        mc.log(f"Queue runner started (DISTILL_HOME={mc.DISTILL_HOME})")
        self.recover()

        def on_term(signum, frame):
            mc.log("Runner stopping; pausing the running job so it can resume later")
            if self.proc:
                self.signal_stop("pause")
                try:
                    self.proc.wait(timeout=STOP_GRACE_SEC)
                except subprocess.TimeoutExpired:
                    os.killpg(self.proc.pid, signal.SIGKILL)
                # runner shutdown is not a user pause: requeue at the head
                self._clear_since.pop(self.cur, None)
                write_status(self.cur, status="queued", pid=None, priority=1, stopping=None,
                             auto_paused=False, auto_pause_reason=None)
            sys.exit(0)

        signal.signal(signal.SIGTERM, on_term)
        signal.signal(signal.SIGINT, on_term)
        while True:
            try:
                self.handle_controls()
                self.handle_gguf_requests()
                self.check_auto_pause()
                self.reap()
                self.schedule()
                with open(os.path.join(mc.QUEUE_DIR, "runner-heartbeat"), "w") as f:
                    f.write(mc.now_iso())
            except Exception as e:  # noqa: BLE001
                import traceback
                traceback.print_exc()
                mc.log(f"runner loop error: {e}")
            time.sleep(POLL)


if __name__ == "__main__":
    os.makedirs(mc.QUEUE_DIR, exist_ok=True)
    Runner().loop()
