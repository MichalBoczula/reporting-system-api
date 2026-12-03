"""Contract projections over the supervisor's immutable published editions."""

import base64
import re
from urllib.parse import quote

from azure.core.exceptions import ResourceNotFoundError
from reporting_system_supervisor.manifest import window

from .commands import Missing

FORMATS = {
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
}
KINDS = ("quarter", "half_year", "annual", "multi_year")
PREFIX = "/api/v1"


def edition_id(run_id):
    return base64.urlsafe_b64encode(run_id.encode()).decode().rstrip("=")


def project(row):
    e = row.get("published")
    if not isinstance(e, dict) or e.get("run_id") != row["_id"] or e.get("period_type") not in KINDS:
        return None
    if not isinstance(e.get("name"), str) or not e["name"] or type(e.get("revision")) is not int or e["revision"] < 1:
        return None
    try:
        period = window(e.get("period"))
    except ValueError:
        return None
    identifier = edition_id(row["_id"])
    result = {
        "edition_id": identifier,
        "name": e["name"],
        "period_type": e["period_type"],
        "period": period,
        "revision": e["revision"],
    }
    for ext in FORMATS:
        ref = e.get(ext)
        expected = f"editions/{quote(e['name'], safe='')}/r{e['revision']}/report.{ext}"
        if (
            not isinstance(ref, dict)
            or ref.get("blob") != expected
            or not isinstance(ref.get("sha256"), str)
            or not re.fullmatch("[0-9a-f]{64}", ref["sha256"])
        ):
            return None
        name = re.sub(r"[\x00-\x1f\x7f/\\]", "_", e["name"])
        result[ext] = {
            "name": f"{name}-r{e['revision']}.{ext}",
            "download_path": f"{PREFIX}/editions/{identifier}/files/{ext}",
        }
    return result


class Catalog:
    def __init__(self, runs, outputs):
        self.runs, self.outputs = runs, outputs
        runs.create_index(
            [("status", 1), ("published.period.through_month", -1), ("published.revision", -1), ("_id", 1)]
        )

    def list(self, latest, period_type):
        query = {"status": "published", "published": {"$type": "object"}}
        if period_type:
            query["published.period_type"] = period_type
        cursor = self.runs.find(query, {"published": 1}).sort(
            [("published.period.through_month", -1), ("published.revision", -1), ("_id", 1)]
        )
        items = []
        seen = set()
        for row in cursor:
            item = project(row)
            if item and (not latest or item["period_type"] not in seen):
                items.append(item)
                seen.add(item["period_type"])
        return {"editions": items}

    def download(self, identifier, ext):
        try:
            run_id = base64.b64decode(identifier + "=" * (-len(identifier) % 4), altchars=b"-_", validate=True).decode()
        except (ValueError, UnicodeError) as exc:
            raise Missing("Unknown edition") from exc
        row = self.runs.find_one({"_id": run_id, "status": "published"}, {"published": 1})
        item = project(row) if row else None
        if not item or item["edition_id"] != identifier or ext not in FORMATS:
            raise Missing("Unknown edition or format")
        try:
            download = self.outputs.get_blob_client(row["published"][ext]["blob"]).download_blob()
        except ResourceNotFoundError as exc:
            raise Missing("Published file unavailable") from exc
        return item[ext]["name"], download
