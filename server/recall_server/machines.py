# -*- coding: utf-8 -*-
"""GET /v1/raw: raw transcript search that returns structured hits (session
id, file path, machine), newest first and without the internal summary
sessions. Backs both GET /v1/raw and the MCP recall_raw tool."""
from __future__ import annotations

import os
import glob
import json
from datetime import datetime, timedelta

from recall_pipeline import machines, timeline
from recall_pipeline.context import TenantContext

from . import search

DEFAULT_LIMIT = 15
MAX_LIMIT = 50
SNIPPET_CHARS = 400


def raw_hits(ctx: TenantContext, terms, since=None, until=None, project=None,
             limit=DEFAULT_LIMIT):
    """Raises ValueError on a malformed since/until date."""
    s_dt = datetime.strptime(since, "%Y-%m-%d").replace(tzinfo=ctx.tz) if since else None
    u_dt = (datetime.strptime(until, "%Y-%m-%d").replace(tzinfo=ctx.tz)
            + timedelta(days=1)) if until else None
    mtime_floor = (s_dt - timedelta(days=1)).timestamp() if s_dt else None
    limit = max(1, min(limit, MAX_LIMIT))
    registry = machines.load(ctx)

    hits = []
    for path in glob.glob(os.path.join(ctx.projects_dir, "*", "*.jsonl")):
        try:
            if mtime_floor and os.path.getmtime(path) < mtime_floor:
                continue
        except OSError:
            continue
        relpath = "%s/%s" % (os.path.basename(os.path.dirname(path)), os.path.basename(path))
        sid = os.path.splitext(os.path.basename(path))[0]
        mid = registry["files"].get(relpath)
        file_hits = []
        internal = False
        cwd = None
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except Exception:
                        continue
                    typ = rec.get("type")
                    msg = rec.get("message")
                    if typ == "user" and not rec.get("isMeta"):
                        if rec.get("cwd"):
                            cwd = rec.get("cwd")
                        if isinstance(msg, dict) and timeline.extract_text(
                                msg.get("content")).startswith(timeline.INTERNAL_MARKER):
                            internal = True
                            break
                    if typ not in ("user", "assistant"):
                        continue
                    ts = search._parse_ts(rec.get("timestamp"))
                    if ts is None:
                        continue
                    lt = ts.astimezone(ctx.tz)
                    if s_dt and lt < s_dt:
                        continue
                    if u_dt and lt >= u_dt:
                        continue
                    if not isinstance(msg, dict):
                        continue
                    text = search._extract_text(msg.get("content"))
                    if not text:
                        continue
                    low = text.lower()
                    if not all(search.count_term(low, t) for t in terms):
                        continue
                    proj = search._project_of(path, cwd)
                    if project and project.lower() not in proj.lower():
                        continue
                    snippet = " ".join(text.split())
                    if len(snippet) > SNIPPET_CHARS:
                        snippet = snippet[:SNIPPET_CHARS - 1] + "…"
                    file_hits.append((lt, {
                        "ts": lt.isoformat(), "role": typ, "project": proj,
                        "machine": (registry["labels"].get(mid) or mid) if mid else None,
                        "machine_id": mid, "sid": sid, "relpath": relpath,
                        "snippet": snippet}))
        except OSError:
            continue
        if not internal:
            hits.extend(file_hits)
    hits.sort(key=lambda h: h[0], reverse=True)
    return [h for _lt, h in hits[:limit]]
