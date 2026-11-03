# -*- coding: utf-8 -*-
"""Machine registry: X-Recall-Machine on ingest, PUT /v1/machines/{id},
claim, GET /v1/machines, GET /v1/raw, machine_label lookup, and the cold
restore of machines.json through moto."""
import os
import json
import logging
import tempfile
import unittest
from unittest import mock

_IMPORT_ROOT = tempfile.TemporaryDirectory()
os.environ["RECALL_DATA_ROOT"] = _IMPORT_ROOT.name
for _var in ("RECALL_R2_BUCKET", "RECALL_SEED_TENANT", "RECALL_TENANTS_DB",
             "RECALL_TENANTS_FILE"):
    os.environ.pop(_var, None)

from fastapi.testclient import TestClient  # noqa: E402
from moto.server import ThreadedMotoServer  # noqa: E402

from recall_pipeline import machines  # noqa: E402
from recall_pipeline.context import TenantContext  # noqa: E402
from recall_server import app as server  # noqa: E402
from recall_server.r2 import R2Config, R2Sync  # noqa: E402
from recall_server.tenants import TenantStore  # noqa: E402

TOKEN = "rcl_test_token"
AUTH = {"Authorization": "Bearer " + TOKEN}
BUCKET = "recall-machines-test"
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("werkzeug").setLevel(logging.ERROR)

client = None
_moto = None
_endpoint = None


def make_r2():
    return R2Sync(R2Config(bucket=BUCKET, endpoint_url=_endpoint,
                           access_key="test", secret_key="test"))


def setUpModule():
    global client, _moto, _endpoint
    # No `with`: the lifespan (MCP session manager) may start once per process.
    client = TestClient(server.app)
    _moto = ThreadedMotoServer(ip_address="127.0.0.1", port=0, verbose=False)
    _moto.start()
    _endpoint = "http://%s:%d" % _moto.get_host_and_port()
    make_r2()._s3.create_bucket(
        Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": "auto"})


def tearDownModule():
    _moto.stop()


def line(role, ts, text, **extra):
    rec = {"type": role, "timestamp": ts, "message": {"content": text}}
    rec.update(extra)
    return json.dumps(rec) + "\n"


class MachinesTestCase(unittest.TestCase):
    r2 = None

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for target, attr, value in ((server.cfg, "data_root", tmp.name),
                                    (server, "store", TenantStore(os.path.join(tmp.name, "tenants.db"))),
                                    (server, "r2", self.r2),
                                    (server.scheduler, "after_build", None),
                                    (server.scheduler, "schedule", lambda *a, **k: None)):
            p = mock.patch.object(target, attr, value)
            p.start()
            self.addCleanup(p.stop)
        server.store.add_with_token("alice", TOKEN, tz="Asia/Seoul")
        self.ctx = TenantContext(data_root=os.path.join(tmp.name, "alice"))

    def ingest(self, project, name, data=b'{"type":"user"}\n', offset=0, machine=None):
        headers = dict(AUTH, **{"X-Base-Offset": str(offset)})
        if machine is not None:
            headers["X-Recall-Machine"] = machine
        return client.post("/v1/ingest/%s/%s" % (project, name), content=data, headers=headers)

    def registry(self):
        with open(self.ctx.machines_file, encoding="utf-8") as f:
            return json.load(f)


class IngestHeaderTest(MachinesTestCase):
    def test_header_is_recorded(self):
        self.assertEqual(self.ingest("-p", "a.jsonl", machine="abc123def456").status_code, 200)
        self.assertEqual(self.registry()["files"], {"-p/a.jsonl": "abc123def456"})

    def test_invalid_header_is_400_and_nothing_is_stored(self):
        for bad in ("bad id", "a/b", "x" * 65):
            self.assertEqual(self.ingest("-p", "a.jsonl", machine=bad).status_code, 400, bad)
        self.assertFalse(os.path.exists(os.path.join(self.ctx.projects_dir, "-p", "a.jsonl")))
        self.assertFalse(os.path.exists(self.ctx.machines_file))

    def test_absent_header_keeps_existing_mapping(self):
        self.ingest("-p", "a.jsonl", data=b"x\n", machine="m1")
        self.assertEqual(self.ingest("-p", "a.jsonl", data=b"y\n", offset=2).status_code, 200)
        self.assertEqual(self.registry()["files"], {"-p/a.jsonl": "m1"})

    def test_failed_ingest_does_not_record(self):
        self.assertEqual(self.ingest("-p", "a.jsonl", offset=5, machine="m1").status_code, 409)
        self.assertFalse(os.path.exists(self.ctx.machines_file))


class LabelAndClaimTest(MachinesTestCase):
    def test_non_ascii_label_round_trips_and_is_stripped(self):
        r = client.put("/v1/machines/m1", json={"label": "  박준하의 Mac mini "}, headers=AUTH)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), {"id": "m1", "label": "박준하의 Mac mini"})
        self.assertEqual(client.get("/v1/machines", headers=AUTH).json()["labels"],
                         {"m1": "박준하의 Mac mini"})
        with open(self.ctx.machines_file, encoding="utf-8") as f:
            self.assertIn("박준하의", f.read())

    def test_bad_label_or_id_is_400(self):
        for label in ("", "   ", "x" * 65):
            r = client.put("/v1/machines/m1", json={"label": label}, headers=AUTH)
            self.assertEqual(r.status_code, 400, label)
        for bad_id in ("bad id", "abc%0A"):
            self.assertEqual(client.put("/v1/machines/" + bad_id, json={"label": "a"},
                                        headers=AUTH).status_code, 400, bad_id)
        self.assertFalse(machines.valid_id("abc\n"))

    def test_claim_fills_only_unmapped_existing_files(self):
        self.ingest("-p", "mapped.jsonl", machine="other")
        self.ingest("-p", "free.jsonl")
        r = client.post("/v1/machines/m1/claim", headers=AUTH, json={
            "files": ["-p/mapped.jsonl", "-p/free.jsonl", "-p/missing.jsonl", "../x/y.jsonl", "bad"]})
        self.assertEqual(r.json(), {"claimed": 1, "skipped": 4})
        self.assertEqual(self.registry()["files"],
                         {"-p/mapped.jsonl": "other", "-p/free.jsonl": "m1"})

    def test_claim_limit_and_counts(self):
        r = client.post("/v1/machines/m1/claim", headers=AUTH,
                        json={"files": ["-p/%d.jsonl" % i for i in range(5001)]})
        self.assertEqual(r.status_code, 400)
        self.ingest("-p", "a.jsonl", machine="m1")
        self.ingest("-p", "b.jsonl", machine="m1")
        self.ingest("-p", "c.jsonl", machine="m2")
        self.assertEqual(client.get("/v1/machines", headers=AUTH).json()["counts"],
                         {"m1": 2, "m2": 1})

    def test_endpoints_require_auth(self):
        self.assertEqual(client.get("/v1/machines").status_code, 401)
        self.assertEqual(client.get("/v1/raw?q=a").status_code, 401)


class MachineLabelTest(MachinesTestCase):
    def test_lookup_prefers_label_then_id_then_none(self):
        machines.record_file(self.ctx, "-p/a.jsonl", "m1")
        machines.record_file(self.ctx, "-p/b.jsonl", "m2")
        machines.set_label(self.ctx, "m1", "MacBook")
        self.assertEqual(machines.machine_label(self.ctx, "-p/a.jsonl"), "MacBook")
        self.assertEqual(machines.machine_label(self.ctx, "projects/-p/a.jsonl"), "MacBook")
        self.assertEqual(machines.machine_label(self.ctx, "-p/b.jsonl"), "m2")
        self.assertIsNone(machines.machine_label(self.ctx, "-p/c.jsonl"))

    def test_missing_or_corrupt_file_reads_as_unknown(self):
        self.assertIsNone(machines.machine_label(self.ctx, "-p/a.jsonl"))
        os.makedirs(self.ctx.data_root)
        with open(self.ctx.machines_file, "w") as f:
            f.write("{not json")
        self.assertIsNone(machines.machine_label(self.ctx, "-p/a.jsonl"))


class RawApiTest(MachinesTestCase):
    def put_session(self, project, sid, text, machine=None):
        data = (line("user", "2026-10-15T01:00:00Z", text, cwd="/Users/x/proj")
                + line("assistant", "2026-10-16T01:00:00Z", text + " reply")).encode()
        self.assertEqual(self.ingest(project, sid + ".jsonl", data=data, machine=machine).status_code, 200)

    def test_hits_are_newest_first_with_machine_fields(self):
        machines.set_label(self.ctx, "m1", "박준하의 Mac mini")
        self.put_session("-p", "s1", "needle one", machine="m1")
        self.put_session("-p", "s2", "needle two")
        r = client.get("/v1/raw", params={"q": "needle"}, headers=AUTH)
        self.assertEqual(r.status_code, 200)
        hits = r.json()["hits"]
        self.assertEqual(len(hits), 4)
        self.assertEqual([h["ts"] for h in hits], sorted((h["ts"] for h in hits), reverse=True))
        self.assertEqual(hits[0]["ts"], "2026-10-16T10:00:00+09:00")
        by_sid = {h["sid"]: h for h in hits}
        self.assertEqual(by_sid["s1"]["machine"], "박준하의 Mac mini")
        self.assertEqual(by_sid["s1"]["machine_id"], "m1")
        self.assertEqual(by_sid["s1"]["relpath"], "-p/s1.jsonl")
        self.assertEqual(by_sid["s1"]["project"], "proj")
        self.assertIsNone(by_sid["s2"]["machine"])
        self.assertIsNone(by_sid["s2"]["machine_id"])
        self.assertEqual({h["role"] for h in hits}, {"user", "assistant"})

    def test_filters_limit_internal_sessions_and_errors(self):
        self.put_session("-p", "s1", "needle alpha")
        self.put_session("-p", "internal", "[work-timeline-internal] needle alpha")
        def get(**p):
            return client.get("/v1/raw", params=p, headers=AUTH)

        self.assertEqual({h["sid"] for h in get(q="needle").json()["hits"]}, {"s1"})
        self.assertEqual(len(get(q="needle", limit=1).json()["hits"]), 1)
        self.assertEqual(len(get(q="needle", since="2026-10-16").json()["hits"]), 1)
        self.assertEqual(len(get(q="needle", until="2026-10-15").json()["hits"]), 1)
        self.assertEqual(get(q="needle", project="nomatch").json()["hits"], [])
        self.assertEqual(get(q="needle alpha missing").json()["hits"], [])
        self.assertEqual(get(q="").status_code, 400)
        self.assertEqual(get(q="needle", since="oops").status_code, 400)

    def test_snippet_is_capped(self):
        self.put_session("-p", "s1", "needle " + "word " * 200)
        for h in client.get("/v1/raw", params={"q": "needle"}, headers=AUTH).json()["hits"]:
            self.assertLessEqual(len(h["snippet"]), 400)


class R2Test(MachinesTestCase):
    def setUp(self):
        self.r2 = make_r2()
        self.r2.delete_tenant("alice")
        super().setUp()
        self.addCleanup(self.r2.delete_tenant, "alice")

    def remote_json(self):
        body = self.r2._s3.get_object(Bucket=BUCKET, Key="tenants/alice/machines.json")["Body"]
        return json.loads(body.read().decode("utf-8"))

    def test_changes_are_pushed_immediately_and_survive_a_cold_restore(self):
        warm = mock.patch.object(server, "_ensure_warm", mock.AsyncMock())
        warm.start()
        self.addCleanup(warm.stop)
        self.ingest("-p", "a.jsonl", machine="m1")
        client.put("/v1/machines/m1", json={"label": "박준하의 Mac mini"}, headers=AUTH)
        self.assertEqual(self.remote_json(), {"labels": {"m1": "박준하의 Mac mini"},
                                              "files": {"-p/a.jsonl": "m1"}})

        restored = TenantContext(data_root=os.path.join(self.ctx.data_root, "..", "restored"))
        self.r2.pull_tenant("alice", restored)
        self.assertEqual(machines.machine_label(restored, "-p/a.jsonl"), "박준하의 Mac mini")

    def test_transcript_reaches_r2_before_the_machines_push(self):
        warm = mock.patch.object(server, "_ensure_warm", mock.AsyncMock())
        warm.start()
        self.addCleanup(warm.stop)

        def failing_push():
            raise OSError("r2 down")

        with mock.patch.object(server, "_machines_pusher", lambda tenant: failing_push), \
                self.assertRaises(OSError):
            self.ingest("-p", "a.jsonl", machine="m1")
        body = self.r2._s3.get_object(Bucket=BUCKET, Key="tenants/alice/projects/-p/a.jsonl")["Body"]
        self.assertEqual(body.read(), b'{"type":"user"}\n')

    def test_machines_json_is_in_the_output_push_list(self):
        machines.record_file(self.ctx, "-p/a.jsonl", "m1")
        self.r2.push_outputs("alice", self.ctx)
        self.assertEqual(self.remote_json()["files"], {"-p/a.jsonl": "m1"})


if __name__ == "__main__":
    unittest.main()
