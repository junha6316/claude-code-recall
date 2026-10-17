# -*- coding: utf-8 -*-
"""MCP recall_search with the optional Jev relevance filter.

urlopen is replaced by a fake that scores each passage from a table, so no
request ever leaves the machine.
"""
import os
import io
import json
import socket
import asyncio
import tempfile
import threading
import unittest
import importlib.util
import urllib.error
from unittest import mock

# app.py opens a tenant DB under RECALL_DATA_ROOT at import time: point it at
# a temp dir and keep R2 and env-seeded tenants off before importing it.
_IMPORT_ROOT = tempfile.TemporaryDirectory()
os.environ["RECALL_DATA_ROOT"] = _IMPORT_ROOT.name
for _var in ("RECALL_R2_BUCKET", "RECALL_SEED_TENANT", "RECALL_TENANTS_DB",
             "RECALL_TENANTS_FILE"):
    os.environ.pop(_var, None)

from recall_pipeline.context import TenantContext  # noqa: E402
from recall_server import app as server, jev, search  # noqa: E402
from recall_server.config import Tenant  # noqa: E402

KEY = "test-jev-key"
QUERY = "remote mode"
GATE = os.path.join(os.path.dirname(__file__), "..", "..", "scripts", "recall-gate.py")

REGISTRY = {
    "remote-server": {"name": "Remote server build",
                      "current_state": "Server builds summaries once a day."},
    "remote-client": {"name": "Remote client sync"},
    "lunch": {"name": "Lunch notes"},
}
THREADS = {
    "remote-server": "# Remote server build\n\n## 2026-10-01\n- 09:00 remote mode server on cloudflare\n",
    "remote-client": "# Remote client sync\n\n## 2026-10-02\n- 10:00 remote mode client pull\n",
    "lunch": "# Lunch notes\n\n## 2026-10-03\n- 12:00 remote lunch order\n",
}
TIMELINE = ("# 2026-10-01\n\n"
            "## 09:00 ~ 09:15\n- remote mode server deployed to cloudflare\n\n"
            "## 10:00 ~ 10:15\n- remote mode client sync written\n\n"
            "## 11:00 ~ 11:15\n- remote lunch with the team\n")

# Each passage starts with its hit's header; these keys pick it out.
SERVER, CLIENT, LUNCH = "● Remote server build", "● Remote client sync", "● Lunch notes"
T09, T10, T11 = "09:00 ~ 09:15", "10:00 ~ 10:15", "11:00 ~ 11:15"


class FakeJev:
    """Stands in for urllib.request.urlopen: records each request and answers
    with the score of the first table key found in each passage."""

    def __init__(self, table=None, raises=None, body=None):
        self.table, self.raises, self.body = table or {}, raises, body
        self.requests, self.threads = [], []

    def __call__(self, req, timeout=None):
        self.requests.append((req, timeout))
        self.threads.append(threading.current_thread())
        if self.raises is not None:
            raise self.raises
        if self.body is not None:
            return io.BytesIO(self.body)
        questions = json.loads(req.data.decode("utf-8"))["questions"]
        answers = {}
        for qid, q in questions.items():
            passage = q["instructions"]["passage"]
            score = next((s for k, s in self.table.items() if k in passage), 0.0)
            answers[qid] = {"noul": score}
        return io.BytesIO(json.dumps({"answers": answers}).encode("utf-8"))


def hit_headers(output, section):
    """'● ' lines of one output section, in order."""
    lines = output.split("\n")
    start = next(i for i, ln in enumerate(lines) if ln.startswith("=== " + section))
    out = []
    for ln in lines[start + 1:]:
        if ln.startswith("=== "):
            break
        if ln.startswith("● "):
            out.append(ln)
    return out


class RecallSearchJevTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ctx = TenantContext(data_root=tmp.name)
        os.makedirs(self.ctx.threads_dir)
        for slug, text in THREADS.items():
            with open(os.path.join(self.ctx.threads_dir, slug + ".md"), "w", encoding="utf-8") as f:
                f.write(text)
        with open(self.ctx.registry_file, "w", encoding="utf-8") as f:
            json.dump(REGISTRY, f)
        with open(os.path.join(self.ctx.output_dir, "2026-10-01.md"), "w", encoding="utf-8") as f:
            f.write(TIMELINE)
        token = server._mcp_tenant.set(Tenant(tenant_id="erin", ctx=self.ctx))
        self.addCleanup(server._mcp_tenant.reset, token)
        p = mock.patch.dict(os.environ)
        p.start()
        self.addCleanup(p.stop)
        os.environ.pop(jev.KEY_ENV, None)

    def call(self, query=QUERY, fake=None):
        """Run the tool through FastMCP, with urlopen replaced by `fake`."""
        fake = fake or FakeJev()
        with mock.patch("urllib.request.urlopen", fake):
            content, _structured = asyncio.run(
                server.mcp.call_tool("recall_search", {"query": query}))
        return content[0].text, fake

    def ranked(self, query=QUERY):
        """The tool's output before the Jev filter existed."""
        terms = search.terms_of(query)
        return search.render_results(terms, search.search_threads(self.ctx, terms, 15),
                                     search.search_timeline(self.ctx, terms, 15))

    def test_without_key_output_is_unchanged_and_jev_is_not_called(self):
        out, fake = self.call()
        self.assertEqual(out, self.ranked())
        self.assertEqual(fake.requests, [])
        # Sanity: the fixture has hits in both sections and a keyword tie.
        self.assertEqual(len(hit_headers(out, "Work threads")), 3)
        self.assertEqual(len(hit_headers(out, "Timeline")), 3)
        self.assertIn(search.AMBIGUOUS_MARKER, out)

    def test_with_key_keeps_only_hits_at_or_above_threshold_best_first(self):
        os.environ[jev.KEY_ENV] = KEY
        fake = FakeJev({SERVER: 0.35, CLIENT: 0.9, LUNCH: 0.29,
                        T09: 0.3, T10: 0.8, T11: 0.05})
        out, fake = self.call(fake=fake)
        threads = hit_headers(out, "Work threads")
        timeline = hit_headers(out, "Timeline")
        self.assertEqual(len(threads), 2)
        self.assertTrue(threads[0].startswith(CLIENT), threads)
        self.assertTrue(threads[1].startswith(SERVER), threads)
        self.assertEqual(len(timeline), 2)
        self.assertIn(T10, timeline[0])
        self.assertIn(T09, timeline[1])   # exactly 0.3 is kept
        self.assertNotIn("Lunch notes", out)
        self.assertNotIn(T11, out)
        self.assertIn("=== Work threads (2 hits", out)
        self.assertEqual(len(fake.requests), 1)   # one request for all six hits

    def test_request_matches_the_gate_and_carries_query_and_every_hit(self):
        os.environ[jev.KEY_ENV] = KEY
        _out, fake = self.call(fake=FakeJev({CLIENT: 0.9}))
        req, timeout = fake.requests[0]
        self.assertEqual(req.full_url, "https://api.typesafe.ai/v1/systemone")
        self.assertEqual(req.get_method(), "POST")
        self.assertEqual(req.get_header("Authorization"), "Bearer " + KEY)
        self.assertEqual(req.get_header("Content-type"), "application/json")
        self.assertEqual(timeout, jev.TIMEOUT)
        body = json.loads(req.data.decode("utf-8"))
        self.assertEqual(body["model"], "jev-latest")
        self.assertEqual(body["state"], {"user_question": QUERY})
        self.assertEqual(sorted(body["questions"]), ["b%d" % n for n in range(6)])
        passages = [q["instructions"]["passage"] for q in body["questions"].values()]
        for header in (SERVER, CLIENT, LUNCH, T09, T10, T11):
            self.assertEqual(sum(header in p for p in passages), 1, header)
        for q in body["questions"].values():
            self.assertEqual(q["type"], "noul")
            self.assertEqual(q["instructions"]["question"], jev.QUESTION)
            self.assertEqual(q["criteria"], jev.CRITERIA)

    @unittest.skipUnless(os.path.exists(GATE), "scripts/recall-gate.py not in this checkout")
    def test_request_body_and_headers_are_identical_to_recall_gate(self):
        spec = importlib.util.spec_from_file_location("ccrecall_gate", GATE)
        gate = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(gate)
        self.assertEqual((gate.JEV_KEY_ENV, gate.JEV_URL, gate.JEV_KEEP),
                         (jev.KEY_ENV, jev.URL, jev.KEEP))
        os.environ[jev.KEY_ENV] = KEY
        passages = ["● one\n    line", "● 둘\n    한국어"]
        sent = []
        for fn in (gate.jev_scores, jev.jev_scores):
            fake = FakeJev({"one": 0.7, "둘": 0.2})
            with mock.patch("urllib.request.urlopen", fake):
                self.assertEqual(fn(QUERY, passages), ([0.7, 0.2], None))
            req = fake.requests[0][0]
            sent.append((req.full_url, req.get_method(), sorted(req.header_items()), req.data))
        self.assertEqual(sent[0], sent[1])

    def test_all_hits_below_threshold_returns_one_line(self):
        os.environ[jev.KEY_ENV] = KEY
        out, _fake = self.call(fake=FakeJev({SERVER: 0.29, CLIENT: 0.1}))
        self.assertNotIn("\n", out)
        self.assertIn("No past work relevant", out)
        self.assertIn("none of 6 hits", out)

    def test_jev_failure_returns_the_ranked_output(self):
        os.environ[jev.KEY_ENV] = KEY
        failures = {
            "http error": FakeJev(raises=urllib.error.HTTPError(
                jev.URL, 503, "unavailable", {}, io.BytesIO(b""))),
            "connection": FakeJev(raises=urllib.error.URLError("connection refused")),
            "timeout": FakeJev(raises=socket.timeout("timed out")),
            "not json": FakeJev(body=b"<html>oops</html>"),
            "missing answer": FakeJev(body=b'{"answers": {"b0": {"noul": 0.9}}}'),
            "non-numeric": FakeJev(body=json.dumps(
                {"answers": {"b%d" % n: {"noul": "high"} for n in range(6)}}).encode()),
        }
        expected = self.ranked()
        for name, fake in failures.items():
            with self.subTest(failure=name):
                out, fake = self.call(fake=fake)
                self.assertEqual(len(fake.requests), 1)
                self.assertEqual(out, expected)

    def test_no_hits_skips_jev(self):
        os.environ[jev.KEY_ENV] = KEY
        out, fake = self.call(query="kubernetes")
        self.assertEqual(fake.requests, [])
        self.assertEqual(out, self.ranked("kubernetes"))

    def test_jev_runs_off_the_event_loop_thread(self):
        os.environ[jev.KEY_ENV] = KEY
        _out, fake = self.call(fake=FakeJev({CLIENT: 0.9}))
        self.assertIsNot(fake.threads[0], threading.main_thread())

    def test_ambiguity_note_compares_keyword_rank_not_jev_order(self):
        os.environ[jev.KEY_ENV] = KEY
        # Jev puts the weak keyword match first. Server and lunch are far apart
        # in keyword weight, so no tie may be claimed between them.
        out, _fake = self.call(fake=FakeJev({LUNCH: 0.95, SERVER: 0.5, CLIENT: 0.1}))
        threads = hit_headers(out, "Work threads")
        self.assertTrue(threads[0].startswith(LUNCH), threads)
        self.assertNotIn(search.AMBIGUOUS_MARKER, out)
        # Both keyword-tied threads kept: the note still names them.
        out, _fake = self.call(fake=FakeJev({CLIENT: 0.8, SERVER: 0.4}))
        self.assertIn(search.AMBIGUOUS_MARKER, out)
        note = out.split(search.AMBIGUOUS_MARKER, 1)[1].split("\n\n", 1)[0]
        self.assertIn("Remote server build", note)
        self.assertIn("Remote client sync", note)


if __name__ == "__main__":
    unittest.main()
