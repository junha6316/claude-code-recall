# -*- coding: utf-8 -*-
"""GET /v1/raw/session/{sid}: one stored transcript as plain messages, a
window at a time, so a client on another machine can read the conversation
around a raw-search hit. Tool calls and results are shortened and thinking is
dropped, so a window fits in an agent's context."""
from __future__ import annotations

import os
import re
import glob
import json
from datetime import datetime

from recall_pipeline import machines
from recall_pipeline.context import TenantContext

from . import search

SID_RE = re.compile(r"[0-9a-fA-F-]{8,36}")
DEFAULT_COUNT = 30
MAX_COUNT = 200
MESSAGE_CHARS = 2000      # per message
TOOL_CHARS = 300          # per tool call input / tool result
WINDOW_CHARS = 60000      # per response; the window ends early past this


class NotFound(Exception):
    pass


class Ambiguous(Exception):
    def __init__(self, relpaths):
        super().__init__("ambiguous session id")
        self.relpaths = relpaths


def _relpath(path):
    return "%s/%s" % (os.path.basename(os.path.dirname(path)), os.path.basename(path))


def find(ctx: TenantContext, sid: str) -> str:
    """The stored file whose name starts with `sid` (a full id or a prefix of
    at least 8 characters). Raises ValueError, NotFound or Ambiguous."""
    if not SID_RE.fullmatch(sid):
        raise ValueError("session id must be 8-36 hex characters or dashes")
    paths = sorted(glob.glob(os.path.join(ctx.projects_dir, "*", sid.lower() + "*.jsonl")))
    if not paths:
        raise NotFound(sid)
    if len(paths) > 1:
        raise Ambiguous([_relpath(p) for p in paths])
    return paths[0]


def _clip(text, limit):
    if len(text) <= limit:
        return text
    return text[:limit] + "… (%d more chars)" % (len(text) - limit)


def _render(content):
    if isinstance(content, str):
        return content.strip()
    parts = []
    for b in content if isinstance(content, list) else []:
        if not isinstance(b, dict):
            continue
        kind = b.get("type")
        if kind == "text" and isinstance(b.get("text"), str):
            parts.append(b["text"].strip())
        elif kind == "tool_use":
            args = json.dumps(b.get("input"), ensure_ascii=False)
            parts.append("[tool: %s] %s" % (b.get("name"), _clip(args, TOOL_CHARS)))
        elif kind == "tool_result":
            body = b.get("content")
            body = body if isinstance(body, str) else search._extract_text(body)
            parts.append("[tool result] %s" % _clip((body or "").strip(), TOOL_CHARS))
        elif kind == "image":
            parts.append("[image]")
    return "\n".join(p for p in parts if p)


def _messages(ctx, path):
    """([{"ts", "role", "text"}], cwd) for the user/assistant records."""
    out, cwd = [], None
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if not isinstance(rec, dict) or rec.get("type") not in ("user", "assistant"):
                continue
            if rec.get("isMeta"):
                continue
            cwd = cwd or rec.get("cwd")
            msg = rec.get("message")
            text = _render(msg.get("content")) if isinstance(msg, dict) else ""
            if not text:
                continue
            ts = search._parse_ts(rec.get("timestamp"))
            out.append({"ts": ts.astimezone(ctx.tz).isoformat() if ts else None,
                        "role": rec["type"], "text": _clip(text, MESSAGE_CHARS)})
    return out, cwd


def _parse_around(ctx, value):
    """ISO time; without an offset it is read in the tenant's timezone, so the
    'YYYY-MM-DD HH:MM' printed on a raw hit works as is."""
    dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    return dt.replace(tzinfo=ctx.tz) if dt.tzinfo is None else dt


def window(ctx: TenantContext, sid: str, around=None, start=None, count=DEFAULT_COUNT):
    """Messages [start, start+count) of the session; with `around` and no
    `start`, the window opens a third of `count` before the first message at
    or after that time. Raises ValueError, NotFound or Ambiguous."""
    path = find(ctx, sid)
    msgs, cwd = _messages(ctx, path)
    count = max(1, min(count, MAX_COUNT))
    if start is None:
        start = 0
        if around:
            at = _parse_around(ctx, around)
            idx = next((i for i, m in enumerate(msgs)
                        if m["ts"] and datetime.fromisoformat(m["ts"]) >= at),
                       max(len(msgs) - 1, 0))
            start = max(0, idx - count // 3)
    start = max(0, min(start, max(len(msgs) - 1, 0)))
    picked, size = [], 0
    for i in range(start, min(len(msgs), start + count)):
        if picked and size + len(msgs[i]["text"]) > WINDOW_CHARS:
            break
        picked.append(dict(msgs[i], index=i))
        size += len(msgs[i]["text"])
    # The earlier page must reach `start` - 1 even when the character budget
    # cuts windows short, so walk back under the same limits.
    prev, size = start, 0
    while prev > 0 and start - prev < count:
        n = len(msgs[prev - 1]["text"])
        if prev < start and size + n > WINDOW_CHARS:
            break
        prev -= 1
        size += n
    relpath = _relpath(path)
    registry = machines.load(ctx)
    mid = registry["files"].get(relpath)
    return {"sid": os.path.splitext(os.path.basename(path))[0], "relpath": relpath,
            "project": search._project_of(path, cwd),
            "machine": (registry["labels"].get(mid) or mid) if mid else None,
            "machine_id": mid, "total": len(msgs), "start": start, "prev_start": prev,
            "messages": picked}
