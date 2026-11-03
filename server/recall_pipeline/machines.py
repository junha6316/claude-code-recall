# -*- coding: utf-8 -*-
"""Machine registry: which machine uploaded each transcript, and each
machine's display label.

Stored as {data_root}/machines.json = {"labels": {id: label}, "files":
{"<project>/<session>.jsonl": id}}. The tenant database is rebuilt on every
cold start, so this file (pushed to R2) is the only durable copy.
"""
from __future__ import annotations

import os
import re
import json
import threading

from recall_pipeline.context import TenantContext

MACHINE_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
MAX_LABEL_CHARS = 64

_locks: dict = {}
_locks_guard = threading.Lock()


def valid_id(machine_id) -> bool:
    return isinstance(machine_id, str) and bool(MACHINE_ID_RE.fullmatch(machine_id))


def _lock_for(ctx: TenantContext) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(ctx.data_root, threading.Lock())


def load(ctx: TenantContext) -> dict:
    try:
        with open(ctx.machines_file, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        data = {}
    if not isinstance(data, dict):
        data = {}
    labels = data.get("labels")
    files = data.get("files")
    return {"labels": labels if isinstance(labels, dict) else {},
            "files": files if isinstance(files, dict) else {}}


def _save(ctx: TenantContext, data: dict):
    os.makedirs(ctx.data_root, exist_ok=True)
    tmp = ctx.machines_file + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, ctx.machines_file)


def update(ctx: TenantContext, mutate, push=None):
    """Run `mutate(data)` under the tenant lock; it returns a result and may
    edit `data` in place. The file is written (and `push()` called, still under
    the lock) only when `data` changed. Returns the mutate result."""
    with _lock_for(ctx):
        data = load(ctx)
        before = json.dumps(data, sort_keys=True)
        result = mutate(data)
        if json.dumps(data, sort_keys=True) != before:
            _save(ctx, data)
            if push is not None:
                push()
        return result


def record_file(ctx: TenantContext, relpath: str, machine_id: str, push=None):
    def mutate(data):
        data["files"][relpath] = machine_id
    update(ctx, mutate, push)


def set_label(ctx: TenantContext, machine_id: str, label: str, push=None):
    def mutate(data):
        data["labels"][machine_id] = label
    update(ctx, mutate, push)


def claim(ctx: TenantContext, machine_id: str, relpaths, exists, push=None) -> dict:
    """Give `machine_id` every listed file that `exists(relpath)` and has no
    mapping yet."""
    def mutate(data):
        claimed = skipped = 0
        for rel in relpaths:
            if not isinstance(rel, str) or rel in data["files"] or not exists(rel):
                skipped += 1
                continue
            data["files"][rel] = machine_id
            claimed += 1
        return {"claimed": claimed, "skipped": skipped}
    return update(ctx, mutate, push)


def summary(ctx: TenantContext) -> dict:
    data = load(ctx)
    counts: dict = {}
    for mid in data["files"].values():
        counts[mid] = counts.get(mid, 0) + 1
    return {"labels": data["labels"], "counts": counts}


def machine_id_of(ctx: TenantContext, relpath: str):
    return load(ctx)["files"].get(_normalize(relpath))


def _normalize(relpath: str) -> str:
    return relpath[len("projects/"):] if relpath.startswith("projects/") else relpath


def machine_label(ctx: TenantContext, relpath: str):
    """Label of the machine that uploaded `relpath` ("<project-dir>/<session>.jsonl",
    a leading "projects/" is tolerated); the id when only the id is known;
    None when no machine is recorded."""
    data = load(ctx)
    mid = data["files"].get(_normalize(relpath))
    if mid is None:
        return None
    return data["labels"].get(mid) or mid
