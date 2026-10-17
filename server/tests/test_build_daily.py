# -*- coding: utf-8 -*-
"""run_build runs rollup/threads/consolidate once per tenant-local day.

Pipeline stages are stubbed and the build module's clock is fixed, so these
tests need no transcripts, no LLM and no network.
"""
import os
import json
import tempfile
import unittest
from datetime import datetime, timezone
from unittest import mock
from zoneinfo import ZoneInfo

from recall_pipeline import llm
from recall_pipeline.context import TenantContext
from recall_server import build

DAILY = ("rollup", "threads", "consolidate")


def clock(instant):
    """A datetime class whose now() is `instant` (an aware UTC datetime)."""
    class Fixed(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant.astimezone(tz) if tz else instant.replace(tzinfo=None)
    return Fixed


class DailyGateTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ctx = TenantContext(data_root=tmp.name, tz=ZoneInfo("Asia/Seoul"))
        self.calls = []
        self.fail = set()   # stage names whose stub raises LLMError
        for stage, mod, fn in (("timeline", build.timeline, "run_incremental"),
                               ("rollup", build.rollup, "rollup_day"),
                               ("threads", build.threads, "run_threads"),
                               ("consolidate", build.consolidate, "run_consolidate")):
            p = mock.patch.object(mod, fn, side_effect=self._stub(stage))
            p.start()
            self.addCleanup(p.stop)

    def _stub(self, stage):
        def run(ctx, *a, **kw):
            self.calls.append(stage)
            if stage in self.fail:
                raise llm.LLMError("%s stub failure" % stage)
        return run

    def build_at(self, iso_utc):
        self.calls.clear()
        instant = datetime.fromisoformat(iso_utc).replace(tzinfo=timezone.utc)
        with mock.patch.object(build, "datetime", clock(instant)):
            return build.run_build(self.ctx, daily_cap=100)

    def stamp(self):
        path = os.path.join(self.ctx.data_root, "daily_state.json")
        if not os.path.exists(path):
            return None
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)

    def test_first_build_of_the_day_runs_all_stages_and_stamps_the_day(self):
        status = self.build_at("2026-10-15T03:00:00")   # 12:00 KST
        self.assertEqual(self.calls, ["timeline", *DAILY])
        self.assertEqual(status, {"timeline": "ok", "rollup": "ok", "threads": "ok",
                                  "consolidate": "ok"})
        self.assertEqual(self.stamp(), {"last_daily": "2026-10-15"})

    def test_second_build_on_the_same_day_runs_only_timeline(self):
        self.build_at("2026-10-15T03:00:00")
        status = self.build_at("2026-10-15T14:59:00")   # 23:59 KST, same day
        self.assertEqual(self.calls, ["timeline"])
        self.assertEqual(status["timeline"], "ok")
        for name in DAILY:
            self.assertTrue(status[name].startswith("skipped"), status)
        self.assertEqual(self.stamp(), {"last_daily": "2026-10-15"})

    def test_new_day_runs_daily_stages_again_and_updates_the_stamp(self):
        self.build_at("2026-10-15T03:00:00")
        self.build_at("2026-10-15T15:00:00")   # 00:00 KST on the 16th
        self.assertEqual(self.calls, ["timeline", *DAILY])
        self.assertEqual(self.stamp(), {"last_daily": "2026-10-16"})

    def test_llm_error_in_any_daily_stage_keeps_the_old_stamp_and_retries(self):
        for failing in DAILY:
            with self.subTest(stage=failing):
                os.makedirs(self.ctx.data_root, exist_ok=True)
                with open(os.path.join(self.ctx.data_root, "daily_state.json"), "w") as f:
                    json.dump({"last_daily": "2026-10-14"}, f)
                self.fail = {failing}
                status = self.build_at("2026-10-15T03:00:00")
                # The other stages still run; only the stamp is withheld.
                self.assertEqual(self.calls, ["timeline", *DAILY])
                self.assertTrue(status[failing].startswith("failed:"), status)
                self.assertEqual(self.stamp(), {"last_daily": "2026-10-14"})
                # Same day, next build: the daily stages are retried.
                self.fail = set()
                self.build_at("2026-10-15T04:00:00")
                self.assertEqual(self.calls, ["timeline", *DAILY])
                self.assertEqual(self.stamp(), {"last_daily": "2026-10-15"})

    def test_timeline_failure_skips_daily_stages_and_does_not_stamp(self):
        self.fail = {"timeline"}
        status = self.build_at("2026-10-15T03:00:00")
        self.assertEqual(self.calls, ["timeline"])
        self.assertTrue(status["timeline"].startswith("failed:"))
        self.assertIsNone(self.stamp())

    def test_day_is_judged_in_the_tenant_timezone(self):
        # 16:00 UTC on the 15th is already the 16th in Seoul.
        self.build_at("2026-10-15T16:00:00")
        self.assertEqual(self.stamp(), {"last_daily": "2026-10-16"})
        self.ctx.tz = ZoneInfo("UTC")
        self.build_at("2026-10-15T16:30:00")   # a different day in UTC → runs again
        self.assertEqual(self.calls, ["timeline", *DAILY])
        self.assertEqual(self.stamp(), {"last_daily": "2026-10-15"})


if __name__ == "__main__":
    unittest.main()
