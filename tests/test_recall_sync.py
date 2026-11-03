# -*- coding: utf-8 -*-
"""Tests for client/recall-sync.py and the --prune/--verify flags of
client/recall-push-outputs.py, against a local fake recall server.

Every run uses a temp CLAUDE_CONFIG_DIR (and HOME), so the real ~/.claude and
the real server are never touched.

Run: python3 -m unittest discover -s tests -v
"""
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SYNC = os.path.join("client", "recall-sync.py")
PUSH = os.path.join("client", "recall-push-outputs.py")
TOKEN = "test-token"


def sha(data):
    return hashlib.sha256(data).hexdigest()


class FakeRecall:
    """Answers the recall server contract (/v1/ingest, /v1/outputs) from memory
    and records every request as (method, path)."""

    def __init__(self):
        self.outputs = {}       # relpath -> bytes
        self.ingested = {}      # "<project>/<file>" -> bytes
        self.requests = []
        self.busy = False       # GET /v1/outputs -> 409 while True
        self.no_listing = False # GET /v1/outputs -> 404 (older server)
        self.corrupt = set()    # served with a body that differs from the listing
        self.vanish = set()     # listed, but GET 404s (deleted after the listing)
        self.ignore_put = set() # PUT accepted but not stored
        lock = threading.Lock()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def _send(self, status, body=b"", ctype="application/json"):
                if isinstance(body, (dict, list)):
                    body = json.dumps(body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _body(self):
                return self.rfile.read(int(self.headers.get("Content-Length", 0)))

            def _start(self):
                with lock:
                    fake.requests.append((self.command, self.path))
                if self.headers.get("Authorization") != "Bearer %s" % TOKEN:
                    self._send(401, {"detail": "unauthorized"})
                    return False
                return True

            def do_GET(self):
                if not self._start():
                    return
                if self.path == "/v1/outputs":
                    if fake.no_listing:
                        return self._send(404, {"detail": "Not Found"})
                    if fake.busy:
                        return self._send(409, {"detail": "build in progress"})
                    with lock:
                        files = [{"path": p, "size": len(d), "sha256": sha(d)}
                                 for p, d in sorted(fake.outputs.items())
                                 if p != "state.json" and not p.endswith(".tmp")]
                    return self._send(200, {"files": files})
                rel = self.path[len("/v1/outputs/"):]
                with lock:
                    data = fake.outputs.get(rel)
                if data is None or rel in fake.vanish:
                    return self._send(404, {"detail": "not found"})
                if rel in fake.corrupt:
                    data = data + b"tampered"
                self._send(200, data, "application/octet-stream")

            def do_POST(self):
                if not self._start():
                    return
                key = self.path[len("/v1/ingest/"):]
                data = self._body()
                with lock:
                    cur = b"" if self.headers.get("X-Truncate") else fake.ingested.get(key, b"")
                    if int(self.headers.get("X-Base-Offset", 0)) != len(cur):
                        return self._send(409, {"detail": {"current_size": len(cur)}})
                    fake.ingested[key] = cur + data
                    size = len(fake.ingested[key])
                self._send(200, {"size": size})

            def do_PUT(self):
                if not self._start():
                    return
                rel = self.path[len("/v1/outputs/"):]
                data = self._body()
                with lock:
                    if rel not in fake.ignore_put:
                        fake.outputs[rel] = data
                self._send(200, {"size": len(data)})

            def do_DELETE(self):
                if not self._start():
                    return
                rel = self.path[len("/v1/outputs/"):]
                with lock:
                    gone = fake.outputs.pop(rel, None)
                self._send(404 if gone is None else 200, {"deleted": rel})

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = "http://127.0.0.1:%d" % self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def calls(self, method=None):
        return [p for m, p in self.requests if method is None or m == method]


def script_env(config, home, **extra):
    """A clean env: no inherited RECALL_* settings, no proxy for the local server.
    HOME is separate from the config dir: the macOS CLT python caches bytecode
    under ~/Library, which would show up as files in the config dir."""
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("RECALL_") and k.lower() not in ("http_proxy", "https_proxy", "all_proxy")}
    env.update(CLAUDE_CONFIG_DIR=config, HOME=home, no_proxy="*", NO_PROXY="*")
    env.update(extra)
    return env


class FakeServerCase(unittest.TestCase):
    def setUp(self):
        self.config, self.home = tempfile.mkdtemp(), tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.config, True)
        self.addCleanup(shutil.rmtree, self.home, True)
        self.srv = FakeRecall()
        self.addCleanup(self.srv.close)

    def remote_env(self):
        return {"RECALL_SERVER_URL": self.srv.url, "RECALL_TOKEN": TOKEN}

    def run_script(self, rel, args, **extra):
        return subprocess.run([sys.executable, os.path.join(ROOT, rel)] + list(args),
                              env=script_env(self.config, self.home, **extra),
                              capture_output=True, text=True, timeout=60)

    def sync(self, *args, remote=True):
        return self.run_script(SYNC, args, **(self.remote_env() if remote else {}))

    def local(self, rel):
        return os.path.join(self.config, *rel.split("/"))

    def write_local(self, rel, data):
        path = self.local(rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(data)
        return path

    def read_local(self, rel):
        with open(self.local(rel), "rb") as f:
            return f.read()

    def all_files(self):
        out = []
        for d, _, names in os.walk(self.config):
            out += [os.path.relpath(os.path.join(d, n), self.config) for n in names]
        return sorted(out)


class LocalModeTest(FakeServerCase):
    """Condition 1: without remote config the sync is a silent no-op."""

    def test_exits_zero_silently_without_network_when_not_remote(self):
        for args in (["--stop"], ["--pull"], ["--stop", "--log"], ["--pull", "--log"]):
            r = self.run_script(SYNC, args)
            self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""), args)
        self.assertEqual(self.srv.requests, [])
        self.assertEqual(self.all_files(), [])   # no stamp, no log, no state

    def test_one_env_var_alone_is_not_remote_mode(self):
        r = self.run_script(SYNC, ["--stop"], RECALL_SERVER_URL=self.srv.url)
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""))
        r = self.run_script(SYNC, ["--pull"], RECALL_TOKEN=TOKEN)
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""))
        self.assertEqual(self.srv.requests, [])
        self.assertEqual(self.all_files(), [])


class PullTest(FakeServerCase):
    """Condition 3."""

    def test_downloads_only_files_whose_sha256_differs(self):
        self.srv.outputs = {
            "work-timeline/2026-10-01.md": b"same\n",
            "work-timeline/2026-10-02.md": b"server version\n",
            "work-timeline/threads/fargate.md": b"new thread\n",
            "work-timeline/threads/_registry.json": b"{}",
        }
        self.write_local("work-timeline/2026-10-01.md", b"same\n")
        self.write_local("work-timeline/2026-10-02.md", b"stale local version\n")
        r = self.sync("--pull")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(sorted(self.srv.calls("GET")), sorted([
            "/v1/outputs",
            "/v1/outputs/work-timeline/2026-10-02.md",
            "/v1/outputs/work-timeline/threads/fargate.md",
            "/v1/outputs/work-timeline/threads/_registry.json",
        ]))
        for rel, data in self.srv.outputs.items():
            self.assertEqual(self.read_local(rel), data, rel)

    def test_keeps_files_that_exist_only_locally(self):
        self.srv.outputs = {"work-timeline/2026-10-02.md": b"server\n"}
        self.write_local("work-timeline/2026-09-30.md", b"only here\n")
        self.write_local("work-timeline/threads/local-only.md", b"only here too\n")
        r = self.sync("--pull")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.read_local("work-timeline/2026-09-30.md"), b"only here\n")
        self.assertEqual(self.read_local("work-timeline/threads/local-only.md"), b"only here too\n")
        self.assertEqual(self.read_local("work-timeline/2026-10-02.md"), b"server\n")
        self.assertEqual(self.srv.calls("DELETE"), [])

    def test_does_not_write_a_body_whose_sha256_differs_from_the_listing(self):
        self.srv.outputs = {"work-timeline/2026-10-02.md": b"listed\n",
                            "work-timeline/2026-10-03.md": b"fine\n"}
        self.srv.corrupt = {"work-timeline/2026-10-02.md"}
        self.write_local("work-timeline/2026-10-02.md", b"old\n")
        r = self.sync("--pull")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("/v1/outputs/work-timeline/2026-10-02.md", self.srv.calls("GET"))
        self.assertEqual(self.read_local("work-timeline/2026-10-02.md"), b"old\n")
        self.assertEqual(self.read_local("work-timeline/2026-10-03.md"), b"fine\n")
        self.assertNotIn(".tmp", "".join(self.all_files()))

    def test_replaces_files_by_rename_and_leaves_no_temp_file(self):
        self.srv.outputs = {"work-timeline/2026-10-02.md": b"server version\n"}
        path = self.write_local("work-timeline/2026-10-02.md", b"stale\n")
        inode_before = os.stat(path).st_ino
        r = self.sync("--pull")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.read_local("work-timeline/2026-10-02.md"), b"server version\n")
        # an in-place write keeps the inode; a temp file renamed over it does not
        self.assertNotEqual(os.stat(path).st_ino, inode_before)
        self.assertEqual(self.all_files(), [os.path.join("work-timeline", "2026-10-02.md")])

    def test_failed_rename_keeps_the_old_file_and_removes_the_temp_file(self):
        sync = load_sync(self.config)
        path = self.write_local("work-timeline/2026-10-02.md", b"old\n")
        with mock.patch.object(sync.os, "replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                sync.write_atomic(path, b"new\n")
        self.assertEqual(self.read_local("work-timeline/2026-10-02.md"), b"old\n")
        self.assertEqual(os.listdir(os.path.dirname(path)), ["2026-10-02.md"])

    def test_skips_a_409_listing_and_exits_zero(self):
        self.srv.outputs = {"work-timeline/2026-10-02.md": b"server\n"}
        self.srv.busy = True
        r = self.sync("--pull")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.srv.calls("GET"), ["/v1/outputs"])
        self.assertEqual(self.all_files(), [])

    def test_skips_a_404_listing_and_exits_zero(self):
        self.srv.no_listing = True
        r = self.sync("--pull")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.all_files(), [])

    def test_skips_a_file_that_404s_after_the_listing(self):
        self.srv.outputs = {"work-timeline/2026-10-02.md": b"gone\n",
                            "work-timeline/2026-10-03.md": b"here\n"}
        self.srv.vanish = {"work-timeline/2026-10-02.md"}
        r = self.sync("--pull")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(os.path.exists(self.local("work-timeline/2026-10-02.md")))
        self.assertEqual(self.read_local("work-timeline/2026-10-03.md"), b"here\n")

    def test_ignores_listed_paths_outside_work_timeline(self):
        # a listing must never make the client write outside work-timeline/
        self.srv.outputs = {"daily_state.json": b"{}", "work-timeline/..": b"x",
                            "work-timeline/threads/..%2Fx": b"x", "projects/p/s.jsonl": b"x"}
        r = self.sync("--pull")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.srv.calls("GET"), ["/v1/outputs"])
        self.assertEqual(self.all_files(), [])

    def test_reads_url_and_token_from_recall_remote_json(self):
        self.srv.outputs = {"work-timeline/2026-10-02.md": b"server\n"}
        self.write_local("recall-remote.json",
                         json.dumps({"url": self.srv.url + "/", "token": TOKEN}).encode())
        r = self.sync("--pull", remote=False)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.read_local("work-timeline/2026-10-02.md"), b"server\n")

    def test_log_flag_sends_output_to_the_log_file(self):
        self.srv.outputs = {"work-timeline/2026-10-02.md": b"server\n"}
        r = self.sync("--pull", "--log")
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""))
        with open(self.local("scripts/recall-sync.log"), encoding="utf-8") as f:
            log = f.read()
        self.assertIn("recall-sync --pull", log)
        self.assertIn("pull complete: 1 downloaded", log)


class StopTest(FakeServerCase):
    """Condition 4."""

    def setUp(self):
        super().setUp()
        self.write_local("projects/-Users-a-proj/sess.jsonl", b'{"type":"user"}\n')
        self.srv.outputs = {"work-timeline/2026-10-02.md": b"server\n"}

    def test_uploads_then_pulls(self):
        r = self.sync("--stop")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.srv.ingested, {"-Users-a-proj/sess.jsonl": b'{"type":"user"}\n'})
        order = [p for _, p in self.srv.requests]
        self.assertLess(order.index("/v1/ingest/-Users-a-proj/sess.jsonl"),
                        order.index("/v1/outputs"))
        self.assertEqual(self.read_local("work-timeline/2026-10-02.md"), b"server\n")

    def test_second_call_within_ten_minutes_does_nothing(self):
        self.assertEqual(self.sync("--stop").returncode, 0)
        seen = len(self.srv.requests)
        self.write_local("projects/-Users-a-proj/sess.jsonl", b'{"type":"user"}\n{"x":1}\n')
        for args in (["--stop"], ["--stop", "--log"]):
            r = self.sync(*args)
            self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""))
        self.assertEqual(len(self.srv.requests), seen)
        self.assertFalse(os.path.exists(self.local("scripts/recall-sync.log")))

    def test_runs_again_once_ten_minutes_have_passed(self):
        self.write_local("scripts/.recall-sync-stamp", str(time.time() - 601).encode())
        r = self.sync("--stop")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("/v1/ingest/-Users-a-proj/sess.jsonl", self.srv.calls("POST"))
        self.assertIn("/v1/outputs", self.srv.calls("GET"))
        with open(self.local("scripts/.recall-sync-stamp"), encoding="utf-8") as f:
            self.assertAlmostEqual(float(f.read()), time.time(), delta=60)


class PushOutputsTest(FakeServerCase):
    """Condition 6: recall-push-outputs.py --prune / --verify."""

    def setUp(self):
        super().setUp()
        self.write_local("work-timeline/2026-10-01.md", b"day one\n")
        self.write_local("work-timeline/threads/fargate.md", b"thread\n")
        self.write_local("work-timeline/threads/_registry.json", b"{}")
        self.srv.outputs = {
            "work-timeline/2026-10-01.md": b"stale on server\n",
            "work-timeline/2026-09-01.md": b"server only\n",
            "work-timeline/threads/old.md": b"server only thread\n",
            "state.json": b'{"last_processed_epoch": 1}',
        }

    def push(self, *args):
        return self.run_script(PUSH, args, **self.remote_env())

    def test_prune_deletes_only_files_that_exist_only_on_the_server(self):
        r = self.push("--prune", "--confirm-delete", "2", "--include-state")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(sorted(self.srv.calls("DELETE")), [
            "/v1/outputs/work-timeline/2026-09-01.md",
            "/v1/outputs/work-timeline/threads/old.md",
        ])
        self.assertEqual(self.srv.outputs, {
            "work-timeline/2026-10-01.md": b"day one\n",
            "work-timeline/threads/fargate.md": b"thread\n",
            "work-timeline/threads/_registry.json": b"{}",
            "state.json": b'{"last_processed_epoch": 1}',   # never pruned
        })

    def test_prune_refuses_to_delete_anything_without_local_files(self):
        shutil.rmtree(self.local("work-timeline"))
        r = self.push("--prune")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("prune refused", r.stderr)
        self.assertEqual(self.srv.calls("DELETE"), [])
        self.assertIn("work-timeline/2026-09-01.md", self.srv.outputs)
        self.assertIn("work-timeline/threads/old.md", self.srv.outputs)

    def test_prune_refuses_without_or_with_a_wrong_confirm_count(self):
        for extra in ([], ["--confirm-delete", "1"], ["--confirm-delete", "3"]):
            r = self.push("--prune", *extra)
            self.assertEqual(r.returncode, 1, r.stderr)
            self.assertIn("would delete 2 server files", r.stderr)
            self.assertIn("work-timeline/2026-09-01.md", r.stderr)
            self.assertEqual(self.srv.calls("DELETE"), [])

    def test_state_files_are_skipped_unless_include_state(self):
        self.write_local("scripts/.work-timeline-state.json", b'{"last_processed_epoch": 9}')
        self.write_local("work-timeline/threads/_cursor.json", b'{"c": 1}')
        r = self.push()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("skipped state files", r.stdout)
        self.assertEqual(self.srv.outputs["state.json"], b'{"last_processed_epoch": 1}')
        self.assertNotIn("work-timeline/threads/_cursor.json", self.srv.outputs)
        self.assertNotIn("work-timeline/threads/_registry.json", self.srv.outputs)
        r = self.push("--include-state")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.srv.outputs["state.json"], b'{"last_processed_epoch": 9}')
        self.assertEqual(self.srv.outputs["work-timeline/threads/_cursor.json"], b'{"c": 1}')
        self.assertEqual(self.srv.outputs["work-timeline/threads/_registry.json"], b"{}")

    def test_skipped_state_files_are_not_pruned_from_the_server(self):
        self.srv.outputs["work-timeline/threads/_registry.json"] = b'{"server": 1}'
        r = self.push("--prune", "--confirm-delete", "2")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("/v1/outputs/work-timeline/threads/_registry.json", self.srv.calls("DELETE"))
        self.assertEqual(self.srv.outputs["work-timeline/threads/_registry.json"], b'{"server": 1}')

    def test_verify_passes_when_the_server_matches(self):
        r = self.push("--prune", "--confirm-delete", "2", "--include-state", "--verify")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("3 files compared, 0 mismatched", r.stdout)

    def test_verify_ignores_state_files_that_were_not_pushed(self):
        self.srv.outputs["work-timeline/threads/_registry.json"] = b'{"server": 1}'
        r = self.push("--prune", "--confirm-delete", "2", "--verify")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("2 files compared, 0 mismatched", r.stdout)
        r = self.push("--include-state", "--verify")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("3 files compared, 0 mismatched", r.stdout)

    def test_verify_fails_when_a_server_file_differs(self):
        self.srv.ignore_put = {"work-timeline/2026-10-01.md"}
        r = self.push("--prune", "--confirm-delete", "2", "--verify")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("work-timeline/2026-10-01.md: sha256 differs", r.stderr)

    def test_verify_fails_when_a_file_exists_only_on_the_server(self):
        r = self.push("--verify")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("work-timeline/2026-09-01.md: only on the server", r.stderr)
        self.assertEqual(self.srv.calls("DELETE"), [])

    def test_verify_fails_when_the_server_is_building(self):
        self.srv.busy = True
        r = self.push("--verify")
        self.assertNotEqual(r.returncode, 0)

    def test_without_flags_only_pushes(self):
        r = self.push()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.srv.calls("GET"), [])
        self.assertEqual(self.srv.calls("DELETE"), [])
        self.assertEqual(self.srv.outputs["work-timeline/2026-09-01.md"], b"server only\n")


class HooksJsonTest(unittest.TestCase):
    """Condition 5 (alongside `claude plugin validate .`)."""

    def setUp(self):
        with open(os.path.join(ROOT, "hooks", "hooks.json"), encoding="utf-8") as f:
            self.hooks = json.load(f)["hooks"]

    def commands(self, event):
        return [(h["command"], h.get("async")) for g in self.hooks[event] for h in g["hooks"]]

    def test_sync_runs_async_on_stop_and_session_start(self):
        self.assertIn(True, [a for c, a in self.commands("Stop")
                             if 'client/recall-sync.py" --stop --log' in c])
        self.assertIn(True, [a for c, a in self.commands("SessionStart")
                             if 'client/recall-sync.py" --pull --log' in c])

    def test_existing_hooks_are_kept(self):
        def has(event, needle):
            return any(needle in c for c, _ in self.commands(event))
        self.assertTrue(has("Stop", 'scripts/work-timeline.py" --hook'))
        self.assertTrue(has("SessionStart", 'scripts/work-timeline.py" --hook'))
        self.assertTrue(has("SessionStart", "scripts/daily-synthesis.sh"))
        self.assertTrue(has("UserPromptSubmit", "scripts/recall-gate.py"))

    def test_sync_hook_commands_run_from_the_plugin_root(self):
        config, home = tempfile.mkdtemp(), tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, config, True)
        self.addCleanup(shutil.rmtree, home, True)
        for event, flag in (("Stop", "--stop"), ("SessionStart", "--pull")):
            cmd = [c for c, _ in self.commands(event) if "recall-sync.py" in c][0]
            env = script_env(config, home, CLAUDE_PLUGIN_ROOT=ROOT)
            r = subprocess.run(["bash", "-c", cmd], env=env, capture_output=True, text=True,
                               timeout=60)
            self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""), flag)
        self.assertEqual(os.listdir(config), [])


def load_sync(config):
    with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": config}):
        spec = importlib.util.spec_from_file_location("recall_sync", os.path.join(ROOT, SYNC))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    return mod


if __name__ == "__main__":
    unittest.main()
