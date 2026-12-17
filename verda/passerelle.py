#!/usr/bin/env python3
"""HTTP gateway for Verda: runs the RunPod handler (socle/handler.py, imported, not copied) behind POST /tirer.

    POST /tirer   {"id": "...", "pas_apres": <unix seconds>, "input": {"workflow": ..., "images": ...}}
        200 {"status": "COMPLETED", "output": <what handler(job) returns>, "executionTime": ms, "workerId": "..."}
        200 {"status": "FAILED", "error": "...", "executionTime": ms}      the job ran (and is paid), it failed
        200 {"status": "FAILED", "perime": true, "executionTime": 0}       pas_apres is past: nothing was started
        200 {"status": "FAILED", "interrompu": true, "executionTime": ms}  SIGTERM before the end of the grace
        200 {"status": "FAILED", "timeout": true, "executionTime": ms}     compute over CALC_MAX_S: ComfyUI interrupted
        400 unreadable body (pas_apres missing or not a number included), 413 body too big,
        503 not ready / already busy / stopping
    GET  /health  200 {"status": "ok"} | 200 {"status": "busy"} (a job runs) | 503 (not ready, or stopping)

One job at a time. SIGTERM: nothing new is accepted, the running job has GRACE seconds, then an explicit FAILED
answer is given and the process exits 0. Continuous deployment only (no batch mode). Standard library only; the
handler comes from HANDLER_DIR (default /).

LOGS: only fixed event names and numbers go to the journal, never a prompt, an image, a file name or an exception
message. The handler prints such things itself (see "WHAT THE HANDLER LEAKS" below), so its stdout and stderr are
thrown away while it runs.

WHAT THE HANDLER LEAKS (socle/handler.py 5.11.0, unchanged): it prints the image names the client uploaded, the output
file names, the websocket URL and prompt ids, the model names of a failed pre-flight, the whole body and parsed errors
of a ComfyUI 400 (node inputs), upload errors, and full tracebacks. Its logging.basicConfig is not used by any call.
It also honours WEBSOCKET_TRACE (frame dump) and NETWORK_VOLUME_DEBUG: both are forced off before the import.
ComfyUI's own log (another process, serveur.sh) is not filtered here.
"""
import contextlib
import json
import os
import shutil
import signal
import socket
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

COMFY_URL = os.environ.get("COMFY_URL", "http://127.0.0.1:8188")
COMFY_DIRS = [Path(p) for p in os.environ.get("COMFY_CLEAN_DIRS", "/opt/ComfyUI/input:/opt/ComfyUI/output:/opt/ComfyUI/temp").split(":") if p]
WEIGHTS_FLAG = Path(os.environ.get("WEIGHTS_FLAG", "/tmp/poids-prets"))   # written by poids_h3.py once the weights are in place
MAX_BODY = int(os.environ.get("MAX_BODY_BYTES", 128 * 1024 * 1024))         # input images travel as base64 in the body
GRACE_S = float(os.environ.get("GRACE_S", 20))                              # Verda: SIGTERM, then SIGKILL after 30 s; answer and exit must fit in it
CALC_MAX_S = float(os.environ.get("CALC_MAX_S", 400))                       # a compute is cut here
NULL = open(os.devnull, "w")


def journal(event, **numbers):
    """The only logging: a fixed word and numbers, on the real stderr (the handler's is redirected while it runs)."""
    print("passerelle:", event, *[f"{k}={v}" for k, v in numbers.items()], file=sys.__stderr__, flush=True)


def comfy_up():
    try:
        with urllib.request.urlopen(COMFY_URL + "/system_stats", timeout=2) as r:
            return r.status == 200
    except Exception:
        return False


def comfy_stop():
    """Really stops ComfyUI's work: interrupts the running prompt, empties its queue, frees the card's memory."""
    for path, body in (("/interrupt", {}), ("/queue", {"clear": True}), ("/free", {"unload_models": True, "free_memory": True})):
        try:
            req = urllib.request.Request(COMFY_URL + path, data=json.dumps(body).encode(), method="POST",
                                         headers={"Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=5).close()
        except Exception:
            journal("comfy stop failed", step=path.strip("/"))


def default_ready():
    return WEIGHTS_FLAG.exists() and comfy_up()


def wipe(dirs):
    """ComfyUI's inputs and outputs hold the client's images: emptied after every job, failed or not."""
    for d in dirs:
        try:
            for p in d.iterdir():
                shutil.rmtree(p, ignore_errors=True) if p.is_dir() and not p.is_symlink() else p.unlink(missing_ok=True)
        except OSError:
            pass


class Passerelle:
    def __init__(self, handler, ready=default_ready, clean_dirs=COMFY_DIRS, grace=GRACE_S, max_body=MAX_BODY,
                 calc_max=CALC_MAX_S, stop=comfy_stop, clock=time.time, settle=20.0):
        self.handler, self.ready, self.clean_dirs = handler, ready, clean_dirs
        self.grace, self.max_body, self.calc_max = grace, max_body, calc_max
        self.stop, self.clock, self.settle = stop, clock, settle
        self.broken = False              # a compute that would not stop: this replica must not take another job
        self.worker_id = os.environ.get("VERDA_REPLICA_ID") or socket.gethostname()
        self.state = threading.Lock()
        self.busy = False
        self.stopping = False
        self.deadline = None
        self.done = threading.Event()    # the process may exit

    # --- state -------------------------------------------------------------------------------------------------
    def take(self):
        """The one job slot: None if taken, else the reason it is refused."""
        with self.state:
            if self.stopping:
                return "stopping"
            if self.broken:
                return "broken"
        if not self.ready():
            return "not ready"
        with self.state:
            if self.stopping:
                return "stopping"
            if self.busy:
                return "busy"
            self.busy = True
        return None

    def release(self):
        with self.state:
            self.busy = False
            if self.stopping:
                self.done.set()

    def terminate(self, *_):
        with self.state:
            if self.stopping:
                return
            self.stopping = True
            self.deadline = time.monotonic() + self.grace
            if not self.busy:
                self.done.set()
        journal("sigterm", busy=int(self.busy))

    def health(self):
        with self.state:
            if self.stopping:
                return 503, {"status": "stopping"}
            if self.broken:
                return 503, {"status": "broken"}
            if self.busy:
                return 200, {"status": "busy"}
        return (200, {"status": "ok"}) if self.ready() else (503, {"status": "not ready"})

    # --- one job -----------------------------------------------------------------------------------------------
    def compute(self, job, pas_apres):
        """Runs the handler in a thread so that the SIGTERM deadline can be enforced. -> (status body)"""
        if self.clock() > pas_apres:   # second look, right before the handler: the slot may have been taken late
            journal("job expired, not started")
            return {"status": "FAILED", "perime": True, "executionTime": 0}
        box, finished = {}, threading.Event()

        def target():
            try:
                with contextlib.redirect_stdout(NULL), contextlib.redirect_stderr(NULL):
                    box["out"] = self.handler(job)
            except BaseException as e:   # the handler's failure is an answer, not a crash of the gateway
                box["exc"] = e
            finally:
                finished.set()

        start = time.perf_counter()
        threading.Thread(target=target, daemon=True).start()
        while not finished.wait(0.2):
            with self.state:
                late = self.stopping and time.monotonic() >= self.deadline
            if late:
                break
            if time.perf_counter() - start >= self.calc_max:
                # The compute itself is stopped, not only the answer: ComfyUI interrupted, queue emptied, memory freed.
                self.stop()
                if not finished.wait(self.settle):
                    self.broken = True   # the handler would not come back: health 503, no further job
                ms = int((time.perf_counter() - start) * 1000)
                journal("compute cut", ms=ms, broken=int(self.broken))
                return {"status": "FAILED", "timeout": True, "error": "compute exceeded the limit", "executionTime": ms}
        ms = int((time.perf_counter() - start) * 1000)
        if not finished.is_set():
            self.stop()
            journal("job abandoned at shutdown", ms=ms)
            return {"status": "FAILED", "interrompu": True, "error": "replica stopped before the job finished", "executionTime": ms}
        if "exc" in box:
            # The text of the exception goes to the client only, never to the journal.
            e = box["exc"]
            journal("job raised", ms=ms)
            return {"status": "FAILED", "error": f"handler raised {type(e).__name__}: {str(e)[:300]}", "executionTime": ms}
        out = box["out"]
        if isinstance(out, dict) and out.get("error"):
            # Same as RunPod: a handler that returns {"error": ...} is a FAILED job.
            body = {"status": "FAILED", "error": str(out["error"]), "executionTime": ms}
            if out.get("details"):
                body["details"] = out["details"]
            journal("job failed", ms=ms)
            return body
        try:
            json.dumps(out)
        except (TypeError, ValueError):
            journal("output not serializable", ms=ms)
            return {"status": "FAILED", "error": "the handler's output is not JSON", "executionTime": ms}
        journal("job done", ms=ms)
        return {"status": "COMPLETED", "output": out, "executionTime": ms, "workerId": self.worker_id}

    def serve_job(self, req):
        """Body in, (HTTP code, answer) out. The slot is already taken."""
        try:
            n = int(req.headers.get("Content-Length", ""))
        except ValueError:
            return 400, {"error": "Content-Length required"}
        if n < 0:
            return 400, {"error": "bad Content-Length"}
        if n > self.max_body:
            return 413, {"error": "body too large"}
        raw = req.rfile.read(n)
        if len(raw) != n:
            return 400, {"error": "body truncated"}
        try:
            data = json.loads(raw.decode("utf-8"))
        except ValueError:   # includes UnicodeDecodeError
            return 400, {"error": "body is not JSON"}
        pas_apres = data.get("pas_apres") if isinstance(data, dict) else None
        if not (isinstance(data, dict) and isinstance(data.get("id"), str) and data["id"]
                and isinstance(data.get("input"), dict)
                and isinstance(pas_apres, (int, float)) and not isinstance(pas_apres, bool)):
            return 400, {"error": "expected {\"id\": string, \"pas_apres\": number, \"input\": object}"}
        if self.clock() > pas_apres:
            journal("job expired, not started")
            return 200, {"status": "FAILED", "perime": True, "executionTime": 0}
        try:
            return 200, self.compute({"id": data["id"], "input": data["input"]}, pas_apres)
        finally:
            wipe(self.clean_dirs)


def make_server(g, port, host="0.0.0.0"):
    class Req(BaseHTTPRequestHandler):
        def log_message(self, *a):   # the default line carries the client's address
            pass

        def send(self, code, body):
            raw = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            self.wfile.flush()

        def do_GET(self):
            self.send(*g.health()) if self.path == "/health" else self.send(404, {"error": "not found"})

        def do_POST(self):
            if self.path != "/tirer":
                return self.send(404, {"error": "not found"})
            reason = g.take()
            if reason:
                return self.send(503, {"error": reason})
            try:
                self.send(*g.serve_job(self))
            except OSError:
                journal("client gone")
            finally:
                g.release()

    srv = ThreadingHTTPServer((host, port), Req)
    srv.daemon_threads = False   # server_close() waits for an answer being written
    return srv


def load_handler():
    # The handler would dump websocket frames or run diagnostics on these; off, whatever the environment says.
    os.environ["WEBSOCKET_TRACE"] = "false"
    os.environ["NETWORK_VOLUME_DEBUG"] = "false"
    sys.path.insert(0, os.environ.get("HANDLER_DIR", "/"))
    import handler   # importing it only defines functions (runpod.serverless.start is under __main__)
    return handler.handler


def main():
    g = Passerelle(load_handler())
    wipe(g.clean_dirs)
    signal.signal(signal.SIGTERM, g.terminate)
    signal.signal(signal.SIGINT, g.terminate)
    srv = make_server(g, int(os.environ.get("PORT", 8000)))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    journal("listening")
    while not g.done.wait(0.5):
        pass
    srv.shutdown()
    srv.server_close()
    journal("exit")
    return 0


if __name__ == "__main__":
    sys.exit(main())
