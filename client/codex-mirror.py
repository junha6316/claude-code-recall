#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Mirror Codex sessions as Claude Code-shaped transcripts (stdlib only).

Codex writes one rollout file per session under $CODEX_HOME/sessions/YYYY/MM/DD/
(and archived_sessions/). This converts each interactive session, incrementally,
into a JSONL file with the same record shape as a Claude Code transcript:

  <config>/recall-codex/projects/codex-<cwd slug>/<session id>.jsonl

so the timeline builder, the raw search and the uploader read Codex work with
the code they already have. The mirror lives outside <config>/projects, so
Claude Code neither lists these sessions nor cleans them up.

What is kept: user prompts, assistant messages, tool calls and (shortened) tool
results. What is dropped: system and developer instructions, injected context
(<environment_context>, AGENTS.md), reasoning, token accounting, account ids.

Which sessions: only those a person started. Automatic reviews and spawned
sub-agents are skipped, and so are `codex exec` runs unless
CCRECALL_CODEX_INCLUDE_EXEC=1 (they are usually launched by another agent).

Mirror files are append-only, like the transcripts the uploader expects. When a
rollout shrinks or is replaced, its mirror is rebuilt from the start.

Usage:
  codex-mirror.py            convert what is new since the last run
  codex-mirror.py --full     rebuild every mirror file from scratch
"""
import os
import re
import sys
import json
import glob
import time
import argparse

try:
    import fcntl
except ImportError:   # non-POSIX
    fcntl = None

HOME = os.path.expanduser("~")
CONFIG_DIR = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(HOME, ".claude")
CODEX_HOME = os.environ.get("CODEX_HOME") or os.path.join(HOME, ".codex")
MIRROR_DIR = os.path.join(CONFIG_DIR, "recall-codex", "projects")
STATE_FILE = os.path.join(CONFIG_DIR, "scripts", ".codex-mirror-state.json")
LOCK_FILE = os.path.join(CONFIG_DIR, "scripts", ".codex-mirror.lock")

DIR_PREFIX = "codex-"
TOOL_RESULT_CHARS = 4000
INCLUDE_EXEC = os.environ.get("CCRECALL_CODEX_INCLUDE_EXEC") == "1"
SID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
# A rewound or forked conversation continues in rollout-<time>-<root id>_<thread id>.jsonl,
# and every such file repeats the root id in its header. The last id in the file
# name is the one that is unique per file.
NAME_ID_RE = re.compile(r"([0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12})\.jsonl$")
# Context the harness sends in the user role: one XML-ish wrapper around the
# whole message (<environment_context>…</environment_context>).
WRAPPED_RE = re.compile(r"^<([A-Za-z_][\w-]*)>.*</\1>$", re.S)
# Only these wrappers are dropped: others can hold the person's own words
# (<send_user_message_question_reply> is their answer to a question).
INJECTED_TAGS = ("environment_context", "external_codex_apps_open_page", "turn_aborted",
                 "heartbeat", "user_instructions")
INJECTED_PREFIXES = ("# AGENTS.md instructions",)
# Turns a scheduled automation starts by itself. Nobody asked for them, so the
# replies and tool calls that follow are left out until the next turn a person starts.
AUTOMATION_TAGS = ("heartbeat",)
AUTOMATION_TRIGGER_PREFIX = "automation"


def load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            state = json.load(f)
    except Exception:
        state = {}
    if not isinstance(state, dict):
        state = {}
    state.setdefault("paths", {})      # rollout path -> session id
    state.setdefault("sessions", {})   # session id -> progress
    return state


def save_state(state):
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f)
    os.replace(tmp, STATE_FILE)


def rollout_paths():
    paths = glob.glob(os.path.join(CODEX_HOME, "sessions", "*", "*", "*", "rollout-*.jsonl"))
    paths += glob.glob(os.path.join(CODEX_HOME, "archived_sessions", "rollout-*.jsonl"))
    return sorted(paths)


def read_meta(path):
    """The session_meta payload on the first line, or None when the line is
    missing, still being written, or not a session_meta record."""
    try:
        with open(path, "rb") as f:
            line = f.readline()
    except OSError:
        return None
    if not line.endswith(b"\n"):
        return None
    try:
        rec = json.loads(line)
    except ValueError:
        return None
    if not isinstance(rec, dict) or rec.get("type") != "session_meta":
        return None
    payload = rec.get("payload")
    return payload if isinstance(payload, dict) else None


def skip_reason(meta):
    """Why this session is not mirrored, or None to mirror it."""
    source = meta.get("source")
    if isinstance(source, dict):          # {"subagent": ...}: reviews, spawned agents
        return "subagent"
    if meta.get("thread_source") not in (None, "user"):
        return str(meta.get("thread_source"))
    if source == "exec" or meta.get("originator") == "codex_exec":
        return "exec"             # mirrored anyway when CCRECALL_CODEX_INCLUDE_EXEC=1
    return None


def dir_for(cwd):
    slug = re.sub(r"[^A-Za-z0-9]", "-", cwd or "")[:200]
    return DIR_PREFIX + (slug or "unknown")


def text_of(content):
    """Joined text of a Codex content list ([{type: input_text|output_text, text}])."""
    if isinstance(content, str):
        return content
    parts = []
    for b in content if isinstance(content, list) else []:
        if isinstance(b, dict) and isinstance(b.get("text"), str):
            parts.append(b["text"])
    return "\n".join(parts)


def is_injected(text):
    t = text.strip()
    if not t or t.startswith(INJECTED_PREFIXES):
        return True
    m = WRAPPED_RE.match(t)
    return bool(m) and m.group(1) in INJECTED_TAGS


def clip(text, limit):
    if len(text) <= limit:
        return text
    return text[:limit] + "… (%d more chars)" % (len(text) - limit)


def _user(ctx, ts, content):
    rec = {"type": "user", "sessionId": ctx["sid"], "timestamp": ts, "source": "codex",
           "cwd": ctx.get("cwd"), "message": {"role": "user", "content": content}}
    if ctx.get("branch"):
        rec["gitBranch"] = ctx["branch"]
    return rec


def _assistant(ctx, ts, blocks):
    return {"type": "assistant", "sessionId": ctx["sid"], "timestamp": ts, "source": "codex",
            "message": {"role": "assistant", "model": ctx.get("model"), "content": blocks}}


def convert(rec, ctx):
    """Claude-shaped records for one rollout record. Updates ctx (cwd, model,
    branch) from the records that carry them."""
    if not isinstance(rec, dict):
        return []
    payload = rec.get("payload")
    if not isinstance(payload, dict):
        return []
    kind, ts = rec.get("type"), rec.get("timestamp")

    if kind in ("session_meta", "turn_context"):
        if isinstance(payload.get("cwd"), str):
            ctx["cwd"] = payload["cwd"]
        if isinstance(payload.get("model"), str):
            ctx["model"] = payload["model"]
        git = payload.get("git")
        if isinstance(git, dict) and isinstance(git.get("branch"), str):
            ctx["branch"] = git["branch"]
        return []

    if kind == "event_msg" and payload.get("type") == "task_started":
        attribution = payload.get("turn_attribution")
        trigger = attribution.get("turn_trigger") if isinstance(attribution, dict) else None
        ctx["muted"] = isinstance(trigger, str) and trigger.startswith(AUTOMATION_TRIGGER_PREFIX)
        return []

    if kind == "event_msg":
        # File edits carry their paths only here; the timeline infers which
        # repository a session was about from tool_use file paths.
        item = payload.get("item")
        if payload.get("type") == "item_completed" and isinstance(item, dict) \
                and item.get("type") == "FileChange" and isinstance(item.get("changes"), dict):
            blocks = [] if ctx.get("muted") else [
                {"type": "tool_use", "name": "FileChange", "input": {"file_path": p}}
                for p in item["changes"] if isinstance(p, str)]
            return [_assistant(ctx, ts, blocks)] if blocks else []
        return []

    if kind != "response_item":
        return []
    ptype = payload.get("type")
    if ptype == "message":
        text = text_of(payload.get("content")).strip()
        role = payload.get("role")
        if role == "user":
            if not is_injected(text):
                ctx["muted"] = False
                return [_user(ctx, ts, text)]
            m = WRAPPED_RE.match(text)
            if m and m.group(1) in AUTOMATION_TAGS:
                ctx["muted"] = True
            return []
        if ctx.get("muted"):
            return []
        if role == "assistant" and text:
            return [_assistant(ctx, ts, [{"type": "text", "text": text}])]
        return []
    if ctx.get("muted"):
        return []
    if ptype in ("function_call", "custom_tool_call"):
        raw = payload.get("arguments") if ptype == "function_call" else payload.get("input")
        args = None
        if isinstance(raw, str):
            try:
                args = json.loads(raw)
            except ValueError:
                args = None
        if not isinstance(args, dict):
            args = {"input": raw}
        return [_assistant(ctx, ts, [{"type": "tool_use", "name": payload.get("name"),
                                      "input": args}])]
    if ptype in ("function_call_output", "custom_tool_call_output"):
        body = text_of(payload.get("output")).strip()
        if not body:
            return []
        return [_user(ctx, ts, [{"type": "tool_result",
                                 "content": clip(body, TOOL_RESULT_CHARS)}])]
    return []


def mirror_one(path, sid, entry, full=False):
    """Convert the new complete lines of one rollout. Mutates `entry`; returns
    the number of mirror bytes written."""
    st = os.stat(path)
    out_path = os.path.join(MIRROR_DIR, entry["dir"], sid + ".jsonl") if entry.get("dir") else None
    try:
        out_size = os.path.getsize(out_path) if out_path else 0
    except OSError:
        out_size = 0

    rebuild = (full or st.st_size < entry.get("offset", 0)
               or entry.get("inode") != st.st_ino or out_size < entry.get("out_size", 0))
    if rebuild:
        entry.update({"offset": 0, "out_size": 0})
        for k in ("cwd", "model", "branch", "dir", "muted"):
            entry.pop(k, None)
    elif st.st_size == entry.get("offset", 0) and out_size == entry.get("out_size", 0):
        return 0

    ctx = {"sid": sid, "cwd": entry.get("cwd"), "model": entry.get("model"),
           "branch": entry.get("branch"), "muted": entry.get("muted", False)}
    out = []
    consumed = 0
    with open(path, "rb") as f:
        f.seek(entry.get("offset", 0))
        for line in f:
            if not line.endswith(b"\n"):
                break                 # still being written: next run
            consumed += len(line)
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            for conv in convert(rec, ctx):
                try:
                    out.append(json.dumps(conv, ensure_ascii=False).encode("utf-8"))
                except UnicodeEncodeError:
                    # A lone surrogate, e.g. "\ud83d" escaped inside tool-call
                    # arguments: keep it escaped rather than fail the run.
                    out.append(json.dumps(conv).encode("ascii"))
            # The directory is fixed by the first working directory seen, so a
            # session that changes directory keeps one mirror file, and a
            # rebuild lands in the same file.
            if not entry.get("dir") and ctx.get("cwd"):
                entry["dir"] = dir_for(ctx["cwd"])
    data = b"\n".join(out) + b"\n" if out else b""

    if not entry.get("dir"):
        entry["dir"] = dir_for(ctx.get("cwd"))
    out_path = os.path.join(MIRROR_DIR, entry["dir"], sid + ".jsonl")
    if data or rebuild or out_size > entry.get("out_size", 0):
        os.makedirs(os.path.dirname(out_path), exist_ok=True)
        # r+b, not append: a previous run may have died after writing but before
        # saving its state, leaving bytes past out_size that would repeat.
        with open(out_path, "r+b" if os.path.exists(out_path) else "w+b") as f:
            f.seek(entry.get("out_size", 0))
            f.truncate()
            f.write(data)
    entry.update({"inode": st.st_ino, "offset": entry.get("offset", 0) + consumed,
                  "out_size": entry.get("out_size", 0) + len(data),
                  "cwd": ctx.get("cwd"), "model": ctx.get("model"), "branch": ctx.get("branch"),
                  "muted": bool(ctx.get("muted"))})
    return len(data)


def run(full=False):
    """Returns (sessions written to, bytes written)."""
    state = load_state()
    paths, sessions = state["paths"], state["sessions"]
    touched = written = 0
    saved_at = time.time()
    for path in rollout_paths():
        sid = paths.get(path)
        if sid is None:
            meta = read_meta(path)
            if meta is None:
                continue          # header not on disk yet: next run
            m = NAME_ID_RE.search(os.path.basename(path))
            sid = m.group(1) if m else (meta.get("id") or meta.get("session_id"))
            if not isinstance(sid, str) or not SID_RE.fullmatch(sid):
                continue
            paths[path] = sid
            entry = sessions.setdefault(sid, {})
            reason = skip_reason(meta)
            if reason:
                entry["skip"] = reason
            else:
                entry.pop("skip", None)
        entry = sessions.setdefault(sid, {})
        if entry.get("skip") and not (entry["skip"] == "exec" and INCLUDE_EXEC):
            continue
        owner = entry.get("path")
        if owner not in (None, path) and os.path.exists(owner):
            continue              # another rollout file already carries this id
        entry["path"] = path
        try:
            n = mirror_one(path, sid, entry, full=full)
        except (OSError, ValueError) as e:
            print("codex-mirror: %s: %s" % (path, e), file=sys.stderr)
            continue
        if n:
            touched += 1
            written += n
        if time.time() - saved_at > 10:
            # Callers kill a run after 300 s: a first import of a long history
            # must keep what it has done so far.
            save_state(state)
            saved_at = time.time()
    for path in [p for p in paths if not os.path.exists(p)]:
        del paths[path]           # moved to the archive or deleted; the mirror stays
    save_state(state)
    return touched, written


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--full", action="store_true", help="rebuild every mirror file from scratch")
    ap.add_argument("--quiet", action="store_true", help="print nothing when nothing changed")
    args = ap.parse_args()

    if not os.path.isdir(CODEX_HOME):
        return 0
    lock = None
    if fcntl is not None:
        os.makedirs(os.path.dirname(LOCK_FILE), exist_ok=True)
        lock = open(LOCK_FILE, "w")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            lock.close()
            return 0              # another run is converting the same files
    try:
        touched, written = run(full=args.full)
    finally:
        if lock is not None:
            lock.close()
    if touched or not args.quiet:
        print("codex-mirror: %d sessions updated, %d bytes" % (touched, written))
    return 0


if __name__ == "__main__":
    sys.exit(main())
