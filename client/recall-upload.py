#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Incremental transcript uploader (stdlib only, like the local scripts).

Scans ~/.claude/projects/**/*.jsonl and uploads the appended bytes since the
last run to the recall server. Codex sessions ride along: codex-mirror.py first
converts them into the same shape under ~/.claude/recall-codex/projects, and
those files are uploaded under their codex-* project names, tagged with the
machine id "<id>-codex" (label "<label> · Codex") so the timeline names the tool.
CCRECALL_CODEX=0 turns this off. Per-file state guards against the (rare) cases
where a transcript is not a pure append:

  - (inode, size) tracking: a shrunk file resets the offset and re-uploads
    from 0 with X-Truncate. A replaced file (new inode) does the same unless
    it is at least as long as the committed offset and the anchor still matches.
  - boundary anchor: SHA-256 of the last 256 bytes before the committed offset;
    if those bytes changed, the prefix diverged → re-upload from 0.
  - complete lines only: deltas are cut at the last newline, so a record being
    written mid-flush is never half-sent.

Server protocol: POST /v1/ingest/{project}/{file} with X-Base-Offset; a 409
carries the server's current size and we retry from there (append-only ⇒ the
prefix content matches).

Every ingest POST carries X-Recall-Machine: <id>. Sessions whose first user
message starts with [work-timeline-internal] are never uploaded.

Machine identity is computed at run time (never stored in recall-remote.json):
  id    first 12 hex chars of sha256(IOPlatformUUID), else sha256(hostname)
  label scutil ComputerName on macOS, else hostname
Overrides: $CLAUDE_CONFIG_DIR/scripts/.recall-machine.json {"id", "label"};
env RECALL_MACHINE_ID / RECALL_MACHINE_LABEL win over the file.

Usage:
  RECALL_SERVER_URL=http://127.0.0.1:8300 RECALL_TOKEN=... recall-upload.py [--full] [--claim]

  --claim   tag every file already in the local upload state with this
            machine's id on the server (only untagged server files change);
            uploads nothing.
"""
import os
import sys
import json
import re
import glob
import socket
import hashlib
import argparse
import subprocess
import threading
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

HOME = os.path.expanduser("~")
CONFIG_DIR = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(HOME, ".claude")
PROJECTS_DIR = os.path.join(CONFIG_DIR, "projects")
CODEX_PROJECTS_DIR = os.path.join(CONFIG_DIR, "recall-codex", "projects")
CODEX_DIR_PREFIX = "codex-"
CODEX_MIRROR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "codex-mirror.py")
CODEX_ENABLED = os.environ.get("CCRECALL_CODEX", "1") != "0"
STATE_FILE = os.path.join(CONFIG_DIR, "scripts", ".recall-upload-state.json")

SERVER_URL = os.environ.get("RECALL_SERVER_URL", "").rstrip("/")
TOKEN = os.environ.get("RECALL_TOKEN", "")
MACHINE_FILE = os.path.join(CONFIG_DIR, "scripts", ".recall-machine.json")
MACHINE_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
INTERNAL_PREFIX = "[work-timeline-internal]"
INTERNAL_SCAN_BYTES = 1024 * 1024
CLAIM_CHUNK = 1000
MACHINE_ID = ""
ANCHOR_BYTES = 256
MAX_DELTA = 4 * 1024 * 1024   # upload in chunks the server accepts comfortably
WORKERS = int(os.environ.get("RECALL_UPLOAD_WORKERS", "8"))


def load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(state):
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f)
    os.replace(tmp, STATE_FILE)


def _run(cmd):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=10).stdout
    except Exception:
        return ""


def machine_id():
    """12 hex chars of sha256(hardware UUID), else of the hostname; overridable."""
    override = machine_overrides().get("id")
    if override is not None:
        if MACHINE_ID_RE.fullmatch(str(override)):
            return str(override)
        print("ignoring invalid machine id override %r" % (override,), file=sys.stderr)
    m = re.search(r'"IOPlatformUUID"\s*=\s*"([^"]+)"',
                  _run(["ioreg", "-rd1", "-c", "IOPlatformExpertDevice"]))
    seed = m.group(1) if m else socket.gethostname()
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:12]


def machine_label():
    """Human-readable machine name (may be non-ASCII); overridable."""
    override = machine_overrides().get("label")
    if override is not None and str(override).strip():
        return str(override).strip()[:64]
    name = ""
    if sys.platform == "darwin":
        name = _run(["scutil", "--get", "ComputerName"]).strip()
    return (name or socket.gethostname() or "unknown").strip()[:64]


def machine_overrides():
    """{"id": ..., "label": ...} from the per-machine file, then env on top."""
    out = {}
    try:
        with open(MACHINE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        for k in ("id", "label"):
            if isinstance(data, dict) and data.get(k) is not None:
                out[k] = data[k]
    except Exception:
        pass
    for k, env in (("id", "RECALL_MACHINE_ID"), ("label", "RECALL_MACHINE_LABEL")):
        if os.environ.get(env):
            out[k] = os.environ[env]
    return out


def is_codex(relpath):
    return relpath.startswith(CODEX_DIR_PREFIX)


def machine_for(relpath):
    """The id a file is tagged with: Codex mirrors get their own, so the server
    shows which tool a conversation came from."""
    if MACHINE_ID and is_codex(relpath):
        return MACHINE_ID + "-codex"
    return MACHINE_ID


def refresh_codex_mirror():
    """Convert new Codex session records before scanning. Never fatal."""
    if not CODEX_ENABLED or not os.path.exists(CODEX_MIRROR):
        return
    try:
        subprocess.run([sys.executable, CODEX_MIRROR, "--quiet"], stdin=subprocess.DEVNULL,
                       timeout=300)
    except (OSError, subprocess.SubprocessError) as e:
        print("  ! codex mirror not refreshed: %s" % e, file=sys.stderr)


def transcript_files():
    """[(path, relpath)] for Claude Code transcripts and Codex mirrors."""
    roots = [PROJECTS_DIR] + ([CODEX_PROJECTS_DIR] if CODEX_ENABLED else [])
    out = []
    for i, root in enumerate(roots):
        for path in glob.glob(os.path.join(root, "*", "*.jsonl")):
            relpath = "%s/%s" % (os.path.basename(os.path.dirname(path)), os.path.basename(path))
            if is_codex(relpath) != (i == 1):
                continue   # a Claude project directory that happens to be named codex-*
            out.append((path, relpath))
    return out


def register_label(state, mid, label, key="machine"):
    """PUT the label once per (id, label) change. Failure only warns."""
    pair = {"id": mid, "label": label}
    if state.get(key) == pair:
        return
    try:
        body = json.dumps({"label": label}).encode("utf-8")
        with http("PUT", "/v1/machines/%s" % mid, data=body,
                  headers={"Content-Type": "application/json"}):
            pass
    except (urllib.error.URLError, OSError, ValueError) as e:
        print("  ! machine label not registered: %s" % e, file=sys.stderr)
        return
    state[key] = pair
    save_state(state)


def claim_files(files, mid):
    """Tag already-uploaded files with this machine's id. Returns (claimed, skipped)."""
    paths = sorted(rp for rp, e in files.items() if not e.get("internal") and not is_codex(rp))
    claimed = skipped = 0
    for i in range(0, len(paths), CLAIM_CHUNK):
        body = json.dumps({"files": paths[i:i + CLAIM_CHUNK]}).encode("utf-8")
        with http("POST", "/v1/machines/%s/claim" % mid, data=body,
                  headers={"Content-Type": "application/json"}) as r:
            res = json.load(r)
        claimed += res.get("claimed", 0)
        skipped += res.get("skipped", 0)
    return claimed, skipped


def is_internal(f):
    """True if the first non-meta user message starts with [work-timeline-internal]."""
    f.seek(0)
    head = f.read(INTERNAL_SCAN_BYTES)
    for line in head.split(b"\n")[:-1] if b"\n" in head else []:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict) or rec.get("type") != "user" or rec.get("isMeta"):
            continue
        content = (rec.get("message") or {}).get("content")
        if isinstance(content, list):
            content = "".join(b.get("text", "") for b in content
                              if isinstance(b, dict) and b.get("type") == "text")
        if isinstance(content, str) and content.strip():
            return content.lstrip().startswith(INTERNAL_PREFIX)
    return False


def anchor_of(f, offset):
    """SHA-256 hex of the ANCHOR_BYTES before `offset` (or fewer at file head)."""
    start = max(0, offset - ANCHOR_BYTES)
    f.seek(start)
    return hashlib.sha256(f.read(offset - start)).hexdigest()


def http(method, path, data=None, headers=None):
    req = urllib.request.Request(SERVER_URL + path, data=data, method=method)
    req.add_header("Authorization", "Bearer %s" % TOKEN)
    # Cloudflare bot protection 403s the default Python-urllib/3.x UA
    req.add_header("User-Agent", "recall-upload/1.0")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    return urllib.request.urlopen(req, timeout=240)   # a cold server restores before answering


def post_delta(relpath, base_offset, data, truncate=False):
    """Returns the server's new size, or the server's current size on 409."""
    proj, name = relpath.split("/", 1)
    headers = {"X-Base-Offset": str(base_offset), "Content-Type": "application/octet-stream"}
    if MACHINE_ID:
        headers["X-Recall-Machine"] = machine_for(relpath)
    if truncate:
        headers["X-Truncate"] = "1"
    try:
        with http("POST", "/v1/ingest/%s/%s" % (proj, name), data=data, headers=headers) as r:
            return json.load(r)["size"], False
    except urllib.error.HTTPError as e:
        if e.code == 409:
            return json.load(e)["detail"]["current_size"], True
        raise


def upload_file(path, relpath, entry, full=False):
    """Upload the delta for one file. Mutates and returns `entry`."""
    st = os.stat(path)
    size, inode = st.st_size, st.st_ino

    offset = entry.get("offset", 0)
    diverged = full
    if size < offset:
        diverged = True   # shrunk file
    elif entry.get("inode") != inode and not (offset > 0 and entry.get("anchor")):
        diverged = True   # replaced file with no anchor to prove it is the same content
    if not diverged and offset > 0 and entry.get("anchor"):
        with open(path, "rb") as f:
            if anchor_of(f, offset) != entry["anchor"]:
                diverged = True   # prefix bytes changed under us

    if diverged:
        offset = 0

    with open(path, "rb") as f:
        if offset == 0 and is_internal(f):
            return {"internal": True, "inode": inode, "mtime": st.st_mtime}, 0
        f.seek(offset)
        pending = f.read()
        # complete lines only — hold back a trailing partial record
        cut = pending.rfind(b"\n")
        if cut < 0:
            pending = b""
        else:
            pending = pending[:cut + 1]

        sent = 0
        base = offset
        truncate = diverged
        while sent < len(pending):
            chunk = pending[sent:sent + MAX_DELTA]
            new_size, mismatch = post_delta(relpath, base, chunk, truncate=truncate)
            truncate = False
            if mismatch:
                # Server is at a different offset. Append-only ⇒ same prefix:
                # adopt the server's size and re-cut our delta from there.
                if new_size > size:
                    # server has MORE than local (shouldn't happen) — start over
                    new_size, _ = post_delta(relpath, 0, b"", truncate=True)
                base = new_size
                f.seek(base)
                pending = f.read()
                cut = pending.rfind(b"\n")
                pending = b"" if cut < 0 else pending[:cut + 1]
                sent = 0
                continue
            sent += len(chunk)
            base = new_size

        entry.pop("internal", None)
        entry.update({"inode": inode, "offset": base, "mtime": st.st_mtime})
        entry["anchor"] = anchor_of(f, base)
    return entry, base - (0 if diverged else offset)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--full", action="store_true",
                    help="ignore state and re-upload everything from 0")
    ap.add_argument("--claim", action="store_true",
                    help="tag files already in the local state with this machine's id; no upload")
    ap.add_argument("--project", help="only project dirs containing this substring")
    args = ap.parse_args()

    if not SERVER_URL or not TOKEN:
        print("Set RECALL_SERVER_URL and RECALL_TOKEN.", file=sys.stderr)
        sys.exit(2)

    global MACHINE_ID
    MACHINE_ID = machine_id()
    state = load_state()
    files = state.setdefault("files", {})
    register_label(state, MACHINE_ID, machine_label())

    if args.claim:
        try:
            claimed, skipped = claim_files(files, MACHINE_ID)
        except (urllib.error.URLError, OSError, ValueError) as e:
            print("claim failed: %s" % e, file=sys.stderr)
            sys.exit(1)
        print("claim complete: %d files claimed, %d skipped (machine %s)"
              % (claimed, skipped, MACHINE_ID))
        return

    uploaded = skipped = 0
    total_bytes = 0

    refresh_codex_mirror()
    todo = []
    for path, relpath in transcript_files():
        if args.project and args.project not in relpath:
            continue
        try:
            st = os.stat(path)
        except OSError:
            continue
        entry = files.get(relpath, {})
        # cheap skip: unchanged since last committed state
        if (not args.full and entry.get("inode") == st.st_ino
                and entry.get("mtime") == st.st_mtime
                and (entry.get("internal") or entry.get("offset") == st.st_size)):
            skipped += 1
            continue
        todo.append((st.st_mtime, path, relpath, dict(entry)))   # copy: workers never touch `files`
    if any(is_codex(t[2]) for t in todo):
        register_label(state, machine_for(CODEX_DIR_PREFIX), machine_label()[:56] + " · Codex",
                       key="codex_machine")
    todo.sort(key=lambda t: (-t[0], t[2]))   # newest first: a daily cap delays old files
    todo = [t[1:] for t in todo]

    cap_hit = threading.Event()   # daily byte cap → every later POST 429s; stop early

    def work(item):
        path, relpath, entry = item
        if cap_hit.is_set():
            return ("cap", relpath, None, 0)
        try:
            entry, delta = upload_file(path, relpath, entry, full=args.full)
            return ("ok", relpath, entry, delta)
        except urllib.error.HTTPError as e:
            if e.code == 429:
                cap_hit.set()
                return ("cap", relpath, None, 0)
            return ("err", relpath, "HTTP %d %s" % (e.code, e.reason), 0)
        except (OSError, ValueError) as e:
            return ("err", relpath, str(e), 0)

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        for fut in as_completed([pool.submit(work, item) for item in todo]):
            status, relpath, payload, delta = fut.result()
            if status == "err":
                print("  ! %s: %s" % (relpath, payload), file=sys.stderr)
                continue
            if status == "cap":
                continue
            files[relpath] = payload
            save_state(state)   # per-file commit (main thread only) — a crash resumes cleanly
            if delta:
                uploaded += 1
                total_bytes += delta
                print("  ↑ %s (+%d bytes)" % (relpath, delta))

    print("upload complete: %d files uploaded (%d bytes), %d unchanged"
          % (uploaded, total_bytes, skipped))
    if cap_hit.is_set():
        print("daily ingest cap reached — re-run tomorrow to continue", file=sys.stderr)


if __name__ == "__main__":
    main()
