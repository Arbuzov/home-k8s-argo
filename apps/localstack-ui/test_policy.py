"""Run inside the StackPort container. No AWS calls or credentials required."""

import json
import sys
import unittest
from unittest.mock import AsyncMock, Mock, patch

from starlette.requests import Request
from starlette.responses import StreamingResponse

sys.path.insert(0, "/config")
import policy
import lab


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
