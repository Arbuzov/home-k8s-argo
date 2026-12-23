"""Constrain the upstream StackPort API behind the pod's authenticating proxy."""

import asyncio
import re
import socket
import sys
import threading
from pathlib import Path

from fastapi.responses import FileResponse, JSONResponse
from starlette.concurrency import run_in_threadpool

import lab
from backend.config import STACKPORT_SERVICES, endpoint_store
from backend.main import app
from backend.routes.stats import SERVICE_REGISTRY

# Both the dashboard and resource browser use this registry. LocalStack
# Community answers REST API queries but stalls on API Gateway v2 GetApis.
SERVICE_REGISTRY["apigateway"] = [
    entry for entry in SERVICE_REGISTRY["apigateway"] if entry[1] != "apigatewayv2"
]

OWNER = "info@whitediver.com"
ORIGIN = "https://stackport.whitediver.keenetic.link"
HOST = "localstack.localstack.svc.cluster.local"
ENDPOINT = f"http://{HOST}:4566"
PAGES = {"/", "/resources", "/settings", "/about", "/favicon.svg", "/stackport-logo.svg",
         "/activity", "/explorer"}
SERVICES = {name.strip() for name in STACKPORT_SERVICES.split(",") if name.strip()}
PAGES.update(f"/resources/{service}" for service in SERVICES)
ASSET = re.compile(r"/(?:assets/[A-Za-z0-9_.-]+|aws-icons/[A-Za-z0-9_-]+\.svg)")
LAB_LOCK = threading.Lock()
STATS_LOCK = asyncio.Lock()
API_GROUPS = SERVICES | {"resources", "tags", "bulk", "explorer", "activity", "connection-details"}
READS = {"GET", "HEAD"}

if set(endpoint_store.list_all()) != {"default"} or endpoint_store.get_default_url() != ENDPOINT:
    raise RuntimeError("StackPort requires the single configured LocalStack endpoint")

# Also constrain Python connections made by the SDK, including redirects and
# service-specific host overrides. The ClusterIP is stable for the Service lifetime.
DESTINATION = (socket.gethostbyname(HOST), 4566)


def check_destination(event, args):
    if event == "socket.connect" and args[1] != DESTINATION:
        raise PermissionError("Only the configured LocalStack service is reachable")


sys.addaudithook(check_destination)


def lab_records(body):
    api = lab.client()
    zid = lab.zone_id(api)
    if body is not None:
        with LAB_LOCK:
            lab.modify(api, zid, body)
    return {"zone": lab.ZONE, "records": list(lab.records(api, zid))}


async def lab_response(request):
    from botocore.exceptions import BotoCoreError, ClientError

    body = None
    if request.method == "POST":
        if (request.headers.get("origin") != ORIGIN
                or request.headers.get("x-lab-request") != "change"
                or request.headers.get("content-type") != "application/json"):
            return JSONResponse({"detail": "Only same-origin changes are allowed"}, 403)
        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise ValueError
        except (ValueError, RecursionError):
            return JSONResponse({"detail": "Invalid JSON"}, 400)
    elif request.method != "GET":
        return JSONResponse({"detail": "Unsupported method"}, 405)
    try:
        return JSONResponse(await run_in_threadpool(lab_records, body))
    except ValueError as error:
        return JSONResponse({"detail": str(error)}, 400)
    except ClientError:
        return JSONResponse({"detail": "Route 53 rejected the request. Refresh and retry."}, 409)
    except (BotoCoreError, RuntimeError):
        return JSONResponse({"detail": "Lab zone unavailable. Refresh before retrying."}, 503)


@app.middleware("http")
async def restrict(request, call_next):
    if request.scope["path"] == "/healthz" and request.method == "GET":
        return JSONResponse({"ok": True})

    if request.headers.get("x-auth-request-email") != OWNER:
        return JSONResponse({"detail": "Owner access required"}, status_code=403)

    path = request.scope["path"]
    if request.method not in READS:
        if (request.method not in {"POST", "PUT", "PATCH", "DELETE"}
                or request.headers.get("origin") != ORIGIN
                or request.headers.get("sec-fetch-site", "same-origin") != "same-origin"):
            return JSONResponse({"detail": "Same-origin request required"}, 403)

    if path == "/api/lab/records":
        return await lab_response(request)
    if path == "/lab.js" and request.method == "GET":
        return FileResponse(Path(__file__).with_name("lab.js"), media_type="text/javascript")

    if any(value != "default" for value in request.query_params.getlist("endpoint")):
        return JSONResponse({"detail": "Only the default LocalStack endpoint is allowed"}, 403)

    if path == "/api/stats" and request.method == "GET":
        # Serialize cache misses across the shell, dashboard and other open tabs.
        async with STATS_LOCK:
            return await call_next(request)
    if request.method in READS and (path in PAGES or ASSET.fullmatch(path) or path in {
            "/api/endpoints", "/api/health", "/api/profiles"}):
        return await call_next(request)
    if path.startswith("/api/") and path.split("/", 3)[2] in API_GROUPS:
        return await call_next(request)
    return JSONResponse({"detail": "This route is disabled on the home instance"}, 403)
