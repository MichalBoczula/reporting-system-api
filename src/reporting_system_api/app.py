"""Reporting API v1. The checked-in OpenAPI contract is shared with the board portal."""

import json
from contextlib import asynccontextmanager
from typing import Annotated, Literal
from urllib.parse import quote

from fastapi import Depends, FastAPI, Header, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator
from reporting_system_supervisor.manifest import window
from reporting_system_supervisor.store import Conflict

from .catalog import FORMATS, PREFIX
from .commands import InvalidInput, Missing, correlation_id
from .runtime import production

Kind = Literal["quarter", "half_year", "annual", "multi_year"]


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Window(Model):
    from_month: str
    through_month: str

    @model_validator(mode="after")
    def ordered(self):
        window(self.model_dump())
        return self


class Start(Model):
    kind: Kind
    period: Window
    comparison: Window


class Resume(Model):
    expected_manifest: str = Field(min_length=1)
    replacement_manifest: str | None


def require(role):
    def check(request: Request):
        auth, _, _ = request.app.state.services
        return auth.authorize(request.headers.get("Authorization"), role)

    return check


Generate = Annotated[str, Depends(require("Reports.Generate"))]
Read = Depends(require("Reports.Read"))
Key = Annotated[str, Header(alias="Idempotency-Key", min_length=1)]


def run_response(result, event):
    data, pin = result
    print(
        json.dumps(
            {"component": "api", "event": event, "run_id": correlation_id(data["run_id"]), "status": data["status"]}
        ),
        flush=True,
    )
    return JSONResponse(
        data, 202, headers={"Location": f"{PREFIX}/runs/{quote(data['run_id'], safe='')}", "X-Manifest-Hash": pin}
    )


def create_app(resources=production):
    @asynccontextmanager
    async def lifespan(app):
        with resources() as services:
            app.state.services = services
            yield

    app = FastAPI(
        title="Board Reporting API", version="1.0.0", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None
    )

    def errors(status):
        async def handler(_, exc):
            return JSONResponse({"detail": str(exc)}, status)

        return handler

    app.add_exception_handler(Conflict, errors(409))
    app.add_exception_handler(InvalidInput, errors(422))
    app.add_exception_handler(Missing, errors(404))

    @app.get("/ready", include_in_schema=False)
    def ready():
        return {"ready": True}

    @app.post(PREFIX + "/runs", status_code=202)
    def start(body: Start, request: Request, actor: Generate, key: Key):
        return run_response(
            request.app.state.services[1].admit(actor, key, "start", None, body.model_dump()), "start_accepted"
        )

    @app.get(PREFIX + "/runs/{run_id}", dependencies=[Depends(require("Reports.Generate"))])
    def status(run_id: str, request: Request, response: Response):
        data, pin = request.app.state.services[1].status(run_id)
        response.headers["X-Manifest-Hash"] = pin
        return data

    @app.post(PREFIX + "/runs/{run_id}/resume", status_code=202)
    def resume(run_id: str, body: Resume, request: Request, actor: Generate, key: Key):
        return run_response(
            request.app.state.services[1].admit(actor, key, "resume", run_id, body.model_dump()), "resume_accepted"
        )

    @app.get(PREFIX + "/editions", dependencies=[Read])
    def editions(request: Request, latest: bool = False, period_type: Kind | None = None):
        return request.app.state.services[2].list(latest, period_type)

    @app.get(PREFIX + "/editions/{edition_id}/files/{format}", dependencies=[Read])
    def download(edition_id: str, format: Literal["xlsx", "pptx"], request: Request):
        name, blob = request.app.state.services[2].download(edition_id, format)
        return StreamingResponse(
            blob.chunks(),
            media_type=FORMATS[format],
            headers={
                "Content-Disposition": f"attachment; filename*=UTF-8''{quote(name, safe='')}",
                "Content-Length": str(blob.size),
                "Cache-Control": "private, no-store",
            },
        )

    return app
