"""Constrain the upstream StackPort API behind the pod's authenticating proxy."""

import json
import re
from urllib.parse import urlencode

from fastapi.responses import JSONResponse

from backend.main import app

OWNER = "info@whitediver.com"
PAGES = {"/", "/resources", "/settings", "/about", "/favicon.svg", "/stackport-logo.svg"}
SERVICES = {"s3", "sqs", "dynamodb", "sns", "lambda", "cloudformation"}
PAGES.update(f"/resources/{service}" for service in SERVICES)
ASSET = re.compile(r"/(?:assets/[A-Za-z0-9_.-]+|aws-icons/[A-Za-z0-9_-]+\.svg)")
OBJECT_LIST = re.compile(r"/api/s3/buckets/[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]/objects")
FUNCTIONS = "/api/lambda/functions"
FUNCTION_FIELDS = {
    "FunctionName", "FunctionArn", "Runtime", "Handler", "CodeSize", "Timeout",
    "MemorySize", "LastModified", "Version", "Architectures", "PackageType", "State",
}
LISTS = {
    "/api/endpoints", "/api/health", "/api/stats", "/api/s3/buckets",
    "/api/s3/upload-config", "/api/sqs/queues", "/api/dynamodb/tables",
    "/api/sns/topics", FUNCTIONS, "/api/resources/cloudformation",
}


@app.middleware("http")
async def restrict(request, call_next):
    if request.scope["path"] == "/healthz" and request.method == "GET":
        return JSONResponse({"ok": True})

    if request.headers.get("x-auth-request-email") != OWNER:
        return JSONResponse({"detail": "Owner access required"}, status_code=403)

    path = request.scope["path"]
    objects = OBJECT_LIST.fullmatch(path)
    allowed = path in PAGES or ASSET.fullmatch(path) or path in LISTS or objects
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
