#!/usr/bin/env python3
"""Verda gateway, no card, no ComfyUI, no outside network: a fake handler, a fake "ComfyUI ready" flag.

    python3 serverless/verda/passerelle_test.py      # "tout passe" or the failed case, code 0 / 1
"""
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ICI = Path(__file__).resolve().parent
sys.path.insert(0, str(ICI))
import passerelle as p  # noqa: E402

SECRET = "SECRET-PROMPT-TEXT picture-of-someone.png"
ok = 0


def vrai(cond, quoi):
    global ok
    assert cond, quoi
    ok += 1
    print("ok   ", quoi)


# --- a fake handler -------------------------------------------------------------------------------------------
RELEASE = threading.Event()
RUNNING = threading.Event()
DIRS = []


def fake_handler(job):
    inp = job["input"]
    print("handler says", SECRET)                       # what the real one does: prints names and texts
    print("handler err", SECRET, file=sys.stderr)
    (DIRS[0] / "in.png").write_bytes(b"x")              # the client's image and the result, left behind
    (DIRS[1] / "out.mp4").write_bytes(b"y")
    if inp.get("sleep"):
        time.sleep(inp["sleep"])
    if inp.get("hold"):
        RUNNING.set()
        RELEASE.wait(30)
    if inp.get("boom"):
        raise RuntimeError("boom " + SECRET)
    if inp.get("err"):
        return {"error": "Job processing failed", "details": ["d1"]}
    if inp.get("bad_output"):
        return {"x": object()}
    return {"images": [{"filename": "a.mp4", "type": "base64", "data": "QQ=="}], "mesure": {"rang": 1}}


class Env:
    """A gateway on a free port, a temporary folder for ComfyUI's input and output, a readiness switch."""

    def __init__(self, **kw):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.dirs = [root / "input", root / "output"]
        DIRS[:] = self.dirs
        for d in DIRS:
            d.mkdir()
        self.is_ready = True
        self.g = p.Passerelle(fake_handler, ready=lambda: self.is_ready, clean_dirs=DIRS, **kw)
        self.srv = p.make_server(self.g, 0, "127.0.0.1")
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def call(self, method, path, body=None, headers=None, raw=None):
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, method=method, headers=headers or {})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def job(self, **inp):
        return self.call("POST", "/tirer", {"id": "j1", "pas_apres": time.time() + 600, "input": inp})

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.tmp.cleanup()


def logs_clean(buffers):
    return all(SECRET.split()[0] not in b.getvalue() and "boom" not in b.getvalue() and ".png" not in b.getvalue() for b in buffers)


# every stream the process has is captured: the journal (sys.__stderr__), stdout and stderr
OUT, ERR, JOURNAL = io.StringIO(), io.StringIO(), io.StringIO()
sys.stdout, sys.stderr, sys.__stderr__ = OUT, ERR, JOURNAL
REAL_OUT = os.fdopen(os.dup(1), "w", buffering=1)
_vrai = vrai


def vrai(cond, quoi):   # noqa: F811  (prints on the real stdout, ours is captured)
    global ok
    assert cond, quoi
    ok += 1
    print("ok   ", quoi, file=REAL_OUT)


def main():
    # 1. health before and after "ready"
    e = Env()
    e.is_ready = False
    vrai(e.call("GET", "/health")[0] == 503, "health 503 until ComfyUI and the weights are ready")
    vrai(e.job()[0] == 503, "a job is refused (503) while not ready")
    e.is_ready = True
    vrai(e.call("GET", "/health") == (200, {"status": "ok"}), "health 200 ok once ready")
    vrai(e.call("GET", "/nope")[0] == 404, "unknown path: 404")

    # 2. normal job, output as is, ComfyUI folders emptied, nothing in the logs
    c, b = e.job(prompt=SECRET)
    vrai(c == 200 and b["status"] == "COMPLETED" and b["output"]["images"][0]["data"] == "QQ==", "normal job: COMPLETED with the handler's output")
    vrai(b["workerId"], "workerId given")
    vrai(not list(DIRS[0].iterdir()) and not list(DIRS[1].iterdir()), "ComfyUI input and output emptied after the job")

    # 3. executionTime is the compute only
    t0 = time.perf_counter()
    c, b = e.job(sleep=0.4)
    total = (time.perf_counter() - t0) * 1000
    vrai(400 <= b["executionTime"] <= total, f"executionTime = compute time ({b['executionTime']} ms of {total:.0f})")

    # 4. handler raises / returns an error / returns something not JSON
    c, b = e.job(boom=1)
    vrai(c == 200 and b["status"] == "FAILED" and "RuntimeError" in b["error"] and "executionTime" in b, "handler raised: 200 FAILED, paid")
    vrai(not list(DIRS[0].iterdir()) and not list(DIRS[1].iterdir()), "folders emptied after a failed job too")
    c, b = e.job(err=1)
    vrai(c == 200 and b["status"] == "FAILED" and b["error"] == "Job processing failed", "handler returned an error: FAILED, as on RunPod")
    c, b = e.job(bad_output=1)
    vrai(c == 200 and b["status"] == "FAILED", "output that is not JSON: FAILED")
    vrai(e.call("GET", "/health")[0] == 200, "gateway still healthy after failures")

    # 5. invalid bodies; the slot is free again each time
    vrai(e.call("POST", "/tirer", raw=b"not json", headers={"Content-Type": "application/json"})[0] == 400, "body not JSON: 400")
    vrai(e.call("POST", "/tirer", raw=b"\xff\xfe")[0] == 400, "body not UTF-8: 400")
    vrai(e.call("POST", "/tirer", {"pas_apres": time.time() + 600, "input": {}})[0] == 400, "no id: 400")
    vrai(e.call("POST", "/tirer", {"id": "a", "pas_apres": time.time() + 600, "input": "x"})[0] == 400, "input not an object: 400")
    vrai(e.call("POST", "/tirer", {"id": "a", "input": {}})[0] == 400, "pas_apres missing: 400")
    vrai(e.call("POST", "/tirer", {"id": "a", "pas_apres": "soon", "input": {}})[0] == 400, "pas_apres unreadable: 400")
    vrai(e.call("POST", "/tirer", {"id": "a", "pas_apres": True, "input": {}})[0] == 400, "pas_apres a boolean: 400")
    vrai(e.call("POST", "/tirer", ["a"])[0] == 400, "body not an object: 400")
    vrai(e.job()[0] == 200, "slot free after the 400s")

    # expired: nothing is started
    DIRS[0].joinpath("marker").unlink(missing_ok=True)
    calls = []
    e.g.handler = lambda job: calls.append(1)
    c, b = e.call("POST", "/tirer", {"id": "old", "pas_apres": time.time() - 5, "input": {}})
    vrai(c == 200 and b == {"status": "FAILED", "perime": True, "executionTime": 0} and not calls, "pas_apres past: FAILED perime, handler never called")
    e.g.handler = fake_handler
    ticks = iter([0, 1000])   # fresh at the first look, late at the second (right before the handler)
    e.g.clock = lambda: next(ticks)
    c, b = e.call("POST", "/tirer", {"id": "late", "pas_apres": 500, "input": {}})
    vrai(c == 200 and b.get("perime") is True and not calls, "pas_apres passed between the slot and the handler: FAILED perime, handler not called")
    e.g.clock = time.time
    small = Env(max_body=100)
    vrai(small.call("POST", "/tirer", {"id": "a", "pas_apres": 1, "input": {"x": "y" * 500}})[0] == 413, "body too big: 413")
    small.close()
    DIRS[:] = e.dirs

    # 6. a second job while one runs
    RELEASE.clear()
    RUNNING.clear()
    first = {}
    t = threading.Thread(target=lambda: first.update(r=e.job(hold=1)))
    t.start()
    RUNNING.wait(10)
    vrai(e.job()[0] == 503, "second simultaneous job: 503")
    vrai(e.call("GET", "/health") == (200, {"status": "busy"}), "health says busy during a job")
    RELEASE.set()
    t.join(10)
    vrai(first["r"][0] == 200 and first["r"][1]["status"] == "COMPLETED", "the first job is not disturbed")
    e.close()

    # 7. SIGTERM
    e = Env(grace=1.0)
    e.g.terminate()
    vrai(e.g.done.is_set(), "SIGTERM while idle: ready to exit at once")
    vrai(e.job()[0] == 503 and e.call("GET", "/health")[0] == 503, "stopping: no job accepted, health 503")
    e.close()

    e = Env(grace=1.0)   # a job that ends within the grace
    RELEASE.clear()
    RUNNING.clear()
    res = {}
    t = threading.Thread(target=lambda: res.update(r=e.job(hold=1)))
    t.start()
    RUNNING.wait(10)
    e.g.terminate()
    vrai(not e.g.done.is_set(), "SIGTERM during a job: not exiting yet")
    vrai(e.job()[0] == 503, "SIGTERM during a job: nothing new accepted")
    RELEASE.set()
    t.join(10)
    vrai(res["r"][1]["status"] == "COMPLETED" and e.g.done.is_set(), "the job finishing in time is answered, then exit")
    e.close()

    e = Env(grace=1.0)   # a job that does not end
    RELEASE.clear()
    RUNNING.clear()
    res = {}
    t = threading.Thread(target=lambda: res.update(r=e.job(hold=1)))
    t.start()
    RUNNING.wait(10)
    t0 = time.monotonic()
    e.g.terminate()
    t.join(10)
    waited = time.monotonic() - t0
    vrai(res["r"][0] == 200 and res["r"][1]["status"] == "FAILED" and res["r"][1].get("interrompu") is True and "executionTime" in res["r"][1], "grace over: explicit FAILED interrompu answer")
    vrai(0.8 <= waited < 3, f"the answer comes at the end of the grace ({waited:.1f} s)")
    vrai(e.g.done.is_set() and not list(DIRS[0].iterdir()), "then exit, folders emptied")
    RELEASE.set()
    e.close()

    # 8. compute cut at calc_max: ComfyUI really stopped, the replica usable again
    stops = []
    e = Env(calc_max=0.5, stop=lambda: (stops.append(1), RELEASE.set()))   # the real stop makes the handler come back
    RELEASE.clear()
    RUNNING.clear()
    c, b = e.job(hold=1)
    vrai(c == 200 and b["status"] == "FAILED" and b["timeout"] is True and 500 <= b["executionTime"] < 3000, "compute over the limit: explicit FAILED timeout with executionTime")
    vrai(stops == [1], "ComfyUI's interrupt/clear/free was called (stop hook)")
    vrai(not e.g.broken and e.job()[0] == 200 and e.call("GET", "/health")[0] == 200, "handler came back: replica usable again")
    e.close()
    e = Env(calc_max=0.3, stop=lambda: None, settle=0.5)   # a stop that does not stop anything
    RELEASE.clear()
    c, b = e.job(hold=1)
    vrai(b["timeout"] is True and e.g.broken, "handler not coming back: replica marked broken")
    vrai(e.job()[0] == 503 and e.call("GET", "/health")[0] == 503, "broken replica: no job, health 503 (Verda replaces it)")
    RELEASE.set()
    e.close()
    # the real stop talks to ComfyUI: interrupt, queue clear, free
    seen = []

    class Rec(BaseHTTPRequestHandler):
        def do_POST(self):
            seen.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *a):
            pass
    fake = HTTPServer(("127.0.0.1", 0), Rec)
    threading.Thread(target=fake.serve_forever, daemon=True).start()
    p.COMFY_URL = f"http://127.0.0.1:{fake.server_address[1]}"
    p.comfy_stop()
    fake.shutdown()
    vrai([x[0] for x in seen] == ["/interrupt", "/queue", "/free"] and seen[1][1] == {"clear": True}
         and seen[2][1]["unload_models"] is True, "comfy_stop: /interrupt, /queue clear, /free sent to ComfyUI")

    # 8b. no batch mode, ComfyUI logs at ERROR level
    vrai("BATCH" not in (ICI / "serveur.sh").read_text() and "batch" not in (ICI / "passerelle.py").read_text().lower().replace("no batch mode", ""),
         "no batch mode left in the gateway or the start script")
    vrai(":-ERROR}" in (ICI / "serveur.sh").read_text() and ":-INFO}" not in (ICI / "serveur.sh").read_text(), "ComfyUI journal at ERROR level by default")

    # 9. nothing of the client in any log, all along
    vrai(logs_clean([OUT, ERR, JOURNAL]), "no prompt, image name or exception text in stdout, stderr or the journal")
    vrai("job done" in JOURNAL.getvalue(), "the journal still says that jobs ran")

    # 10. the real entry point, as a subprocess: import of a handler module, ready flag, health, SIGTERM exit 0
    process_test()


class FakeComfy(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *a):
        pass


def free_port():
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    n = s.getsockname()[1]
    s.close()
    return n


def process_test():
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        (tmp / "handler.py").write_text(
            "import sys\n"
            "def handler(job):\n    return {'echo': job['input'], 'id': job['id']}\n"
            "if __name__ == '__main__':\n    sys.exit('the gateway must not run the handler as main')\n")
        comfy = HTTPServer(("127.0.0.1", 0), FakeComfy)
        threading.Thread(target=comfy.serve_forever, daemon=True).start()
        for batch in ("0",):
            port = free_port()
            flag = tmp / f"flag{batch}"
            env = dict(os.environ, HANDLER_DIR=str(tmp), PORT=str(port), WEIGHTS_FLAG=str(flag),
                       COMFY_URL=f"http://127.0.0.1:{comfy.server_address[1]}", COMFY_CLEAN_DIRS=str(tmp / "clean"),
                       WEBSOCKET_TRACE="true")
            proc = subprocess.Popen([sys.executable, "-I", str(ICI / "passerelle.py")], env=env, stderr=subprocess.PIPE, text=True)
            base = f"http://127.0.0.1:{port}"

            def get(path):
                try:
                    with urllib.request.urlopen(base + path, timeout=5) as r:
                        return r.status
                except urllib.error.HTTPError as err:
                    return err.code
                except OSError:
                    return None
            # -I ignores PYTHONPATH and the script directory is added by python itself: HANDLER_DIR is what matters
            for _ in range(100):
                if get("/health") is not None:
                    break
                time.sleep(0.1)
            vrai(get("/health") == 503, f"process (batch={batch}): up, health 503 without the weights flag")
            flag.write_text("ok")
            vrai(get("/health") == 200, f"process (batch={batch}): health 200 once flag and ComfyUI are there")
            req = urllib.request.Request(base + "/tirer", data=json.dumps({"id": "z", "pas_apres": time.time() + 600, "input": {"a": 1}}).encode(), method="POST")
            with urllib.request.urlopen(req, timeout=10) as r:
                b = json.loads(r.read())
            vrai(b["status"] == "COMPLETED" and b["output"] == {"echo": {"a": 1}, "id": "z"}, f"process (batch={batch}): the imported handler answers")
            proc.send_signal(signal.SIGTERM)
            vrai(proc.wait(10) == 0, "process: SIGTERM while idle, exit 0")
            err = proc.stderr.read()
            vrai("the gateway must not run" not in err and "SECRET" not in err, f"process (batch={batch}): clean journal")
        comfy.shutdown()
        sigterm_default_test(tmp)


def sigterm_default_test(tmp):
    """Real defaults, real SIGTERM during a long job: answer received and process gone well before Verda's 30 s."""
    (tmp / "handler.py").write_text("import time\ndef handler(job):\n    time.sleep(300)\n")
    port = free_port()
    flag = tmp / "flagS"
    flag.write_text("ok")
    comfy = HTTPServer(("127.0.0.1", 0), FakeComfy)
    threading.Thread(target=comfy.serve_forever, daemon=True).start()
    env = {k: v for k, v in os.environ.items() if k not in ("GRACE_S", "CALC_MAX_S")}
    env.update(HANDLER_DIR=str(tmp), PORT=str(port), WEIGHTS_FLAG=str(flag), COMFY_URL=f"http://127.0.0.1:{comfy.server_address[1]}",
               COMFY_CLEAN_DIRS=str(tmp / "clean"))
    proc = subprocess.Popen([sys.executable, "-I", str(ICI / "passerelle.py")], env=env, stderr=subprocess.DEVNULL)
    base = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            urllib.request.urlopen(base + "/health", timeout=2).close()
            break
        except OSError:
            time.sleep(0.1)
    res = {}

    def post():
        req = urllib.request.Request(base + "/tirer", data=json.dumps({"id": "s", "pas_apres": time.time() + 600, "input": {}}).encode(), method="POST")
        with urllib.request.urlopen(req, timeout=60) as r:
            res["b"] = json.loads(r.read())
    th = threading.Thread(target=post)
    th.start()
    time.sleep(1)
    t0 = time.monotonic()
    proc.send_signal(signal.SIGTERM)
    th.join(60)
    code = proc.wait(30)
    gone = time.monotonic() - t0
    vrai(res["b"]["status"] == "FAILED" and res["b"].get("interrompu") is True, "default grace, real SIGTERM in a long job: FAILED interrompu received")
    vrai(code == 0 and gone < 28, f"process out (code 0) {gone:.1f} s after SIGTERM, before Verda's 30 s")
    comfy.shutdown()


try:
    main()
except BaseException as ex:   # stderr is captured: say it on the real stdout
    import traceback
    print("ECHEC :", ex, file=REAL_OUT)
    traceback.print_exc(file=REAL_OUT)
    sys.exit(1)
print(f"tout passe ({ok})", file=REAL_OUT)
