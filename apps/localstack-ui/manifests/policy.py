"""Constrain the upstream StackPort API behind the pod's authenticating proxy."""

import json
import re
import threading
from pathlib import Path
from urllib.parse import urlencode

from fastapi.responses import FileResponse, JSONResponse
from starlette.concurrency import run_in_threadpool

import lab
from backend.main import app

OWNER = "info@whitediver.com"
PAGES = {"/", "/resources", "/settings", "/about", "/favicon.svg", "/stackport-logo.svg"}
SERVICES = {"s3", "sqs", "dynamodb", "sns", "lambda", "cloudformation", "route53"}
PAGES.update(f"/resources/{service}" for service in SERVICES)
ASSET = re.compile(r"/(?:assets/[A-Za-z0-9_.-]+|aws-icons/[A-Za-z0-9_-]+\.svg)")
OBJECT_LIST = re.compile(r"/api/s3/buckets/[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]/objects")
ZONE_DETAIL = re.compile(r"/api/resources/route53/hosted_zones/(?:/hostedzone/)?[A-Za-z0-9_-]{1,64}")
LAB_LOCK = threading.Lock()
FUNCTIONS = "/api/lambda/functions"
FUNCTION_FIELDS = {
    "FunctionName", "FunctionArn", "Runtime", "Handler", "CodeSize", "Timeout",
    "MemorySize", "LastModified", "Version", "Architectures", "PackageType", "State",
}
LISTS = {
    "/api/endpoints", "/api/health", "/api/stats", "/api/s3/buckets",
    "/api/s3/upload-config", "/api/sqs/queues", "/api/dynamodb/tables",
    "/api/sns/topics", FUNCTIONS, "/api/resources/cloudformation", "/api/resources/route53",
}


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
        if (request.headers.get("origin") != "https://stackport.whitediver.keenetic.link"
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
    if path == "/api/lab/records":
        return await lab_response(request)
    if path == "/lab.js" and request.method == "GET":
        return FileResponse(Path(__file__).with_name("lab.js"), media_type="text/javascript")
    objects = OBJECT_LIST.fullmatch(path)
    allowed = path in PAGES or ASSET.fullmatch(path) or path in LISTS or objects or ZONE_DETAIL.fullmatch(path)
    if request.method not in {"GET", "HEAD"} or not allowed:
        return JSONResponse({"detail": "Only resource lists are enabled"}, status_code=403)

    # Rebuild the query before FastAPI resolves dependencies. Never forward
    # endpoint (StackPort accepts an arbitrary URL there), region or credentials.
    query = {}
    if objects:
        query = {key: request.query_params[key] for key in ("prefix", "delimiter")
                 if key in request.query_params}
    request.scope["query_string"] = urlencode(query).encode()
    response = await call_next(request)
    if path == FUNCTIONS and response.status_code == 200:
        # ListFunctions includes environment variables and other configuration.
        payload = json.loads(b"".join([chunk async for chunk in response.body_iterator]))
        return JSONResponse({"functions": [
            {k: v for k, v in fn.items() if k in FUNCTION_FIELDS}
            for fn in payload["functions"]
        ]})
    return response
