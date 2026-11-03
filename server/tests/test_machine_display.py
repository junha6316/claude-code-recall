# -*- coding: utf-8 -*-
"""Machine label in timeline lines, thread lines/headers and the registry;
consolidate parsing of both forms; classification prompts stay machine-free."""
import os
import json
import tempfile
import unittest
from datetime import datetime
from zoneinfo import ZoneInfo

from recall_pipeline import consolidate, threads, timeline
from recall_pipeline.context import TenantContext

TZ = ZoneInfo("Asia/Seoul")
DIR = "-Users-bob-Projects-acme"
LABEL = "박준하의 Mac mini"


def write_session(ctx, name, prompt):
    d = os.path.join(ctx.projects_dir, DIR)
    os.makedirs(d, exist_ok=True)
    recs = [
        {"type": "user", "cwd": "/Users/bob/Projects/acme", "gitBranch": "feat/x",
         "timestamp": "2026-10-15T01:00:00.000Z",
         "message": {"role": "user", "content": prompt}},
        {"type": "assistant", "timestamp": "2026-10-15T01:01:00.000Z",
         "message": {"role": "assistant", "content": [{"type": "text", "text": "done"}]}},
    ]
    with open(os.path.join(d, name), "w", encoding="utf-8") as f:
        f.write("\n".join(json.dumps(r) for r in recs) + "\n")


class MachineDisplayTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ctx = TenantContext(data_root=tmp.name, tz=TZ)
        write_session(self.ctx, "aaaaaaaa-1.jsonl", "fix the parser")
        write_session(self.ctx, "bbbbbbbb-2.jsonl", "write the docs")
        with open(self.ctx.machines_file, "w", encoding="utf-8") as f:
            json.dump({"labels": {"m1": LABEL},
                       "files": {DIR + "/aaaaaaaa-1.jsonl": "m1"}}, f)
        self.start = datetime(2026, 10, 15, 0, 0, tzinfo=TZ)
        self.sessions = timeline.collect_sessions(
            self.ctx, self.start, self.start.replace(day=16))

    def test_collect_sessions_adds_machine_without_touching_project(self):
        a = self.sessions["aaaaaaaa-1"]
        self.assertEqual(a["project"], "acme")
        self.assertEqual(a["machine"], LABEL)
        self.assertEqual(a["machine_id"], "m1")
        b = self.sessions["bbbbbbbb-2"]
        self.assertEqual(b["project"], "acme")
        self.assertIsNone(b["machine"])

    def test_timeline_line_has_machine_inside_bold_only_when_known(self):
        out = timeline.render_section(self.ctx, self.start, self.sessions)[1]
        self.assertIn("- **acme · %s** · `feat/x` — " % LABEL, out)
        self.assertIn("- **acme** · `feat/x` — ", out)

    def test_consolidate_parses_both_timeline_forms(self):
        out = timeline.render_section(self.ctx, self.start, self.sessions)[1]
        digests = []
        for line in out.splitlines():
            m = consolidate.DAY_DIGEST_RE.match(line)
            if m:
                digests.append(m.group(1).split(" · ")[0].strip())
        self.assertEqual(digests, ["acme", "acme"])

    def test_thread_line_and_entry_project(self):
        a = threads.format_line(self.sessions["aaaaaaaa-1"], "aaaaaaaa-1")
        b = threads.format_line(self.sessions["bbbbbbbb-2"], "bbbbbbbb-2")
        self.assertIn("[acme · %s · `feat/x`]" % LABEL, a)
        self.assertIn("[acme · `feat/x`]", b)
        self.assertEqual(consolidate.entry_project(a.split("` ", 1)[1]), "acme")
        self.assertEqual(consolidate.entry_project(b.split("` ", 1)[1]), "acme")
        s = dict(self.sessions["aaaaaaaa-1"], branch=None)
        self.assertIn("[acme · %s]" % LABEL, threads.format_line(s, "aaaaaaaa-1"))

    def test_registry_machines_and_header(self):
        e = threads.new_entry("t", "T")
        threads.update_entry(e, self.sessions["aaaaaaaa-1"], "aaaaaaaa-1", "2026-10-15")
        threads.update_entry(e, self.sessions["bbbbbbbb-2"], "bbbbbbbb-2", "2026-10-15")
        self.assertEqual(e["machines"], ["m1"])
        header = threads.render_thread_header(e, {"m1": LABEL})
        self.assertIn("- machine: %s\n" % LABEL, header)
        self.assertEqual(e["projects"], ["acme"])

    def test_header_without_machine_is_unchanged(self):
        e = threads.new_entry("t", "T")
        threads.update_entry(e, self.sessions["bbbbbbbb-2"], "bbbbbbbb-2", "2026-10-15")
        self.assertNotIn("machine", threads.render_thread_header(e, {}))
        self.assertNotIn("machines", e)

    def test_classification_prompts_have_no_machine(self):
        e = threads.new_entry("t", "T")
        threads.update_entry(e, self.sessions["aaaaaaaa-1"], "aaaaaaaa-1", "2026-10-15")
        e["last_active"] = "2026-10-15"
        unmatched = {"S1": ("aaaaaaaa-1", self.sessions["aaaaaaaa-1"])}
        text = (threads.render_sessions_block(unmatched) + "\n"
                + threads.render_threads_block({"t": e}, "2026-10-15"))
        self.assertNotIn(LABEL, text)
        self.assertNotIn("m1", text)
        self.assertNotIn("machine", text)


if __name__ == "__main__":
    unittest.main()
