# -*- coding: utf-8 -*-
"""Tests for skills/recall/recall.py: term matching, and the file line ranges it
attaches to timeline hits.

Run: python3 -m unittest discover -s tests -v
"""
import contextlib
import importlib.util
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location(
    "recall_skill_spans", os.path.join(ROOT, "skills", "recall", "recall.py"))
recall = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(recall)


class BlockSpanTest(unittest.TestCase):
    def test_gives_first_and_last_file_line_per_block(self):
        # The H1 and the blank line after it belong to no block; the final newline adds no line.
        content = "# 2026-08-01\n\n## 10:00 a\nx\n\n## 10:15 b\ny\n"
        self.assertEqual(recall.block_spans(content), [(3, 5), (6, 7)])
        self.assertEqual(recall.block_spans(content.rstrip("\n")), [(3, 5), (6, 7)])

    def test_no_headings_gives_empty_list(self):
        self.assertEqual(recall.block_spans("# 2026-08-01\nfoo\n"), [])

    def test_none_when_block_count_differs_from_split_blocks(self):
        # Only splitlines() breaks on U+2028, so the '## ' after it starts a block in
        # split_blocks alone.
        content = "## a\nfoo ## b\n"
        self.assertEqual(len(recall.split_blocks(content)), 2)
        self.assertIsNone(recall.block_spans(content))


class TermMatchTest(unittest.TestCase):
    def test_short_latin_term_matches_whole_words_and_plural(self):
        text = "setup settings dataset reset set sets set-up set을 offset"
        self.assertEqual(recall.count_term(text, "set"), 4)  # set, sets, set(-up), set(을)
        self.assertEqual(recall.count_term("ai detail maintain ai-generated", "ai"), 2)
        self.assertEqual(recall.count_term("2026-08-22 2022 220", "22"), 1)

    def test_longer_and_korean_terms_stay_substrings(self):
        self.assertEqual(recall.count_term("fargate-spot fargatespot", "fargate"), 2)
        self.assertEqual(recall.count_term("autoscaling autoscaler", "autoscal"), 2)
        self.assertEqual(recall.count_term("게이트웨이 장애", "게이트웨"), 1)

    def test_generic_short_word_no_longer_outranks_the_topic(self):
        # "fargate" is common here and "set" is rare, so "set" weighs most. As a
        # substring, "setup"/"settings" counted as "set" and put the noise first.
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        files = {"noise.md": "# Tooling\n\n" + "- setup settings dataset reset\n" * 20,
                 "fargate.md": "# Fargate scaling\n\n- set fargate autoscaling target\n"}
        for i in range(3):
            files["cost%d.md" % i] = "# Fargate cost %d\n\n- fargate autoscaling 비용\n" % i
        for name, body in files.items():
            with open(os.path.join(d, name), "w", encoding="utf-8") as f:
                f.write(body)
        with mock.patch.object(recall, "THREADS_DIR", d):
            hits = recall.search_threads(["set", "fargate", "autoscaling"], 10, {})
        names = [h["name"] for h in hits]
        self.assertEqual(names[0], "Fargate scaling")
        self.assertNotIn("Tooling", names)


class TimelineHitTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        p = mock.patch.object(recall, "TIMELINE_DIR", self.dir)
        p.start()
        self.addCleanup(p.stop)

    def printed(self, name, data):
        path = os.path.join(self.dir, name)
        with open(path, "wb") as f:
            f.write(data.encode("utf-8"))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            recall.print_timeline_hits(recall.search_timeline(["fargate"], 10), ["fargate"])
        return path, buf.getvalue()

    def test_crlf_file_gets_same_line_numbers_as_sed(self):
        path, out = self.printed(
            "2026-08-01.md",
            "# 2026-08-01\r\n\r\n## 10:00 a\r\nfargate cost\r\n\r\n## 10:15 b\r\nfargate spot\r\n")
        self.assertIn("    ↳ %s (lines 3-5)\n" % path, out)
        self.assertIn("    ↳ %s (lines 6-7)\n" % path, out)
        with open(path, "rb") as f:
            raw = f.read().split(b"\n")  # count lines the way sed does
        self.assertEqual(raw[3 - 1], "## 10:00 a\r".encode())
        self.assertEqual(raw[6 - 1], "## 10:15 b\r".encode())

    def test_prints_only_the_file_when_spans_do_not_line_up(self):
        path, out = self.printed("2026-08-02.md", "## a\nfargate ## b\nfargate\n")
        self.assertIn("    ↳ %s\n" % path, out)
        self.assertNotIn("(lines ", out)


TOKEN = "tok"


def jsonl(*recs):
    return "".join(json.dumps(r) + "\n" for r in recs)


def rec(role, ts, text):
    return {"type": role, "timestamp": ts, "cwd": "/Users/x/proj", "message": {"content": text}}


class RawFallbackTest(unittest.TestCase):
    """--raw: local hits newest first, then the recall server's other machines."""

    def setUp(self):
        self.cfg = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.cfg)
        self.projects = os.path.join(self.cfg, "projects")
        os.makedirs(os.path.join(self.projects, "-p"))
        for target, value in (("PROJECTS_DIR", self.projects),
                              ("REMOTE_FILE", os.path.join(self.cfg, "recall-remote.json"))):
            p = mock.patch.object(recall, target, value)
            p.start()
            self.addCleanup(p.stop)
        env = mock.patch.dict(os.environ, {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        for k in ("RECALL_SERVER_URL", "RECALL_TOKEN"):
            os.environ.pop(k, None)
        self.hits = []
        self.delay = 0
        self.requests = []
        self.status = 200
        outer = self

        class H(BaseHTTPRequestHandler):
            def do_GET(self):
                outer.requests.append((self.path, dict(self.headers)))
                time.sleep(outer.delay)
                body = json.dumps({"hits": outer.hits}).encode("utf-8")
                self.send_response(outer.status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                try:
                    self.wfile.write(body)
                except OSError:
                    pass

            def log_message(self, *a):
                pass

        self.httpd = HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)
        self.url = "http://127.0.0.1:%d" % self.httpd.server_address[1]

    def write_local(self, name, *recs):
        with open(os.path.join(self.projects, "-p", name), "w", encoding="utf-8") as f:
            f.write(jsonl(*recs))

    def server_hit(self, relpath, sid, text="needle remote", machine="Mac mini"):
        return {"ts": "2026-10-20T10:00:00+09:00", "role": "user", "project": "proj",
                "machine": machine, "machine_id": "m1" if machine else None, "sid": sid,
                "relpath": relpath, "snippet": text}

    def run_main(self, *args, remote=True):
        for k in ("RECALL_SERVER_URL", "RECALL_TOKEN"):
            os.environ.pop(k, None)
        if remote:
            os.environ["RECALL_SERVER_URL"] = self.url
            os.environ["RECALL_TOKEN"] = TOKEN
        out = io.StringIO()
        with mock.patch.object(sys, "argv", ["recall.py", "needle", "--raw"] + list(args)), \
                contextlib.redirect_stdout(out):
            recall.main()
        return out.getvalue()

    def test_local_hits_are_newest_first(self):
        self.write_local("old.jsonl", rec("user", "2026-10-01T01:00:00Z", "needle old"))
        self.write_local("new.jsonl", rec("user", "2026-10-20T01:00:00Z", "needle new"))
        out = self.run_main(remote=False)
        self.assertLess(out.index("needle new"), out.index("needle old"))

    def test_server_hits_are_merged_after_local_and_local_duplicates_dropped(self):
        self.write_local("here.jsonl", rec("user", "2026-10-20T01:00:00Z", "needle local"))
        self.hits = [self.server_hit("-p/here.jsonl", "here", "needle dup"),
                     self.server_hit("-p/there0001.jsonl", "there0001-aaaa")]
        out = self.run_main("--since", "2026-10-01", "--project", "proj")
        self.assertIn("=== Other machines (recall server) ===", out)
        self.assertLess(out.index("needle local"), out.index("=== Other machines"))
        self.assertNotIn("needle dup", out)
        self.assertIn("● 2026-10-20 10:00 · proj · [user] there000 · Mac mini", out)
        self.assertIn("↳ server: -p/there0001.jsonl (original on: Mac mini)", out)
        path, headers = self.requests[0]
        self.assertIn("q=needle", path)
        self.assertIn("since=2026-10-01", path)
        self.assertIn("project=proj", path)
        self.assertEqual(headers["User-Agent"], "recall-upload/1.0")
        self.assertEqual(headers["Authorization"], "Bearer " + TOKEN)

    def test_unknown_machine_label(self):
        self.hits = [self.server_hit("-p/x.jsonl", "x" * 12, machine=None)]
        out = self.run_main()
        self.assertIn("· unknown machine", out)
        self.assertIn("(original on: unknown machine)", out)

    def test_config_file_is_used_without_env(self):
        with open(recall.REMOTE_FILE, "w") as f:
            json.dump({"url": self.url, "token": TOKEN}, f)
        self.hits = [self.server_hit("-p/x.jsonl", "x" * 12)]
        self.assertIn("Other machines", self.run_main(remote=False))

    def test_no_remote_flag_and_missing_config_never_call_the_server(self):
        self.run_main("--no-remote")
        self.run_main(remote=False)
        self.assertEqual(self.requests, [])

    def test_timeout_prints_waking_up_notice_and_keeps_local_hits(self):
        self.write_local("here.jsonl", rec("user", "2026-10-20T01:00:00Z", "needle local"))
        self.delay = 1.5
        out = self.run_main("--remote-timeout", "0.2")
        self.assertIn("needle local", out)
        self.assertIn("waking up", out)
        self.assertIn("retry later", out)
        self.assertNotIn("Other machines", out)

    def test_http_error_prints_notice(self):
        self.status = 500
        self.assertIn("waking up", self.run_main())

    def test_unreachable_server_prints_notice(self):
        os.environ["RECALL_SERVER_URL"] = "http://127.0.0.1:1"
        os.environ["RECALL_TOKEN"] = TOKEN
        out = io.StringIO()
        with mock.patch.object(sys, "argv", ["recall.py", "needle", "--raw"]), \
                contextlib.redirect_stdout(out):
            recall.main()
        self.assertIn("waking up", out.getvalue())

if __name__ == "__main__":
    unittest.main()
