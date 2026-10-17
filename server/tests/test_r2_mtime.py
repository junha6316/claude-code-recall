# -*- coding: utf-8 -*-
"""R2 persistence against moto's S3 server: cold-pull mtimes follow
LastModified, daily_state.json is pushed, and single-object delete (also via
DELETE /v1/outputs on a cold tenant).

moto runs as a local HTTP server, so R2Sync talks to it through a custom
endpoint_url exactly as it talks to R2.
"""
import os
import time
import logging
import tempfile
import unittest
from datetime import datetime
from unittest import mock

# app.py opens a tenant DB under RECALL_DATA_ROOT at import time: point it at
# a temp dir and keep R2 and env-seeded tenants off before importing it.
_IMPORT_ROOT = tempfile.TemporaryDirectory()
os.environ["RECALL_DATA_ROOT"] = _IMPORT_ROOT.name
for _var in ("RECALL_R2_BUCKET", "RECALL_SEED_TENANT", "RECALL_TENANTS_DB",
             "RECALL_TENANTS_FILE"):
    os.environ.pop(_var, None)

from fastapi.testclient import TestClient  # noqa: E402
from moto.server import ThreadedMotoServer  # noqa: E402

from recall_pipeline.context import TenantContext  # noqa: E402
from recall_server import app as server  # noqa: E402
from recall_server.r2 import R2Config, R2Sync  # noqa: E402
from recall_server.tenants import TenantStore  # noqa: E402

BUCKET = "recall-test"
logging.getLogger("werkzeug").setLevel(logging.ERROR)   # moto's per-request log
logging.getLogger("httpx").setLevel(logging.WARNING)

_moto = None
_endpoint = None


def setUpModule():
    global _moto, _endpoint
    _moto = ThreadedMotoServer(ip_address="127.0.0.1", port=0, verbose=False)
    _moto.start()
    _endpoint = "http://%s:%d" % _moto.get_host_and_port()
    make_r2()._s3.create_bucket(
        Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": "auto"})


def tearDownModule():
    _moto.stop()


def make_r2():
    return R2Sync(R2Config(bucket=BUCKET, endpoint_url=_endpoint,
                           access_key="test", secret_key="test"))


# Pushed at distinct past instants (naive UTC, as moto stores them).
SEED = {
    "projects/-Users-bob-proj/0001.jsonl": (b'{"type":"user"}\n', datetime(2026, 7, 1, 9, 30, 5)),
    "work-timeline/2026-07-01.md": ("# 2026-07-01\n- 작업\n".encode("utf-8"),
                                    datetime(2026, 7, 2, 0, 0, 0)),
    "work-timeline/threads/_registry.json": (b"{}", datetime(2026, 7, 3, 12, 0, 59)),
    "work-timeline/threads/old-thread.md": (b"# old\n", datetime(2026, 7, 4, 1, 2, 3)),
    "state.json": (b'{"last_processed_epoch": 1}', datetime(2026, 7, 5, 23, 59, 59)),
}


class R2Case(unittest.TestCase):
    tenant = None   # set per test class: each uses its own R2 prefix

    def setUp(self):
        self.r2 = make_r2()
        self.r2.delete_tenant(self.tenant)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name

    def seed(self):
        """Push SEED through R2Sync.push_file with moto's clock set back."""
        src = TenantContext(data_root=os.path.join(self.tmp, "source"))
        for relpath, (data, when) in SEED.items():
            path = os.path.join(src.data_root, relpath)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "wb") as f:
                f.write(data)
            with mock.patch("moto.s3.models.utcnow", return_value=when):
                self.r2.push_file(self.tenant, src, relpath)

    def remote(self):
        """{relpath: LastModified} of the tenant's objects."""
        resp = self.r2._s3.list_objects_v2(Bucket=BUCKET, Prefix="tenants/%s/" % self.tenant)
        return {self.r2._rel(self.tenant, o["Key"]): o["LastModified"]
                for o in resp.get("Contents", [])}


class ColdPullTest(R2Case):
    tenant = "bob"

    def test_cold_pull_sets_each_file_mtime_to_its_last_modified(self):
        self.seed()
        remote = self.remote()
        self.assertEqual(sorted(remote), sorted(SEED))
        ctx = TenantContext(data_root=os.path.join(self.tmp, "restored"))
        self.assertTrue(self.r2.is_cold(ctx))

        self.assertEqual(self.r2.pull_tenant(self.tenant, ctx), len(SEED))

        self.assertFalse(self.r2.is_cold(ctx))
        for relpath, (data, _when) in SEED.items():
            path = os.path.join(ctx.data_root, relpath)
            with open(path, "rb") as f:
                self.assertEqual(f.read(), data, relpath)
            mtime = os.path.getmtime(path)
            self.assertAlmostEqual(mtime, remote[relpath].timestamp(), delta=1, msg=relpath)
            # Months old, so not the download time.
            self.assertLess(mtime, time.time() - 30 * 86400, relpath)


class PushAndDeleteTest(R2Case):
    tenant = "carol"

    def test_push_outputs_includes_daily_state(self):
        ctx = TenantContext(data_root=os.path.join(self.tmp, "carol"))
        for relpath, data in (("work-timeline/2026-10-15.md", b"day\n"),
                              ("state.json", b"{}"),
                              ("daily_state.json", b'{"last_daily": "2026-10-15"}')):
            path = os.path.join(ctx.data_root, relpath)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "wb") as f:
                f.write(data)
        self.r2.push_outputs(self.tenant, ctx)
        self.assertEqual(sorted(self.remote()), ["daily_state.json", "state.json",
                                                 "work-timeline/2026-10-15.md"])
        body = self.r2._s3.get_object(Bucket=BUCKET, Key="tenants/carol/daily_state.json")["Body"]
        self.assertEqual(body.read(), b'{"last_daily": "2026-10-15"}')

    def test_delete_file_removes_only_that_key_and_tolerates_a_missing_one(self):
        self.seed()
        self.r2.delete_file(self.tenant, "work-timeline/threads/old-thread.md")
        self.r2.delete_file(self.tenant, "work-timeline/threads/never-existed.md")
        self.assertEqual(sorted(self.remote()),
                         sorted(p for p in SEED if p != "work-timeline/threads/old-thread.md"))


class DeleteEndpointTest(R2Case):
    """DELETE /v1/outputs on a cold tenant: the request restores the tenant
    from R2 first, then deletes the file locally and in R2."""
    tenant = "dave"

    def setUp(self):
        super().setUp()
        for target, attr, value in (
                (server.cfg, "data_root", self.tmp),
                (server, "store", TenantStore(os.path.join(self.tmp, "tenants.db"))),
                (server, "r2", self.r2)):
            p = mock.patch.object(target, attr, value)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.dict(server._pull_tasks, clear=True)
        p.start()
        self.addCleanup(p.stop)
        server.store.add_with_token(self.tenant, "rcl_dave", tz="Asia/Seoul")
        # No `with`: the app lifespan (MCP session manager) is not needed here.
        self.client = TestClient(server.app)
        self.auth = {"Authorization": "Bearer rcl_dave"}

    def test_delete_restores_cold_tenant_then_removes_file_and_r2_key(self):
        self.seed()
        remote = self.remote()
        root = os.path.join(self.tmp, self.tenant)
        self.assertFalse(os.path.exists(root))   # cold: nothing on local disk

        r = self.client.delete("/v1/outputs/work-timeline/threads/old-thread.md",
                               headers=self.auth)
        self.assertEqual(r.status_code, 200)

        self.assertNotIn("work-timeline/threads/old-thread.md", self.remote())
        self.assertFalse(os.path.exists(os.path.join(root, "work-timeline/threads/old-thread.md")))
        for relpath in SEED:
            if relpath == "work-timeline/threads/old-thread.md":
                continue
            self.assertIn(relpath, self.remote())
            path = os.path.join(root, relpath)
            self.assertAlmostEqual(os.path.getmtime(path), remote[relpath].timestamp(),
                                   delta=1, msg=relpath)
        # Gone everywhere: a second delete is 404, and the list no longer has it.
        self.assertEqual(self.client.delete("/v1/outputs/work-timeline/threads/old-thread.md",
                                            headers=self.auth).status_code, 404)
        listed = [f["path"] for f in
                  self.client.get("/v1/outputs", headers=self.auth).json()["files"]]
        self.assertEqual(listed, ["work-timeline/2026-07-01.md",
                                  "work-timeline/threads/_registry.json"])


if __name__ == "__main__":
    unittest.main()
