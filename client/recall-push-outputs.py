#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""One-shot migration: push the LOCAL pipeline's finished outputs to the
recall server, so a tenant starts with its history already built instead of
waiting for a server-side LLM backfill.

Uploads (full-file replace via PUT /v1/outputs/<relpath>):
  ~/.claude/work-timeline/*.md                  -> work-timeline/*.md
  ~/.claude/work-timeline/threads/*             -> work-timeline/threads/*
  ~/.claude/scripts/.work-timeline-state.json   -> state.json  (timeline cursor,
                                                   so server builds continue
                                                   where the local run stopped)

The state files (state.json, threads/_cursor.json, threads/_registry.json)
overwrite the server's cursors, so they are uploaded only with --include-state.

  --prune   then delete work-timeline/** files that exist only on the server
            (state.json is never deleted; refused when there are no local
            work-timeline files, and unless --confirm-delete N is given with N
            equal to the number of files it would delete)
  --confirm-delete N
            the exact number of server files --prune is expected to delete
  --include-state
            also upload the state files listed above
  --verify  then check that the server's listing (path + sha256) matches the
            local work-timeline files exactly (the state files only with
            --include-state); exit 1 on any difference

Usage:
  RECALL_SERVER_URL=... RECALL_TOKEN=... recall-push-outputs.py
      [--include-state] [--prune --confirm-delete N] [--verify]
"""
import os
import sys
import glob
import json
import hashlib
import argparse
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

HOME = os.path.expanduser("~")
CONFIG_DIR = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(HOME, ".claude")
TIMELINE_DIR = os.path.join(CONFIG_DIR, "work-timeline")
STATE_FILE = os.path.join(CONFIG_DIR, "scripts", ".work-timeline-state.json")

SERVER_URL = os.environ.get("RECALL_SERVER_URL", "").rstrip("/")
TOKEN = os.environ.get("RECALL_TOKEN", "")
STATE_RELPATHS = ("state.json", "work-timeline/threads/_cursor.json",
                  "work-timeline/threads/_registry.json")
WORKERS = int(os.environ.get("RECALL_UPLOAD_WORKERS", "8"))


def request(method, path, data=None):
    req = urllib.request.Request(SERVER_URL + path, data=data, method=method)
    req.add_header("Authorization", "Bearer %s" % TOKEN)
    req.add_header("User-Agent", "recall-upload/1.0")
    if data is not None:
        req.add_header("Content-Type", "application/octet-stream")
    with urllib.request.urlopen(req, timeout=240) as r:   # a cold server restores first
        return r.read()


def put(relpath, data):
    request("PUT", "/v1/outputs/%s" % relpath, data)


def server_outputs():
    """{relpath: sha256} of the server's work-timeline/** outputs."""
    listing = json.loads(request("GET", "/v1/outputs").decode("utf-8"))
    return {f["path"]: f["sha256"] for f in listing.get("files", [])
            if f.get("path", "").startswith("work-timeline/")}


def prune(local, confirm):
    """Delete server outputs that have no local counterpart. Returns failures."""
    if not local:
        # A wrong CLAUDE_CONFIG_DIR or a fresh machine would delete every server output.
        print("  ! prune refused: no local work-timeline files in %s" % TIMELINE_DIR,
              file=sys.stderr)
        return 1
    doomed = sorted(set(server_outputs()) - set(local))
    if doomed and confirm != len(doomed):
        print("  ! prune refused: it would delete %d server files; pass --confirm-delete %d "
              "to proceed%s" % (len(doomed), len(doomed),
                                "" if confirm is None else " (got %d)" % confirm), file=sys.stderr)
        for relpath in doomed[:20]:
            print("    - %s" % relpath, file=sys.stderr)
        if len(doomed) > 20:
            print("    ... and %d more" % (len(doomed) - 20), file=sys.stderr)
        return 1
    failed = 0
    for relpath in doomed:
        try:
            request("DELETE", "/v1/outputs/%s" % urllib.parse.quote(relpath))
            print("  - %s" % relpath)
        except urllib.error.HTTPError as e:
            if e.code != 404:   # already gone is fine
                print("  ! delete %s: HTTP %d %s" % (relpath, e.code, e.reason), file=sys.stderr)
                failed += 1
    return failed


def verify(local, skip=()):
    """Compare the server listing with local sha256s, except `skip` paths.
    Returns the mismatch count."""
    remote = server_outputs()
    bad = 0
    compared = (set(remote) | set(local)) - set(skip)
    for relpath in sorted(compared):
        if relpath not in remote:
            why = "missing on the server"
        elif relpath not in local:
            why = "only on the server"
        else:
            with open(local[relpath], "rb") as f:
                if hashlib.sha256(f.read()).hexdigest() == remote[relpath]:
                    continue
            why = "sha256 differs"
        print("  ! %s: %s" % (relpath, why), file=sys.stderr)
        bad += 1
    print("verify: %d files compared, %d mismatched" % (len(compared), bad))
    return bad


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--prune", action="store_true",
                    help="delete work-timeline/** files that exist only on the server")
    ap.add_argument("--verify", action="store_true",
                    help="exit 1 unless the server listing matches the local files")
    ap.add_argument("--confirm-delete", type=int, metavar="N",
                    help="number of server files --prune must delete (required with --prune)")
    ap.add_argument("--include-state", action="store_true",
                    help="also upload state.json and threads/_cursor.json, _registry.json")
    args = ap.parse_args()

    if not SERVER_URL or not TOKEN:
        print("Set RECALL_SERVER_URL and RECALL_TOKEN.", file=sys.stderr)
        sys.exit(2)

    jobs = []   # (local_path, relpath)
    for p in sorted(glob.glob(os.path.join(TIMELINE_DIR, "*.md"))):
        jobs.append((p, "work-timeline/%s" % os.path.basename(p)))
    for p in sorted(glob.glob(os.path.join(TIMELINE_DIR, "threads", "*"))):
        if os.path.isfile(p):
            jobs.append((p, "work-timeline/threads/%s" % os.path.basename(p)))
    if os.path.exists(STATE_FILE):
        jobs.append((STATE_FILE, "state.json"))

    # Everything is "local" for --prune, even state files that are not uploaded
    local = {relpath: path for path, relpath in jobs if relpath.startswith("work-timeline/")}
    if not args.include_state:
        skipped = [r for _, r in jobs if r in STATE_RELPATHS]
        jobs = [j for j in jobs if j[1] not in STATE_RELPATHS]
        if skipped:
            print("skipped state files (use --include-state): %s" % ", ".join(skipped))

    def work(job):
        path, relpath = job
        with open(path, "rb") as f:
            data = f.read()
        put(relpath, data)
        return relpath, len(data)

    done = failed = total = 0
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        for fut in as_completed([pool.submit(work, j) for j in jobs]):
            try:
                relpath, n = fut.result()
            except (urllib.error.HTTPError, urllib.error.URLError, OSError) as e:
                print("  ! %s" % e, file=sys.stderr)
                failed += 1
                continue
            done += 1
            total += n
    print("outputs pushed: %d files (%d bytes), %d failed" % (done, total, failed))

    try:
        if args.prune:
            failed += prune(local, args.confirm_delete)
        if args.verify:
            failed += verify(local, () if args.include_state else STATE_RELPATHS)
    except (urllib.error.HTTPError, urllib.error.URLError, OSError, ValueError) as e:
        print("  ! listing: %s" % e, file=sys.stderr)   # e.g. 409 while the server builds
        failed += 1
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
