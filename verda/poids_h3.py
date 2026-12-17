#!/usr/bin/env python3
"""Puts the five H3 weight files on the shared disk (/data) and links them into ComfyUI. Standard library only.

The URLs, folders and SHA-256 are read from the service's own Dockerfile (services/h3/Dockerfile, copied into the image
as POIDS_SOURCE): one list for the RunPod image build and for this script, never two copies.

  1. A witness file next to the weights (name, SHA-256 and size of each file, written after a full check) lets the next
     starts trust a file whose size is the recorded one: no re-reading of 44 GB. Any other file is hashed.
  2. A file that is missing or has the wrong hash is downloaded to its own temporary name (".part.<random>"), cut
     downloads are resumed with a Range request, the hash is checked, then the file is renamed into place. Two replicas
     starting together each use their own temporary name; the renames are atomic and carry identical bytes, so the last
     one wins harmlessly (it costs a second download, not a corruption; no lock on a shared disk).
  3. Each file is linked into ComfyUI's models/ folder, and a flag file says "weights ready" (read by the gateway).

Public repository: no token, none in the image. Exit 0 when everything is in place, 1 otherwise.
"""
import hashlib
import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

SOURCE = Path(os.environ.get("POIDS_SOURCE", "/opt/poids-h3.Dockerfile"))
DATA = Path(os.environ.get("POIDS_DATA", "/data/poids"))
MODELS = Path(os.environ.get("COMFY_MODELS", "/opt/ComfyUI/models"))
FLAG = Path(os.environ.get("WEIGHTS_FLAG", "/tmp/poids-prets"))
ATTEMPTS = int(os.environ.get("POIDS_TENTATIVES", 5))
PAUSE_S = float(os.environ.get("POIDS_PAUSE_S", 3))
STALE_S = 6 * 3600     # a temporary file older than this belongs to a replica that died
CHUNK = 8 * 1024 * 1024


def say(*a):
    print("poids:", *a, flush=True)


def read_specs(path):
    """-> [{"url", "dir", "sha", "name"}] from the `RUN descendre-poids "<url>" <folder> <sha256>` lines."""
    text = Path(path).read_text().replace("\\\n", " ")
    args = dict(re.findall(r"^ARG\s+(\w+)=(\S+)", text, re.M))
    specs = []
    for url, folder, sha in re.findall(r'descendre-poids\s+"([^"]+)"\s+(\S+)\s+([0-9a-f]{64})', text):
        url = re.sub(r"\$\{?(\w+)\}?", lambda m: args.get(m.group(1), m.group(0)), url)
        specs.append({"url": url, "dir": folder, "sha": sha, "name": os.path.basename(url.split("?")[0])})
    return specs


def sha256_of(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(CHUNK):
            h.update(chunk)
    return h.hexdigest()


def fetch_aria2(url, tmp):
    """One attempt with aria2c (in the image, 16 connections as descendre-poids): -c resumes from tmp and its .aria2 file."""
    subprocess.run(["aria2c", "-q", "-c", "-x", "16", "-s", "16", "-k", "64M", "--file-allocation=none",
                    "--auto-file-renaming=false", "--allow-overwrite=true", "--max-tries=1",
                    "-d", str(tmp.parent), "-o", tmp.name, url], check=True)


def fetch_urllib(url, tmp):
    """One attempt, standard library only (used where aria2c is absent): appends to tmp (resuming where it stopped). Raises on any cut."""
    have = tmp.stat().st_size if tmp.exists() else 0
    req = urllib.request.Request(url, headers={"Range": f"bytes={have}-"} if have else {})
    try:
        resp = urllib.request.urlopen(req, timeout=60)
    except urllib.error.HTTPError as e:
        if e.code == 416:      # asked past the end: the temporary file is already whole (or wrong: the hash decides)
            return
        raise
    with resp:
        if resp.status == 206:
            expected = have + int(resp.headers["Content-Length"])
            mode = "ab"
        else:                  # the server ignored Range: start again
            expected = int(resp.headers["Content-Length"]) if resp.headers.get("Content-Length") else None
            mode, have = "wb", 0
        got = have
        with open(tmp, mode) as out:
            while chunk := resp.read(CHUNK):
                out.write(chunk)
                got += len(chunk)
    if expected is not None and got != expected:
        raise http.client.IncompleteRead(b"", expected - got)


def fetch(url, tmp):
    (fetch_aria2 if shutil.which("aria2c") else fetch_urllib)(url, tmp)


def download(spec, final):
    tmp = final.with_name(f"{final.name}.part.{uuid.uuid4().hex[:12]}")
    try:
        for attempt in range(1, ATTEMPTS + 1):
            try:
                fetch(spec["url"], tmp)
            except (OSError, http.client.HTTPException, ValueError, subprocess.CalledProcessError) as e:   # URLError and timeouts are OSErrors
                say(f"{spec['name']}: attempt {attempt}/{ATTEMPTS} cut ({type(e).__name__})")
                time.sleep(PAUSE_S)
                continue
            if sha256_of(tmp) == spec["sha"]:
                os.replace(tmp, final)
                return True
            say(f"{spec['name']}: wrong hash on attempt {attempt}/{ATTEMPTS}, starting again")
            tmp.unlink(missing_ok=True)
            tmp.with_name(tmp.name + ".aria2").unlink(missing_ok=True)
        return False
    finally:
        tmp.unlink(missing_ok=True)   # after os.replace there is nothing left to remove
        tmp.with_name(tmp.name + ".aria2").unlink(missing_ok=True)


def clean_stale(folder):
    for p in list(folder.glob("*.part.*")):
        try:
            if time.time() - p.stat().st_mtime > STALE_S:
                p.unlink()
        except OSError:
            pass


def link(src, dst):
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(f".{dst.name}.{uuid.uuid4().hex[:8]}")
    os.symlink(src, tmp)
    os.replace(tmp, dst)


def main():
    FLAG.unlink(missing_ok=True)
    specs = read_specs(SOURCE)
    if len(specs) != 5:
        say(f"expected 5 files in {SOURCE.name}, found {len(specs)}")
        return 1
    DATA.mkdir(parents=True, exist_ok=True)
    witness_path = DATA / ".verifies.json"
    try:
        witness = json.loads(witness_path.read_text())
    except (OSError, ValueError):
        witness = {}
    new_witness = {}
    for s in specs:
        folder = DATA / s["dir"]
        folder.mkdir(parents=True, exist_ok=True)
        clean_stale(folder)
        final = folder / s["name"]
        size = final.stat().st_size if final.exists() else None
        known = witness.get(s["name"])
        if size is not None and known and known["sha"] == s["sha"] and known["size"] == size:
            say(f"{s['name']}: trusted (witness, size {size})")
        else:
            if size is not None and sha256_of(final) != s["sha"]:
                say(f"{s['name']}: wrong hash, removed")
                final.unlink()
                size = None
            if size is None:
                say(f"{s['name']}: downloading")
                if not download(s, final):
                    say(f"{s['name']}: failed")
                    return 1
            say(f"{s['name']}: verified")
        new_witness[s["name"]] = {"sha": s["sha"], "size": final.stat().st_size}
    tmp = witness_path.with_name(f".verifies.{uuid.uuid4().hex[:8]}")
    tmp.write_text(json.dumps(new_witness))
    os.replace(tmp, witness_path)
    for s in specs:
        link(DATA / s["dir"] / s["name"], MODELS / s["dir"] / s["name"])
    FLAG.write_text("ok\n")
    say("ready")
    return 0


if __name__ == "__main__":
    sys.exit(main())
