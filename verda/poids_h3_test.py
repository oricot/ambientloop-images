#!/usr/bin/env python3
"""The weights script, no card, no outside network: a local server plays Hugging Face (Range, cuts, bad bytes).

    python3 serverless/verda/poids_h3_test.py      # "tout passe" or the failed case, code 0 / 1
Downloads use aria2c when it is installed (the image), else urllib: the result is printed.
"""
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ICI = Path(__file__).resolve().parent
sys.path.insert(0, str(ICI))
import poids_h3 as w  # noqa: E402

ok = 0


def vrai(cond, quoi):
    global ok
    assert cond, quoi
    ok += 1
    print("ok   ", quoi)


FILES = {  # name -> (folder, bytes)
    "a_model.safetensors": ("diffusion_models", os.urandom(300_000)),
    "b_text.safetensors": ("text_encoders", os.urandom(200_000)),
    "c_vae.safetensors": ("vae", os.urandom(100_000)),
    "d_lora.safetensors": ("loras", os.urandom(50_000)),
    "e_audio.safetensors": ("vae", os.urandom(80_000)),
}
MODE = {}      # per file name: "cut" (first response stops half way), "bad" (always wrong bytes), "bad_once"
HITS = []      # (name, Range header)


class Fake(BaseHTTPRequestHandler):
    def do_GET(self):
        name = self.path.rsplit("/", 1)[-1].split("?")[0]
        HITS.append((name, self.headers.get("Range")))
        if name not in FILES:
            self.send_response(404)
            self.end_headers()
            return
        data = FILES[name][1]
        mode = MODE.get(name)
        if mode in ("bad", "bad_once"):
            if mode == "bad_once":
                MODE.pop(name)
            data = bytes(len(data))
        start = 0
        rng = self.headers.get("Range")
        if rng:
            start = int(rng.split("=")[1].split("-")[0])
        body = data[start:]
        self.send_response(206 if rng else 200)
        self.send_header("Content-Length", str(len(body)))
        if rng:
            self.send_header("Content-Range", f"bytes {start}-{len(data) - 1}/{len(data)}")
        self.end_headers()
        if mode == "cut" and not start:
            MODE.pop(name)
            self.wfile.write(body[: len(body) // 2])
            self.wfile.flush()
            self.close_connection = True
            return   # connection closed with half the promised bytes
        self.wfile.write(body)

    def log_message(self, *a):
        pass


srv = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
threading.Thread(target=srv.serve_forever, daemon=True).start()
BASE = f"http://127.0.0.1:{srv.server_address[1]}"


def dockerfile(path):
    lines = [f"ARG MMX={BASE}/rev1", "FROM x"]
    for name, (folder, data) in FILES.items():
        lines.append(f'RUN descendre-poids "$MMX/{folder}/{name}" {folder} \\\n        {hashlib.sha256(data).hexdigest()}')
    path.write_text("\n".join(lines) + "\n")


class Site:
    """A fresh /data, a fresh ComfyUI models folder, its own flag."""

    def __init__(self, root, name="r1", data=None):
        self.data = data or root / "data"
        self.models, self.flag = root / name / "models", root / name / "flag"
        self.env = dict(os.environ, POIDS_SOURCE=str(root / "Dockerfile"), POIDS_DATA=str(self.data), COMFY_MODELS=str(self.models),
                        WEIGHTS_FLAG=str(self.flag), POIDS_PAUSE_S="0", POIDS_TENTATIVES="4")

    def run(self):
        return subprocess.run([sys.executable, "-I", str(ICI / "poids_h3.py")], env=self.env, capture_output=True, text=True)


def complete(site):
    return all((site.models / f / n).is_symlink() and (site.models / f / n).read_bytes() == d for n, (f, d) in FILES.items()) and site.flag.exists()


def leftovers(data):
    return [p for p in data.rglob("*") if ".part." in p.name]


def main():
    print("downloader:", "aria2c" if shutil.which("aria2c") else "urllib (aria2c not installed here)")
    # the real Dockerfile of the service is parsed (found in the main repository checkout when present)
    for real in (ICI.parent / "services/h3/Dockerfile", Path("/Users/olivierricot/Nextcloud/Claude/AmbientLoop/serverless/services/h3/Dockerfile")):
        if real.exists():
            specs = w.read_specs(real)
            vrai(len(specs) == 5 and all(len(s["sha"]) == 64 and s["url"].startswith("https://huggingface.co/") and "$" not in s["url"] for s in specs),
                 "the real services/h3/Dockerfile gives five files, URLs expanded, hashes")
            break
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        dockerfile(root / "Dockerfile")
        specs = w.read_specs(root / "Dockerfile")
        vrai([s["name"] for s in specs] == list(FILES) and specs[0]["url"] == f"{BASE}/rev1/diffusion_models/a_model.safetensors", "list read from the Dockerfile")

        # missing files: downloaded, linked, flag, witness
        s1 = Site(root)
        r = s1.run()
        vrai(r.returncode == 0 and complete(s1) and (s1.data / ".verifies.json").exists() and not leftovers(s1.data), "all missing: downloaded, linked into ComfyUI, flag and witness written")
        vrai(len(HITS) == 5, "five downloads")

        # next start: the witness and the size are enough, nothing is read or downloaded
        HITS.clear()
        s1.flag.unlink()
        r = s1.run()
        vrai(r.returncode == 0 and complete(s1) and not HITS and r.stdout.count("trusted") == 5, "second start: witness + size, no download, no hash")

        # a file with a wrong size: re-verified, then re-downloaded
        victim = s1.data / "vae" / "c_vae.safetensors"
        victim.write_bytes(b"short")
        HITS.clear()
        r = s1.run()
        vrai(r.returncode == 0 and complete(s1) and [h[0] for h in HITS] == ["c_vae.safetensors"], "truncated file: only that one is downloaded again")

        # witness lost, files fine: hashed, nothing downloaded
        (s1.data / ".verifies.json").unlink()
        HITS.clear()
        r = s1.run()
        vrai(r.returncode == 0 and complete(s1) and not HITS and r.stdout.count("verified") == 5, "no witness: files hashed, none downloaded")

        # a corrupt file of the right size is caught by the hash
        (s1.data / ".verifies.json").unlink()
        (s1.data / "loras" / "d_lora.safetensors").write_bytes(bytes(len(FILES["d_lora.safetensors"][1])))
        HITS.clear()
        r = s1.run()
        vrai(r.returncode == 0 and complete(s1) and [h[0] for h in HITS] == ["d_lora.safetensors"], "same size, wrong bytes: hash catches it, downloaded again")

    # cut download
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        dockerfile(root / "Dockerfile")
        MODE["a_model.safetensors"] = "cut"
        HITS.clear()
        s = Site(root)
        r = s.run()
        vrai(r.returncode == 0 and complete(s) and not leftovers(s.data), "cut download: retried and completed")
        a = [h for h in HITS if h[0] == "a_model.safetensors"]
        vrai(len(a) >= 2, f"the file was asked again after the cut ({len(a)} requests, resume Range: {[h[1] for h in a]})")

    # wrong hash once, then good
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        dockerfile(root / "Dockerfile")
        MODE["b_text.safetensors"] = "bad_once"
        s = Site(root)
        r = s.run()
        vrai(r.returncode == 0 and complete(s) and not leftovers(s.data), "wrong bytes once: refused, downloaded again, ok")

    # wrong hash always
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        dockerfile(root / "Dockerfile")
        MODE["e_audio.safetensors"] = "bad"
        s = Site(root)
        r = s.run()
        vrai(r.returncode == 1 and not (s.data / "vae" / "e_audio.safetensors").exists() and not s.flag.exists() and not leftovers(s.data),
             "always wrong hash: exit 1, nothing renamed into place, no flag, no temporary file left")
        MODE.clear()

    # missing on the server
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        dockerfile(root / "Dockerfile")
        saved = FILES.pop("d_lora.safetensors")
        s = Site(root)
        r = s.run()
        FILES["d_lora.safetensors"] = saved
        vrai(r.returncode == 1 and not s.flag.exists(), "file not on the server (404): exit 1, no flag")

    # two replicas at once on the same /data
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        dockerfile(root / "Dockerfile")
        s1, s2 = Site(root, "r1"), Site(root, "r2", data=root / "data")
        p1 = subprocess.Popen([sys.executable, "-I", str(ICI / "poids_h3.py")], env=s1.env, stdout=subprocess.PIPE, text=True)
        p2 = subprocess.Popen([sys.executable, "-I", str(ICI / "poids_h3.py")], env=s2.env, stdout=subprocess.PIPE, text=True)
        p1.communicate(); p2.communicate()
        vrai(p1.returncode == 0 and p2.returncode == 0 and complete(s1) and complete(s2) and not leftovers(root / "data"), "two replicas together: both ready, files intact, no temporary left")

    # no token anywhere
    text = (ICI / "poids_h3.py").read_text() + (ICI / "Dockerfile").read_text()
    vrai("Authorization" not in text and "HF_TOKEN" not in text, "no token in the script or the Dockerfile")


try:
    main()
except BaseException as ex:
    import traceback
    print("ECHEC :", ex)
    traceback.print_exc()
    sys.exit(1)
print(f"tout passe ({ok})")
