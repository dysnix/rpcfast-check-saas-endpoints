import asyncio
import json
import re
from typing import Annotated

import grpc
import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, StringConstraints
from sse_starlette.sse import EventSourceResponse

from app.checks.aperture_txstream import (
    check_aperture_simulation,
    check_aperture_txstream,
)
from app.checks.beam_http import check_beam_http
from app.checks.beam_quic import check_beam_quic
from app.checks.jsonrpc_http import check_jsonrpc_http
from app.checks.jsonrpc_ws import check_jsonrpc_ws
from app.checks.shredstream import check_shredstream
from app.checks.yellowstone import check_yellowstone
from app.endpoints import resolve_endpoints

# Only allow alphanumeric and hyphens in client_id to prevent SSRF
CLIENT_ID_PATTERN = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?$")
VALID_ENDPOINT_TYPES = {"saas", "saas-devnet", "dedicated"}

# Tokens are forwarded as headers/metadata and may become metric labels upstream,
# so reject junk before contacting any endpoint. Generated SaaS keys are
# alphanumeric and at most 100 chars; "_" and "-" also admit UUID and URL-safe tokens.
Token = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{1,128}$")]
# Empty is allowed: it means "reuse http_token"
OptionalToken = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{0,128}$")]


def format_error(e: Exception) -> str:
    if isinstance(e, grpc.aio.AioRpcError):
        code = e.code().name
        message = e.details() or str(e)
        return f"gRPC {code}: {message}"
    if isinstance(e, httpx.HTTPStatusError):
        return f"HTTP {e.response.status_code}: {e.response.reason_phrase}"
    return str(e)

app = FastAPI(title="RPCFast Endpoint Checker")


@app.exception_handler(RequestValidationError)
async def validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
    # The default handler echoes the rejected input: that would return API keys in
    # full, and fails with a 500 on input that cannot be encoded as UTF-8.
    detail = [{key: error[key] for key in ("type", "loc", "msg")} for error in exc.errors()]
    return JSONResponse(status_code=422, content={"detail": detail})


class CheckRequest(BaseModel):
    http_token: Token
    endpoint_type: str = "saas"
    client_id: str | None = None
    yellowstone_token: OptionalToken | None = None
    shredstream_token: OptionalToken | None = None


@app.post("/api/check")
async def run_checks(req: CheckRequest):
    # Validate endpoint_type
    if req.endpoint_type not in VALID_ENDPOINT_TYPES:
        raise HTTPException(status_code=400, detail=f"Invalid endpoint_type: must be one of {VALID_ENDPOINT_TYPES}")

    # Validate client_id to prevent SSRF via URL injection
    if req.endpoint_type == "dedicated":
        if not req.client_id:
            raise HTTPException(status_code=400, detail="client_id is required for dedicated endpoints")
        if not CLIENT_ID_PATTERN.match(req.client_id) or len(req.client_id) > 64:
            raise HTTPException(status_code=400, detail="client_id must be lowercase alphanumeric with optional hyphens (max 64 chars)")

    endpoints = resolve_endpoints(req.endpoint_type, req.client_id)

    # Resolve per-service tokens:
    # Dedicated: single http_token for all services
    # SaaS / SaaS Devnet: http_token used for all services by default; optional
    # per-service tokens override it (kept for backward compatibility with the
    # pre-unified-key setup)
    http_token = req.http_token
    if req.endpoint_type == "dedicated":
        ys_token = req.http_token
        ss_token = req.http_token
    else:
        ys_token = req.yellowstone_token or req.http_token
        ss_token = req.shredstream_token or req.http_token

    async def event_generator():
        checks = [
            ("jsonrpc_http", check_jsonrpc_http, [endpoints.jsonrpc_http, http_token]),
            ("jsonrpc_ws", check_jsonrpc_ws, [endpoints.jsonrpc_ws, http_token, endpoints.jsonrpc_http]),
        ]
        if ys_token and endpoints.yellowstone_grpc:
            checks.append(("yellowstone_grpc", check_yellowstone, [endpoints.yellowstone_grpc, ys_token, endpoints.jsonrpc_http, http_token]))
        if ss_token and endpoints.shredstream_grpc:
            checks.append(("shredstream_grpc", check_shredstream, [endpoints.shredstream_grpc, ss_token, endpoints.jsonrpc_http, http_token]))
        if endpoints.aperture_txstream_grpc:
            checks.append(("aperture_txstream_grpc", check_aperture_txstream, [endpoints.aperture_txstream_grpc, http_token]))
            checks.append(("aperture_simulation_grpc", check_aperture_simulation, [endpoints.aperture_txstream_grpc, http_token]))
        if endpoints.beam_http:
            checks.append(("beam_http", check_beam_http, [endpoints.beam_http, http_token]))
        if endpoints.beam_quic:
            checks.append(("beam_quic", check_beam_quic, [endpoints.beam_quic, http_token]))

        # Emit all "running" statuses first
        for name, _, args in checks:
            yield {
                "event": "status",
                "data": json.dumps({"check": name, "status": "running", "endpoint": args[0]}),
            }

        # Run all checks in parallel
        async def run_check(name, check_fn, args):
            try:
                result = await asyncio.wait_for(check_fn(*args), timeout=30.0)
                return name, result
            except TimeoutError:
                return name, {"status": "error", "error": "Timeout (30s)"}
            except Exception as e:
                return name, {"status": "error", "error": format_error(e)}

        tasks = [asyncio.create_task(run_check(name, fn, args)) for name, fn, args in checks]
        try:
            for task in asyncio.as_completed(tasks):
                name, result = await task
                yield {
                    "event": "result",
                    "data": json.dumps({"check": name, **result}),
                }
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

        yield {"event": "done", "data": "{}"}

    return EventSourceResponse(event_generator())


@app.get("/health")
async def health():
    return {"status": "ok"}


app.mount("/static", StaticFiles(directory="app/static"), name="static")


@app.get("/")
async def root():
    return FileResponse("app/static/index.html")
