#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Remote-mode sync with the recall server (stdlib only, like the local scripts).

In remote mode the server builds the timeline and threads; this machine only
uploads its transcripts and downloads the built outputs:

  --stop   Stop hook. At most once per 10 minutes: run recall-upload.py, then pull.
  --pull   SessionStart hook (or by hand): download the outputs that changed.

Remote mode is on when RECALL_SERVER_URL and RECALL_TOKEN are both set, or when
$CLAUDE_CONFIG_DIR/recall-remote.json ({"url": ..., "token": ...}) exists.
Otherwise this script exits 0 at once: no output, no request, no file written.

Pull (GET /v1/outputs, then GET /v1/outputs/<path> per file):
  - only work-timeline/** files whose sha256 differs from the local copy are fetched
  - a body whose sha256 differs from the listing is not written
  - each file is written to a temp file in the same directory, then renamed
  - files that exist only locally are kept
  - 409 (server is building) and 404 are skipped with exit 0

Usage:
  recall-sync.py --stop [--log]
  recall-sync.py --pull [--log]
"""
import os
import re
import sys
import json
import time
import hashlib
import argparse
import tempfile
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

HOME = os.path.expanduser("~")
CONFIG_DIR = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(HOME, ".claude")
REMOTE_FILE = os.path.join(CONFIG_DIR, "recall-remote.json")
STAMP_FILE = os.path.join(CONFIG_DIR, "scripts", ".recall-sync-stamp")
LOG_FILE = os.path.join(CONFIG_DIR, "scripts", "recall-sync.log")
UPLOADER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "recall-upload.py")

STOP_INTERVAL = 10 * 60   # seconds; the Stop hook fires after every turn
TIMEOUT = 240             # a cold server restores its data before it answers
SAFE_SEGMENT = re.compile(r"^[A-Za-z0-9._-]{1,301}$")   # same rule as the server


def remote_mode():
    return bool((os.environ.get("RECALL_SERVER_URL") and os.environ.get("RECALL_TOKEN"))
                or os.path.exists(REMOTE_FILE))


def remote_config():
    """(url, token). Env wins over recall-remote.json. Raises ValueError when the
    file exists but does not hold both fields."""
    url, token = os.environ.get("RECALL_SERVER_URL"), os.environ.get("RECALL_TOKEN")
    if not (url and token):
        with open(REMOTE_FILE, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        url, token = cfg.get("url"), cfg.get("token")
        if not (isinstance(url, str) and url and isinstance(token, str) and token):
            raise ValueError("%s needs non-empty \"url\" and \"token\"" % REMOTE_FILE)
    return url.rstrip("/"), token


def synced_recently(now):
    try:
        with open(STAMP_FILE, "r", encoding="utf-8") as f:
            return now - float(f.read().strip()) < STOP_INTERVAL
    except (OSError, ValueError):
        return False


def http_get(url, token, path):
    req = urllib.request.Request(url + path, method="GET")
    req.add_header("Authorization", "Bearer %s" % token)
    # Cloudflare bot protection 403s the default Python-urllib/3.x UA
    req.add_header("User-Agent", "recall-upload/1.0")
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        return r.read()


def sha256_of(path):
    try:
        with open(path, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()
    except OSError:
        return None


def local_path(relpath):
    """Local target of a listed output, or None unless it is a safe
    work-timeline/** path."""
    parts = relpath.split("/")
    if len(parts) < 2 or parts[0] != "work-timeline" or relpath.endswith(".tmp"):
        return None
    if not all(SAFE_SEGMENT.match(p) and p not in (".", "..") for p in parts):
        return None
    return os.path.join(CONFIG_DIR, *parts)


def write_atomic(path, data):
    """Write to a unique temp file next to `path`, then rename over it, so a
    reader (or a concurrent pull) never sees a half-written file."""
    d = os.path.dirname(path)
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".%s." % os.path.basename(path), suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def pull(url, token):
    """Download changed outputs. Returns the exit code."""
    try:
        listing = json.loads(http_get(url, token, "/v1/outputs").decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code == 409:
            print("pull skipped: the server is building")
            return 0
        if e.code == 404:
            print("pull skipped: the server has no outputs endpoint")
            return 0
        print("pull failed: HTTP %d %s" % (e.code, e.reason), file=sys.stderr)
        return 1
    except (OSError, ValueError) as e:   # URLError and timeouts are OSErrors
        print("pull failed: %s" % e, file=sys.stderr)
        return 1

    got = same = failed = 0
    for item in listing.get("files", []):
        relpath, want = item.get("path") or "", item.get("sha256")
        path = local_path(relpath)
        if path is None or not want:
            continue
        if sha256_of(path) == want:
            same += 1
            continue
        try:
            data = http_get(url, token, "/v1/outputs/" + urllib.parse.quote(relpath))
        except urllib.error.HTTPError as e:
            if e.code == 404:
                continue   # deleted since the listing
            if e.code == 409:
                print("pull stopped: the server started a build")
                break
            print("  ! %s: HTTP %d %s" % (relpath, e.code, e.reason), file=sys.stderr)
            failed += 1
            continue
        except OSError as e:
            print("  ! %s: %s" % (relpath, e), file=sys.stderr)
            failed += 1
            continue
        if hashlib.sha256(data).hexdigest() != want:
            # changed after the listing; the next pull picks up the new version
            print("  ! %s: body does not match the listed sha256, not written" % relpath,
                  file=sys.stderr)
            continue
        try:
            write_atomic(path, data)
        except OSError as e:
            print("  ! %s: %s" % (relpath, e), file=sys.stderr)
            failed += 1
            continue
        got += 1
        print("  ↓ %s" % relpath)
    print("pull complete: %d downloaded, %d unchanged, %d failed" % (got, same, failed))
    return 1 if failed else 0


def main():
    ap = argparse.ArgumentParser()
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--stop", action="store_true",
                      help="Stop hook: at most once per 10 minutes, upload transcripts then pull")
    mode.add_argument("--pull", action="store_true", help="download the outputs that changed")
    ap.add_argument("--log", action="store_true",
                    help="append output to <config>/scripts/recall-sync.log (hooks show none)")
    args = ap.parse_args()

    if not remote_mode():
        return 0
    if args.stop:
        now = time.time()
        if synced_recently(now):
            return 0
        # Claim the window before the slow part so Stop hooks of other live
        # sessions skip instead of uploading the same bytes in parallel.
        os.makedirs(os.path.dirname(STAMP_FILE), exist_ok=True)
        with open(STAMP_FILE, "w", encoding="utf-8") as f:
            f.write(str(now))

    if args.log:
        os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)
        sys.stdout = sys.stderr = open(LOG_FILE, "a", encoding="utf-8", buffering=1)
        print("[%s] recall-sync %s" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                                       "--stop" if args.stop else "--pull"))
    try:
        url, token = remote_config()
    except (OSError, ValueError) as e:
        print("recall-sync: bad remote config: %s" % e, file=sys.stderr)
        return 1

    rc = 0
    if args.stop:
        env = dict(os.environ, RECALL_SERVER_URL=url, RECALL_TOKEN=token)
        up = subprocess.run([sys.executable, UPLOADER], env=env, stdin=subprocess.DEVNULL,
                            stdout=sys.stdout, stderr=sys.stderr)
        if up.returncode:
            print("upload failed (exit %d)" % up.returncode, file=sys.stderr)
            rc = 1
    return max(rc, pull(url, token))


if __name__ == "__main__":
    sys.exit(main())
