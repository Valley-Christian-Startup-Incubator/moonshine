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
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.request
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import moonshine_common as mc  # noqa: E402

SCRIPTS = os.path.dirname(os.path.abspath(__file__))
PY = sys.executable
POLL = 1.5
STOP_GRACE_SEC = 90
AUTO_PAUSE_CHECK_SEC = 6
AUTO_RESUME_CLEAR_SEC = 180
SWAP_SAMPLE_SEC = 60
SWAP_ACTIVE_MB = 10 * 1024
SWAP_GROWTH_MB = 512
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
# State containers for module-level helpers (Runner keeps its own, see __init__).
_swap_state = {"ts": None, "used": None}
_heavy_state = {"prev": set()}


def _memory_pressure_check(swap_state):
    active = False
    try:
        out = subprocess.run(["memory_pressure"], capture_output=True, text=True, timeout=3).stdout
        m = re.search(r"System-wide memory free percentage:\s*(\d+(?:\.\d+)?)\s*%", out or "")
        if m and float(m.group(1)) < 15:
            active = True
    except Exception:  # noqa: BLE001
        pass
    try:
        out = subprocess.run(["sysctl", "-n", "vm.swapusage"], capture_output=True, text=True, timeout=3).stdout
        m = re.search(r"used\s*=\s*(\d+(?:\.\d+)?)\s*([MG])", out or "", re.IGNORECASE)
        if m:
            used = float(m.group(1))
            if m.group(2).upper() == "G":
                used *= 1024
            now = time.time()
            prev_ts, prev_used = swap_state.get("ts"), swap_state.get("used")
            if prev_ts is not None and prev_used is not None and now - prev_ts >= SWAP_SAMPLE_SEC:
                if used > SWAP_ACTIVE_MB and used - prev_used > SWAP_GROWTH_MB:
                    active = True
                swap_state["ts"], swap_state["used"] = now, used
            elif prev_ts is None:
                swap_state["ts"], swap_state["used"] = now, used
    except Exception:  # noqa: BLE001
        pass
    return active


def _opencode_check():
    try:
        out = subprocess.run(["ps", "-axo", "pid=,args="], capture_output=True, text=True, timeout=3).stdout
    except Exception:  # noqa: BLE001
        return False
    for line in (out or "").splitlines():
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        args = parts[1].split()
        if not args or os.path.basename(args[0]) != "opencode":
            continue
        if "serve" in args[1:]:
            continue
        return True
    return False


def _ollama_busy_check():
    try:
        with urllib.request.urlopen("http://127.0.0.1:11434/api/ps", timeout=3) as r:
            models = (json.loads(r.read().decode())).get("models") or []
    except Exception:  # noqa: BLE001
        return False
    if not models:
        return False
    now = datetime.now(timezone.utc)
    non_pinned = []
    for model in models:
        pinned = False
        exp = model.get("expires_at") if isinstance(model, dict) else None
        if isinstance(exp, str):
            try:
                dt = datetime.fromisoformat(exp.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                if dt - now > timedelta(days=365):
                    pinned = True
            except Exception:  # noqa: BLE001
                pass
        if not pinned:
            non_pinned.append(model)
    if not non_pinned:
        return False
    try:
        out = subprocess.run(["ps", "-axo", "pcpu=,comm=,args="], capture_output=True, text=True, timeout=3).stdout
    except Exception:  # noqa: BLE001
        return True  # CPU unknown: treat a loaded non-pinned model as busy
    if not (out or "").strip():
        return True
    total, seen = 0.0, False
    for line in out.splitlines():
        m = re.match(r"\s*(\d+(?:\.\d+)?)\s+(.*)", line)
        if not m:
            continue
        rest = m.group(2)
        if "ollama" in rest or "llama-server" in rest:
            total += float(m.group(1))
            seen = True
    return seen and total > 20.0


def _heavy_cpu_check(job_pgid, job_type, heavy_state):
    try:
        out = subprocess.run(["ps", "-axo", "pid=,pcpu=,args="], capture_output=True, text=True, timeout=3).stdout
    except Exception:  # noqa: BLE001
        heavy_state["prev"] = set()
        return False
    offenders = set()
    for line in (out or "").splitlines():
        m = re.match(r"\s*(\d+)\s+(\d+(?:\.\d+)?)\s+(.*)", line)
        if not m or float(m.group(2)) <= 40:
            continue
        pid, args = int(m.group(1)), m.group(3).strip()
        if pid == os.getpid():
            continue
        if job_pgid:
            try:
                if os.getpgid(pid) == job_pgid:
                    continue
            except Exception:  # noqa: BLE001
                pass
        parts = args.split()
        if not parts:
            continue
        if os.path.basename(parts[0]) in ("WindowServer", "kernel_task", "launchd"):
            continue
        if parts[0].startswith(("/System/", "/usr/libexec/", "/usr/sbin/", "/sbin/")):
            continue
        if job_type == "generate" and ("ollama" in args or "llama-server" in args):
            continue
        offenders.add(pid)
    prev = heavy_state.get("prev") or set()
    heavy_state["prev"] = offenders
    return bool(offenders & prev)


def _active_triggers(job_type, job_pgid, swap_state, heavy_state):
    reasons = []
    if _memory_pressure_check(swap_state):
        reasons.append("memory_pressure")
    if _opencode_check():
        reasons.append("opencode")
    if job_type != "generate" and _ollama_busy_check():
        reasons.append("ollama_busy")
    if _heavy_cpu_check(job_pgid, job_type, heavy_state):
        reasons.append("heavy_cpu")
    return reasons


def memory_pressure_active():
    return _memory_pressure_check(_swap_state)


def opencode_active():
    return _opencode_check()


def ollama_busy():
    return _ollama_busy_check()


def heavy_cpu_active(job_pgid, job_type):
    return _heavy_cpu_check(job_pgid, job_type, _heavy_state)


def active_triggers(job_type, job_pgid=None):
    return _active_triggers(job_type, job_pgid, _swap_state, _heavy_state)


class Runner:
    def __init__(self):
        self.proc: subprocess.Popen | None = None
        self.cur: str | None = None
        self.stop_reason: str | None = None  # 'pause' | 'cancel' | 'purge'
        self.stop_sent_at = 0.0
        self.cur_type: str | None = None
        self._swap_state = {"ts": None, "used": None}
        self._heavy_state = {"prev": set()}
        self._last_auto_check = 0.0
        self._clear_since: dict = {}
        self._start_blocked_key: str | None = None
        os.makedirs(mc.CONTROL_DIR, exist_ok=True)
        os.makedirs(GGUF_REQ_DIR, exist_ok=True)
        self.gguf_proc: subprocess.Popen | None = None

    # ---------------------------------------------------------- auto-pause triggers
    def memory_pressure_active(self):
        return _memory_pressure_check(self._swap_state)

    def opencode_active(self):
        return _opencode_check()

    def ollama_busy(self):
        return _ollama_busy_check()

    def heavy_cpu_active(self, job_pgid, job_type):
        return _heavy_cpu_check(job_pgid, job_type, self._heavy_state)

    def active_triggers(self, job_type, job_pgid=None):
        return _active_triggers(job_type, job_pgid, self._swap_state, self._heavy_state)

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
        self._last_auto_check = 0.0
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
            if self.active_triggers(meta.get("type"), None):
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
        if now - self._last_auto_check < AUTO_PAUSE_CHECK_SEC:
            return
        self._last_auto_check = now
        job_type = self.cur_type
        if not job_type:
            meta = mc.read_json(os.path.join(mc.JOBS_DIR, self.cur, "meta.json"), {}) or {}
            job_type = meta.get("type")
        try:
            job_pgid = os.getpgid(self.proc.pid)
        except Exception:  # noqa: BLE001
            job_pgid = self.proc.pid
        triggers = self.active_triggers(job_type, job_pgid)
        if not triggers:
            return
        joined = ", ".join(triggers)
        self._clear_since.pop(self.cur, None)
        write_status(self.cur, auto_paused=True, auto_pause_reason=joined)
        mc.log(f"Auto-pausing job {self.cur}: {joined}")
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
        triggers = self.active_triggers(meta.get("type"), None)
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
