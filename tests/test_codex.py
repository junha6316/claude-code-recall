# -*- coding: utf-8 -*-
"""Tests for Codex support: client/codex-mirror.py, the Codex files in the
uploader / timeline / raw search, scripts/codex-setup.py and scripts/codex-hook.py.

Every run uses a temp HOME, CLAUDE_CONFIG_DIR and CODEX_HOME with synthetic
rollout files; the real ~/.claude and ~/.codex are never touched.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_recall_upload import FakeUploadServer, MID, TOKEN   # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MIRROR = os.path.join(ROOT, "client", "codex-mirror.py")
UPLOAD = os.path.join(ROOT, "client", "recall-upload.py")
TIMELINE = os.path.join(ROOT, "scripts", "work-timeline.py")
RECALL = os.path.join(ROOT, "skills", "recall", "recall.py")
SETUP = os.path.join(ROOT, "scripts", "codex-setup.py")
HOOK = os.path.join(ROOT, "scripts", "codex-hook.py")

SID = "01a20000-0000-7000-8000-000000000001"
SID2 = "01a20000-0000-7000-8000-000000000002"
NOW = datetime.now(timezone.utc).replace(microsecond=0)


def ts(minutes=0):
    return (NOW - timedelta(minutes=30) + timedelta(minutes=minutes)).isoformat().replace("+00:00", "Z")


def line(kind, payload, minutes=0):
    return json.dumps({"timestamp": ts(minutes), "type": kind, "payload": payload},
                      ensure_ascii=False) + "\n"


def meta(sid=SID, cwd="/work/acme-api", **extra):
    payload = {"id": sid, "session_id": sid, "cwd": cwd, "originator": "codex-tui",
               "source": "vscode", "thread_source": "user",
               "base_instructions": {"text": "SYSTEM PROMPT " * 50},
               "creator_account_id": "acct-secret"}
    payload.update(extra)
    return line("session_meta", payload)


def message(role, text, minutes=0):
    kind = "output_text" if role == "assistant" else "input_text"
    return line("response_item", {"type": "message", "role": role,
                                  "content": [{"type": kind, "text": text}]}, minutes)


def conversation(sid=SID, **meta_extra):
    return "".join([
        meta(sid, **meta_extra),
        message("developer", "developer instructions"),
        message("user", "<environment_context>\n  <cwd>/work/acme-api</cwd>\n</environment_context>"),
        message("user", "# AGENTS.md instructions for /work/acme-api\n\nbe terse"),
        line("turn_context", {"cwd": "/work/acme-api", "model": "gpt-test"}),
        message("user", "why does the zebrafish migration fail?", 1),
        line("response_item", {"type": "reasoning", "encrypted_content": "xxxx"}, 1),
        line("response_item", {"type": "function_call", "name": "shell", "call_id": "c1",
                               "arguments": json.dumps({"cmd": "pytest -k zebrafish"})}, 1),
        line("response_item", {"type": "function_call_output", "call_id": "c1",
                               "output": [{"type": "input_text", "text": "E" * 9000}]}, 1),
        line("response_item", {"type": "custom_tool_call", "name": "exec", "call_id": "c2",
                               "input": "tools.exec_command({cmd: 'ls'})"}, 2),
        line("event_msg", {"type": "item_completed", "item": {
            "type": "FileChange", "changes": {"/home/u/Projects/acme-api/migrate.py": {}}}}, 2),
        line("event_msg", {"type": "token_count", "info": {}}, 2),
        message("assistant", "The zebrafish migration fails on a missing index.", 2),
    ])


class CodexCase(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.home, True)
        self.config = os.path.join(self.home, ".claude")
        self.codex = os.path.join(self.home, ".codex")
        os.makedirs(self.config)
        os.makedirs(self.codex)

    def env(self, **extra):
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("RECALL_", "CCRECALL_", "CODEX_"))
               and k.lower() not in ("http_proxy", "https_proxy", "all_proxy")}
        env.update(HOME=self.home, CLAUDE_CONFIG_DIR=self.config, CODEX_HOME=self.codex,
                   PYTHONIOENCODING="utf-8", no_proxy="*", NO_PROXY="*")
        env.update(extra)
        return env

    def run_py(self, script, *args, **extra):
        stdin = extra.pop("stdin", None)
        return subprocess.run([sys.executable, script] + list(args), env=self.env(**extra),
                              input=stdin, capture_output=True, text=True, encoding="utf-8",
                              timeout=60)

    def rollout(self, text, sid=SID, name=None, archived=False):
        d = os.path.join(self.codex, "archived_sessions") if archived \
            else os.path.join(self.codex, "sessions", "2026", "01", "02")
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, name or "rollout-2026-01-02T03-04-05-%s.jsonl" % sid)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        return path

    def mirror(self, *args, **extra):
        r = self.run_py(MIRROR, *args, **extra)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r

    def mirror_path(self, sid=SID, proj="codex--work-acme-api"):
        return os.path.join(self.config, "recall-codex", "projects", proj, sid + ".jsonl")

    def records(self, sid=SID, **kw):
        with open(self.mirror_path(sid, **kw), encoding="utf-8") as f:
            return [json.loads(l) for l in f]


class MirrorTest(CodexCase):
    def test_converts_a_session_into_claude_shaped_records(self):
        self.rollout(conversation())
        self.mirror()
        recs = self.records()
        self.assertEqual([r["type"] for r in recs],
                         ["user", "assistant", "user", "assistant", "assistant", "assistant"])
        prompt = recs[0]
        self.assertEqual(prompt["message"]["content"], "why does the zebrafish migration fail?")
        self.assertEqual(prompt["cwd"], "/work/acme-api")
        self.assertEqual(prompt["sessionId"], SID)
        self.assertEqual(recs[1]["message"]["content"][0],
                         {"type": "tool_use", "name": "shell", "input": {"cmd": "pytest -k zebrafish"}})
        result = recs[2]["message"]["content"][0]
        self.assertEqual(result["type"], "tool_result")
        self.assertTrue(result["content"].startswith("E" * 4000 + "… (5000 more chars)"))
        self.assertEqual(recs[3]["message"]["content"][0]["input"],
                         {"input": "tools.exec_command({cmd: 'ls'})"})
        self.assertEqual(recs[4]["message"]["content"][0]["input"],
                         {"file_path": "/home/u/Projects/acme-api/migrate.py"})
        self.assertEqual(recs[5]["message"]["model"], "gpt-test")
        self.assertEqual(recs[5]["message"]["content"][0]["text"],
                         "The zebrafish migration fails on a missing index.")

    def test_instructions_injected_context_and_account_ids_are_left_out(self):
        self.rollout(conversation())
        self.mirror()
        with open(self.mirror_path(), encoding="utf-8") as f:
            text = f.read()
        for leaked in ("SYSTEM PROMPT", "acct-secret", "environment_context",
                       "AGENTS.md", "developer instructions", "xxxx"):
            self.assertNotIn(leaked, text)

    def test_a_prompt_that_only_starts_with_a_tag_is_kept(self):
        self.rollout(meta() + message("user", "<div> is not closing, why?"))
        self.mirror()
        self.assertEqual(self.records()[0]["message"]["content"], "<div> is not closing, why?")

    def test_turns_an_automation_started_are_left_out_until_the_next_prompt(self):
        path = self.rollout(
            meta() + message("user", "check the queue every hour")
            + message("assistant", "scheduled")
            + message("user", "<heartbeat>\n  <automation_id>q</automation_id>\n</heartbeat>", 5)
            + line("response_item", {"type": "function_call", "name": "shell", "call_id": "h1",
                                     "arguments": "{}"}, 5))
        self.mirror()
        with open(path, "a", encoding="utf-8") as f:          # the turn continues in a later run
            f.write(line("response_item", {"type": "function_call_output", "call_id": "h1",
                                           "output": "nothing failed"}, 5))
            f.write(message("assistant", "nothing new failed", 5))
            f.write(message("user", "<environment_context>\n</environment_context>", 6))
            f.write(message("user", "stop the checks", 6))
            f.write(message("assistant", "stopped", 6))
        self.mirror()
        self.assertEqual([r["message"]["content"] if r["type"] == "user"
                          else r["message"]["content"][0]["text"] for r in self.records()],
                         ["check the queue every hour", "scheduled", "stop the checks", "stopped"])

    def test_a_scheduled_turn_is_left_out_by_its_trigger_alone(self):
        def started(trigger, minutes):
            return line("event_msg", {"type": "task_started",
                                      "turn_attribution": {"turn_trigger": trigger}}, minutes)
        self.rollout(meta() + started("composer", 0) + message("user", "watch the queue")
                     + message("assistant", "watching")
                     + started("automation_heartbeat_scheduled", 5)
                     + line("response_item", {"type": "function_call_output", "call_id": "h",
                                              "output": "<heartbeat>\n</heartbeat>"}, 5)
                     + message("assistant", "nothing new failed", 5)
                     + started("send_user_message_async_question", 6)
                     + message("user", "<send_user_message_question_reply>\n"
                                       "[{\"answer\": \"go ahead\"}]\n</send_user_message_question_reply>", 6)
                     + message("assistant", "going ahead", 6))
        self.mirror()
        texts = [r["message"]["content"] if r["type"] == "user"
                 else r["message"]["content"][0]["text"] for r in self.records()]
        self.assertEqual(texts[:2] + texts[3:], ["watch the queue", "watching", "going ahead"])
        self.assertIn("go ahead", texts[2])

    def test_reviews_subagents_and_exec_runs_are_skipped(self):
        self.rollout(conversation("a" * 8 + SID[8:], source={"subagent": {"other": "guardian"}},
                                  thread_source="guardian_review"), sid="a" * 8 + SID[8:])
        self.rollout(conversation("b" * 8 + SID[8:], thread_source="subagent"), sid="b" * 8 + SID[8:])
        self.rollout(conversation("c" * 8 + SID[8:], source="exec", originator="codex_exec"),
                     sid="c" * 8 + SID[8:])
        self.mirror()
        self.assertFalse(os.path.exists(os.path.join(self.config, "recall-codex")))

    def test_exec_runs_are_mirrored_on_request(self):
        self.rollout(conversation(source="exec", originator="codex_exec"))
        self.mirror(CCRECALL_CODEX_INCLUDE_EXEC="1")
        self.assertEqual(len(self.records()), 6)

    def test_exec_runs_seen_before_are_mirrored_once_requested(self):
        self.rollout(conversation(source="exec", originator="codex_exec"))
        self.mirror()
        self.assertFalse(os.path.exists(self.mirror_path()))
        self.mirror(CCRECALL_CODEX_INCLUDE_EXEC="1")
        self.assertEqual(len(self.records()), 6)

    def test_the_first_working_directory_names_the_file_and_a_rebuild_keeps_it(self):
        self.rollout(conversation() + line("turn_context", {"cwd": "/work/other"}, 3)
                     + message("user", "now in another directory", 3))
        self.mirror()
        self.assertEqual(self.records()[-1]["message"]["content"], "now in another directory")
        self.mirror("--full")
        self.assertEqual(os.listdir(os.path.join(self.config, "recall-codex", "projects")),
                         ["codex--work-acme-api"])
        self.assertEqual(len(self.records()), 7)

    def test_a_line_that_is_not_utf8_is_skipped_and_the_rest_kept(self):
        path = self.rollout(meta() + message("user", "before"))
        with open(path, "ab") as f:
            f.write(b'{"type": "response_item", "payload": "\xff\xfe"}\n')
            f.write(message("user", "after").encode("utf-8"))
        self.mirror()
        self.assertEqual([r["message"]["content"] for r in self.records()], ["before", "after"])

    def test_an_escaped_lone_surrogate_does_not_stop_the_run(self):
        self.rollout(meta() + line("response_item", {
            "type": "function_call", "name": "shell", "arguments": '{"cmd": "\\ud83d"}'}))
        self.rollout(meta(SID2) + message("user", "healthy"), sid=SID2)
        self.mirror()
        self.assertEqual(self.records()[0]["message"]["content"][0]["input"], {"cmd": "\ud83d"})
        self.assertEqual(self.records(SID2)[0]["message"]["content"], "healthy")

    def test_a_second_file_with_the_same_id_does_not_rebuild_every_run(self):
        path = self.rollout(conversation())
        self.rollout(meta() + message("user", "stale copy"), archived=True,
                     name=os.path.basename(path))
        self.mirror()
        self.assertIn("0 sessions updated", self.mirror().stdout)
        self.assertEqual(len(self.records()), 1)    # archived_sessions sorts first and keeps the id

    def test_new_records_are_appended_and_the_prefix_never_changes(self):
        path = self.rollout(conversation())
        self.mirror()
        with open(self.mirror_path(), "rb") as f:
            first = f.read()
        with open(path, "a", encoding="utf-8") as f:
            f.write(message("user", "and the giraffe one?", 5))
            f.write('{"timestamp": "half a rec')        # still being written
        r = self.mirror()
        self.assertIn("1 sessions updated", r.stdout)
        with open(self.mirror_path(), "rb") as f:
            second = f.read()
        self.assertTrue(second.startswith(first))
        self.assertEqual(self.records()[-1]["message"]["content"], "and the giraffe one?")
        self.assertEqual(self.records()[-1]["cwd"], "/work/acme-api")   # carried across runs
        self.assertEqual(self.mirror("--quiet").stdout, "")

    def test_a_rewritten_rollout_rebuilds_its_mirror(self):
        path = self.rollout(conversation())
        self.mirror()
        with open(path, "w", encoding="utf-8") as f:
            f.write(meta() + message("user", "start over"))
        self.mirror()
        self.assertEqual([r["message"]["content"] for r in self.records()], ["start over"])

    def test_bytes_left_by_an_interrupted_run_are_not_repeated(self):
        self.rollout(conversation())
        self.mirror()
        size = os.path.getsize(self.mirror_path())
        with open(self.mirror_path(), "ab") as f:
            f.write(b'{"type": "user", "stray": true}\n')
        self.mirror()
        self.assertEqual(os.path.getsize(self.mirror_path()), size)

    def test_a_continued_thread_gets_its_own_file(self):
        self.rollout(conversation())
        self.rollout(meta() + message("user", "continued here"),
                     name="rollout-2026-01-02T04-00-00-%s_%s.jsonl" % (SID, SID2))
        self.mirror()
        self.assertEqual(len(self.records()), 6)
        self.assertEqual(self.records(SID2)[0]["message"]["content"], "continued here")

    def test_archiving_a_session_does_not_rewrite_its_mirror(self):
        path = self.rollout(conversation())
        self.mirror()
        before = os.stat(self.mirror_path())
        os.makedirs(os.path.join(self.codex, "archived_sessions"))
        os.rename(path, os.path.join(self.codex, "archived_sessions", os.path.basename(path)))
        self.assertIn("0 sessions updated", self.mirror().stdout)
        after = os.stat(self.mirror_path())
        self.assertEqual((before.st_ino, before.st_size, before.st_mtime),
                         (after.st_ino, after.st_size, after.st_mtime))

    def test_no_codex_home_is_not_an_error(self):
        shutil.rmtree(self.codex)
        self.assertEqual(self.mirror().stdout, "")


class UploadTest(CodexCase):
    def setUp(self):
        super().setUp()
        self.srv = FakeUploadServer()
        self.addCleanup(self.srv.close)

    def upload(self, *args, **extra):
        extra.setdefault("RECALL_MACHINE_LABEL", "Test Mac")
        r = self.run_py(UPLOAD, *args, RECALL_SERVER_URL=self.srv.url, RECALL_TOKEN=TOKEN,
                        RECALL_MACHINE_ID=MID, RECALL_UPLOAD_WORKERS="1", **extra)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r

    def claude_session(self):
        d = os.path.join(self.config, "projects", "-work-acme-api")
        os.makedirs(d)
        with open(os.path.join(d, "s1.jsonl"), "w", encoding="utf-8") as f:
            f.write(json.dumps({"type": "user", "message": {"role": "user", "content": "hi"}}) + "\n")

    def test_codex_sessions_upload_under_their_own_machine_id(self):
        self.claude_session()
        self.rollout(conversation())
        self.upload()
        by_key = {k: m for k, _, _, m, _ in self.srv.ingest_log}
        self.assertEqual(by_key, {"-work-acme-api/s1.jsonl": MID,
                                  "codex--work-acme-api/%s.jsonl" % SID: MID + "-codex"})
        with open(self.mirror_path(), "rb") as f:
            self.assertEqual(self.srv.ingested["codex--work-acme-api/%s.jsonl" % SID], f.read())
        self.assertIn(("/v1/machines/%s-codex" % MID, {"label": u"Test Mac · Codex"}), self.srv.puts)
        self.upload()
        self.assertEqual(len(self.srv.puts), 2)       # each label registered once

    def test_claim_leaves_codex_files_out(self):
        self.claude_session()
        self.rollout(conversation())
        self.upload()
        self.upload("--claim")
        self.assertEqual(self.srv.claims, [["-work-acme-api/s1.jsonl"]])

    def test_codex_can_be_turned_off(self):
        self.rollout(conversation())
        self.upload(CCRECALL_CODEX="0")
        self.assertEqual(self.srv.ingest_log, [])
        self.assertFalse(os.path.exists(os.path.join(self.config, "recall-codex")))


class LocalSearchTest(CodexCase):
    def test_the_timeline_names_codex_sessions(self):
        self.rollout(conversation())
        self.mirror()
        day = (NOW - timedelta(minutes=30)).astimezone().strftime("%Y-%m-%d")
        r = self.run_py(TIMELINE, "--date", day, "--no-llm")
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(os.path.join(self.config, "work-timeline", day + ".md"), encoding="utf-8") as f:
            text = f.read()
        self.assertIn("**acme-api** · Codex — ", text)
        self.assertIn("why does the zebrafish migration fail?", text)

    def test_raw_search_finds_codex_conversations(self):
        self.rollout(conversation())
        self.mirror()
        r = self.run_py(RECALL, "zebrafish index", "--raw", "--no-remote")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("· acme-api · Codex · [assistant] %s" % SID[:8], r.stdout)
        self.assertIn(self.mirror_path(), r.stdout)

    def test_session_lookup_points_at_the_local_mirror(self):
        self.rollout(conversation())
        self.mirror()
        r = self.run_py(RECALL, "--session", SID[:8], "--no-remote")
        self.assertIn(self.mirror_path(), r.stdout)


class SetupTest(CodexCase):
    OTHER = {"type": "command", "command": "/bin/sh other-hook.sh", "timeout": 10}

    def hooks(self):
        with open(os.path.join(self.codex, "hooks.json"), encoding="utf-8") as f:
            return json.load(f)["hooks"]

    def test_install_keeps_existing_hooks_and_is_idempotent(self):
        original = {"hooks": {"Stop": [{"hooks": [self.OTHER]}], "PreToolUse": [{"hooks": [self.OTHER]}]}}
        with open(os.path.join(self.codex, "hooks.json"), "w", encoding="utf-8") as f:
            json.dump(original, f)
        for _ in range(2):
            r = self.run_py(SETUP, "install")
            self.assertEqual(r.returncode, 0, r.stderr)
        hooks = self.hooks()
        self.assertEqual(hooks["PreToolUse"], [{"hooks": [self.OTHER]}])
        self.assertEqual(hooks["Stop"][0], {"hooks": [self.OTHER]})
        link = os.path.join(self.codex, "recall")
        for event, mode in (("UserPromptSubmit", "prompt"), ("Stop", "stop"), ("SessionStart", "start")):
            ours = [h for g in hooks[event] for h in g["hooks"] if "codex-hook.py" in h["command"]]
            self.assertEqual([h["command"] for h in ours],
                             ['python3 "%s/scripts/codex-hook.py" %s 2>/dev/null || true' % (link, mode)])
        self.assertEqual(os.path.realpath(link), os.path.realpath(ROOT))
        backups = [n for n in os.listdir(self.codex) if n.startswith("hooks.json.bak-recall-")]
        self.assertEqual(len(backups), 1)             # the second install changed nothing
        with open(os.path.join(self.codex, backups[0]), encoding="utf-8") as f:
            self.assertEqual(json.load(f), original)

    def test_the_skill_spells_out_the_script_path(self):
        self.run_py(SETUP, "install")
        with open(os.path.join(self.codex, "skills", "recall", "SKILL.md"), encoding="utf-8") as f:
            text = f.read()
        self.assertTrue(text.startswith("---\nname: recall\n"))
        self.assertIn('python3 "%s/skills/recall/recall.py" "<terms>"' % os.path.join(self.codex, "recall"), text)
        self.assertNotIn("<skill dir>", text)
        self.assertNotIn("AskUserQuestion", text)
        self.assertNotIn("allowed-tools", text)

    def test_uninstall_removes_only_what_install_added(self):
        with open(os.path.join(self.codex, "hooks.json"), "w", encoding="utf-8") as f:
            json.dump({"hooks": {"Stop": [{"hooks": [self.OTHER]}]}}, f)
        os.makedirs(os.path.join(self.codex, "skills", "zettel"))
        self.run_py(SETUP, "install")
        r = self.run_py(SETUP, "uninstall")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.hooks(), {"Stop": [{"hooks": [self.OTHER]}]})
        self.assertFalse(os.path.lexists(os.path.join(self.codex, "recall")))
        self.assertEqual(os.listdir(os.path.join(self.codex, "skills")), ["zettel"])

    def test_a_symlinked_hooks_file_stays_a_symlink(self):
        target = os.path.join(self.home, "dotfiles-hooks.json")
        with open(target, "w", encoding="utf-8") as f:
            json.dump({"hooks": {"Stop": [{"hooks": [self.OTHER]}]}}, f)
        link = os.path.join(self.codex, "hooks.json")
        os.symlink(target, link)
        r = self.run_py(SETUP, "install")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(os.path.islink(link))
        self.assertIn("UserPromptSubmit", self.hooks())
        self.run_py(SETUP, "uninstall")
        self.assertTrue(os.path.islink(link))
        self.assertEqual(self.hooks(), {"Stop": [{"hooks": [self.OTHER]}]})

    def test_a_user_hook_with_a_similar_name_is_kept(self):
        mine = {"type": "command", "command": "/bin/sh ~/bin/my-codex-hook.py"}
        with open(os.path.join(self.codex, "hooks.json"), "w", encoding="utf-8") as f:
            json.dump({"hooks": {"Stop": [{"hooks": [mine]}]}}, f)
        self.run_py(SETUP, "install")
        self.assertEqual(self.hooks()["Stop"][0], {"hooks": [mine]})
        self.run_py(SETUP, "uninstall")
        self.assertEqual(self.hooks(), {"Stop": [{"hooks": [mine]}]})

    def test_an_empty_event_list_of_someone_else_is_kept(self):
        path = os.path.join(self.codex, "hooks.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"hooks": {"PreToolUse": []}}, f)
        r = self.run_py(SETUP, "uninstall")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.hooks(), {"PreToolUse": []})
        self.assertEqual(os.listdir(self.codex), ["hooks.json"])

    def test_a_broken_hooks_file_is_left_alone_and_nothing_is_installed(self):
        path = os.path.join(self.codex, "hooks.json")
        for text in ("{not json", '{"hooks": {"Stop": {}}}'):
            with open(path, "w", encoding="utf-8") as f:
                f.write(text)
            r = self.run_py(SETUP, "install")
            self.assertNotEqual(r.returncode, 0)
            self.assertNotIn("Traceback", r.stderr)
            self.assertEqual(os.listdir(self.codex), ["hooks.json"])
            with open(path, encoding="utf-8") as f:
                self.assertEqual(f.read(), text)

    def test_uninstall_with_a_broken_hooks_file_still_removes_the_link_and_skill(self):
        self.run_py(SETUP, "install")
        with open(os.path.join(self.codex, "hooks.json"), "w", encoding="utf-8") as f:
            f.write("{not json")
        r = self.run_py(SETUP, "uninstall")
        self.assertNotEqual(r.returncode, 0)
        self.assertFalse(os.path.lexists(os.path.join(self.codex, "recall")))
        self.assertFalse(os.path.exists(os.path.join(self.codex, "skills", "recall")))

    def test_uninstall_without_a_hooks_file_creates_none(self):
        r = self.run_py(SETUP, "uninstall")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(os.listdir(self.codex), [])

    def test_a_skill_someone_else_wrote_is_not_overwritten(self):
        os.makedirs(os.path.join(self.codex, "skills", "recall"))
        path = os.path.join(self.codex, "skills", "recall", "SKILL.md")
        with open(path, "w", encoding="utf-8") as f:
            f.write("mine")
        r = self.run_py(SETUP, "install")
        self.assertNotEqual(r.returncode, 0)
        with open(path, encoding="utf-8") as f:
            self.assertEqual(f.read(), "mine")

    def test_refresh_does_nothing_unless_installed_and_repoints_a_stale_link(self):
        self.run_py(SETUP, "refresh")
        self.assertEqual(os.listdir(self.codex), [])
        os.symlink(self.home, os.path.join(self.codex, "recall"))   # an older plugin directory
        r = self.run_py(SETUP, "refresh")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(os.path.realpath(os.path.join(self.codex, "recall")), os.path.realpath(ROOT))
        self.assertIn("UserPromptSubmit", self.hooks())


class HookTest(CodexCase):
    QUESTION = "when did I fix the zebrafish migration?"

    def timeline(self):
        d = os.path.join(self.config, "work-timeline")
        os.makedirs(d)
        with open(os.path.join(d, "2026-01-02.md"), "w", encoding="utf-8") as f:
            f.write("# 2026-01-02\n\n## 10:00–10:15\n\n- **acme-api** · Codex — fixed the zebrafish migration\n"
                    "    - `10:01` why does the zebrafish migration fail?\n")

    def prompt(self, transcript, **extra):
        payload = json.dumps({"hook_event_name": "UserPromptSubmit", "prompt": self.QUESTION,
                              "transcript_path": transcript})
        return self.run_py(HOOK, "prompt", stdin=payload, **extra)

    def test_a_recall_question_gets_a_reading_list(self):
        self.timeline()
        r = self.prompt(self.rollout(conversation()))
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)["hookSpecificOutput"]
        self.assertEqual(out["hookEventName"], "UserPromptSubmit")
        self.assertIn("zebrafish", out["additionalContext"])

    def test_exec_and_subagent_sessions_get_nothing(self):
        self.timeline()
        for extra in ({"source": "exec", "originator": "codex_exec"},
                      {"source": {"subagent": {"other": "guardian"}}}):
            r = self.prompt(self.rollout(conversation(**extra)))
            self.assertEqual((r.returncode, r.stdout), (0, ""))

    def test_an_ordinary_prompt_and_bad_input_print_nothing(self):
        r = self.run_py(HOOK, "prompt", stdin=json.dumps({"prompt": "rename this variable"}))
        self.assertEqual((r.returncode, r.stdout), (0, ""))
        r = self.run_py(HOOK, "prompt", stdin="not json")
        self.assertEqual((r.returncode, r.stdout), (0, ""))


if __name__ == "__main__":
    unittest.main()
