import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4
from zipfile import ZipFile

import jwt
import pytest
from azure.mgmt.appcontainers.models import Container, JobTemplate
from azure.storage.blob import BlobServiceClient
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator
from pymongo import MongoClient
from reporting_system_supervisor.graph import Supervisor
from reporting_system_supervisor.manifest import normalize
from reporting_system_supervisor.store import digest

from reporting_system_api.app import create_app
from reporting_system_api.auth import Access
from reporting_system_api.catalog import FORMATS, Catalog, edition_id
from reporting_system_api.commands import Commands
from reporting_system_api.runtime import Launcher, Manifests

TENANT = "aa000000-0000-0000-0000-000000000001"
AUD = "aa000000-0000-0000-0000-000000000002"
P = "/api/v1"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
REQUEST = {
    "kind": "half_year",
    "period": {"from_month": "2026-01", "through_month": "2026-06"},
    "comparison": {"from_month": "2025-01", "through_month": "2025-06"},
}
READER = "Reports.Read"
OPERATOR = "Reports.Generate"
SPEC = json.loads(Path("contracts/v1/openapi.json").read_text())


def headers(role=OPERATOR, key="op1", signing_key=KEY, **overrides):
    now = int(time.time())
    claims = {
        "tid": TENANT,
        "iss": f"https://login.microsoftonline.com/{TENANT}/v2.0",
        "aud": AUD,
        "ver": "2.0",
        "exp": now + 300,
        "nbf": now - 5,
        "roles": [role],
        "oid": "board-user",
        "scp": "access_as_user",
    } | overrides
    if overrides.get("idtyp") == "app" and "scp" not in overrides:
        claims.pop("scp")
    return {"Authorization": "Bearer " + jwt.encode(claims, signing_key, algorithm="RS256"), "Idempotency-Key": key}


def validate(name, data):
    Draft202012Validator({"$ref": "#/components/schemas/" + name, "components": SPEC["components"]}).validate(data)


@pytest.fixture
def env():
    if not os.getenv("RS_MONGO") or not os.getenv("RS_BLOB"):
        pytest.skip("MongoDB replica set and Blob emulator required")
    name = "rs" + uuid4().hex
    with (
        MongoClient(os.environ["RS_MONGO"]) as mongo,
        BlobServiceClient.from_connection_string(os.environ["RS_BLOB"], api_version="2023-11-03") as service,
    ):
        db = mongo[name]
        blobs = service.create_container(name)
        access = Access(TENANT, AUD)
        access.keys = Mock()
        access.keys.get_signing_key_from_jwt.return_value = SimpleNamespace(key=KEY.public_key())
        launch = Mock()
        commands = Commands(db, Manifests(blobs), launch)
        catalog = Catalog(db.report_runs, blobs)

        @contextmanager
        def resources():
            yield access, commands, catalog

        try:
            with TestClient(create_app(resources)) as api:
                yield SimpleNamespace(api=api, db=db, blobs=blobs, commands=commands, launch=launch)
        finally:
            blobs.delete_container()
            mongo.drop_database(name)


def inputs(env, missing=False, legacy=False):
    archive = Path(os.environ["RS_REFERENCE_ARCHIVE"])
    with ZipFile(archive) as z:
        catalog = json.loads(z.read("manifests/complete.json"))

    def pin(name):
        return {"blob": name, "version_id": "reference-v1"}

    spec = {
        **REQUEST,
        "products": pin(catalog["products"]),
        **{d: [pin(p) for p in catalog["workbooks"] if p.startswith(d.title() + "/")] for d in ("sales", "production")},
    }
    hr_archive = archive.parents[2] / "hr/v1/fixtures/h1-hr-reference.zip"
    if not legacy:
        with ZipFile(hr_archive) as z:
            spec.update(schema_version=2, hr=[pin(name) for name in z.namelist()])
    original = {**spec, "hr": [p for p in spec["hr"] if "2026-06" not in p["blob"]]} if missing else spec
    key = "manifests/half_year/2026-01_2026-06_2025-01_2025-06.json"
    env.blobs.upload_blob(key, json.dumps(original).encode(), overwrite=True)
    fixed = digest(normalize(spec))
    env.blobs.upload_blob(f"manifests/by-sha256/{fixed}.json", json.dumps(spec).encode(), overwrite=True)

    def read(name, version):
        assert version == "reference-v1"
        with ZipFile(hr_archive if name.startswith("HR/") else archive) as z:
            return z.read(name)

    return fixed, read


def post(env, key="op1"):
    return env.api.post(P + "/runs", json=REQUEST, headers=headers(key=key))


def test_launch_failure_restarts_and_offline_downloads(env):
    _, read = inputs(env)
    with ThreadPoolExecutor(4) as pool:
        replies = list(pool.map(lambda _: post(env), range(4)))
    assert all(r.status_code == 202 for r in replies)
    assert len({r.headers["Location"] for r in replies}) == 1
    reply = replies[0]
    validate("Run", reply.json())
    rid = reply.json()["run_id"]
    assert reply.json()["status"] == "queued" and env.db.api_commands.count_documents({}) == 1
    changed = {**REQUEST, "kind": "annual"}
    assert env.api.post(P + "/runs", json=changed, headers=headers()).status_code == 409
    env.launch.side_effect = TimeoutError("Azure launch unavailable")
    assert env.commands.dispatch_one()
    assert env.db.api_commands.find_one()["active"] and env.db.report_runs.count_documents({}) == 1
    assert post(env).json()["run_id"] == rid
    env.db.api_commands.update_one({}, {"$set": {"due": datetime.now(UTC) - timedelta(seconds=1)}})

    def local_job(run_id):
        assert (
            Supervisor(env.commands.store, read, env.blobs, lambda q, fs: {"index": 1, "finding": fs[0]}).run(run_id)
            == "published"
        )

        raise TimeoutError("Lost acknowledgment after the job published")

    restarted = Commands(env.db, Manifests(env.blobs), local_job)
    assert restarted.dispatch_one()
    assert env.db.api_commands.find_one()["active"]
    env.db.api_commands.update_one({}, {"$set": {"due": datetime.now(UTC) - timedelta(seconds=1)}})
    restarted.launch = Mock(side_effect=AssertionError("Already published"))
    assert restarted.dispatch_one() and not restarted.dispatch_one()
    restarted.launch.assert_not_called()
    assert env.db.api_commands.find_one()["active"] is False
    assert env.api.get(reply.headers["Location"], headers=headers()).json()["status"] == "published"
    result = env.api.get(P + "/editions?latest=true", headers=headers(READER))
    validate("Catalog", result.json())
    (edition,) = result.json()["editions"]
    published = env.db.report_runs.find_one({"_id": rid})["published"]
    for ext in FORMATS:
        response = env.api.get(edition[ext]["download_path"], headers=headers(READER))
        assert response.status_code == 200 and response.headers["content-type"] == FORMATS[ext]
        assert response.headers["content-disposition"].startswith("attachment;")
        assert sha256(response.content).hexdigest() == published[ext]["sha256"]
    assert env.launch.call_count == 1
    assert env.db.report_runs.find_one({"_id": rid})["packages"]["hr-analyst"]["version"] == "0.1.0"


def test_blocked_resume_with_corrected_pins(env):
    fixed, read = inputs(env, missing=True)
    reply = post(env)
    rid = reply.json()["run_id"]
    sup = Supervisor(env.commands.store, read, env.blobs, lambda q, fs: {"index": 0, "finding": None})
    env.launch.side_effect = sup.run
    env.commands.dispatch_one()
    status = env.api.get(reply.headers["Location"], headers=headers())
    assert status.json()["status"] == "blocked" and "2026-06" in status.json()["reason"]
    url = f"{P}/runs/{rid}/resume"
    body = {"expected_manifest": status.headers["X-Manifest-Hash"], "replacement_manifest": fixed}
    assert (
        env.api.post(url, json={**body, "expected_manifest": "stale"}, headers=headers(key="stale")).status_code == 409
    )
    assert (
        env.api.post(url, json={**body, "replacement_manifest": None}, headers=headers(key="unchanged")).status_code
        == 409
    )
    assert env.api.post(url, json=body, headers=headers(key="correct")).status_code == 202
    assert env.api.post(url, json=body, headers=headers(key="correct")).status_code == 202
    assert env.commands.dispatch_one()
    assert env.api.post(url, json=body, headers=headers(key="correct")).json()["status"] == "published"
    assert env.db.report_runs.find_one({"_id": rid})["revision"] == 2
    assert env.api.post(url, json=body, headers=headers(key="after")).status_code == 409


def test_catalog_latest_history_filters_and_partial_editions(env):
    def insert(rid, kind, month, revision, status="published", partial=False):
        name = "Board"
        edition = {
            "run_id": rid,
            "name": name,
            "period_type": kind,
            "period": {"from_month": month, "through_month": month},
            "revision": revision,
            **{ext: {"blob": f"editions/{name}/r{revision}/report.{ext}", "sha256": "a" * 64} for ext in FORMATS},
        }
        if partial:
            del edition["pptx"]
        env.db.report_runs.insert_one(
            {"_id": rid, "edition": rid, "reserved_revisions": [revision], "status": status, "published": edition}
        )

    insert("a", "quarter", "2026-03", 2)
    insert("b", "quarter", "2026-06", 1)
    insert("c", "quarter", "2026-06", 2)
    insert("d", "annual", "2025-12", 1)
    insert("bad", "annual", "2026-12", 4, "failed")
    insert("part", "annual", "2026-12", 3, partial=True)

    def ids(q):
        return [r["edition_id"] for r in env.api.get(P + "/editions" + q, headers=headers(READER)).json()["editions"]]

    assert ids("") == list(map(edition_id, ["c", "b", "a", "d"]))
    assert ids("?latest=true") == list(map(edition_id, ["c", "d"]))
    assert ids("?period_type=quarter&latest=true") == [edition_id("c")]
    for rid in ("bad", "missing", "part"):
        assert env.api.get(f"{P}/editions/{edition_id(rid)}/files/xlsx", headers=headers(READER)).status_code == 404


def test_roles_and_tokens(env):
    for method, path, body, role in [
        ("POST", "/runs", REQUEST, OPERATOR),
        ("GET", "/runs/missing", None, OPERATOR),
        ("POST", "/runs/missing/resume", {"expected_manifest": "old", "replacement_manifest": None}, OPERATOR),
        ("GET", "/editions", None, READER),
        ("GET", "/editions/YQ/files/xlsx", None, READER),
    ]:
        assert env.api.request(method, P + path, json=body).status_code == 401
        assert (
            env.api.request(
                method, P + path, json=body, headers=headers(READER if role == OPERATOR else OPERATOR)
            ).status_code
            == 403
        )
    assert env.api.get(P + "/editions", headers=headers(READER, idtyp="app")).status_code == 200
    foreign = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    assert env.api.get(P + "/editions", headers=headers(READER, signing_key=foreign)).status_code == 401
    for changes in ({"aud": TENANT}, {"exp": 1}, {"iss": "other"}, {"scp": None}, {"tid": AUD}):
        assert env.api.get(P + "/editions", headers=headers(READER, **changes)).status_code == 401
    assert env.api.get(P + "/editions", headers=headers(READER, scp="other")).status_code == 403
    assert env.api.get(P + "/runs/missing", headers=headers()).status_code == 404
    assert (
        env.api.post(
            P + "/runs",
            headers=headers(),
            json={**REQUEST, "period": {"from_month": "2026-06", "through_month": "2026-01"}},
        ).status_code
        == 422
    )


def test_job_override_preserves_template_and_passes_run_id():
    jobs = Mock()
    jobs.get.return_value = SimpleNamespace(
        template=JobTemplate(
            containers=[
                Container(name="supervisor", image="my-image", env=[{"name": "SETTING", "value": "keep"}]),
                Container(name="sidecar", image="other"),
            ]
        )
    )
    Launcher(jobs, "rg", "job", "supervisor")("run-123")
    template = jobs.begin_start.call_args.kwargs["template"]
    worker, sidecar = template.containers
    assert worker.command == ["report-supervisor"] and worker.args == ["resume", "run-123"]
    assert worker.env[0].value == "keep" and sidecar.image == "other"


def test_resume_cannot_launch_a_run_that_changed_after_admission(env):
    inputs(env)
    first = post(env)
    rid = first.json()["run_id"]
    env.commands.dispatch_one()
    env.db.report_runs.update_one({"_id": rid}, {"$set": {"status": "failed"}})
    body = {"expected_manifest": first.headers["X-Manifest-Hash"], "replacement_manifest": None}
    path = f"{P}/runs/{rid}/resume"
    assert env.api.post(path, json=body, headers=headers(key="retry")).status_code == 202
    env.db.report_runs.update_one({"_id": rid}, {"$set": {"manifest_hash": "changed-outside-api", "status": "failed"}})
    env.launch.reset_mock()
    env.commands.dispatch_one()
    env.launch.assert_not_called()
    assert env.api.post(path, json=body, headers=headers(key="retry")).status_code == 409


def test_new_submissions_require_hr_while_existing_legacy_commands_can_resume(env):
    legacy_digest, _ = inputs(env, legacy=True)
    reply = post(env)
    assert reply.status_code == 422
    assert env.db.api_commands.count_documents({}) == 0
    original = Manifests(env.blobs)(REQUEST, None)
    row = env.commands.store.start("legacy-run", "H1-legacy", 1, original)
    env.db.report_runs.update_one({"_id": row["_id"]}, {"$set": {"status": "failed"}})
    fixed, _ = inputs(env)
    url = P + "/runs/legacy-run/resume"
    body = {"expected_manifest": legacy_digest, "replacement_manifest": fixed}
    assert env.api.post(url, json=body, headers=headers(key="upgrade")).status_code == 422
    assert (
        env.api.post(url, json={**body, "replacement_manifest": None}, headers=headers(key="resume")).status_code == 202
    )
    assert env.commands.dispatch_one()
    assert env.db.report_runs.find_one({"_id": row["_id"]})["packages"] == row["packages"]
