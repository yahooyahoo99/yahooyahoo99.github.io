"""Sabbaq's files on GitHub (Sabbaq migration 0384): the jobs come from the server (mirror_jobs), each result goes back to it
(mirror_report), both through the server's gate with this run's GitHub OIDC token. An upload is read back from GitHub and its digest compared before it is reported; the server checks its size
again before any driver is sent to it. Every failure is reported with its reason and tried again later by the server's schedule."""
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

URL = os.environ["SUPABASE_URL"].rstrip("/")
KEY = os.environ["SUPABASE_KEY"]
REPO = os.environ["REPO"]
TIMEOUT = 120
GATE = f"{URL}/functions/v1/mirror-gate"
SERVER_HOST = urllib.parse.urlsplit(URL).hostname
NAME = re.compile(r"^sabbaq-[0-9A-Za-z._-]{1,120}$")
# Where a GitHub release download may lead; the server's own files never redirect.
ASSET_HOSTS = {"release-assets.githubusercontent.com", "objects.githubusercontent.com"}


class Hops(urllib.request.HTTPRedirectHandler):
    """Every redirect checked again: only https, only from github.com to its release-asset hosts."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        src, dst = urllib.parse.urlsplit(req.full_url), urllib.parse.urlsplit(newurl)
        if src.hostname not in ({"github.com"} | ASSET_HOSTS) or dst.scheme != "https" or dst.hostname not in ASSET_HOSTS:
            raise RuntimeError(f"refused redirect to {dst.scheme}://{dst.hostname}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


OPENER = urllib.request.build_opener(Hops)


def oidc():
    """This run's identity, signed by GitHub for the server's gate (the job needs id-token: write)."""
    req = urllib.request.Request(os.environ["ACTIONS_ID_TOKEN_REQUEST_URL"] + "&audience=sabbaq-mirror",
                                 headers={"Authorization": "Bearer " + os.environ["ACTIONS_ID_TOKEN_REQUEST_TOKEN"]})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())["value"]


def gate(body):
    """The server's only door for this workflow: the run's OIDC token, renewed for each call (it lives minutes)."""
    req = urllib.request.Request(GATE, data=json.dumps(body).encode(), method="POST",
                                 headers={"Authorization": "Bearer " + oidc(), "apikey": KEY, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read() or b"null")


def fetch(url, host=None):
    """The body and headers; raises on anything but 200, and on a body shorter than announced. Only https, and only the
    server's own host (or the one given): a job never makes this workflow read anything else."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" or parts.hostname != (host or SERVER_HOST):
        raise RuntimeError(f"refused address {parts.scheme}://{parts.hostname}")
    req = urllib.request.Request(url, headers={"User-Agent": "sabbaq-downloads", "Cache-Control": "no-cache"})
    with OPENER.open(req, timeout=TIMEOUT) as r:
        if r.status != 200:
            raise RuntimeError(f"{r.status} {url}")
        data = r.read()
        want = r.headers.get("Content-Length")
        if want is not None and int(want) != len(data):
            raise RuntimeError(f"short body {len(data)}/{want}")
        return data, r.headers


def gh(*args, ok_missing=False):
    p = subprocess.run(["gh", *args, "-R", REPO], capture_output=True, text=True)
    if p.returncode != 0:
        if ok_missing and ("not found" in p.stderr.lower() or "404" in p.stderr):
            return False
        raise RuntimeError(f"gh {args[0]} {args[1]}: {p.stderr.strip()[:200]}")
    return True


def ensure_release(tag):
    if not gh("release", "view", tag, ok_missing=True):
        gh("release", "create", tag, "--title", tag, "--latest=false",
           "--notes", "Sabbaq download files, kept by the server (do not edit by hand).")


def read_back(tag, asset, want_sha, size):
    url = f"https://github.com/{REPO}/releases/download/{tag}/{asset}"
    last = ""
    for wait in (0, 5, 15, 30):
        time.sleep(wait)
        try:
            data, _ = fetch(url, host="github.com")
            got = hashlib.sha256(data).hexdigest()
            if len(data) == size and got == want_sha:
                return
            last = f"read back {len(data)} bytes, digest {got[:12]}"
        except (urllib.error.URLError, RuntimeError, TimeoutError) as e:
            last = f"read back: {e}"[:200]
    raise RuntimeError(last)


plain_cache = {}


def plain_of(job):
    if job["file"] not in plain_cache:
        plain_cache[job["file"]] = fetch(job["plain"])[0]
    return plain_cache[job["file"]]


def upload(job):
    plain = plain_of(job)
    if job["kind"] == "plain":
        data = plain
    else:
        tail, headers = fetch(job["tail"])
        body_end, source, total = (int(headers[h]) for h in ("X-Sabbaq-Body-End", "X-Sabbaq-Source-Size", "X-Sabbaq-Total"))
        if source != len(plain):
            raise RuntimeError(f"the plain file is {len(plain)} bytes, the server's {source}")
        data = plain[:body_end] + tail
        if len(data) != total:
            raise RuntimeError(f"built {len(data)} bytes, the server's {total}")
    sha = hashlib.sha256(data).hexdigest()
    ensure_release(job["tag"])
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, job["asset"])
        with open(path, "wb") as f:
            f.write(data)
        gh("release", "upload", job["tag"], path, "--clobber")
    read_back(job["tag"], job["asset"], sha, len(data))
    return len(data), sha


def main():
    jobs = gate({"op": "jobs"}) or []
    print(f"{len(jobs)} jobs")
    failed = 0
    for job in jobs:
        try:
            # The names go to the file system and to gh: only the server's own pattern, never an option or a path.
            if not (NAME.match(job["tag"]) and NAME.match(job["asset"]) and job["asset"].endswith(".apk")):
                raise RuntimeError("refused name")
            if job["op"] == "remove":
                gh("release", "delete-asset", job["tag"], job["asset"], "-y", ok_missing=True)
                gate({"op": "report", "kind": "remove", "token": job["token"], "ok": True})
                print(f"removed {job['tag']}/{job['asset']}")
            else:
                size, sha = upload(job)
                gate({"op": "report", "kind": "upload", "token": job["token"], "ok": True, "size": size, "sha256": sha})
                print(f"uploaded {job['tag']}/{job['asset']} {size} {sha[:12]}")
        except Exception as e:  # each job reports its own failure; the others go on
            failed += 1
            reason = f"{type(e).__name__}: {e}"[:300]
            print(f"failed {job['tag']}/{job['asset']}: {reason}", file=sys.stderr)
            try:
                gate({"op": "report", "kind": job["op"], "token": job["token"], "ok": False, "error": reason})
            except Exception as r:
                print(f"report failed: {r}", file=sys.stderr)
    # A failed job is the server's to try again; the run fails so the repository's Actions page shows it.
    sys.exit(1 if failed else 0)


main()
