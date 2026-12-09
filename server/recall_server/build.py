# -*- coding: utf-8 -*-
"""Debounced per-tenant build worker.

Each ingest schedules a build after a quiet period (new ingests reset the
timer). The build runs the four pipeline stages via recall_pipeline's run_*
functions — the same code the Phase 0 CLI drives. Failures propagate from the
pipeline with its fixed cursor semantics, so the next trigger retries exactly
where the last build stopped.

Phase 1 concurrency model: one asyncio event loop, one build at a time
(global lock). rollup/threads/consolidate are day-granular, so recall answers
for *today* come from the timeline tier; the daily tiers run on the first
build of each tenant-local day and are stamped done in daily_state.json only
when all three finish without an LLM error (a failed day retries next build).

A stage that raises anything other than an LLM error is reported as
"crashed: ..." instead of ending the build: the late step and each daily stage
are isolated from the stages after them, and a crashed daily stage waits for
the next day. The post-build push runs after a failed build too.
"""
from __future__ import annotations

import os
import json
import asyncio
import traceback
from datetime import datetime

from recall_pipeline import llm, timeline, rollup, threads, consolidate, late
from recall_pipeline.context import TenantContext

from .config import ServerConfig


class LLMBudget:
    """Daily Anthropic call cap, persisted per tenant. Installed as
    llm.before_call for the duration of one build (builds are serialized)."""

    def __init__(self, ctx: TenantContext, daily_cap: int):
        self.ctx = ctx
        self.daily_cap = daily_cap
        self.path = os.path.join(ctx.data_root, "llm_budget.json")

    def _load(self):
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}

    def check_and_count(self, reserve: int = 0):
        """Count one call; refuse once `reserve` calls or fewer are left today."""
        today = datetime.now(self.ctx.tz).strftime("%Y-%m-%d")
        st = self._load()
        calls = st.get("calls", 0) if st.get("date") == today else 0
        if calls >= self.daily_cap:
            raise llm.BudgetExceeded(
                "daily LLM call cap reached (%d) — build resumes tomorrow" % self.daily_cap)
        if calls >= self.daily_cap - reserve:
            raise llm.BudgetExceeded(
                "the last %d LLM calls today are kept for the regular build" % reserve)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"date": today, "calls": calls + 1}, f)
        os.replace(tmp, self.path)


DAILY_STATE = "daily_state.json"   # {"last_daily": "YYYY-MM-DD"} in tenant tz
LATE_RESERVE_PCT = 30   # share of the daily LLM cap late re-summaries leave to regular builds


def _crashed(stage: str, e: Exception) -> str:
    print("[build] %s crashed:" % stage)
    traceback.print_exc()
    return "crashed: %s: %s" % (type(e).__name__, e)


def last_daily(ctx: TenantContext) -> str | None:
    try:
        with open(os.path.join(ctx.data_root, DAILY_STATE), "r", encoding="utf-8") as f:
            return json.load(f).get("last_daily")
    except Exception:
        return None


def _mark_daily(ctx: TenantContext, day: str):
    os.makedirs(ctx.data_root, exist_ok=True)
    path = os.path.join(ctx.data_root, DAILY_STATE)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"last_daily": day}, f)
    os.replace(tmp, path)


def run_build(ctx: TenantContext, daily_cap: int) -> dict:
    """One full build pass (blocking — call via asyncio.to_thread)."""
    budget = LLMBudget(ctx, daily_cap)
    llm.before_call = budget.check_and_count
    status = {"timeline": "ok", "rollup": "ok", "threads": "ok", "consolidate": "ok"}
    try:
        # Stage order mirrors the local cron: timeline first, day-granular after.
        # Each stage's failure is isolated so a later stage still runs on the
        # data the earlier stages already committed... except timeline, whose
        # output everything else reads — its failure skips the rest (a rollup
        # of a half-built day would stay: summaries are written once).
        with late.build_window(ctx):
            try:
                timeline.run_incremental(ctx)
            except Exception as e:
                status["timeline"] = ("failed: %s" % e if isinstance(e, llm.LLMError)
                                      else _crashed("timeline", e))
                status["rollup"] = status["threads"] = status["consolidate"] = "skipped"
                return status
            # Late-arrival re-summaries come after the normal step (which keeps
            # priority) and leave a share of the daily cap to later regular
            # builds; an LLM error there only leaves buckets dirty for later.
            llm.before_call = lambda: budget.check_and_count(daily_cap * LATE_RESERVE_PCT // 100)
            late_status = None
            try:
                late_status = late.run_late(ctx)
            except Exception as e:
                late_status = _crashed("late", e)
            finally:
                llm.before_call = budget.check_and_count
            if late_status:
                status["late"] = late_status
        # Day-granular stages: once per tenant-local day. Every ingest triggers
        # a build, and re-running them after they all succeeded only spends LLM
        # calls (consolidation re-clusters on every run).
        today = datetime.now(ctx.tz).strftime("%Y-%m-%d")
        if last_daily(ctx) == today:
            status["rollup"] = status["threads"] = status["consolidate"] = "skipped: done today"
            return status
        # An LLM failure is retried by the next build. A crash is not: it
        # would repeat on every build of the day and spend LLM calls in the
        # stages around it, so the day is stamped and it retries tomorrow.
        failed = False
        for name, fn in (("rollup", lambda: rollup.rollup_day(ctx)),
                         ("threads", lambda: threads.run_threads(ctx)),
                         ("consolidate", lambda: consolidate.run_consolidate(ctx))):
            try:
                fn()
            except llm.LLMError as e:
                status[name] = "failed: %s" % e
                failed = True
            except Exception as e:
                status[name] = _crashed(name, e)
        if not failed:
            _mark_daily(ctx, today)
        return status
    finally:
        llm.before_call = None


class BuildScheduler:
    """Debounce ingests into builds. One pending timer per tenant; one global
    build lock (Phase 1: single process, builds serialized)."""

    def __init__(self, cfg: ServerConfig):
        self.cfg = cfg
        self._timers: dict[str, asyncio.Task] = {}
        self._build_lock = asyncio.Lock()
        # Builds running or waiting on the lock. GET /v1/busy reports it so the
        # fronting Worker keeps the container awake mid-build, and GET
        # /v1/outputs refuses (409) to list files a build may be rewriting.
        self._active = 0
        self.last_status: dict[str, dict] = {}
        # Optional async hook run after each build, inside the build lock —
        # the app installs the R2 output push here so persisted state is
        # consistent with what the build just wrote.
        self.after_build = None

    @property
    def busy(self) -> bool:
        return self._active > 0

    @property
    def build_lock(self) -> asyncio.Lock:
        """Held by each build through its after_build push. A request whose
        write must not interleave with a build (DELETE /v1/outputs) takes it
        too. Not reentrant: never take it from inside a build."""
        return self._build_lock

    def schedule(self, tenant_id: str, ctx: TenantContext):
        prev = self._timers.get(tenant_id)
        if prev and not prev.done():
            prev.cancel()  # reset the quiet period
        self._timers[tenant_id] = asyncio.get_running_loop().create_task(
            self._debounced(tenant_id, ctx))

    async def _debounced(self, tenant_id: str, ctx: TenantContext):
        try:
            await asyncio.sleep(self.cfg.build_debounce_seconds)
        except asyncio.CancelledError:
            return
        # Quiet period elapsed — detach from _timers so a later ingest's
        # schedule() cancels only *pending* timers, never this now-running
        # build. (Cancelling a task already inside build_now unwinds the
        # `async with _build_lock`, releasing the lock while the orphaned
        # to_thread build keeps running → two concurrent builds.) No await
        # runs between the sleep returning and this pop, so the detach is
        # atomic w.r.t. other coroutines.
        if self._timers.get(tenant_id) is asyncio.current_task():
            del self._timers[tenant_id]
        await self.build_now(tenant_id, ctx)

    async def build_now(self, tenant_id: str, ctx: TenantContext) -> dict:
        self._active += 1
        try:
            async with self._build_lock:
                try:
                    status = await asyncio.to_thread(run_build, ctx, self.cfg.llm_daily_call_cap)
                finally:
                    # What the build did write must reach the durable store
                    # even when it raised: the container disk is not kept.
                    if self.after_build is not None:
                        await self.after_build(tenant_id, ctx)
        finally:
            self._active -= 1
        status["at"] = datetime.now(ctx.tz).isoformat(timespec="seconds")
        self.last_status[tenant_id] = status
        print("[build] %s: %s" % (tenant_id, status))
        return status
