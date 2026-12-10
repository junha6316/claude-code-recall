# -*- coding: utf-8 -*-
"""Tests for scripts/recall-gate.py output shaping and the Jev relevance filter.

Run: python3 -m unittest discover -s tests -v
"""
import contextlib
import importlib.util
import io
import json
import os
import shlex
import shutil
import socket
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, rel))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


gate = _load("recall_gate", os.path.join("scripts", "recall-gate.py"))
# recall.py's own printers produce the fixtures, so the parser is tested
# against the real stdout format rather than a hand-written copy of it.
recall = _load("recall_skill", os.path.join("skills", "recall", "recall.py"))

TERMS = ["fargate", "cost"]
KWS = ["fargate", "cost"]
PROMPT = "지난번에 fargate cost 줄이던 거 뭐였지"
RERUN = "python3 %s %s" % (shlex.quote(gate.RECALL), shlex.quote("fargate cost"))


def setUpModule():
    # Every gate.run() writes a log line; send them to a temp dir, not the real config dir.
    log_dir = tempfile.mkdtemp()
    unittest.addModuleCleanup(shutil.rmtree, log_dir)
    p = mock.patch.object(gate, "LOG", os.path.join(log_dir, "scripts", "recall-gate.log"))
    p.start()
    unittest.addModuleCleanup(p.stop)


def recall_output(n_threads, n_timeline, lines_per=4, line_len=100, tied=False,
                  heading_len=0):
    threads = [{
        "name": "thread-%02d" % i,
        # Halving scores keep rank 2 well outside the 20% ambiguity margin.
        "w": 10.0 if tied else 100.0 / (2 ** i),
        "d": 2, "t": 5, "last_date": "2026-09-%02d" % (i + 1), "via": set(),
        "current_state": "state of thread %02d" % i if i % 2 else None,
        "lines": ["T%02d-%d " % (i, j) + "x" * line_len for j in range(lines_per)],
        "path": "/home/u/.claude/work-timeline/threads/thread-%02d.md" % i,
    } for i in range(n_threads)]
    timeline = [(1.0, 2, 3, "2026-08-%02d" % (i % 28 + 1),
                 "10:00 project-%03d %s" % (i, "h" * heading_len),
                 ["L%03d-%d " % (i, j) + "y" * line_len for j in range(lines_per)],
                 ("/home/u/.claude/work-timeline/2026-08-%02d.md" % (i % 28 + 1),
                  (10 * i + 1, 10 * i + 8)))
                for i in range(n_timeline)]
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        recall.print_thread_hits(threads, TERMS)
        recall.print_timeline_hits(timeline, TERMS)
    return buf.getvalue().strip()


def medium():
    """12 blocks: more than rank order keeps (4 threads + 4 timeline hits)."""
    return recall_output(6, 6, lines_per=4, line_len=180)


def blocks_of(out):
    """(kind, lines) of each result block, as the gate parses them."""
    return [(k, lines) for k, lines in gate.parse_items(out) if k in ("thread", "timeline")]


def listed(ctx, lines):
    """A listed block: its header, one excerpt line and ↳ line are present, its
    other lines are not. The excerpt is clipped at EXCERPT_LEN, so compare the
    first 100 chars."""
    body = [ln.strip() for ln in lines[1:] if ln.strip() and ln.strip() != "[current state]"]
    refs = [ln for ln in body if ln.startswith("↳ ")]
    text = [ln for ln in body if not ln.startswith("↳ ")]
    return (lines[0] in ctx and all(r in ctx for r in refs)
            and (not text or text[0][:100] in ctx)
            and all(ln[:100] not in ctx for ln in text[1:]))


def absent(ctx, lines):
    return lines[0] not in ctx


class JevMock:
    """Local stand-in for the TypeSafe endpoint; records every request."""

    def __init__(self, respond):
        self.requests = []
        self.respond = respond  # body dict -> (status, bytes)
        mock_ = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                body = json.loads(raw.decode("utf-8"))
                mock_.requests.append({
                    "path": self.path,
                    "authorization": self.headers.get("Authorization"),
                    "content_type": self.headers.get("Content-Type"),
                    "body": body,
                })
                status, payload = mock_.respond(body)
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = "http://127.0.0.1:%d/v1/systemone" % self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def scored(scores):
    """Mock responder answering each question id with scores.get(id, 0.0)."""
    def respond(body):
        answers = {qid: {"type": "noul", "noul": scores.get(qid, 0.0)}
                   for qid in body["questions"]}
        return 200, json.dumps({"model": "jev-1.13.0", "answers": answers}).encode()
    return respond


def env_without_key(**extra):
    env = {k: v for k, v in os.environ.items() if k != gate.JEV_KEY_ENV}
    env.update(extra)
    return env


class TriggerTest(unittest.TestCase):
    def test_non_trigger_prompt_no_output(self):
        with mock.patch.object(gate.subprocess, "run") as run:
            self.assertIsNone(gate.run({"prompt": "add a dark mode toggle to settings"}))
            run.assert_not_called()

    def test_run_injects_reading_list(self):
        big = recall_output(15, 15, lines_per=8, line_len=180)
        self.assertGreater(gate.ulen(big), gate.CONTEXT_BUDGET)
        fake = mock.Mock(stdout=big + "\n")
        with mock.patch.dict(os.environ, env_without_key(), clear=True), \
                mock.patch.object(gate.subprocess, "run", return_value=fake):
            out = gate.run({"prompt": PROMPT})
        ctx = json.loads(out)["hookSpecificOutput"]["additionalContext"]
        self.assertLessEqual(gate.ulen(ctx), gate.CONTEXT_BUDGET)
        self.assertIn("--- recall reading list ---", ctx)
        self.assertIn("8 of 30 results are listed", ctx)

    def assert_skipped(self, prompt):
        with mock.patch.object(gate.subprocess, "run") as run:
            self.assertIsNone(gate.run({"prompt": prompt}))
            run.assert_not_called()

    def recall_query(self, prompt):
        """The keyword string the gate passes to recall.py for prompt."""
        with mock.patch.dict(os.environ, env_without_key(), clear=True), \
                mock.patch.object(gate.subprocess, "run",
                                  return_value=mock.Mock(stdout="")) as run:
            self.assertIsNotNone(gate.run({"prompt": prompt}))
        return run.call_args[0][0][-1]

    def test_internal_summary_prompt_skipped(self):
        # The plugin's own claude -p prompts quote user prompts, triggers included.
        self.assert_skipped("[work-timeline-internal]\nBelow are the work sessions"
                            "\n- 10:02 통화 음성 파일 형식 고민했던거 기억나?")

    def test_agent_message_skipped(self):
        self.assert_skipped('Another Claude session sent a message:\n'
                            '<agent-message from="a1addb8352149c265">\n'
                            '[Subagent hand-back] 전에 했던 작업 결과입니다.')

    def test_trigger_only_inside_paste_skipped(self):
        self.assert_skipped('<pasted_content id="c40b">\n지난번에 이어서 CTranslate2 '
                            '최적화를 한다.\n</pasted_content id="c40b">\n')
        # Cut off before its closing tag: still pasted text to the end.
        self.assert_skipped('they gave us credits\n<pasted_content id="90d7">\n'
                            'as we discussed last time')

    def test_before_doing_is_not_a_recall_cue(self):
        self.assert_skipped("오케이, 작업하기 전에 확인해야되는거 있어?")
        self.assert_skipped("terraform apply 실행하기전에 검토 할거 있나")
        # A time before now still is.
        self.assertEqual(self.recall_query("며칠 전에 fargate 비용 확인"), "며칠 fargate 비용 확인")

    def test_recall_cue_word_dropped_from_keywords(self):
        self.assertEqual(self.recall_query("BE-3851 이거 기억남?"), "be-3851")
        self.assertEqual(self.recall_query("저번주에 fargate 설정 기억나지?"), "fargate 설정")

    def test_paste_dropped_from_keywords(self):
        q = self.recall_query('<pasted_content id="64db">\nAWS access key leaked in plain text\n'
                              '</pasted_content id="64db">\n\n faster pymysql 기억나?')
        self.assertEqual(q, "faster pymysql")

    def test_url_and_path_reduced_to_last_segment(self):
        kw = gate.extract_keywords
        self.assertEqual(kw("https://github.com/yplabs-ltd/engineering-handbook 이거 기억나?"),
                         ["engineering-handbook"])
        self.assertEqual(kw("https://github.com/o/r/pull/6119/ 이거 기억나?"), ["6119"])
        self.assertEqual(kw("~/Projects/connecting/docs/sendbird-message-archive-design.md "
                            "이거 기억나?"), ["sendbird-message-archive-design"])
        # Only a token that starts as a URL or path; a slash inside a word stays a split.
        self.assertEqual(kw("dev/qa env-on 기억나?"), ["dev", "qa", "env-on"])

    def test_english_recall_questions_trigger_and_keep_topic_words(self):
        cases = {
            "do you remember when we set up the fargate autoscaling?":
                ["set", "fargate", "autoscaling"],
            "remember the redis timeout fix?": ["redis", "timeout", "fix"],
            "Remember how we sharded the users table?": ["sharded", "users", "table"],
            "I can't remember how we sharded the users table": ["sharded", "users", "table"],
            "what did we decide about the auth migration last time?":
                ["decide", "auth", "migration"],
            "how did I fix the openssl regression before?": ["fix", "openssl", "regression"],
            "we worked on sentry alerts a while ago, what happened?":
                ["worked", "sentry", "alerts"],
            "the deploy script from two weeks ago, where is it?": ["deploy", "script", "two"],
            "what broke in yesterday's release?": ["broke", "release"],
            "the flaky test from last week, how did we handle it?": ["flaky", "test", "handle"],
            # Contractions split at the apostrophe; their stems are not topic words.
            "why wasn't the cron job running last week?": ["cron", "job", "running"],
            "the redis fix from several weeks ago, isn't it in main?": ["redis", "fix", "main"],
            "we changed the billing job a year ago, why?": ["changed", "billing", "job"],
            # A typographic apostrophe, as pasted from docs or chat apps.
            "don’t you remember the redis timeout fix?": ["redis", "timeout", "fix"],
            # "recall" is a topic word (this tool, precision/recall), not phrasing.
            "do you remember the recall gate log format?": ["recall", "gate", "log", "format"],
        }
        for prompt, kws in cases.items():
            self.assertTrue(gate.TRIG_RE.search(prompt), prompt)
            self.assertEqual(gate.extract_keywords(prompt), kws, prompt)

    def test_english_instructions_do_not_trigger(self):
        for prompt in ("remember to run the tests before you commit",
                       "remember to update the changelog too, ok?",
                       "Remember, we use pnpm not npm.",
                       "remember: keep the API backward compatible",
                       "Please remember that the config lives in /etc/app",
                       "this worked 10 minutes ago, now it fails",
                       "before you deploy, check the config",
                       # NRQL time ranges, pasted to run or explain a query.
                       "SELECT count(*) FROM Transaction SINCE 7 days ago",
                       "SELECT count(*) FROM Transaction SINCE last week UNTIL yesterday",
                       "SELECT count(*) FROM Transaction SINCE 2 weeks ago UNTIL 1 week ago",
                       "SELECT count(*) FROM Transaction SINCE 1 day ago COMPARE WITH 1 week ago"):
            self.assertIsNone(gate.TRIG_RE.search(prompt), prompt)

    def test_keywords_capped_at_recalls_term_limit(self):
        # Topic words past the old cap of 4 used to be dropped.
        kws = gate.extract_keywords("remember the stripe webhook signature retry backoff jitter bug?")
        self.assertEqual(kws, ["stripe", "webhook", "signature", "retry", "backoff", "jitter"])
        self.assertEqual(len(kws), recall.MAX_TERMS)


class ShapeTest(unittest.TestCase):
    def setUp(self):
        p = mock.patch.dict(os.environ, env_without_key(), clear=True)
        p.start()
        self.addCleanup(p.stop)

    def test_lists_header_one_excerpt_and_file_instead_of_text(self):
        out = recall_output(2, 3)
        ctx = gate.shape(out, PROMPT, KWS)
        self.assertTrue(ctx.startswith("[recall enforcement hook]"))
        self.assertIn("--- recall reading list ---", ctx)
        for _, lines in blocks_of(out):
            self.assertTrue(listed(ctx, lines), lines)
        # Everything is listed, so there is no footer.
        self.assertNotIn("results are listed", ctx)

    def test_thread_excerpt_is_first_line_of_current_state(self):
        ctx = gate.shape(recall_output(2, 0), PROMPT, KWS)
        self.assertIn("    current state: state of thread 01\n", ctx)
        self.assertIn("    T00-0 ", ctx)  # no current state: the first matched line
        self.assertNotIn("    T01-0 ", ctx)

    def test_thread_without_state_skips_file_header_metadata(self):
        # The thread file's title and slug/metadata lines come back as matched lines
        # too, but they only repeat the header.
        thread = {"name": "Fargate cost", "w": 1.0, "d": 1, "t": 2, "last_date": "2026-09-22",
                  "via": set(), "current_state": None,
                  # Files written before the header switched to English keep Korean keys.
                  "lines": ["# Fargate cost", "- slug: `fargate-cost`", "- subject: fargate",
                            "- 프로젝트: fargate-infra", "- 브랜치: `fargate-spot`",
                            "- 기간: 2026-06-25  · 세션 1개",
                            "- `13:14` [infra] cut fargate cost"],
                  "path": "/home/u/.claude/work-timeline/threads/fargate-cost.md"}
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            recall.print_thread_hits([thread], TERMS)
        ctx = gate.shape(buf.getvalue().strip(), PROMPT, KWS)
        self.assertIn("    - `13:14` [infra] cut fargate cost\n    ↳ ", ctx)
        for meta in ("# Fargate cost", "- slug: ", "- subject: ", "- 프로젝트: ", "- 브랜치: ",
                     "- 기간: "):
            self.assertNotIn(meta, ctx)

    def test_current_state_that_looks_like_metadata_is_still_the_excerpt(self):
        # The current state is not the file header, so it stays even if it starts with '# '.
        thread = {"name": "Fargate cost", "w": 1.0, "d": 1, "t": 2, "last_date": "2026-09-22",
                  "via": set(), "current_state": "# Fargate cost notes",
                  "lines": ["- `13:14` [infra] cut fargate cost"],
                  "path": "/home/u/.claude/work-timeline/threads/fargate-cost.md"}
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            recall.print_thread_hits([thread], TERMS)
        ctx = gate.shape(buf.getvalue().strip(), PROMPT, KWS)
        self.assertIn("    current state: # Fargate cost notes\n    ↳ ", ctx)
        self.assertNotIn("current state: - `13:14`", ctx)

    def test_timeline_entry_gives_file_and_line_range(self):
        ctx = gate.shape(recall_output(0, 2), PROMPT, KWS)
        self.assertIn("    ↳ /home/u/.claude/work-timeline/2026-08-01.md (lines 1-8)", ctx)
        self.assertIn("    ↳ /home/u/.claude/work-timeline/2026-08-02.md (lines 11-18)", ctx)

    def test_empty_result_says_no_result(self):
        ctx = gate.shape("", PROMPT, KWS)
        self.assertTrue(ctx.endswith("--- recall reading list ---\n(no result)"))

    def test_missing_id_note_replaces_the_reading_list(self):
        note = recall.no_match_note(["be-3851"])
        stats = {}
        ctx = gate.shape(note, "BE-3851 이거 기억남?", ["be-3851"], stats)
        self.assertIn(note, ctx)
        self.assertNotIn("reading list", ctx)
        self.assertNotIn("AskUserQuestion", ctx)
        self.assertEqual((stats["listed"], stats["total"]), (0, 0))
        self.assertEqual(stats["no_match"], True)

    def test_missing_id_note_above_hits_keeps_the_reading_list(self):
        out = recall.no_match_note(["be-3851"]) + "\n\n" + recall_output(1, 1)
        ctx = gate.shape(out, PROMPT, KWS)
        self.assertIn("--- recall reading list ---", ctx)
        self.assertIn(recall.NO_MATCH_MARKER, ctx)
        self.assertIn("● thread-00", ctx)

    def test_rank_order_lists_4_threads_and_4_timeline_hits(self):
        out = recall_output(15, 15, lines_per=8, line_len=180)
        ctx = gate.shape(out, PROMPT, KWS)
        threads = [ln for k, ln in blocks_of(out) if k == "thread"]
        timeline = [ln for k, ln in blocks_of(out) if k == "timeline"]
        for lines in threads[:4] + timeline[:4]:
            self.assertTrue(listed(ctx, lines), lines)
        for lines in threads[4:] + timeline[4:]:
            self.assertTrue(absent(ctx, lines), lines)
        # Section headers stay, in their original order.
        self.assertLess(ctx.index("=== Work threads"), ctx.index("=== Timeline search results"))
        self.assertIn("8 of 30 results are listed, picked by rank order", ctx)
        self.assertIn("To list them all, run: " + RERUN, ctx)
        self.assertLessEqual(gate.ulen(ctx), 4000)

    def test_long_header_and_excerpt_are_clipped(self):
        out = recall_output(0, 1, lines_per=1, line_len=500, heading_len=500)
        ctx = gate.shape(out, PROMPT, KWS)
        header = next(ln for ln in ctx.split("\n") if ln.startswith("● "))
        excerpt = next(ln for ln in ctx.split("\n") if ln.startswith("    L000-0 "))
        self.assertEqual(gate.ulen(header), gate.HEADER_LEN)
        self.assertTrue(header.endswith("…"))
        self.assertEqual(gate.ulen(excerpt), 4 + gate.EXCERPT_LEN)

    def test_clip_counts_emoji_as_two_units(self):
        s = gate.clip("🧠" * 100, 11)
        self.assertLessEqual(gate.ulen(s), 11)
        self.assertTrue(s.endswith("…"))
        self.assertEqual(gate.clip("🧠" * 5, 10), "🧠" * 5)

    def test_rerun_command_is_shell_quoted(self):
        kws = ["$HOME", "settings"]
        ctx = gate.shape(medium(), "how did I change $HOME settings earlier?", kws)
        line = next(ln for ln in ctx.split("\n") if "To list them all, run: " in ln)
        cmd = line.split("To list them all, run: ", 1)[1]
        self.assertTrue(cmd.startswith("python3 "), cmd)
        # Let a real shell parse the arguments, so $HOME expansion would show.
        argv = subprocess.run(["sh", "-c", "printf '%s\\n' " + cmd[len("python3 "):]],
                              capture_output=True, text=True).stdout.split("\n")[:-1]
        self.assertEqual(argv, [gate.RECALL, "$HOME settings"])

    def test_cap_holds_with_huge_keyword(self):
        # A pasted blob (token, hash) can become a keyword; head and footer echo it.
        ctx = gate.shape(medium(), PROMPT, ["a" * 9000])
        self.assertLessEqual(gate.ulen(ctx), gate.CONTEXT_BUDGET)

    def test_rerun_hint_at_end_survives_overflow(self):
        out = recall_output(15, 15, tied=True)
        start = out.index(gate.AMBIGUOUS_MARKER)
        out = (out[:start] + gate.AMBIGUOUS_MARKER + " " + "n" * 9000
               + out[start + len(gate.AMBIGUOUS_MARKER):])
        ctx = gate.shape(out, PROMPT, KWS)
        self.assertLessEqual(gate.ulen(ctx), gate.CONTEXT_BUDGET)
        self.assertTrue(ctx.endswith("To list them all, run: " + RERUN), ctx[-300:])

    def test_ambiguity_note_kept_and_all_candidates_listed(self):
        out = recall_output(15, 15, lines_per=6, line_len=110, tied=True)
        start = out.index(gate.AMBIGUOUS_MARKER)
        note = out[start:out.index("\n\n", start)]
        self.assertIn("  4. thread-03", note)
        ctx = gate.shape(out, PROMPT, KWS)
        self.assertIn(note, ctx)
        self.assertIn("AskUserQuestion", ctx)
        threads = [ln for k, ln in blocks_of(out) if k == "thread"]
        for lines in threads[:4]:
            self.assertTrue(listed(ctx, lines), lines)


class RemoteGuidanceTest(unittest.TestCase):
    def inject(self, env, remote_file):
        fake = mock.Mock(stdout=recall_output(1, 1) + "\n")
        with mock.patch.dict(os.environ, env_without_key(**env), clear=True), \
                mock.patch.object(gate._recall, "REMOTE_FILE", remote_file), \
                mock.patch.object(gate.subprocess, "run", return_value=fake) as run, \
                mock.patch.object(gate.urllib.request, "urlopen") as urlopen:
            out = gate.run({"prompt": PROMPT})
        urlopen.assert_not_called()
        self.assertNotIn("--raw", run.call_args[0][0])
        return json.loads(out)["hookSpecificOutput"]["additionalContext"]

    def test_remote_mode_adds_raw_hint_without_calling_the_server(self):
        ctx = self.inject({"RECALL_SERVER_URL": "http://x", "RECALL_TOKEN": "t"}, "/nonexistent")
        self.assertIn("`--raw` also searches", ctx)

    def test_remote_file_counts_as_remote_mode(self):
        with tempfile.NamedTemporaryFile() as f:
            self.assertIn("`--raw` also searches", self.inject({}, f.name))

    def test_local_mode_has_no_hint(self):
        self.assertNotIn("`--raw` also searches", self.inject({}, "/nonexistent"))

    def test_machine_header_line_is_metadata(self):
        self.assertTrue(gate.THREAD_META_RE.match("- machine: MacBook, Mac mini"))


class JevTest(unittest.TestCase):
    def use(self, respond=None, url=None, key="test-key"):
        """Point the gate at a mock (or a raw url) with the recall key set."""
        mock_ = None
        if respond is not None:
            mock_ = JevMock(respond)
            self.addCleanup(mock_.close)
            url = mock_.url
        p = mock.patch.object(gate, "JEV_URL", url)
        p.start()
        self.addCleanup(p.stop)
        env = env_without_key(**({gate.JEV_KEY_ENV: key} if key else {}))
        env["TYPESAFE_API_KEY"] = "generic-key-must-be-ignored"
        e = mock.patch.dict(os.environ, env, clear=True)
        e.start()
        self.addCleanup(e.stop)
        return mock_

    def assert_rank_order(self, ctx, out):
        threads = [ln for k, ln in blocks_of(out) if k == "thread"]
        for lines in threads[:4]:
            self.assertTrue(listed(ctx, lines), lines)
        for lines in threads[4:]:
            self.assertTrue(absent(ctx, lines), lines)
        self.assertIn("picked by rank order", ctx)

    def test_one_request_and_only_blocks_over_threshold_listed(self):
        jev = self.use(scored({"b1": 0.9, "b4": 0.8, "b5": 0.3, "b6": 0.29, "b8": 0.5}))
        out = medium()
        prompt = PROMPT + " " + "z" * 3000
        ctx = gate.shape(out, prompt, KWS)
        self.assertEqual(len(jev.requests), 1)
        req = jev.requests[0]
        self.assertEqual(req["path"], "/v1/systemone")
        self.assertEqual(req["authorization"], "Bearer test-key")
        self.assertEqual(req["content_type"], "application/json")
        body = req["body"]
        self.assertEqual(body["model"], "jev-latest")
        self.assertEqual(body["state"], {"user_question": prompt[:2000]})
        blocks = blocks_of(out)
        self.assertEqual(sorted(body["questions"]), sorted("b%d" % n for n in range(len(blocks))))
        for n, (_, lines) in enumerate(blocks):
            q = body["questions"]["b%d" % n]
            self.assertEqual(q["type"], "noul")
            self.assertEqual(q["instructions"]["passage"], "\n".join(lines).rstrip("\n"))
            self.assertEqual(q["instructions"]["question"], gate.JEV_QUESTION)
            self.assertEqual(set(q["criteria"]), {"true", "false"})
        # b0..b5 are threads, b6..b11 timeline hits; only >= 0.3 is listed.
        for n, (_, lines) in enumerate(blocks):
            if n in (1, 4, 5, 8):
                self.assertTrue(listed(ctx, lines), lines)
            else:
                self.assertTrue(absent(ctx, lines), lines)
        self.assertIn("4 of 12 results are listed, picked by Jev relevance", ctx)

    def test_only_top_8_by_score_when_many_pass(self):
        scores = {"b%d" % n: 0.4 + n * 0.05 for n in range(12)}  # b4..b11 are the top 8
        self.use(scored(scores))
        out = medium()
        ctx = gate.shape(out, PROMPT, KWS)
        for n, (_, lines) in enumerate(blocks_of(out)):
            self.assertTrue(listed(ctx, lines) if n >= 4 else absent(ctx, lines), lines)
        self.assertIn("8 of 12 results are listed", ctx)

    def test_ambiguous_candidates_kept_even_if_jev_drops_them(self):
        self.use(scored({"b6": 0.9}))
        out = recall_output(6, 6, tied=True)
        ctx = gate.shape(out, PROMPT, KWS)
        blocks = blocks_of(out)
        for n, (_, lines) in enumerate(blocks):
            self.assertTrue(listed(ctx, lines) if n in (0, 1, 2, 3, 6) else absent(ctx, lines),
                            lines)

    def test_zero_relevant_lists_nothing(self):
        jev = self.use(scored({}))
        out = medium()
        ctx = gate.shape(out, PROMPT, KWS)
        self.assertEqual(len(jev.requests), 1)
        for _, lines in blocks_of(out):
            self.assertTrue(absent(ctx, lines), lines)
        self.assertIn("Jev judged none of 12 hits relevant", ctx)
        self.assertIn(gate.RECALL, ctx)  # the command to search by hand
        self.assertNotIn("reading list", ctx)

    def test_zero_relevant_drops_the_ambiguity_question(self):
        self.use(scored({}))
        out = recall_output(6, 6, tied=True)
        ctx = gate.shape(out, PROMPT, KWS)
        self.assertNotIn("AskUserQuestion", ctx)
        self.assertNotIn(gate.AMBIGUOUS_MARKER, ctx)
        for _, lines in blocks_of(out):
            self.assertTrue(absent(ctx, lines), lines)

    def test_http_500_falls_back_to_rank(self):
        self.use(lambda body: (500, b'{"error": "boom"}'))
        out = medium()
        ctx = gate.shape(out, PROMPT, KWS)
        self.assert_rank_order(ctx, out)
        self.assertIn("(Jev relevance check failed: HTTP 500; used rank order.)", ctx)

    def test_missing_answers_falls_back_to_rank(self):
        self.use(lambda body: (200, b'{"model": "jev-1.13.0"}'))
        out = medium()
        ctx = gate.shape(out, PROMPT, KWS)
        self.assert_rank_order(ctx, out)
        self.assertIn("(Jev relevance check failed: unexpected response; used rank order.)", ctx)

    def test_connection_refused_falls_back_to_rank(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()  # nothing listens on this port now
        self.use(url="http://127.0.0.1:%d/v1/systemone" % port)
        out = medium()
        ctx = gate.shape(out, PROMPT, KWS)
        self.assert_rank_order(ctx, out)
        self.assertIn("(Jev relevance check failed: ", ctx)
        self.assertIn("; used rank order.)", ctx)

    def test_timeout_falls_back_to_rank(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        s.listen(1)  # the kernel accepts the connection; nothing ever answers
        self.addCleanup(s.close)
        self.use(url="http://127.0.0.1:%d/v1/systemone" % s.getsockname()[1])
        p = mock.patch.object(gate, "JEV_TIMEOUT", 0.3)
        p.start()
        self.addCleanup(p.stop)
        out = medium()
        ctx = gate.shape(out, PROMPT, KWS)
        self.assert_rank_order(ctx, out)
        self.assertIn("(Jev relevance check failed: timed out; used rank order.)", ctx)

    def test_key_unset_makes_no_request(self):
        jev = self.use(scored({"b5": 1.0}), key=None)
        out = medium()
        ctx = gate.shape(out, PROMPT, KWS)
        self.assertEqual(jev.requests, [])
        self.assert_rank_order(ctx, out)
        self.assertNotIn("Jev", ctx)

    def test_no_request_when_rank_order_lists_everything(self):
        jev = self.use(scored({}))
        out = recall_output(4, 4)
        ctx = gate.shape(out, PROMPT, KWS)
        self.assertEqual(jev.requests, [])
        for _, lines in blocks_of(out):
            self.assertTrue(listed(ctx, lines), lines)


class LogTest(unittest.TestCase):
    def setUp(self):
        if os.path.exists(gate.LOG):
            os.remove(gate.LOG)

    def entries(self):
        if not os.path.exists(gate.LOG):
            return []
        with open(gate.LOG, encoding="utf-8") as f:
            return [json.loads(ln) for ln in f]

    def jev_env(self, respond):
        jev = JevMock(respond)
        self.addCleanup(jev.close)
        p = mock.patch.object(gate, "JEV_URL", jev.url)
        p.start()
        self.addCleanup(p.stop)
        return env_without_key(**{gate.JEV_KEY_ENV: "test-key"})

    def run_gate(self, recall_out, env=None):
        with mock.patch.dict(os.environ, env or env_without_key(), clear=True), \
                mock.patch.object(gate.subprocess, "run",
                                  return_value=mock.Mock(stdout=recall_out + "\n")):
            return gate.run({"prompt": PROMPT})

    def test_no_trigger_no_log_line(self):
        gate.run({"prompt": "add a dark mode toggle to settings"})
        self.assertEqual(self.entries(), [])

    def test_logs_one_line_when_everything_is_listed(self):
        out = recall_output(2, 3)
        self.run_gate(out)
        [e] = self.entries()
        self.assertEqual(e["prompt"], PROMPT)
        self.assertEqual(e["kws"], gate.extract_keywords(PROMPT))
        self.assertEqual(e["result_len"], gate.ulen(out))
        self.assertIsInstance(e["recall_ms"], int)
        self.assertEqual((e["listed"], e["total"]), (5, 5))
        self.assertNotIn("jev", e)

    def test_logs_how_hits_were_picked(self):
        env = self.jev_env(scored({"b1": 0.9, "b4": 0.8}))
        ctx = json.loads(self.run_gate(medium(), env))["hookSpecificOutput"]["additionalContext"]
        [e] = self.entries()
        self.assertEqual(e["jev"], "picked")
        self.assertIsInstance(e["jev_ms"], int)
        self.assertEqual((e["listed"], e["total"]), (2, 12))
        self.assertIn("2 of 12 results are listed", ctx)

    def test_logs_each_jev_outcome(self):
        self.run_gate(medium(), self.jev_env(scored({})))
        self.run_gate(medium(), self.jev_env(lambda body: (500, b"{}")))
        self.run_gate(medium())  # no key: no request
        none, failed, off = self.entries()
        self.assertEqual(none["jev"], "none relevant")
        self.assertEqual((none["listed"], none["total"]), (0, 12))
        self.assertEqual(failed["jev"], "failed: HTTP 500")
        self.assertEqual(off["jev"], "off")
        self.assertIsInstance(none["jev_ms"], int)
        self.assertIsInstance(failed["jev_ms"], int)
        self.assertNotIn("jev_ms", off)

    def test_logs_prompt_without_keywords(self):
        self.assertIsNone(gate.run({"prompt": "그때 그거 기억나?"}))
        [e] = self.entries()
        self.assertEqual(e["skip"], "no keywords")

    def test_logs_recall_run_failure(self):
        with mock.patch.dict(os.environ, env_without_key(), clear=True), \
                mock.patch.object(gate.subprocess, "run", side_effect=OSError("boom")):
            self.assertIsNotNone(gate.run({"prompt": PROMPT}))
        [e] = self.entries()
        self.assertEqual(e["recall_err"], "boom")

    def test_lone_surrogate_is_logged_and_injected(self):
        # A "\ud800" from a JS string cannot be written as UTF-8; injection must work
        # even if logging fails.
        prompt = PROMPT + " \ud800"
        with mock.patch.dict(os.environ, env_without_key(), clear=True), \
                mock.patch.object(gate.subprocess, "run", return_value=mock.Mock(stdout="")):
            self.assertIsNotNone(gate.run({"prompt": prompt}))
        [e] = self.entries()
        self.assertEqual(e["prompt"], prompt)

    def test_injects_even_when_log_cannot_be_written(self):
        blocker = os.path.join(os.path.dirname(gate.LOG), "not-a-dir")
        os.makedirs(os.path.dirname(blocker), exist_ok=True)
        open(blocker, "w").close()
        self.addCleanup(os.remove, blocker)
        with mock.patch.object(gate, "LOG", os.path.join(blocker, "recall-gate.log")):
            self.assertIsNotNone(self.run_gate(recall_output(2, 3)))

    def test_exception_prints_nothing_but_logs(self):
        out = io.StringIO()
        with mock.patch.object(gate, "run", side_effect=RuntimeError("bad")), \
                mock.patch.object(gate.sys, "stdin", io.StringIO("{}")), \
                contextlib.redirect_stdout(out):
            gate.main()
        self.assertEqual(out.getvalue(), "")
        [e] = self.entries()
        self.assertEqual(e["error"], "RuntimeError: bad")


if __name__ == "__main__":
    unittest.main()
