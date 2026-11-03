# -*- coding: utf-8 -*-
"""Late-arrival handling for the timeline.

The timeline cursor (state.json last_processed_epoch) is tenant-wide, so a
record uploaded after its bucket was processed is never summarized. Ingest
records such buckets in {data_root}/dirty_buckets.json; the build re-summarizes
them after the normal incremental step, and re-runs threads + the daily rollup
for the completed days they belong to.

dirty_buckets.json: {"buckets": [bucket_start_epoch, ...], "pending_days": ["YYYY-MM-DD", ...]}
"""
import os
import json
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta

from .context import TenantContext
from . import llm, timeline, threads, rollup

DIRTY_FILE = "dirty_buckets.json"
MAX_BUCKETS_PER_BUILD = 40

_lock = threading.Lock()          # ingest threads and the build thread both rewrite the file
_internal_cache = {}              # session file path -> bool (decided files only)
_resent_until = {}                # session file path -> server size before a truncating re-upload
_building = {}                    # data_root -> (end epoch of the running build's range, buckets marked meanwhile)


@contextmanager
def build_window(ctx: TenantContext):
    """Wrap a build's timeline and late steps. A record that lands while they
    run can miss its bucket's scan and then fall behind the cursor the build
    saves, or have its bucket cleared by run_late. So completed buckets count
    as late meanwhile, and every bucket marked meanwhile is dirty again after."""
    end = timeline.bucket_floor(ctx, datetime.now(ctx.tz)).timestamp()
    marked = set()
    with _lock:
        _building[ctx.data_root] = (end, marked)
    try:
        yield
    finally:
        with _lock:
            _building.pop(ctx.data_root, None)
            st = load_dirty(ctx)
            merged = sorted(set(st["buckets"]) | marked)
            if merged != st["buckets"]:
                st["buckets"] = merged
                _save_dirty(ctx, st)


def dirty_path(ctx: TenantContext) -> str:
    return os.path.join(ctx.data_root, DIRTY_FILE)


def load_dirty(ctx: TenantContext) -> dict:
    try:
        with open(dirty_path(ctx), "r", encoding="utf-8") as f:
            raw = json.load(f)
    except Exception:
        raw = {}
    return {"buckets": sorted({int(b) for b in raw.get("buckets", [])}),
            "pending_days": sorted(set(raw.get("pending_days", [])))}


def _save_dirty(ctx: TenantContext, st: dict):
    path = dirty_path(ctx)
    os.makedirs(ctx.data_root, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f)
    os.replace(tmp, path)


def is_internal_session(path: str) -> bool:
    """True if the stored session's first prompt carries the local pipeline's
    marker. Undecided files (no prompt yet) are not cached."""
    if path in _internal_cache:
        return _internal_cache[path]
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                if rec.get("type") != "user" or rec.get("isMeta"):
                    continue
                msg = rec.get("message")
                if not isinstance(msg, dict):
                    continue
                text = timeline.extract_text(msg.get("content"))
                if text:
                    res = text.startswith(timeline.INTERNAL_MARKER)
                    _internal_cache[path] = res
                    return res
    except OSError:
        pass
    return False


def _new_bytes(path: str, data: bytes, base_offset: int, prev_size: int, truncate: bool) -> bytes:
    """The part of `data` past what the server stored before. A truncating
    re-upload (possibly over several chunks) resends content whose records
    were handled when they first arrived."""
    with _lock:
        until = _resent_until.get(path, 0)
        if truncate:
            until = max(until, prev_size)   # an aborted re-upload restarts from a shorter file
        if base_offset + len(data) < until:
            _resent_until[path] = until
        else:
            _resent_until.pop(path, None)
    return data[max(0, min(len(data), until - base_offset)):]


def mark_late_records(ctx: TenantContext, project: str, session_file: str, data: bytes,
                      base_offset: int = 0, prev_size: int = 0, truncate: bool = False) -> bool:
    """Add the buckets touched by this delta that the incremental build will
    not (re)visit to the dirty set: already processed ones, and ones behind
    its max_backfill_hours reach (an hour of slack covers the build debounce).
    Returns True if the file changed."""
    path = os.path.join(ctx.projects_dir, project, session_file)
    data = _new_bytes(path, data, base_offset, prev_size, truncate)
    with _lock:
        building = _building.get(ctx.data_root)   # read before the cursor: a build saves it, then ends
    last = timeline.load_state(ctx).get("last_processed_epoch")
    if not last or not data:
        return False
    reach = (timeline.bucket_floor(ctx, datetime.now(ctx.tz))
             - timedelta(hours=ctx.max_backfill_hours) + timedelta(hours=1)).timestamp()
    found = set()
    lines = data.split(b"\n")
    lines.pop()   # trailing partial line (or the empty tail after the last newline)
    for raw in lines:
        if b'"timestamp"' not in raw:
            continue
        try:
            rec = json.loads(raw)
        except Exception:
            continue
        if not isinstance(rec, dict) or rec.get("type") not in ("user", "assistant"):
            continue
        ts = timeline.parse_ts(rec.get("timestamp"))
        if ts is None:
            continue
        try:
            start = timeline.bucket_floor(ctx, ts.astimezone(ctx.tz)).timestamp()
        except (OverflowError, OSError, ValueError):
            continue
        if start <= last or start < reach or (building and start < building[0]):
            found.add(int(start))
    if not found:
        return False
    if is_internal_session(path):
        return False
    with _lock:
        if building:
            building[1].update(found)
        st = load_dirty(ctx)
        merged = sorted(set(st["buckets"]) | found)
        if merged == st["buckets"]:
            return False
        st["buckets"] = merged
        _save_dirty(ctx, st)
    return True


def _resummarize_bucket(ctx: TenantContext, h) -> bool:
    """Rebuild one bucket section from every session present. Returns False
    if the bucket has no sessions (nothing written)."""
    bucket = timedelta(minutes=ctx.bucket_minutes)
    sessions = timeline.collect_sessions(ctx, h, h + bucket)
    if not sessions:
        return False
    ordered = sorted(sessions.items(), key=lambda kv: kv[1]["first_active"])
    summaries = timeline.summarize_hour(ctx, h, ordered)
    heading, body = timeline.render_section(ctx, h, sessions, summaries)
    timeline.upsert_section(timeline.date_file(ctx, h), h, heading, body)
    return True


def run_late(ctx: TenantContext, max_buckets: int = MAX_BUCKETS_PER_BUILD) -> str | None:
    """Re-summarize dirty buckets (newest first), then threads + rollup for the
    completed days they touched once none of that day's buckets is dirty.
    Stops on the first LLM error (budget included) and keeps the rest dirty.
    Returns a status string, or None if there was nothing to do."""
    with _lock:
        st = load_dirty(ctx)
    if not st["buckets"] and not st["pending_days"]:
        return None
    now = datetime.now(ctx.tz)
    today = now.strftime("%Y-%m-%d")
    current_bucket = timeline.bucket_floor(ctx, now).timestamp()
    done = 0
    stopped = None
    pending_days = set(st["pending_days"])

    todo = sorted((b for b in st["buckets"] if b < current_bucket), reverse=True)
    for epoch in todo[:max_buckets]:
        h = datetime.fromtimestamp(epoch, ctx.tz)
        try:
            _resummarize_bucket(ctx, h)
        except llm.LLMError as e:
            stopped = "stopped: %s" % e
            break
        done += 1
        day = h.strftime("%Y-%m-%d")
        if day < today:
            pending_days.add(day)
        with _lock:
            cur = load_dirty(ctx)
            cur["buckets"] = [b for b in cur["buckets"] if b != epoch]
            cur["pending_days"] = sorted(pending_days)
            _save_dirty(ctx, cur)

    if stopped is None:
        with _lock:
            unfinished = {datetime.fromtimestamp(b, ctx.tz).strftime("%Y-%m-%d")
                          for b in load_dirty(ctx)["buckets"]}
        for day in sorted((d for d in pending_days if d < today and d not in unfinished), reverse=True):
            try:
                threads.run_threads(ctx, since=day, only_day=True)
                rollup.rollup_day(ctx, day, force=True)
            except llm.LLMError as e:
                stopped = "stopped: %s" % e
                break
            pending_days.discard(day)
            with _lock:
                cur = load_dirty(ctx)
                cur["pending_days"] = sorted(pending_days)
                _save_dirty(ctx, cur)

    with _lock:
        left = load_dirty(ctx)
    msg = "resummarized %d bucket(s), %d bucket(s) / %d day(s) left" % (
        done, len(left["buckets"]), len(left["pending_days"]))
    if stopped:
        msg += " (%s)" % stopped
    print("[late] " + msg)
    return msg
