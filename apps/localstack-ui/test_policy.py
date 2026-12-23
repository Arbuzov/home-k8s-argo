"""Run inside the StackPort container. No AWS calls or credentials required."""

import asyncio
import json
import sys
import unittest
from unittest.mock import AsyncMock, Mock, patch

from backend.config import STACKPORT_CACHE_TTL, STACKPORT_PROBE_WORKERS
from backend.routes.stats import SERVICE_REGISTRY
from starlette.requests import Request
from starlette.responses import StreamingResponse

sys.path.insert(0, "/config")
import policy
import lab


class PolicyTest(unittest.IsolatedAsyncioTestCase):
    async def call(self, path, method="GET", email=policy.OWNER, query=b"", origin=None):
        self.scope = dict(type="http", path=path, method=method, query_string=query,
                          headers=[(b"x-auth-request-email", email.encode())])
        if origin:
            self.scope["headers"].append((b"origin", origin.encode()))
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

    async def test_catalog(self):
        self.assertEqual(len(policy.SERVICES), 23)
        self.assertTrue(policy.SERVICES <= SERVICE_REGISTRY.keys())
        self.assertEqual([entry[0] for entry in SERVICE_REGISTRY["apigateway"]], ["rest_apis"])
        self.assertEqual(STACKPORT_PROBE_WORKERS, 1)
        self.assertEqual(STACKPORT_CACHE_TTL, 30)
        for service in policy.SERVICES:
            for path in (f"/resources/{service}", f"/api/resources/{service}"):
                await self.call(path)
                self.backend.assert_awaited_once()
        for group in ("iam", "logs", "secretsmanager", "ec2", "kms", "stepfunctions", "monitoring"):
            await self.call(f"/api/{group}/")
            self.backend.assert_awaited_once()
        self.assertEqual((await self.call("/resources/rds")).status_code, 403)

    async def test_stats_requests_do_not_overlap(self):
        active = 0

        async def collect(request):
            nonlocal active
            active += 1
            await asyncio.sleep(0)
            self.assertEqual(active, 1)
            active -= 1

        req = Mock(method="GET", scope={"path": "/api/stats"},
                   headers={"x-auth-request-email": policy.OWNER})
        req.query_params.getlist.return_value = ["default"]
        await asyncio.gather(policy.restrict(req, collect), policy.restrict(req, collect))

    async def test_lab_boundaries(self):
        for path in ["/resources/route53", "/api/resources/route53"]:
            await self.call(path)
            self.backend.assert_awaited_once()
        for path, email in [("/api/lab/records", ""), ("/api/lab/records", "other"),
                            ("/api/lab/records", policy.OWNER),
                            ("/api/resources/route53", policy.OWNER)]:
            self.assertEqual((await self.call(path, "POST", email)).status_code, 403)
            self.backend.assert_not_called()

    async def test_lab_post(self):
        req = Mock(method="POST", headers={
            "origin": "https://stackport.whitediver.keenetic.link",
            "content-type": "application/json", "x-lab-request": "change",
        })
        req.json = AsyncMock(return_value={"action": "CREATE"})
        with patch.object(policy, "lab_records", return_value={}) as change:
            self.assertEqual((await policy.lab_response(req)).status_code, 200)
            change.assert_called_once_with({"action": "CREATE"})
            for key in list(req.headers):
                with patch.dict(req.headers, {key: "untrusted"}):
                    self.assertEqual((await policy.lab_response(req)).status_code, 403)
            self.assertEqual(change.call_count, 1)

    async def test_denied_before_dispatch(self):
        for args in [
            ("/", "GET", ""), ("/api/stats", "GET", "other@example.com"),
            ("/healthz/", "GET", ""), ("/healthz", "POST", ""),
            ("/api/sqs/queues", "POST", ""), ("/api/s3/buckets", "DELETE", "other"),
            ("/api/endpoints", "POST"), ("/api/endpoints/default", "PUT"),
            ("/api/endpoints/default", "DELETE"), ("/api/endpoints/test-connection", "POST"),
            ("/api/endpoints/default/reset", "POST"), ("/api/try-it", "POST"), ("/ws",),
        ]:
            with self.subTest(args=args):
                self.assertEqual((await self.call(*args, origin=policy.ORIGIN)).status_code, 403)
                self.backend.assert_not_called()

    async def test_owner_writes(self):
        for path, method in [
            ("/api/sqs/queues", "POST"), ("/api/s3/buckets/test/objects/key", "DELETE"),
            ("/api/dynamodb/tables/test/items", "PUT"), ("/api/lambda/functions/demo/invoke", "POST"),
            ("/api/sns/topics", "POST"), ("/api/explorer/services/s3/operations/CreateBucket/run", "POST"),
        ]:
            for origin in [None, "null", "https://other.example"]:
                self.assertEqual((await self.call(path, method, origin=origin)).status_code, 403)
                self.backend.assert_not_called()
            await self.call(path, method, origin=policy.ORIGIN, query=b"endpoint=default")
            self.backend.assert_awaited_once()

    async def test_fixed_endpoint(self):
        for query in [b"endpoint=other", b"endpoint=default&endpoint=other",
                      b"end%70oint=https%3A%2F%2Fexample.org", b"endpoint="]:
            for method in ("GET", "POST"):
                response = await self.call("/api/sqs/queues", method, query=query, origin=policy.ORIGIN)
                self.assertEqual(response.status_code, 403)
                self.backend.assert_not_called()
        query = b"endpoint=default&prefix=folder%2F&delimiter=%2F"
        await self.call("/api/s3/buckets/demo/objects", query=query)
        self.backend.assert_awaited_once()
        self.assertEqual(self.scope["query_string"], query)

    def test_outbound_guard(self):
        policy.check_destination("socket.connect", (None, policy.DESTINATION))
        for target in [("127.0.0.1", 4566), (policy.DESTINATION[0], 443), ("::1", 4566, 0, 0)]:
            with self.assertRaises(PermissionError):
                policy.check_destination("socket.connect", (None, target))


class RecordTest(unittest.TestCase):
    example = dict(name="demo", type="A", values=["192.168.99.44"], ttl=30)

    def test_validation(self):
        for kind, value in [("A", "192.168.99.44"), ("AAAA", "fd00::1"),
                            ("TXT", "demo"), ("CNAME", "other.lab.home.arpa.")]:
            item = dict(self.example, type=kind, values=[value])
            self.assertEqual(lab.public(lab.validate(item)), item)
        for delta in [dict(name="ns"), dict(name="example.org."), dict(name="@"),
                      dict(type="NS"), dict(values=["8.8.8.8"]), dict(ttl=0),
                      dict(type="CNAME", values=["outside.org."]),
                      dict(type="TXT", values=["bad\n$INCLUDE /file"]),
                      dict(type="AAAA", values=["fd00::1%zone"]),
                      dict(HostedZoneId="other")]:
            with self.subTest(delta=delta), self.assertRaises(ValueError):
                lab.validate(dict(self.example, **delta))

    def test_retry_bootstrap(self):
        api = Mock()
        zone = dict(Name=lab.ZONE, CallerReference=lab.REFERENCE, Id="lab",
                    Config={"Comment": lab.PENDING})
        api.get_paginator.return_value.paginate.return_value = [{"HostedZones": [zone]}]
        with patch.object(lab, "records", return_value=[]):
            self.assertEqual(lab.zone_id(api, bootstrap=True), "lab")
            api.change_resource_record_sets.assert_called_once()
            api.update_hosted_zone_comment.assert_called_once()
            zone["Config"]["Comment"] = "StackPort home lab"
            lab.zone_id(api, bootstrap=True)
            api.change_resource_record_sets.assert_called_once()

    def test_cname(self):
        alias = dict(self.example, name="other", type="CNAME", values=["DEMO.Lab.Home.Arpa"])
        rr = lab.validate(alias)
        rr["Name"] = rr["Name"].upper()
        rr["ResourceRecords"][0]["Value"] = rr["ResourceRecords"][0]["Value"].upper()
        normalized = lab.public(rr)
        self.assertEqual(normalized["values"], ["demo.lab.home.arpa."])
        api = Mock()
        with patch.object(lab, "records", return_value=[normalized]):
            with self.assertRaisesRegex(ValueError, "loop"):
                lab.modify(api, "lab", dict(action="CREATE", previous=None,
                           record=dict(alias, name="demo", values=["other"])))
            api.change_resource_record_sets.assert_not_called()

    def test_stale_or_cross_zone_changes(self):
        api = Mock()
        with patch.object(lab, "records", return_value=[self.example]):
            for delta in [dict(previous=None), dict(action="UPSERT"), dict(zone="other"),
                          dict(record=dict(self.example, name="other"))]:
                change = dict(action="DELETE", record=self.example, previous=self.example)
                with self.assertRaises(ValueError):
                    lab.modify(api, "lab", {**change, **delta})
            api.change_resource_record_sets.assert_not_called()


if __name__ == "__main__":
    unittest.main()
