# -*- coding: utf-8 -*-
"""GET /v1/raw/session/{sid}: a window of one stored transcript as plain
messages, found by session id prefix, with tool output shortened."""
import os
import json
import tempfile
import unittest
from unittest import mock
from zoneinfo import ZoneInfo

_IMPORT_ROOT = tempfile.TemporaryDirectory()
os.environ["RECALL_DATA_ROOT"] = _IMPORT_ROOT.name
for _var in ("RECALL_R2_BUCKET", "RECALL_SEED_TENANT", "RECALL_TENANTS_DB",
             "RECALL_TENANTS_FILE"):
    os.environ.pop(_var, None)

from fastapi.testclient import TestClient  # noqa: E402

from recall_pipeline import machines  # noqa: E402
from recall_pipeline.context import TenantContext  # noqa: E402
from recall_server import app as server, sessions  # noqa: E402
from recall_server.tenants import TenantStore  # noqa: E402

TZ = ZoneInfo("Asia/Seoul")
TOKEN = "rcl_session_token"
AUTH = {"Authorization": "Bearer " + TOKEN}
SID = "13677178-69d0-4b0d-b506-d3614916ba41"
client = None


def setUpModule():
    global client
    client = TestClient(server.app)   # no `with`: the MCP lifespan starts once per process


def rec(role, minute, content, **extra):
    r = {"type": role, "timestamp": "2026-11-02T01:%02d:00.000Z" % minute,
         "cwd": "/Users/bob/proj", "message": {"role": role, "content": content}}
    r.update(extra)
    return json.dumps(r) + "\n"


def write(ctx, name, lines, project="-Users-bob-proj"):
    d = os.path.join(ctx.projects_dir, project)
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, name), "w", encoding="utf-8") as f:
        f.writelines(lines)


class WindowTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ctx = TenantContext(data_root=tmp.name, tz=TZ)
        write(self.ctx, SID + ".jsonl",
              [rec("user" if m % 2 == 0 else "assistant", m, "message %d" % m) for m in range(40)])

    def test_around_opens_a_third_of_the_window_before_the_hit(self):
        out = sessions.window(self.ctx, SID[:8], around="2026-11-02 10:20", count=30)
        self.assertEqual(out["total"], 40)
        self.assertEqual(out["start"], 10)
        self.assertEqual(out["messages"][0]["text"], "message 10")
        self.assertEqual(out["messages"][10]["text"], "message 20")
        self.assertEqual(len(out["messages"]), 30)
        self.assertEqual(out["messages"][10]["ts"], "2026-11-02T10:20:00+09:00")
        self.assertEqual(out["project"], "proj")

    def test_start_pages_and_is_clamped(self):
        out = sessions.window(self.ctx, SID, start=35, count=30)
        self.assertEqual([m["index"] for m in out["messages"]], [35, 36, 37, 38, 39])
        self.assertEqual(out["prev_start"], 5)
        self.assertEqual(sessions.window(self.ctx, SID, start=999)["start"], 39)

    def test_around_outside_the_conversation_and_empty_transcript(self):
        self.assertEqual(sessions.window(self.ctx, SID, around="2026-11-01 00:00")["start"], 0)
        out = sessions.window(self.ctx, SID, around="2026-11-03T00:00:00Z", count=30)
        self.assertEqual((out["start"], out["messages"][-1]["index"]), (29, 39))
        write(self.ctx, "eeeeffff-0000.jsonl", ['{"type": "file-history-snapshot"}\n'])
        out = sessions.window(self.ctx, "eeeeffff", around="2026-11-02 10:00")
        self.assertEqual((out["total"], out["start"], out["prev_start"], out["messages"]),
                         (0, 0, 0, []))

    def test_earlier_page_ends_where_this_one_starts_under_the_budget(self):
        write(self.ctx, "ccccdddd-0000.jsonl",
              [rec("user", m % 60, "z" * 1000) for m in range(100)])
        out = sessions.window(self.ctx, "ccccdddd", start=80, count=200)
        prev = sessions.window(self.ctx, "ccccdddd", start=out["prev_start"], count=200)
        self.assertEqual(out["prev_start"], 20)
        self.assertEqual(prev["messages"][-1]["index"], 79)

    def test_earlier_page_edges(self):
        self.assertEqual(sessions.window(self.ctx, SID, start=0)["prev_start"], 0)
        self.assertEqual(sessions.window(self.ctx, SID, start=7, count=1)["prev_start"], 6)
        # message 4 alone is over the budget: the earlier page is just that message
        with mock.patch.object(sessions, "WINDOW_CHARS", 5):
            out = sessions.window(self.ctx, SID, start=5, count=30)
            self.assertEqual(out["prev_start"], 4)
            prev = sessions.window(self.ctx, SID, start=4, count=30)
            self.assertEqual([m["index"] for m in prev["messages"]], [4])

    def test_tool_calls_are_shortened_thinking_and_meta_dropped(self):
        write(self.ctx, "aaaabbbb-0000.jsonl", [
            rec("user", 0, "<local-command-caveat>x</local-command-caveat>", isMeta=True),
            rec("assistant", 1, [{"type": "thinking", "thinking": "secret plan"},
                                 {"type": "text", "text": "Running it."},
                                 {"type": "tool_use", "name": "Bash",
                                  "input": {"command": "x" * 1000}}]),
            rec("user", 2, [{"type": "tool_result", "content": "y" * 1000}]),
        ])
        out = sessions.window(self.ctx, "aaaabbbb")
        texts = [m["text"] for m in out["messages"]]
        self.assertEqual(len(texts), 2)
        self.assertNotIn("secret plan", texts[0])
        self.assertIn("Running it.\n[tool: Bash] ", texts[0])
        self.assertIn("more chars)", texts[0])
        self.assertLess(len(texts[0]), 400)
        self.assertTrue(texts[1].startswith("[tool result] yyy"))
        self.assertLess(len(texts[1]), 400)

    def test_window_stops_at_the_character_budget(self):
        write(self.ctx, "ccccdddd-0000.jsonl",
              [rec("user", m, "z" * 5000) for m in range(50)])
        out = sessions.window(self.ctx, "ccccdddd", count=200)
        self.assertLess(len(out["messages"]), 50)
        self.assertLessEqual(sum(len(m["text"]) for m in out["messages"]), sessions.WINDOW_CHARS)

    def test_machine_label_is_attached(self):
        machines.record_file(self.ctx, "-Users-bob-proj/%s.jsonl" % SID, "m1")
        machines.set_label(self.ctx, "m1", "MacBook Pro")
        out = sessions.window(self.ctx, SID)
        self.assertEqual((out["machine"], out["machine_id"]), ("MacBook Pro", "m1"))

    def test_bad_missing_and_ambiguous_ids(self):
        with self.assertRaises(ValueError):
            sessions.window(self.ctx, "abc")
        with self.assertRaises(ValueError):
            sessions.window(self.ctx, "../../etc")
        with self.assertRaises(sessions.NotFound):
            sessions.window(self.ctx, "ffffffff")
        write(self.ctx, SID[:8] + "-other.jsonl", [rec("user", 0, "hi")], project="-other")
        with self.assertRaises(sessions.Ambiguous) as cm:
            sessions.window(self.ctx, SID[:8])
        self.assertEqual(len(cm.exception.relpaths), 2)


class SessionApiTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for target, attr, value in ((server.cfg, "data_root", tmp.name),
                                    (server, "store", TenantStore(os.path.join(tmp.name, "t.db"))),
                                    (server, "r2", None)):
            p = mock.patch.object(target, attr, value)
            p.start()
            self.addCleanup(p.stop)
        server.store.add_with_token("alice", TOKEN, tz="Asia/Seoul")
        self.ctx = TenantContext(data_root=os.path.join(tmp.name, "alice"), tz=TZ)
        write(self.ctx, SID + ".jsonl", [rec("user", m, "message %d" % m) for m in range(5)])

    def test_returns_the_window(self):
        r = client.get("/v1/raw/session/%s?around=2026-11-02T10:03:00%%2B09:00&count=3" % SID[:8],
                       headers=AUTH)
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual((body["sid"], body["total"], body["start"]), (SID, 5, 2))
        self.assertEqual([m["text"] for m in body["messages"]], ["message 2", "message 3", "message 4"])

    def test_error_statuses(self):
        self.assertEqual(client.get("/v1/raw/session/" + SID).status_code, 401)
        self.assertEqual(client.get("/v1/raw/session/ffffffff", headers=AUTH).status_code, 404)
        self.assertEqual(client.get("/v1/raw/session/abc", headers=AUTH).status_code, 400)
        self.assertEqual(client.get("/v1/raw/session/%s?around=oops" % SID[:8],
                                    headers=AUTH).status_code, 400)
        write(self.ctx, SID[:8] + "-x.jsonl", [rec("user", 0, "hi")], project="-other")
        r = client.get("/v1/raw/session/" + SID[:8], headers=AUTH)
        self.assertEqual(r.status_code, 409)
        self.assertEqual(len(r.json()["detail"]["matches"]), 2)


if __name__ == "__main__":
    unittest.main()
