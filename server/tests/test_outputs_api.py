# -*- coding: utf-8 -*-
"""HTTP API: /v1/busy, GET/DELETE /v1/outputs, and the existing ingest,
PUT /v1/outputs and /v1/status routes (regression).

Runs the real FastAPI app in-process with R2 off. Each test gets its own data
root and tenant store; builds are stubbed, so nothing calls an LLM.
"""
import os
import json
import hashlib
import logging
import tempfile
import threading
import unittest
from unittest import mock

# app.py opens a tenant DB under RECALL_DATA_ROOT at import time: point it at
# a temp dir and keep R2 and env-seeded tenants off before importing it.
_IMPORT_ROOT = tempfile.TemporaryDirectory()
os.environ["RECALL_DATA_ROOT"] = _IMPORT_ROOT.name
for _var in ("RECALL_R2_BUCKET", "RECALL_SEED_TENANT", "RECALL_TENANTS_DB",
             "RECALL_TENANTS_FILE"):
    os.environ.pop(_var, None)

from fastapi.testclient import TestClient  # noqa: E402

from recall_server import app as server, build  # noqa: E402
from recall_server.tenants import TenantStore  # noqa: E402

TOKEN = "rcl_test_token"
AUTH = {"Authorization": "Bearer " + TOKEN}
OK_STATUS = {"timeline": "ok", "rollup": "ok", "threads": "ok", "consolidate": "ok"}

logging.getLogger("httpx").setLevel(logging.WARNING)   # one INFO line per request

_client_cm = None
client = None


def setUpModule():
    # One client for the module: entering it runs the app lifespan (the MCP
    # session manager), which may start only once per process.
    global _client_cm, client
    _client_cm = TestClient(server.app)
    client = _client_cm.__enter__()


def tearDownModule():
    _client_cm.__exit__(None, None, None)


def sha(data):
    return hashlib.sha256(data).hexdigest()


class ApiTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for target, attr, value in ((server.cfg, "data_root", tmp.name),
                                    (server, "store", TenantStore(os.path.join(tmp.name, "tenants.db"))),
                                    (server, "r2", None),
                                    (server.scheduler, "after_build", None)):
            p = mock.patch.object(target, attr, value)
            p.start()
            self.addCleanup(p.stop)
        server.store.add_with_token("alice", TOKEN, tz="Asia/Seoul")
        self.root = os.path.join(tmp.name, "alice")

    def write(self, relpath, data):
        path = os.path.join(self.root, relpath)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(data)
        return path


class BusyTest(ApiTestCase):
    def test_busy_is_true_and_outputs_list_is_409_only_while_a_build_runs(self):
        self.write("work-timeline/2026-10-15.md", b"# day\n")
        started, release = threading.Event(), threading.Event()
        responses = []

        def slow_build(ctx, daily_cap):
            started.set()
            release.wait(10)
            return dict(OK_STATUS)

        with mock.patch.object(build, "run_build", slow_build):
            self.assertEqual(client.get("/v1/busy").json(), {"busy": False})
            t = threading.Thread(
                target=lambda: responses.append(client.post("/v1/build", headers=AUTH)))
            t.start()
            try:
                self.assertTrue(started.wait(10), "build never started")
                r = client.get("/v1/busy")   # no auth header: the endpoint is open
                self.assertEqual(r.status_code, 200)
                self.assertEqual(r.json(), {"busy": True})
                r = client.get("/v1/outputs", headers=AUTH)
                self.assertEqual(r.status_code, 409)
            finally:
                release.set()
                t.join(10)
        self.assertEqual(responses[0].status_code, 200)
        self.assertEqual(client.get("/v1/busy").json(), {"busy": False})
        self.assertEqual(client.get("/v1/outputs", headers=AUTH).status_code, 200)

    def test_outputs_list_is_409_when_a_build_starts_while_it_is_hashed(self):
        self.write("work-timeline/2026-10-15.md", b"# day\n")
        real_list = server.storage.list_outputs

        def list_while_a_build_starts(ctx):
            server.scheduler._active += 1
            return real_list(ctx)

        try:
            with mock.patch.object(server.storage, "list_outputs", list_while_a_build_starts):
                self.assertEqual(client.get("/v1/outputs", headers=AUTH).status_code, 409)
        finally:
            server.scheduler._active -= 1
        self.assertEqual(client.get("/v1/outputs", headers=AUTH).status_code, 200)

    def test_delete_waits_for_a_running_build(self):
        path = self.write("work-timeline/threads/old-thread.md", b"x")
        started, release = threading.Event(), threading.Event()
        responses = {}

        def slow_build(ctx, daily_cap):
            started.set()
            release.wait(10)
            return dict(OK_STATUS)

        with mock.patch.object(build, "run_build", slow_build):
            b = threading.Thread(
                target=lambda: responses.update(build=client.post("/v1/build", headers=AUTH)))
            b.start()
            try:
                self.assertTrue(started.wait(10), "build never started")
                d = threading.Thread(target=lambda: responses.update(delete=client.delete(
                    "/v1/outputs/work-timeline/threads/old-thread.md", headers=AUTH)))
                d.start()
                d.join(0.5)
                self.assertTrue(d.is_alive(), "DELETE must wait for the build")
                self.assertTrue(os.path.exists(path))
            finally:
                release.set()
                b.join(10)
            d.join(10)
        self.assertEqual(responses["build"].status_code, 200)
        self.assertEqual(responses["delete"].status_code, 200)
        self.assertFalse(os.path.exists(path))

    def test_busy_drops_back_to_false_when_a_build_raises(self):
        def broken_build(ctx, daily_cap):
            raise RuntimeError("boom")

        with mock.patch.object(build, "run_build", broken_build):
            with self.assertRaises(RuntimeError):   # the client re-raises server errors
                client.post("/v1/build", headers=AUTH)
        self.assertEqual(client.get("/v1/busy").json(), {"busy": False})


class OutputsListTest(ApiTestCase):
    def test_list_matches_files_on_disk_and_skips_tmp_state_and_transcripts(self):
        expected = {
            "work-timeline/2026-10-15.md": "# 2026-10-15\n## 09:00 ~ 09:15\n- 작업\n".encode("utf-8"),
            "work-timeline/threads/remote-mode.md": b"# remote mode\n",
            "work-timeline/threads/_registry.json": b'{"remote-mode": {}}',
            "work-timeline/threads/_cursor.json": b'{"last_date": "2026-10-14"}',
        }
        for relpath, data in expected.items():
            self.write(relpath, data)
        for relpath in ("work-timeline/2026-10-16.md.tmp",
                        "work-timeline/threads/_registry.json.tmp",
                        "state.json", "daily_state.json", "llm_budget.json",
                        "projects/-Users-alice-proj/0001.jsonl"):
            self.write(relpath, b"{}")

        r = client.get("/v1/outputs", headers=AUTH)
        self.assertEqual(r.status_code, 200)
        files = r.json()["files"]
        self.assertEqual(sorted(f["path"] for f in files), sorted(expected))
        for f in files:
            with open(os.path.join(self.root, f["path"]), "rb") as fh:
                on_disk = fh.read()
            self.assertEqual(f["size"], len(on_disk), f)
            self.assertEqual(f["sha256"], sha(on_disk), f)

    def test_list_is_empty_for_a_tenant_without_outputs(self):
        r = client.get("/v1/outputs", headers=AUTH)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), {"files": []})

    def test_list_requires_a_valid_token(self):
        self.assertEqual(client.get("/v1/outputs").status_code, 401)
        self.assertEqual(
            client.get("/v1/outputs", headers={"Authorization": "Bearer nope"}).status_code, 401)


BAD_PATHS = (
    "work-timeline/..%2F..%2Ftenants.db",     # traversal (decoded server-side)
    "%2E%2E/%2E%2E/tenants.db",
    "work-timeline/%2E%2E/state.json",
    "%2Fetc%2Fpasswd",                        # absolute
    "projects/-Users-alice-proj/0001.jsonl",  # raw transcripts are not outputs
    "llm_budget.json",
    "work-timeline/a/b/c.md",                 # deeper than the output layout
    "work-timeline//x.md",
)


class OutputFileTest(ApiTestCase):
    def test_get_returns_the_exact_bytes(self):
        payloads = {
            "work-timeline/2026-10-15.md": "## 10:00 ~ 10:15\n- 한국어 줄\n".encode("utf-8"),
            "work-timeline/threads/_registry.json": b'{"a": 1}',
            "work-timeline/blob.bin": bytes(range(256)) + b"\xff\xfe\x00",
        }
        for relpath, data in payloads.items():
            self.write(relpath, data)
        for relpath, data in payloads.items():
            r = client.get("/v1/outputs/" + relpath, headers=AUTH)
            self.assertEqual(r.status_code, 200, relpath)
            self.assertEqual(r.content, data, relpath)

    def test_get_and_delete_of_a_missing_file_are_404(self):
        os.makedirs(os.path.join(self.root, "work-timeline", "threads"))
        for relpath in ("work-timeline/2020-01-01.md", "work-timeline/threads/nope.md",
                        "work-timeline/threads"):   # a directory is not a file
            self.assertEqual(client.get("/v1/outputs/" + relpath, headers=AUTH).status_code,
                             404, relpath)
            self.assertEqual(client.delete("/v1/outputs/" + relpath, headers=AUTH).status_code,
                             404, relpath)

    def test_traversal_and_out_of_layout_paths_are_rejected(self):
        self.write("projects/-Users-alice-proj/0001.jsonl", b"raw\n")
        self.write("llm_budget.json", b"{}")
        self.write("work-timeline/2026-10-15.md", b"day\n")
        for relpath in BAD_PATHS:
            with self.subTest(path=relpath):
                self.assertEqual(client.get("/v1/outputs/" + relpath, headers=AUTH).status_code, 400)
                self.assertEqual(client.delete("/v1/outputs/" + relpath, headers=AUTH).status_code, 400)
        # Nothing outside the layout was touched.
        self.assertTrue(os.path.exists(os.path.join(self.root, "projects/-Users-alice-proj/0001.jsonl")))
        self.assertTrue(os.path.exists(os.path.join(self.root, "llm_budget.json")))

    def test_delete_removes_only_that_file(self):
        self.write("work-timeline/2026-10-14.md", b"old\n")
        keep = self.write("work-timeline/2026-10-15.md", b"keep\n")
        r = client.delete("/v1/outputs/work-timeline/2026-10-14.md", headers=AUTH)
        self.assertEqual(r.status_code, 200)
        self.assertFalse(os.path.exists(os.path.join(self.root, "work-timeline/2026-10-14.md")))
        self.assertTrue(os.path.exists(keep))
        listed = [f["path"] for f in client.get("/v1/outputs", headers=AUTH).json()["files"]]
        self.assertEqual(listed, ["work-timeline/2026-10-15.md"])

    def test_delete_also_deletes_the_r2_key(self):
        r2 = mock.Mock()
        self.write("work-timeline/threads/old-thread.md", b"x")
        with mock.patch.object(server, "r2", r2):
            r2.is_cold.return_value = False
            r = client.delete("/v1/outputs/work-timeline/threads/old-thread.md", headers=AUTH)
            self.assertEqual(r.status_code, 200)
            r2.delete_file.assert_called_once_with("alice", "work-timeline/threads/old-thread.md")
            # Rejected or missing paths never reach R2.
            client.delete("/v1/outputs/work-timeline/threads/missing.md", headers=AUTH)
            client.delete("/v1/outputs/%2E%2E/tenants.db", headers=AUTH)
            self.assertEqual(r2.delete_file.call_count, 1)

    def test_get_and_delete_require_a_valid_token(self):
        self.write("work-timeline/2026-10-15.md", b"day\n")
        self.assertEqual(client.get("/v1/outputs/work-timeline/2026-10-15.md").status_code, 401)
        self.assertEqual(client.delete("/v1/outputs/work-timeline/2026-10-15.md").status_code, 401)
        self.assertTrue(os.path.exists(os.path.join(self.root, "work-timeline/2026-10-15.md")))


class ExistingRoutesTest(ApiTestCase):
    """Routes that existed before the outputs endpoints keep their behavior."""

    def test_ingest_appends_by_offset_and_schedules_a_build(self):
        with mock.patch.object(server.scheduler, "schedule") as schedule:
            url = "/v1/ingest/-Users-alice-proj/0001.jsonl"
            r = client.post(url, content=b'{"a":1}\n', headers={**AUTH, "X-Base-Offset": "0"})
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.json(), {"size": 8})
            r = client.post(url, content=b'{"b":2}\n', headers={**AUTH, "X-Base-Offset": "8"})
            self.assertEqual(r.json(), {"size": 16})
            r = client.post(url, content=b'{"c":3}\n', headers={**AUTH, "X-Base-Offset": "3"})
            self.assertEqual(r.status_code, 409)
            self.assertEqual(r.json()["detail"], {"current_size": 16})
            for bad in ("/v1/ingest/bad%20name/0001.jsonl", "/v1/ingest/p/0001.txt"):
                r = client.post(bad, content=b"{}\n", headers={**AUTH, "X-Base-Offset": "0"})
                self.assertEqual(r.status_code, 400, bad)
            self.assertEqual(schedule.call_count, 2)
            self.assertEqual(schedule.call_args[0][0], "alice")
        with open(os.path.join(self.root, "projects/-Users-alice-proj/0001.jsonl"), "rb") as f:
            self.assertEqual(f.read(), b'{"a":1}\n{"b":2}\n')
        self.assertEqual(client.get("/v1/files", headers=AUTH).json(),
                         {"-Users-alice-proj/0001.jsonl": 16})
        self.assertEqual(client.post("/v1/ingest/p/s.jsonl", content=b"{}\n",
                                     headers={"X-Base-Offset": "0"}).status_code, 401)

    def test_put_output_replaces_the_file_and_shows_up_in_the_list(self):
        r = client.put("/v1/outputs/work-timeline/2026-10-15.md", content=b"v1\n", headers=AUTH)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), {"size": 3})
        r = client.put("/v1/outputs/work-timeline/2026-10-15.md", content=b"version 2\n",
                       headers=AUTH)
        self.assertEqual(r.json(), {"size": 10})
        r = client.put("/v1/outputs/state.json", content=b'{"last_processed_epoch": 1}',
                       headers=AUTH)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(client.put("/v1/outputs/projects/x/y.jsonl", content=b"x",
                                    headers=AUTH).status_code, 400)
        self.assertEqual(client.put("/v1/outputs/work-timeline/x.md", content=b"x").status_code, 401)
        files = client.get("/v1/outputs", headers=AUTH).json()["files"]
        self.assertEqual(files, [{"path": "work-timeline/2026-10-15.md", "size": 10,
                                  "sha256": sha(b"version 2\n")}])
        self.assertEqual(client.get("/v1/outputs/work-timeline/2026-10-15.md",
                                    headers=AUTH).content, b"version 2\n")
        with open(os.path.join(self.root, "state.json"), "rb") as f:
            self.assertEqual(json.load(f), {"last_processed_epoch": 1})

    def test_status_reports_files_and_last_build(self):
        self.write("projects/-Users-alice-proj/0001.jsonl", b"{}\n")
        server.scheduler.last_status.pop("alice", None)
        r = client.get("/v1/status", headers=AUTH)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), {"tenant": "alice", "files": 1, "last_build": None})
        with mock.patch.object(build, "run_build", lambda ctx, cap: dict(OK_STATUS)):
            self.assertEqual(client.post("/v1/build", headers=AUTH).status_code, 200)
        last = client.get("/v1/status", headers=AUTH).json()["last_build"]
        self.assertEqual({k: last[k] for k in OK_STATUS}, OK_STATUS)
        self.assertIn("at", last)
        self.assertEqual(client.get("/v1/status").status_code, 401)

    def test_mcp_mount_still_requires_a_token(self):
        self.assertEqual(client.post("/mcp/", json={}).status_code, 401)


if __name__ == "__main__":
    unittest.main()
