"""Validate the lab zone at both boundaries: browser input and LocalStack output."""

import ipaddress
import re

import boto3
from botocore.config import Config

ZONE = "lab.home.arpa."
SERVER = "192.168.99.44"
NETWORK = ipaddress.ip_network("192.168.99.0/24")
LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
TYPES = {"A", "AAAA", "CNAME", "TXT"}
REFERENCE = "stackport-home-lab-v1"
PENDING = "stackport-seed-pending"


def client():
    return boto3.client(
        "route53", endpoint_url="http://localstack.localstack.svc.cluster.local:4566",
        region_name="us-east-1", aws_access_key_id="test", aws_secret_access_key="test",
        config=Config(connect_timeout=3, read_timeout=8, retries={"total_max_attempts": 1}),
    )


def zone_id(api, *, bootstrap=False):
    zones = [z for page in api.get_paginator("list_hosted_zones").paginate()
             for z in page["HostedZones"] if z["Name"].lower() == ZONE]
    if not zones and bootstrap:
        zones.append(api.create_hosted_zone(
            Name=ZONE, CallerReference=REFERENCE, HostedZoneConfig={"Comment": PENDING}
        )["HostedZone"])
    if len(zones) != 1:
        raise RuntimeError("Expected exactly one lab zone")
    zone = zones[0]
    if (bootstrap and zone.get("CallerReference") == REFERENCE
            and zone.get("Config", {}).get("Comment") == PENDING):
        if not any(r["name"] == "demo" for r in records(api, zone["Id"])):
            seed = validate(dict(name="demo", type="A", ttl=30, values=[SERVER]))
            apply_change(api, zone["Id"], "CREATE", seed)
        api.update_hosted_zone_comment(Id=zone["Id"], Comment="StackPort home lab")
    return zone["Id"]


def label(name):
    if not isinstance(name, str) or not name.isascii():
        raise ValueError("Use a relative DNS name")
    name = name.lower()
    if (len(name) + len(ZONE) > 252 or name == "ns" or name.endswith(".home.arpa")
            or not all(LABEL.fullmatch(part) for part in name.split("."))):
        raise ValueError("Use a relative name, for example api or dev.api. The name ns is reserved.")
    return name


def validate(item):
    if not isinstance(item, dict) or set(item) != {"name", "type", "ttl", "values"}:
        raise ValueError("Invalid record")
    name = label(item["name"])
    kind, ttl, values = item["type"], item["ttl"], item["values"]
    if not isinstance(kind, str) or kind not in TYPES or type(ttl) is not int or not 10 <= ttl <= 3600:
        raise ValueError("Choose A, AAAA, CNAME or TXT and a TTL between 10 and 3600")
    if not isinstance(values, list) or not 1 <= len(values) <= 8:
        raise ValueError("Enter 1 to 8 values")
    result = []
    for value in values:
        if not isinstance(value, str):
            raise ValueError("Invalid value")
        if kind == "A":
            addr = ipaddress.IPv4Address(value)
            if addr not in NETWORK or addr in (NETWORK.network_address, NETWORK.broadcast_address):
                raise ValueError("Use a host in 192.168.99.0/24")
        elif kind == "AAAA":
            addr = ipaddress.IPv6Address(value)
            if "%" in value or addr not in ipaddress.ip_network("fc00::/7"):
                raise ValueError("Use a private IPv6 address in fc00::/7")
            value = str(addr)
        elif kind == "CNAME":
            target = value.lower()
            suffix = "." + (ZONE if target.endswith(".") else ZONE.rstrip("."))
            target = label(target.removesuffix(suffix))
            if len(values) != 1 or target == name:
                raise ValueError("Use one other name in the lab")
            value = target + "." + ZONE
        else:
            if not re.fullmatch(r'[a-zA-Z0-9 .,=_:/@+!?%-]{1,200}', value):
                raise ValueError("Use plain TXT text, up to 200 characters, without quotes")
            value = '"' + value + '"'
        if value in result:
            raise ValueError("Duplicate value")
        result.append(value)
    return {"Name": name + "." + ZONE, "Type": kind, "TTL": ttl,
            "ResourceRecords": [{"Value": v} for v in result]}


def public(rr):
    suffix = "." + ZONE
    rr = {**rr, "Name": rr["Name"].lower()}
    if (set(rr) != {"Name", "Type", "TTL", "ResourceRecords"} or not rr["Name"].endswith(suffix)):
        raise ValueError("Unsupported record")
    values = [r["Value"] for r in rr["ResourceRecords"]]
    if rr["Type"] == "CNAME":
        values = [v.lower() for v in values]
        rr["ResourceRecords"] = [{**r, "Value": v} for r, v in zip(rr["ResourceRecords"], values)]
    if rr["Type"] == "TXT":
        values = [v[1:-1] for v in values]
    item = dict(name=rr["Name"][:-len(suffix)], type=rr["Type"], ttl=rr["TTL"], values=values)
    if validate(item) != rr:
        raise ValueError("Record is not canonical")
    return item


def records(api, zid):
    pages = api.get_paginator("list_resource_record_sets").paginate(HostedZoneId=zid)
    for page in pages:
        for rr in page["ResourceRecordSets"]:
            if rr["Type"] not in TYPES:
                continue
            try:
                yield public(rr)
            except (KeyError, ValueError, TypeError, AttributeError):
                # Raw LAN clients can bypass the UI. Never render untrusted zone-file syntax.
                continue


def apply_change(api, zid, action, rr):
    api.change_resource_record_sets(HostedZoneId=zid, ChangeBatch={
        "Changes": [{"Action": action, "ResourceRecordSet": rr}]
    })


def alias_loop(name, target, aliases):
    seen = {name}
    while target in aliases:
        if target in seen:
            return True
        seen.add(target)
        target = aliases[target]
    return target in seen


def aliases_for(items):
    return {r["name"] + "." + ZONE: r["values"][0] for r in items if r["type"] == "CNAME"}


def modify(api, zid, body):
    if not isinstance(body, dict) or set(body) != {"action", "record", "previous"}:
        raise ValueError("Invalid change")
    action = body["action"]
    if action not in ("CREATE", "UPDATE", "DELETE"):
        raise ValueError("Unknown action")
    rr = validate(body["record"])
    items = list(records(api, zid))
    current = [r for r in items if r["name"] == body["record"]["name"].lower()]
    same = next((r for r in current if r["type"] == rr["Type"]), None)
    if action == "CREATE":
        if same or body["previous"] is not None:
            raise ValueError("Record already exists")
    elif not same or same != body["previous"]:
        raise ValueError("Record changed. Refresh before editing.")
    if action == "DELETE":
        rr = validate(same)
    elif any(r["type"] != rr["Type"] and "CNAME" in (r["type"], rr["Type"]) for r in current):
        raise ValueError("A CNAME must be the only record for its name")
    elif rr["Type"] == "CNAME" and alias_loop(rr["Name"], rr["ResourceRecords"][0]["Value"], aliases_for(items)):
        raise ValueError("CNAME loop in the lab zone")
    apply_change(api, zid, "UPSERT" if action == "UPDATE" else action, rr)
