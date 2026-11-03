# -*- coding: utf-8 -*-
"""Tests for client/recall-upload.py against a local fake recall server.

Every run uses a temp CLAUDE_CONFIG_DIR (and HOME); the real ~/.claude and the
real server are never touched.
"""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
UPLOAD = os.path.join(ROOT, "client", "recall-upload.py")
TOKEN = "test-token"
MID = "abcdef012345"


def load_module():
    spec = importlib.util.spec_from_file_location("recall_upload_under_test", UPLOAD)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class FakeUploadServer:
    def __init__(self):
        self.ingested = {}     # key -> bytes
        self.ingest_log = []   # (key, base_offset, truncate, machine header, body length)
        self.puts = []         # (path, json body)
        self.claims = []       # list of file lists
        self.fail_put = False
        lock = threading.Lock()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def _send(self, status, body):
                body = json.dumps(body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _body(self):
                return self.rfile.read(int(self.headers.get("Content-Length", 0)))

            def do_POST(self):
                data = self._body()
                if self.path.startswith("/v1/machines/") and self.path.endswith("/claim"):
                    with lock:
                        files = json.loads(data)["files"]
                        fake.claims.append(files)
                    return self._send(200, {"claimed": len(files), "skipped": 0})
                key = self.path[len("/v1/ingest/"):]
                with lock:
                    trunc = bool(self.headers.get("X-Truncate"))
                    base = int(self.headers.get("X-Base-Offset", 0))
                    fake.ingest_log.append((key, base, trunc, self.headers.get("X-Recall-Machine"), len(data)))
                    cur = b"" if trunc else fake.ingested.get(key, b"")
                    if base != len(cur):
                        return self._send(409, {"detail": {"current_size": len(cur)}})
                    fake.ingested[key] = cur + data
                    self._send(200, {"size": len(fake.ingested[key])})

            def do_PUT(self):
                data = self._body()
                with lock:
                    fake.puts.append((self.path, json.loads(data)))
                if fake.fail_put:
                    return self._send(500, {"detail": "boom"})
                self._send(200, {})

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = "http://127.0.0.1:%d" % self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def record(role, text, **extra):
    rec = {"type": role, "message": {"role": role, "content": text}}
    rec.update(extra)
    return json.dumps(rec) + "\n"


class UploadCase(unittest.TestCase):
    def setUp(self):
        self.config, self.home = tempfile.mkdtemp(), tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.config, True)
        self.addCleanup(shutil.rmtree, self.home, True)
        self.srv = FakeUploadServer()
        self.addCleanup(self.srv.close)

    def session(self, proj, name, text=None, mtime=None):
        d = os.path.join(self.config, "projects", proj)
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, name)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text if text is not None else record("user", "hello"))
        if mtime:
            os.utime(path, (mtime, mtime))
        return path

    def run_upload(self, *args, **extra):
        env = {k: v for k, v in os.environ.items()
               if not k.startswith("RECALL_") and k.lower() not in ("http_proxy", "https_proxy", "all_proxy")}
        env.update(CLAUDE_CONFIG_DIR=self.config, HOME=self.home, no_proxy="*", NO_PROXY="*",
                   RECALL_SERVER_URL=self.srv.url, RECALL_TOKEN=TOKEN,
                   RECALL_MACHINE_ID=MID, RECALL_MACHINE_LABEL=u"박준하의 Mac mini",
                   RECALL_UPLOAD_WORKERS="1", PYTHONIOENCODING="utf-8")
        env.update(extra)
        return subprocess.run([sys.executable, UPLOAD] + list(args), env=env,
                              capture_output=True, text=True, encoding="utf-8", timeout=60)

    def state(self):
        with open(os.path.join(self.config, "scripts", ".recall-upload-state.json"), encoding="utf-8") as f:
            return json.load(f)


class UploadTest(UploadCase):
    def test_every_post_carries_the_machine_header_and_label_is_registered_once(self):
        self.session("-p", "a.jsonl")
        r = self.run_upload()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([m for _, _, _, m, _ in self.srv.ingest_log], [MID])
        self.assertEqual(self.srv.puts, [("/v1/machines/%s" % MID, {"label": u"박준하의 Mac mini"})])
        self.assertEqual(self.state()["machine"], {"id": MID, "label": u"박준하의 Mac mini"})
        self.run_upload()
        self.assertEqual(len(self.srv.puts), 1)
        self.run_upload(RECALL_MACHINE_LABEL="renamed")
        self.assertEqual(self.srv.puts[-1], ("/v1/machines/%s" % MID, {"label": "renamed"}))

    def test_label_registration_failure_only_warns(self):
        self.srv.fail_put = True
        self.session("-p", "a.jsonl")
        r = self.run_upload()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("machine label not registered", r.stderr)
        self.assertEqual(len(self.srv.ingested), 1)
        self.assertNotIn("machine", self.state())
        self.srv.fail_put = False
        self.run_upload()
        self.assertEqual(self.state()["machine"]["id"], MID)

    def test_inode_only_change_does_not_reupload(self):
        path = self.session("-p", "a.jsonl", record("user", "one") + record("assistant", "two"))
        self.run_upload()
        n = len(self.srv.ingest_log)
        old_inode = self.state()["files"]["-p/a.jsonl"]["inode"]
        with open(path, "rb") as f:
            data = f.read()
        os.remove(path)
        with open(path, "wb") as f:   # same bytes, new inode
            f.write(data + record("user", "three").encode("utf-8"))
        self.assertNotEqual(os.stat(path).st_ino, old_inode)
        self.run_upload()
        new = self.srv.ingest_log[n:]
        self.assertEqual(len(new), 1)
        self.assertEqual((new[0][1], new[0][2]), (len(data), False))   # appended, no truncate
        self.assertEqual(self.state()["files"]["-p/a.jsonl"]["inode"], os.stat(path).st_ino)
        self.assertEqual(self.srv.ingested["-p/a.jsonl"], data + record("user", "three").encode("utf-8"))

    def test_inode_change_with_different_prefix_reuploads_from_zero(self):
        path = self.session("-p", "a.jsonl", record("user", "one"))
        self.run_upload()
        os.remove(path)
        with open(path, "w", encoding="utf-8") as f:
            f.write(record("user", "ONE") + record("assistant", "more"))
        self.run_upload()
        base, trunc = self.srv.ingest_log[-1][1:3]
        self.assertEqual((base, trunc), (0, True))

    def test_newest_files_upload_first(self):
        for i, name in enumerate(["a", "b", "c"]):
            self.session("-p", name + ".jsonl", mtime=1_700_000_000 + (2 - i) * 1000)
        # zzz sorts last by path but is the newest
        self.session("-p", "zzz.jsonl", mtime=1_800_000_000)
        self.run_upload()
        order = [k for k, _, _, _, _ in self.srv.ingest_log]
        self.assertEqual(order, ["-p/zzz.jsonl", "-p/a.jsonl", "-p/b.jsonl", "-p/c.jsonl"])

    def test_internal_sessions_are_skipped_and_remembered(self):
        text = (record("user", "meta", isMeta=True)
                + record("user", "[work-timeline-internal] summarise"))
        path = self.session("-p", "int.jsonl", text)
        self.session("-p", "ok.jsonl")
        r = self.run_upload()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(list(self.srv.ingested), ["-p/ok.jsonl"])
        entry = self.state()["files"]["-p/int.jsonl"]
        self.assertTrue(entry["internal"])
        self.assertEqual(entry["inode"], os.stat(path).st_ino)
        # not re-read while the file is unchanged
        os.chmod(path, 0o000)
        self.addCleanup(os.chmod, path, 0o600)
        r = self.run_upload()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("!", r.stdout + r.stderr)

    def test_internal_prefix_in_list_content_and_non_first_message(self):
        blocks = json.dumps({"type": "user", "message": {"role": "user", "content": [
            {"type": "text", "text": "[work-timeline-internal] x"}]}}) + "\n"
        self.session("-p", "blocks.jsonl", blocks)
        self.session("-p", "later.jsonl", record("user", "real") + record("user", "[work-timeline-internal] x"))
        self.run_upload()
        self.assertEqual(list(self.srv.ingested), ["-p/later.jsonl"])

    def test_internal_entry_is_rechecked_when_the_inode_changes(self):
        path = self.session("-p", "x.jsonl", record("user", "[work-timeline-internal] a"))
        self.run_upload()
        self.assertEqual(self.srv.ingested, {})
        os.remove(path)
        self.session("-p", "x.jsonl", record("user", "a real session"))
        self.run_upload()
        self.assertIn("-p/x.jsonl", self.srv.ingested)
        self.assertNotIn("internal", self.state()["files"]["-p/x.jsonl"])

    def test_claim_posts_state_files_in_chunks_and_uploads_nothing(self):
        self.session("-p", "int.jsonl", record("user", "[work-timeline-internal] a"))
        self.session("-p", "a.jsonl")
        self.run_upload()
        st = self.state()
        for i in range(1500):
            st["files"]["-q/f%04d.jsonl" % i] = {"inode": 1, "offset": 1}
        with open(os.path.join(self.config, "scripts", ".recall-upload-state.json"), "w") as f:
            json.dump(st, f)
        before = len(self.srv.ingest_log)
        self.session("-p", "new.jsonl")
        r = self.run_upload("--claim")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([len(c) for c in self.srv.claims], [1000, 501])
        flat = [x for c in self.srv.claims for x in c]
        self.assertIn("-p/a.jsonl", flat)
        self.assertNotIn("-p/int.jsonl", flat)
        self.assertNotIn("-p/new.jsonl", flat)
        self.assertEqual(len(self.srv.ingest_log), before)
        self.assertIn("1501 files claimed", r.stdout)


class MachineIdentityTest(unittest.TestCase):
    def setUp(self):
        self.mod = load_module()
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.mod.MACHINE_FILE = os.path.join(self.tmp, ".recall-machine.json")
        for k in ("RECALL_MACHINE_ID", "RECALL_MACHINE_LABEL"):
            os.environ.pop(k, None)

    def test_default_id_is_12_hex_chars_and_stable(self):
        a = self.mod.machine_id()
        self.assertRegex(a, r"^[0-9a-f]{12}$")
        self.assertEqual(a, self.mod.machine_id())

    def test_id_falls_back_to_hostname_hash(self):
        import hashlib
        self.mod._run = lambda cmd: ""
        p = mock.patch.object(self.mod.socket, "gethostname", lambda: "box")
        p.start()
        self.addCleanup(p.stop)
        self.assertEqual(self.mod.machine_id(), hashlib.sha256(b"box").hexdigest()[:12])
        self.assertEqual(self.mod.machine_label(), "box")

    def test_id_hashes_the_ioplatform_uuid(self):
        import hashlib
        self.mod._run = lambda cmd: '  "IOPlatformUUID" = "AAAA-BBBB"\n' if cmd[0] == "ioreg" else "Name\n"
        self.assertEqual(self.mod.machine_id(), hashlib.sha256(b"AAAA-BBBB").hexdigest()[:12])
        if sys.platform == "darwin":
            self.assertEqual(self.mod.machine_label(), "Name")

    def test_file_override_then_env_wins(self):
        with open(self.mod.MACHINE_FILE, "w", encoding="utf-8") as f:
            json.dump({"id": "from-file", "label": u"파일 라벨"}, f)
        self.assertEqual(self.mod.machine_id(), "from-file")
        self.assertEqual(self.mod.machine_label(), u"파일 라벨")
        os.environ["RECALL_MACHINE_ID"] = "from-env"
        os.environ["RECALL_MACHINE_LABEL"] = "env label"
        self.addCleanup(os.environ.pop, "RECALL_MACHINE_ID", None)
        self.addCleanup(os.environ.pop, "RECALL_MACHINE_LABEL", None)
        self.assertEqual(self.mod.machine_id(), "from-env")
        self.assertEqual(self.mod.machine_label(), "env label")

    def test_invalid_id_override_is_ignored(self):
        self.addCleanup(os.environ.pop, "RECALL_MACHINE_ID", None)
        for bad in (u"한글 id", "abc\n"):
            os.environ["RECALL_MACHINE_ID"] = bad
            self.assertRegex(self.mod.machine_id(), r"\A[0-9a-f]{12}\Z")


if __name__ == "__main__":
    unittest.main()
