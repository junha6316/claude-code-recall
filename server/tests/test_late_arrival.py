# -*- coding: utf-8 -*-
"""Late-arrival re-summarize: ingest marks already-processed buckets dirty, the
build rewrites those sections (LLM stubbed), and the dirty file survives an R2
cold restore."""
import os
import json
import logging
import tempfile
import unittest
from datetime import datetime, timezone
from unittest import mock
from zoneinfo import ZoneInfo

_IMPORT_ROOT = tempfile.TemporaryDirectory()
os.environ["RECALL_DATA_ROOT"] = _IMPORT_ROOT.name
for _var in ("RECALL_R2_BUCKET", "RECALL_SEED_TENANT", "RECALL_TENANTS_DB",
             "RECALL_TENANTS_FILE"):
    os.environ.pop(_var, None)

from fastapi.testclient import TestClient  # noqa: E402
from moto.server import ThreadedMotoServer  # noqa: E402

from recall_pipeline import late, llm, timeline  # noqa: E402
from recall_pipeline.context import TenantContext  # noqa: E402
from recall_server import app as server, build  # noqa: E402
from recall_server.r2 import R2Config, R2Sync  # noqa: E402
from recall_server.tenants import TenantStore  # noqa: E402

TZ = ZoneInfo("Asia/Seoul")
PROJECT = "-Users-bob-Projects-acme"
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("werkzeug").setLevel(logging.ERROR)


def clock(instant):
    class Fixed(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant.astimezone(tz) if tz else instant.replace(tzinfo=None)
    return Fixed


def rec(kind, iso_kst, text, **extra):
    ts = datetime.fromisoformat(iso_kst).replace(tzinfo=TZ).astimezone(timezone.utc)
    r = {"type": kind, "timestamp": ts.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
         "cwd": "/Users/bob/Projects/acme",
         "message": {"role": kind, "content": text}}
    r.update(extra)
    return (json.dumps(r) + "\n").encode()


def epoch(iso_kst):
    return datetime.fromisoformat(iso_kst).replace(tzinfo=TZ).timestamp()


class LateCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ctx = TenantContext(data_root=tmp.name, tz=TZ)
        # cursor: everything up to the 10:00 bucket is processed
        timeline.save_state(self.ctx, epoch("2026-10-15T10:00:00"))

    def put(self, name, data, project=PROJECT):
        path = os.path.join(self.ctx.projects_dir, project, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "ab") as f:
            f.write(data)
        return path

    def dirty(self):
        return late.load_dirty(self.ctx)


class MarkTest(LateCase):
    def setUp(self):
        super().setUp()
        self.at("2026-10-15T10:40:00")

    def at(self, iso_kst):
        instant = datetime.fromisoformat(iso_kst).replace(tzinfo=TZ).astimezone(timezone.utc)
        p = mock.patch.object(late, "datetime", clock(instant))
        p.start()
        self.addCleanup(p.stop)

    def test_record_in_processed_bucket_is_marked(self):
        data = rec("user", "2026-10-15T09:20:00", "hello") + rec("assistant", "2026-10-15T09:21:00", "hi")
        self.put("a.jsonl", data)
        self.assertTrue(late.mark_late_records(self.ctx, PROJECT, "a.jsonl", data))
        self.assertEqual(self.dirty()["buckets"], [epoch("2026-10-15T09:15:00")])

    def test_unprocessed_and_current_buckets_are_not_marked(self):
        data = rec("user", "2026-10-15T10:20:00", "later")
        self.put("a.jsonl", data)
        self.assertFalse(late.mark_late_records(self.ctx, PROJECT, "a.jsonl", data))
        self.assertEqual(self.dirty()["buckets"], [])

    def test_partial_trailing_line_is_ignored(self):
        data = rec("user", "2026-10-15T09:20:00", "x").rstrip(b"\n")
        self.put("a.jsonl", data)
        self.assertFalse(late.mark_late_records(self.ctx, PROJECT, "a.jsonl", data))

    def test_internal_sessions_do_not_mark(self):
        data = rec("user", "2026-10-15T09:20:00", "[work-timeline-internal] summarize")
        self.put("a.jsonl", data)
        self.assertFalse(late.mark_late_records(self.ctx, PROJECT, "a.jsonl", data))
        self.assertEqual(self.dirty()["buckets"], [])

    def test_no_cursor_marks_nothing(self):
        os.remove(self.ctx.state_file)
        data = rec("user", "2026-10-15T09:20:00", "x")
        self.put("a.jsonl", data)
        self.assertFalse(late.mark_late_records(self.ctx, PROJECT, "a.jsonl", data))

    def test_stale_cursor_marks_buckets_the_incremental_build_cannot_reach(self):
        self.at("2026-10-17T12:00:00")   # cursor is two days old; the build reaches back to 10-16 12:00
        data = (rec("user", "2026-10-16T08:20:00", "behind the reach")
                + rec("user", "2026-10-17T09:20:00", "within the reach"))
        self.put("a.jsonl", data)
        self.assertTrue(late.mark_late_records(self.ctx, PROJECT, "a.jsonl", data))
        self.assertEqual(self.dirty()["buckets"], [epoch("2026-10-16T08:15:00")])

    def test_truncating_reupload_only_marks_bytes_past_the_old_size(self):
        old = rec("user", "2026-10-15T08:20:00", "seen")
        self.put("a.jsonl", old)
        self.assertFalse(late.mark_late_records(self.ctx, PROJECT, "a.jsonl", old,
                                                base_offset=0, prev_size=len(old), truncate=True))
        extra = rec("user", "2026-10-15T09:20:00", "new and late")
        self.assertTrue(late.mark_late_records(self.ctx, PROJECT, "a.jsonl", old + extra,
                                               base_offset=0, prev_size=len(old), truncate=True))
        self.assertEqual(self.dirty()["buckets"], [epoch("2026-10-15T09:15:00")])

    def mark(self, data, base, prev, truncate=False):
        return late.mark_late_records(self.ctx, PROJECT, "a.jsonl", data, base_offset=base,
                                      prev_size=prev, truncate=truncate)

    def test_chunked_reupload_skips_resent_chunks(self):
        a = rec("user", "2026-10-15T08:20:00", "a")
        b = rec("user", "2026-10-15T08:50:00", "b")
        c = rec("user", "2026-10-15T09:20:00", "c")
        self.put("a.jsonl", a + b + c)
        self.assertFalse(self.mark(a, 0, len(a + b), truncate=True))
        self.assertFalse(self.mark(b, len(a), len(a)))
        self.assertTrue(self.mark(c, len(a + b), len(a + b)))
        self.assertEqual(self.dirty()["buckets"], [epoch("2026-10-15T09:15:00")])

    def test_aborted_reupload_restart_still_skips_resent_bytes(self):
        a = rec("user", "2026-10-15T08:20:00", "a")
        b = rec("user", "2026-10-15T08:50:00", "b")
        self.put("a.jsonl", a + b)
        self.assertFalse(self.mark(a, 0, len(a + b), truncate=True))   # then the daily cap stops it
        self.assertFalse(self.mark(a, 0, len(a), truncate=True))       # restart: the server holds only `a`
        self.assertFalse(self.mark(b, len(a), len(a)))
        self.assertEqual(self.dirty()["buckets"], [])

    def test_record_landing_mid_build_stays_dirty_after_the_cursor_moves(self):
        data = rec("user", "2026-10-15T10:20:00", "past the cursor, in the build's range")
        self.put("a.jsonl", data)
        with late.build_window(self.ctx):
            self.assertTrue(late.mark_late_records(self.ctx, PROJECT, "a.jsonl", data))
            timeline.save_state(self.ctx, epoch("2026-10-15T10:15:00"))
            late._save_dirty(self.ctx, {"buckets": [], "pending_days": []})   # run_late cleared it
        self.assertEqual(self.dirty()["buckets"], [epoch("2026-10-15T10:15:00")])

    def test_bucket_cleared_by_run_late_mid_build_is_restored(self):
        first = rec("user", "2026-10-15T09:20:00", "first")
        self.put("a.jsonl", first)
        late.mark_late_records(self.ctx, PROJECT, "a.jsonl", first)
        with late.build_window(self.ctx):
            second = rec("user", "2026-10-15T09:25:00", "second")
            self.put("a.jsonl", second)
            self.assertFalse(late.mark_late_records(self.ctx, PROJECT, "a.jsonl", second))
            late._save_dirty(self.ctx, {"buckets": [], "pending_days": []})   # summarized from an older scan
        self.assertEqual(self.dirty()["buckets"], [epoch("2026-10-15T09:15:00")])

    def test_current_bucket_is_not_marked_mid_build(self):
        data = rec("user", "2026-10-15T10:35:00", "still in progress")
        self.put("a.jsonl", data)
        with late.build_window(self.ctx):
            self.assertFalse(late.mark_late_records(self.ctx, PROJECT, "a.jsonl", data))
        self.assertEqual(self.dirty()["buckets"], [])


class RunLateTest(LateCase):
    def setUp(self):
        super().setUp()
        self.summaries = []
        p = mock.patch.object(timeline, "summarize_hour", side_effect=self._summ)
        p.start()
        self.addCleanup(p.stop)
        self.raise_after = None

    def _summ(self, ctx, h, ordered):
        if self.raise_after is not None and len(self.summaries) >= self.raise_after:
            raise llm.BudgetExceeded("cap")
        self.summaries.append(h)
        return {sid: "summary of %s" % sid[:4] for sid, _ in ordered}

    def run_at(self, iso_kst, **kw):
        instant = datetime.fromisoformat(iso_kst).replace(tzinfo=TZ).astimezone(timezone.utc)
        with mock.patch.object(late, "datetime", clock(instant)):
            return late.run_late(self.ctx, **kw)

    def ingest(self, name, data):
        self.put(name, data)
        late.mark_late_records(self.ctx, PROJECT, name, data)

    def test_late_record_lands_in_the_bucket_section(self):
        early = rec("user", "2026-10-15T09:20:00", "first machine work")
        self.put("a.jsonl", early)
        timeline.upsert_section(timeline.date_file(self.ctx, datetime(2026, 10, 15, tzinfo=TZ)),
                                datetime(2026, 10, 15, tzinfo=TZ), "## 09:15–09:30",
                                "## 09:15–09:30\n\n- **acme** — old\n")
        self.ingest("b.jsonl", rec("user", "2026-10-15T09:25:00", "late machine work"))
        self.run_at("2026-10-15T10:40:00")
        text = open(os.path.join(self.ctx.output_dir, "2026-10-15.md"), encoding="utf-8").read()
        self.assertIn("first machine work", text)
        self.assertIn("late machine work", text)
        self.assertNotIn("old", text)
        self.assertEqual(self.dirty(), {"buckets": [], "pending_days": []})

    def test_budget_exhaustion_keeps_buckets_dirty(self):
        for i, hhmm in enumerate(("09:20", "09:40", "09:50")):
            self.ingest("s%d.jsonl" % i, rec("user", "2026-10-15T%s:00" % hhmm, "work %d" % i))
        self.raise_after = 1
        msg = self.run_at("2026-10-15T10:40:00")
        self.assertEqual(len(self.summaries), 1)
        self.assertEqual(len(self.dirty()["buckets"]), 2)
        self.assertIn("stopped", msg)
        self.raise_after = None
        self.run_at("2026-10-15T10:41:00")
        self.assertEqual(self.dirty()["buckets"], [])

    def test_per_build_cap_leaves_the_rest(self):
        for i, hhmm in enumerate(("09:20", "09:40", "09:50")):
            self.ingest("s%d.jsonl" % i, rec("user", "2026-10-15T%s:00" % hhmm, "work %d" % i))
        self.run_at("2026-10-15T10:40:00", max_buckets=2)
        self.assertEqual(len(self.dirty()["buckets"]), 1)

    def test_newest_bucket_is_resummarized_first(self):
        for i, hhmm in enumerate(("09:20", "09:40", "09:50")):
            self.ingest("s%d.jsonl" % i, rec("user", "2026-10-15T%s:00" % hhmm, "work %d" % i))
        self.run_at("2026-10-15T10:40:00", max_buckets=1)
        self.assertEqual(self.dirty()["buckets"],
                         [epoch("2026-10-15T09:15:00"), epoch("2026-10-15T09:30:00")])

    def test_day_is_rebuilt_only_after_all_its_buckets_are_clean(self):
        self.ingest("o.jsonl", rec("user", "2026-10-13T09:20:00", "an older day, still dirty"))
        self.ingest("a.jsonl", rec("user", "2026-10-14T09:20:00", "morning"))
        self.ingest("b.jsonl", rec("user", "2026-10-14T15:20:00", "afternoon"))
        with mock.patch.object(late.threads, "run_threads") as th, \
                mock.patch.object(late.rollup, "rollup_day") as ru:
            self.run_at("2026-10-15T10:40:00", max_buckets=1)
            th.assert_not_called()
            ru.assert_not_called()
            self.assertEqual(self.dirty()["pending_days"], ["2026-10-14"])
            self.run_at("2026-10-15T10:41:00", max_buckets=1)
        th.assert_called_once_with(self.ctx, since="2026-10-14", only_day=True)
        ru.assert_called_once_with(self.ctx, "2026-10-14", force=True)
        self.assertEqual(self.dirty(), {"buckets": [epoch("2026-10-13T09:15:00")], "pending_days": []})

    def test_transcript_with_invalid_utf8_bytes_is_still_summarized(self):
        broken = rec("user", "2026-10-15T09:21:00", "cut work").replace(b"cut", b"\xb1")
        self.ingest("a.jsonl", rec("user", "2026-10-15T09:20:00", "readable work") + broken)
        self.run_at("2026-10-15T10:40:00")
        text = open(os.path.join(self.ctx.output_dir, "2026-10-15.md"), encoding="utf-8").read()
        self.assertIn("readable work", text)
        self.assertEqual(self.dirty(), {"buckets": [], "pending_days": []})

    def test_bucket_without_sessions_is_dropped(self):
        late._save_dirty(self.ctx, {"buckets": [int(epoch("2026-10-15T08:00:00"))],
                                    "pending_days": []})
        self.run_at("2026-10-15T10:40:00")
        self.assertEqual(self.summaries, [])
        self.assertEqual(self.dirty()["buckets"], [])

    def test_completed_day_reruns_threads_and_forced_rollup_but_today_does_not(self):
        self.ingest("a.jsonl", rec("user", "2026-10-14T09:20:00", "yesterday"))
        timeline.save_state(self.ctx, epoch("2026-10-15T10:00:00"))
        self.ingest("b.jsonl", rec("user", "2026-10-15T09:20:00", "today"))
        with mock.patch.object(late.threads, "run_threads") as th, \
                mock.patch.object(late.rollup, "rollup_day") as ru:
            self.run_at("2026-10-15T10:40:00")
        th.assert_called_once_with(self.ctx, since="2026-10-14", only_day=True)
        ru.assert_called_once_with(self.ctx, "2026-10-14", force=True)
        self.assertEqual(self.dirty(), {"buckets": [], "pending_days": []})

    def test_pending_day_stays_when_rollup_hits_the_budget(self):
        self.ingest("a.jsonl", rec("user", "2026-10-14T09:20:00", "yesterday"))
        with mock.patch.object(late.threads, "run_threads"), \
                mock.patch.object(late.rollup, "rollup_day", side_effect=llm.BudgetExceeded("cap")):
            self.run_at("2026-10-15T10:40:00")
        self.assertEqual(self.dirty()["pending_days"], ["2026-10-14"])

    def test_run_build_runs_late_step_after_timeline(self):
        self.ingest("a.jsonl", rec("user", "2026-10-15T09:20:00", "w"))
        order = []
        with mock.patch.object(build.timeline, "run_incremental", side_effect=lambda c: order.append("tl")), \
                mock.patch.object(build.late, "run_late", side_effect=lambda c: order.append("late") or "ok"), \
                mock.patch.object(build.rollup, "rollup_day"), \
                mock.patch.object(build.threads, "run_threads"), \
                mock.patch.object(build.consolidate, "run_consolidate"):
            status = build.run_build(self.ctx, daily_cap=10)
        self.assertEqual(order, ["tl", "late"])
        self.assertEqual(status["late"], "ok")

    def test_late_step_leaves_the_reserved_share_of_the_daily_cap(self):
        budget_file = os.path.join(self.ctx.data_root, "llm_budget.json")
        seen = {"late_calls": 0}

        def run_late(ctx):
            try:
                while True:
                    llm.before_call()
                    seen["late_calls"] += 1
            except llm.BudgetExceeded as e:
                seen["late"] = str(e)

        def rollup_day(ctx):
            llm.before_call()   # regular stages may still use the reserved calls

        with mock.patch.object(build.timeline, "run_incremental"), \
                mock.patch.object(build.late, "run_late", side_effect=run_late), \
                mock.patch.object(build.rollup, "rollup_day", side_effect=rollup_day), \
                mock.patch.object(build.threads, "run_threads"), \
                mock.patch.object(build.consolidate, "run_consolidate"):
            status = build.run_build(self.ctx, daily_cap=10)
        self.assertEqual(seen["late_calls"], 7)   # 30% of the cap of 10 is left
        self.assertIn("kept for the regular build", seen["late"])
        self.assertEqual(status["rollup"], "ok")
        with open(budget_file, encoding="utf-8") as f:
            self.assertEqual(json.load(f)["calls"], 8)

    def test_run_build_keeps_a_bucket_marked_mid_build_dirty(self):
        data = rec("user", "2026-10-15T10:20:00", "uploaded while the build summarizes 10:15")
        self.put("a.jsonl", data)

        def incremental(ctx):
            late.mark_late_records(ctx, PROJECT, "a.jsonl", data)
            timeline.save_state(ctx, epoch("2026-10-15T10:15:00"))

        def run_late(ctx):
            late._save_dirty(ctx, {"buckets": [], "pending_days": []})

        instant = datetime.fromisoformat("2026-10-15T10:40:00").replace(tzinfo=TZ)
        with mock.patch.object(late, "datetime", clock(instant.astimezone(timezone.utc))), \
                mock.patch.object(build.timeline, "run_incremental", side_effect=incremental), \
                mock.patch.object(build.late, "run_late", side_effect=run_late), \
                mock.patch.object(build.rollup, "rollup_day"), \
                mock.patch.object(build.threads, "run_threads"), \
                mock.patch.object(build.consolidate, "run_consolidate"):
            build.run_build(self.ctx, daily_cap=10)
        self.assertEqual(self.dirty()["buckets"], [epoch("2026-10-15T10:15:00")])


class ThreadsOnlyDayTest(LateCase):
    def test_only_day_processes_that_day_and_keeps_the_cursor(self):
        from recall_pipeline import threads
        threads.save_json(self.ctx.threads_cursor_file, {"last_date": "2026-10-14"})
        calls = []
        real = threads.collect_day

        def spy(ctx, day):
            calls.append(day.strftime("%Y-%m-%d"))
            return real(ctx, day)

        instant = datetime(2026, 10, 15, 12, tzinfo=TZ)
        with mock.patch.object(threads, "collect_day", spy), \
                mock.patch.object(threads, "datetime", clock(instant.astimezone(timezone.utc))):
            threads.run_threads(self.ctx, since="2026-10-12", only_day=True)
        self.assertEqual(calls, ["2026-10-12"])
        self.assertEqual(threads.load_json(self.ctx.threads_cursor_file, {}),
                         {"last_date": "2026-10-14"})

    def test_only_day_before_the_backfill_floor_does_nothing(self):
        from recall_pipeline import threads
        self.ctx.backfill_floor = "2026-10-13"
        calls = []
        instant = datetime(2026, 10, 15, 12, tzinfo=TZ)
        with mock.patch.object(threads, "collect_day", lambda ctx, day: calls.append(day) or []), \
                mock.patch.object(threads, "datetime", clock(instant.astimezone(timezone.utc))):
            threads.run_threads(self.ctx, since="2026-10-12", only_day=True)
        self.assertEqual(calls, [])


class IngestApiTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for target, attr, value in ((server.cfg, "data_root", tmp.name),
                                    (server, "store", TenantStore(os.path.join(tmp.name, "tenants.db"))),
                                    (server, "r2", None),
                                    (server.scheduler, "after_build", None),
                                    (server.scheduler, "schedule", lambda *a: None)):
            p = mock.patch.object(target, attr, value)
            p.start()
            self.addCleanup(p.stop)
        server.store.add_with_token("alice", "tok", tz="Asia/Seoul")
        self.root = os.path.join(tmp.name, "alice")
        os.makedirs(self.root)
        with open(os.path.join(self.root, "state.json"), "w") as f:
            json.dump({"last_processed_epoch": epoch("2026-10-15T10:00:00")}, f)
        self.client = TestClient(server.app)   # no `with`: the MCP lifespan may start once per process

    def post(self, data, **headers):
        headers = dict({"Authorization": "Bearer tok", "X-Base-Offset": "0"}, **headers)
        return self.client.post("/v1/ingest/%s/a.jsonl" % PROJECT, content=data, headers=headers)

    def dirty_buckets(self):
        with open(os.path.join(self.root, "dirty_buckets.json")) as f:
            return json.load(f)["buckets"]

    def test_ingest_marks_late_bucket(self):
        r = self.post(rec("user", "2026-10-15T09:20:00", "late"))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.dirty_buckets(), [int(epoch("2026-10-15T09:15:00"))])

    def test_truncating_reupload_of_stored_content_marks_nothing_new(self):
        old = rec("user", "2026-10-15T09:20:00", "late")
        self.assertEqual(self.post(old).status_code, 200)
        os.remove(os.path.join(self.root, "dirty_buckets.json"))
        self.assertEqual(self.post(old, **{"X-Truncate": "1"}).status_code, 200)
        self.assertFalse(os.path.exists(os.path.join(self.root, "dirty_buckets.json")))

    def test_failed_machines_push_still_marks_the_late_bucket(self):
        def failing_push():
            raise OSError("r2 down")

        with mock.patch.object(server, "_machines_pusher", lambda tenant: failing_push), \
                self.assertRaises(OSError):
            self.post(rec("user", "2026-10-15T09:20:00", "late"), **{"X-Recall-Machine": "m1"})
        self.assertEqual(self.dirty_buckets(), [int(epoch("2026-10-15T09:15:00"))])


class ColdRestoreTest(unittest.TestCase):
    def test_dirty_file_is_pushed_and_restored(self):
        moto = ThreadedMotoServer(ip_address="127.0.0.1", port=0, verbose=False)
        moto.start()
        self.addCleanup(moto.stop)
        r2 = R2Sync(R2Config(bucket="late-test", access_key="test", secret_key="test",
                             endpoint_url="http://%s:%d" % moto.get_host_and_port()))
        r2._s3.create_bucket(Bucket="late-test",
                             CreateBucketConfiguration={"LocationConstraint": "auto"})
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        src = TenantContext(data_root=os.path.join(tmp.name, "src"), tz=TZ)
        late._save_dirty(src, {"buckets": [123], "pending_days": ["2026-10-14"]})
        r2.push_outputs("erin", src)
        dst = TenantContext(data_root=os.path.join(tmp.name, "dst"), tz=TZ)
        r2.pull_tenant("erin", dst)
        self.assertEqual(late.load_dirty(dst), {"buckets": [123], "pending_days": ["2026-10-14"]})


if __name__ == "__main__":
    unittest.main()
