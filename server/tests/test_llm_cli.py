# -*- coding: utf-8 -*-
"""llm.complete backend selection: `claude -p` when CLAUDE_CODE_OAUTH_TOKEN is
set (driven against a fake `claude` script), the Anthropic SDK otherwise."""
import os
import sys
import json
import stat
import tempfile
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest import mock

import anthropic

from recall_pipeline import llm, timeline
from recall_pipeline.context import TenantContext

# Records argv/stdin, then answers according to FAKE_CLAUDE_MODE.
FAKE_CLAUDE = r'''#!@PYTHON@
import json, os, sys, time
prompt = sys.stdin.buffer.read().decode("utf-8")
record = os.environ.get("FAKE_CLAUDE_RECORD")
if record:
    marker = os.environ.get("FAKE_CLAUDE_MARKER", "")
    with open(record, "w", encoding="utf-8") as f:
        json.dump({"argv": sys.argv[1:], "stdin": prompt,
                   "marker_seen": bool(marker) and os.path.exists(marker),
                   "anthropic_env": sorted(k for k in os.environ
                                           if k.startswith("ANTHROPIC_")),
                   "oauth_token": os.environ.get("CLAUDE_CODE_OAUTH_TOKEN")}, f)
mode = os.environ.get("FAKE_CLAUDE_MODE", "ok")
out = {"type": "result", "subtype": "success", "is_error": False,
       "result": "  1. 요약 완료  \n", "session_id": "s"}
if mode == "is_error":
    out.update(is_error=True, result="Invalid API key")
elif mode == "api_error":
    # What the real CLI prints on a rejected token: a result object, exit 1.
    out.update(is_error=True, result="Failed to authenticate. API Error: 401")
    sys.stdout.write(json.dumps(out))
    sys.exit(1)
elif mode == "exit":
    sys.stderr.write("boom\n")
    sys.exit(3)
elif mode == "sleep":
    time.sleep(30)
elif mode == "empty":
    out["result"] = ""
elif mode == "blank":
    out["result"] = "  \n "
elif mode == "no_result":
    del out["result"]
elif mode == "not_json":
    sys.stdout.write("not json at all\n")
    sys.exit(0)
elif mode == "list":
    out = []
sys.stdout.buffer.write(json.dumps(out, ensure_ascii=False).encode("utf-8"))
'''

ENV_KEYS = ("CLAUDE_CODE_OAUTH_TOKEN", "RECALL_CLAUDE_BIN", "ANTHROPIC_API_KEY",
            "ANTHROPIC_AUTH_TOKEN", "FAKE_CLAUDE_MODE", "FAKE_CLAUDE_RECORD",
            "FAKE_CLAUDE_MARKER")


def write_fake_claude(directory, name="fake-claude"):
    path = os.path.join(directory, name)
    with open(path, "w", encoding="utf-8") as f:
        f.write(FAKE_CLAUDE.replace("@PYTHON@", sys.executable))
    os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


class _EnvTestCase(unittest.TestCase):
    """Isolates the LLM env vars and llm module globals per test."""

    def setUp(self):
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        for key in ENV_KEYS:
            os.environ.pop(key, None)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.record = os.path.join(self.tmp.name, "record.json")
        self.fake = write_fake_claude(self.tmp.name)
        os.environ["FAKE_CLAUDE_RECORD"] = self.record
        self.addCleanup(setattr, llm, "before_call", None)
        self.addCleanup(setattr, llm, "_client", None)
        llm.before_call = None
        llm._client = None

    def read_record(self):
        with open(self.record, encoding="utf-8") as f:
            return json.load(f)


class CliBackendTest(_EnvTestCase):

    def setUp(self):
        super().setUp()
        os.environ["CLAUDE_CODE_OAUTH_TOKEN"] = "test-token"
        os.environ["RECALL_CLAUDE_BIN"] = self.fake

    def test_runs_claude_print_with_prompt_on_stdin_and_returns_result(self):
        prompt = "Summarize this hour.\n세션 1: 빌드 수정"
        out = llm.complete(prompt, model="claude-sonnet-5")
        self.assertEqual(out, "1. 요약 완료")
        rec = self.read_record()
        self.assertEqual(rec["argv"], [
            "-p", "--output-format", "json", "--model", "claude-sonnet-5",
            "--tools", "", "--no-session-persistence"])
        self.assertEqual(rec["stdin"], prompt)

    def test_cli_gets_the_token_but_no_anthropic_credentials(self):
        os.environ["ANTHROPIC_API_KEY"] = "sk-should-not-leak"
        os.environ["ANTHROPIC_AUTH_TOKEN"] = "undefined"
        os.environ["ANTHROPIC_BASE_URL"] = "https://dead-tunnel.example"
        llm.complete("p", model="m")
        rec = self.read_record()
        self.assertEqual(rec["anthropic_env"], [])
        self.assertEqual(rec["oauth_token"], "test-token")
        self.assertEqual(os.environ["ANTHROPIC_API_KEY"], "sk-should-not-leak")

    def test_before_call_runs_before_the_cli(self):
        marker = os.path.join(self.tmp.name, "before-call-ran")
        os.environ["FAKE_CLAUDE_MARKER"] = marker

        def hook():
            open(marker, "w").close()
        llm.before_call = hook
        llm.complete("p", model="m")
        self.assertTrue(self.read_record()["marker_seen"])

    def test_before_call_error_stops_the_call(self):
        def hook():
            raise llm.BudgetExceeded("cap")
        llm.before_call = hook
        with self.assertRaises(llm.BudgetExceeded):
            llm.complete("p", model="m")
        self.assertFalse(os.path.exists(self.record))

    def test_uses_claude_from_path_when_bin_unset(self):
        bindir = os.path.join(self.tmp.name, "bin")
        os.mkdir(bindir)
        write_fake_claude(bindir, name="claude")
        del os.environ["RECALL_CLAUDE_BIN"]
        os.environ["PATH"] = bindir + os.pathsep + os.environ.get("PATH", "")
        self.assertEqual(llm.complete("p", model="m"), "1. 요약 완료")
        self.assertEqual(self.read_record()["argv"][0], "-p")

    def assert_llm_error(self, mode, timeout=180.0):
        os.environ["FAKE_CLAUDE_MODE"] = mode
        with self.assertRaises(llm.LLMError):
            llm.complete("p", model="m", timeout=timeout)

    def test_is_error_result_raises(self):
        self.assert_llm_error("is_error")

    def test_api_error_with_nonzero_exit_reports_result_message(self):
        os.environ["FAKE_CLAUDE_MODE"] = "api_error"
        with self.assertRaisesRegex(llm.LLMError, "API Error: 401"):
            llm.complete("p", model="m")

    def test_nonzero_exit_raises(self):
        self.assert_llm_error("exit")

    def test_timeout_raises(self):
        self.assert_llm_error("sleep", timeout=1)

    def test_empty_result_raises(self):
        self.assert_llm_error("empty")

    def test_blank_result_raises(self):
        self.assert_llm_error("blank")

    def test_missing_result_raises(self):
        self.assert_llm_error("no_result")

    def test_non_json_output_raises(self):
        self.assert_llm_error("not_json")

    def test_non_object_json_raises(self):
        self.assert_llm_error("list")

    def test_missing_binary_raises(self):
        os.environ["RECALL_CLAUDE_BIN"] = os.path.join(self.tmp.name, "nope")
        with self.assertRaises(llm.LLMError):
            llm.complete("p", model="m")


class FakeMessages:
    def __init__(self, response=None, error=None):
        self.response, self.error, self.calls = response, error, []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return self.response


class FakeClient:
    def __init__(self, messages):
        self.messages = messages
        self.options = None

    def with_options(self, **kwargs):
        self.options = kwargs
        return self


def text_response(text, stop_reason="end_turn"):
    return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)],
                           stop_reason=stop_reason)


class SdkBackendTest(_EnvTestCase):
    """No CLAUDE_CODE_OAUTH_TOKEN: the SDK path, exactly as before."""

    def setUp(self):
        super().setUp()
        os.environ["ANTHROPIC_API_KEY"] = "sk-test"
        # A CLI on hand that must NOT be used without the token.
        os.environ["RECALL_CLAUDE_BIN"] = self.fake

    def install(self, messages):
        llm._client = FakeClient(messages)
        return llm._client

    def test_without_token_uses_sdk_not_cli(self):
        messages = FakeMessages(text_response("  hello  "))
        client = self.install(messages)
        calls = []
        llm.before_call = lambda: calls.append("before")
        out = llm.complete("prompt", model="claude-sonnet-5", timeout=42, max_tokens=99)
        self.assertEqual(out, "hello")
        self.assertEqual(calls, ["before"])
        self.assertEqual(client.options, {"timeout": 42})
        self.assertEqual(messages.calls, [{
            "model": "claude-sonnet-5", "max_tokens": 99,
            "messages": [{"role": "user", "content": "prompt"}]}])
        self.assertFalse(os.path.exists(self.record))

    def test_empty_token_uses_sdk(self):
        os.environ["CLAUDE_CODE_OAUTH_TOKEN"] = ""
        self.install(FakeMessages(text_response("ok")))
        self.assertEqual(llm.complete("p", model="m"), "ok")
        self.assertFalse(os.path.exists(self.record))

    def test_sdk_error_becomes_llm_error(self):
        self.install(FakeMessages(error=anthropic.AnthropicError("down")))
        with self.assertRaises(llm.LLMError):
            llm.complete("p", model="m")

    def test_sdk_empty_text_raises(self):
        self.install(FakeMessages(text_response("   ")))
        with self.assertRaises(llm.LLMError):
            llm.complete("p", model="m")


class RequireBackendTest(_EnvTestCase):

    def test_no_credentials_raises(self):
        with self.assertRaises(llm.LLMError):
            llm.require_backend()

    def test_token_or_api_key_is_enough(self):
        for key in ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
            with self.subTest(key=key), mock.patch.dict(os.environ, {key: "x"}):
                llm.require_backend()

    def test_timeline_without_credentials_leaves_cursor_alone(self):
        # Empty buckets need no LLM call, so without this check the cursor
        # would still move during a credential-less build.
        ctx = TenantContext(data_root=self.tmp.name)
        start = timeline.bucket_floor(ctx, datetime.now(ctx.tz)) - timedelta(hours=2)
        timeline.save_state(ctx, start.timestamp())
        with open(ctx.state_file, "rb") as f:
            before = f.read()
        with self.assertRaises(llm.LLMError):
            timeline.run_incremental(ctx)
        with open(ctx.state_file, "rb") as f:
            self.assertEqual(f.read(), before)
        # --no-llm runs (render-only) still work without credentials.
        timeline.run_incremental(ctx, no_llm=True)
        self.assertGreater(timeline.load_state(ctx)["last_processed_epoch"],
                           start.timestamp())


if __name__ == "__main__":
    unittest.main()
