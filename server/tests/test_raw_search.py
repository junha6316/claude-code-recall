# -*- coding: utf-8 -*-
"""MCP recall_raw: structured hits rendered newest first, with the machine,
without internal summary sessions, and off the event loop."""
import os
import json
import asyncio
import tempfile
import unittest
from unittest import mock

_IMPORT_ROOT = tempfile.TemporaryDirectory()
os.environ["RECALL_DATA_ROOT"] = _IMPORT_ROOT.name
for _var in ("RECALL_R2_BUCKET", "RECALL_SEED_TENANT", "RECALL_TENANTS_DB",
             "RECALL_TENANTS_FILE"):
    os.environ.pop(_var, None)

from recall_pipeline import machines  # noqa: E402
from recall_pipeline.context import TenantContext  # noqa: E402
from recall_server import app as server, search  # noqa: E402


def write_session(ctx, project, sid, ts, text):
    d = os.path.join(ctx.projects_dir, project)
    os.makedirs(d, exist_ok=True)
    rec = {"type": "user", "timestamp": ts, "cwd": "/Users/x/proj",
           "message": {"content": text}}
    with open(os.path.join(d, sid + ".jsonl"), "w", encoding="utf-8") as f:
        f.write(json.dumps(rec) + "\n")


class RecallRawToolTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ctx = TenantContext(data_root=os.path.join(tmp.name, "alice"))
        tenant = mock.Mock(ctx=self.ctx)
        p = mock.patch.object(server, "_require_mcp_tenant", return_value=tenant)
        p.start()
        self.addCleanup(p.stop)

    def call(self, **kw):
        return asyncio.run(server.recall_raw(**kw))

    def test_newest_first_with_machine_and_no_internal_sessions(self):
        write_session(self.ctx, "-p", "old00000-aaaa", "2026-10-01T01:00:00Z", "needle old")
        write_session(self.ctx, "-p", "new00000-bbbb", "2026-10-20T01:00:00Z", "needle new")
        write_session(self.ctx, "-p", "int00000-cccc", "2026-10-25T01:00:00Z",
                      "[work-timeline-internal] needle")
        machines.record_file(self.ctx, "-p/new00000-bbbb.jsonl", "m1")
        machines.set_label(self.ctx, "m1", "Mac mini")
        out = self.call(query="needle")
        self.assertLess(out.index("new00000"), out.index("old00000"))
        self.assertNotIn("int00000", out)
        self.assertIn("proj · Mac mini", out)
        self.assertEqual(out.count("Mac mini"), 1)

    def test_runs_in_a_thread_and_reports_bad_dates(self):
        with mock.patch.object(server.asyncio, "to_thread",
                               wraps=server.asyncio.to_thread) as to_thread:
            self.call(query="needle")
        self.assertTrue(to_thread.called)
        self.assertIn("YYYY-MM-DD", self.call(query="needle", since="oops"))

    def test_render_without_machine_matches_old_layout(self):
        out = search.render_raw(["a"], [{"ts": "2026-10-20T10:00:00+09:00", "project": "proj",
                                         "machine": None, "role": "user", "sid": "abcdef123456",
                                         "snippet": "hi"}])
        self.assertIn("● 2026-10-20 10:00 · proj · [user] abcdef12", out)


if __name__ == "__main__":
    unittest.main()
