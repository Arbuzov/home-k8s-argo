"""Run inside the StackPort container. No AWS calls or credentials required."""

import json
import sys
import unittest
from unittest.mock import AsyncMock

from starlette.requests import Request
from starlette.responses import StreamingResponse

sys.path.insert(0, "/config")
import policy


class PolicyTest(unittest.IsolatedAsyncioTestCase):
    async def call(self, path, method="GET", email=policy.OWNER, query=b""):
        self.scope = dict(type="http", path=path, method=method, query_string=query,
                          headers=[(b"x-auth-request-email", email.encode())])
        self.backend = AsyncMock(return_value=StreamingResponse(iter([
            b'{"functions":[{"FunctionName":"demo","Environment":{"Variables":{}},',
            b'"UnknownField":"private"}]}',
        ])))
        return await policy.restrict(Request(self.scope), self.backend)

    async def test_health_is_static(self):
        response = await self.call("/healthz", email="")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.body), {"ok": True})
        self.backend.assert_not_called()

    async def test_logo_requires_owner(self):
        response = await self.call("/stackport-logo.svg")
        self.assertEqual(response.status_code, 200)
        self.backend.assert_awaited_once()
        for path, email in [("/stackport-logo.svg", ""), ("/other.svg", policy.OWNER)]:
            self.assertEqual((await self.call(path, email=email)).status_code, 403)
            self.backend.assert_not_called()

    async def test_denied_before_dispatch(self):
        for args in [
            ("/", "GET", ""), ("/api/stats", "GET", "other@example.com"),
            ("/healthz/", "GET", ""), ("/healthz", "POST", ""),
            ("/api/endpoints", "POST"), ("/api/s3/buckets", "DELETE"),
            ("/api/lambda/functions/demo/invoke", "POST"), ("/api/try-it", "POST"),
            ("/api/s3/buckets/demo/objects/file",), ("/api/sqs/queues/demo/messages",),
            ("/api/secretsmanager/secrets",), ("/api/dynamodb/tables/demo/items",),
            ("/api/resources/cloudformation/stacks/demo",), ("/ws",),
        ]:
            with self.subTest(args=args):
                self.assertEqual((await self.call(*args)).status_code, 403)
                self.backend.assert_not_called()

    async def test_fixed_endpoint(self):
        query = b"endpoint=other&prefix=folder%2F&delimiter=%2F&endpoint=second"
        await self.call("/api/stats", query=query)
        self.backend.assert_awaited_once()
        self.assertEqual(self.scope["query_string"], b"")
        await self.call("/api/s3/buckets/demo/objects", query=query)
        self.backend.assert_awaited_once()
        self.assertEqual(self.scope["query_string"], b"prefix=folder%2F&delimiter=%2F")

    async def test_lambda_metadata(self):
        response = await self.call("/api/lambda/functions")
        self.assertEqual(json.loads(response.body), {"functions": [{"FunctionName": "demo"}]})


if __name__ == "__main__":
    unittest.main()
