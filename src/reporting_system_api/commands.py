"""Durable, idempotent API admission and at-least-once ACA Job launch."""

import logging
from datetime import UTC, datetime, timedelta
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError
from reporting_system_supervisor.manifest import normalize
from reporting_system_supervisor.store import Conflict, Store, digest

LOG = logging.getLogger(__name__)


class Missing(LookupError):
    pass


class InvalidInput(ValueError):
    pass


def correlation_id(run_id):
    try:
        return str(UUID(run_id))
    except ValueError:
        # Match the worker's opaque correlation ID for runs created by the original CLI.
        return str(uuid5(NAMESPACE_URL, "reporting-system/" + run_id))


def pending_status(run_id):
    return {"run_id": run_id, "status": "queued", "reason": None}


class Commands:
    def __init__(self, db, resolve, launch):
        self.store = Store(db)
        self.runs = self.store.runs
        self.queue = db["api_commands"]
        self.queue.create_index("run_id", unique=True, partialFilterExpression={"active": True})
        self.queue.create_index([("active", 1), ("due", 1)])
        self.resolve, self.launch = resolve, launch

    def status(self, run_id):
        op = self.queue.find_one({"run_id": run_id, "active": True}, {"action": 1, "manifest_hash": 1})
        row = self.runs.find_one({"_id": run_id}, {"status": 1, "reason": 1, "manifest_hash": 1})
        if row and (not op or row["status"] in ("running", "published")):
            return {"run_id": run_id, "status": row["status"], "reason": row.get("reason")}, row["manifest_hash"]
        if op:
            return pending_status(run_id), op["manifest_hash"]
        raise Missing("Unknown run")

    def read_manifest(self, spec, replacement):
        try:
            return normalize(self.resolve(spec, replacement))
        except ValueError as exc:
            raise InvalidInput(str(exc)) from exc

    def admit(self, actor, key, action, run_id, body):
        if not key.strip():
            raise InvalidInput("Idempotency-Key must be nonempty")
        op_id = digest([actor, key])
        signature = digest([action, run_id, body])

        def replay(existing):
            if existing["signature"] != signature:
                raise Conflict("Idempotency key already used for a different operation")
            if existing.get("conflict"):
                raise Conflict(existing["conflict"])
            return self.status(existing["run_id"])

        existing = self.queue.find_one({"_id": op_id})
        if existing:
            return replay(existing)

        manifest = None
        if action == "start":
            run_id = str(uuid4())
            manifest = self.read_manifest(body, None)
            if manifest.get("schema_version") != 2:
                raise InvalidInput("New runs require a version 2 input manifest with HR submissions")
            if any(manifest[k] != body[k] for k in ("kind", "period", "comparison")):
                raise InvalidInput("Input manifest belongs to a different reporting window")
        else:
            row = self.runs.find_one({"_id": run_id})
            if not row:
                if self.queue.find_one({"run_id": run_id, "active": True}):
                    raise Conflict("Run is already queued")
                raise Missing("Unknown run")
            if row["manifest_hash"] != body["expected_manifest"]:
                if winner := self.queue.find_one({"_id": op_id}):
                    return replay(winner)
                raise Conflict("Pinned inputs have changed")
            if body["replacement_manifest"] is not None:
                manifest = self.read_manifest(row["manifest"], body["replacement_manifest"])
                if manifest.get("schema_version") != row["manifest"].get("schema_version"):
                    raise InvalidInput("Changing manifest version requires a new run")
                if digest(manifest) != body["replacement_manifest"] or any(
                    manifest[k] != row["manifest"][k] for k in ("period", "comparison", "kind")
                ):
                    raise InvalidInput("Replacement does not match the requested digest and window")
                if digest(manifest) == body["expected_manifest"]:
                    raise Conflict("Replacement must change the pinned inputs")
        now = datetime.now(UTC)
        record = {
            "_id": op_id,
            "run_id": run_id,
            "signature": signature,
            "action": action,
            "active": True,
            "body": body,
            "manifest": manifest,
            "manifest_hash": digest(manifest) if manifest else body["expected_manifest"],
            "due": now,
            "attempts": 0,
        }

        def reserve(session):
            already = self.queue.find_one({"_id": op_id}, session=session)
            if already:
                if already["signature"] != signature:
                    raise Conflict("Idempotency key already used for a different operation")
                return already
            if action == "resume":
                statuses = ["failed", "blocked"] if manifest else ["failed", "running", "queued"]
                query = {
                    "_id": run_id,
                    "manifest_hash": body["expected_manifest"],
                    "status": {"$in": statuses},
                    "$or": [{"owner": {"$exists": False}}, {"expires": {"$lte": now}}],
                }
                # Touch the same run document as the supervisor so a concurrent worker conflicts with admission.
                update = {"$set": {"api_command": op_id}, "$unset": {"owner": "", "expires": ""}}
                if manifest is None:
                    update["$set"].update(status="queued", reason=None)
                if not self.runs.update_one(query, update, session=session).matched_count:
                    raise Conflict("Run is active, published, or requires corrected inputs")
            self.queue.insert_one(record.copy(), session=session)
            return record

        try:
            with self.runs.database.client.start_session() as session:
                accepted = session.with_transaction(reserve)
        except DuplicateKeyError as exc:
            winner = self.queue.find_one({"_id": op_id})
            if winner:
                return replay(winner)
            raise Conflict("Another command is pending for this run") from exc
        return replay(accepted)

    def prepare(self, op):
        run_id = op["run_id"]
        if op["action"] == "start":
            spec = op["manifest"]
            period = spec["period"]
            edition = f"{spec['kind']}-{period['from_month']}-{period['through_month']}"
            for _ in range(8):
                old = self.runs.find_one({"_id": run_id})
                if old:
                    return old
                latest = self.runs.find_one({"edition": edition}, sort=[("revision", -1)])
                try:
                    return self.store.start(run_id, edition, latest["revision"] + 1 if latest else 1, spec)
                except Conflict:
                    continue
            raise RuntimeError("Concurrent revision allocation; retry launch")
        current = self.runs.find_one({"_id": run_id})
        if current is None:
            raise Conflict("Run disappeared before dispatch")
        if op["manifest"] is not None:
            if current["manifest_hash"] == op["manifest_hash"]:
                return current
            return self.store.replace(run_id, op["body"]["expected_manifest"], op["manifest"])
        if current["manifest_hash"] != op["body"]["expected_manifest"]:
            raise Conflict("Pinned inputs changed before dispatch")
        return current

    def dispatch_one(self):
        now = datetime.now(UTC)
        token = str(uuid4())
        op = self.queue.find_one_and_update(
            {"active": True, "due": {"$lte": now}},
            {"$set": {"token": token, "due": now + timedelta(minutes=3)}, "$inc": {"attempts": 1}},
            sort=[("due", 1)],
            return_document=ReturnDocument.AFTER,
        )
        if not op:
            return False
        owner = {"_id": op["_id"], "token": token, "active": True}
        try:
            run = self.prepare(op)
            if run["status"] != "published":
                self.launch(op["run_id"])
        except Exception as exc:
            if isinstance(exc, Conflict) and op["action"] == "resume":
                current = self.runs.find_one({"_id": op["run_id"]}, {"manifest_hash": 1, "status": 1})
                if (
                    current is None
                    or current["status"] == "published"
                    or current["manifest_hash"] not in (op["body"]["expected_manifest"], op["manifest_hash"])
                ):
                    self.queue.update_one(
                        owner,
                        {"$set": {"active": False, "conflict": "Run changed before dispatch"}, "$unset": {"token": ""}},
                    )
                    return True
            # Store a bounded diagnostic without persisting tokens or upstream response bodies.
            delay = min(60, 2 ** min(6, op["attempts"]))
            self.queue.update_one(
                owner, {"$set": {"due": datetime.now(UTC) + timedelta(seconds=delay), "last_error": type(exc).__name__}}
            )
            LOG.warning(
                "Report launch pending run=%s attempt=%s error=%s",
                correlation_id(op["run_id"]),
                op["attempts"],
                type(exc).__name__,
            )
        else:
            self.queue.update_one(
                owner,
                {
                    "$set": {"active": False, "launched_at": datetime.now(UTC)},
                    "$unset": {"last_error": "", "token": ""},
                },
            )
        return True
