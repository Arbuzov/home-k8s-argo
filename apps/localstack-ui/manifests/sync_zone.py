"""Publish a validated, atomic snapshot of the emulated lab to CoreDNS."""

import sys
import time
from pathlib import Path

from lab import ZONE, SERVER, alias_loop, aliases_for, client, records, validate, zone_id

FILE = Path("/zone/lab.db")


def snapshot(items, serial):
    lines = [
        f"{ZONE} 30 IN SOA ns.{ZONE} hostmaster.{ZONE} {serial} 30 15 120 10",
        f"{ZONE} 30 IN NS ns.{ZONE}",
        f"ns.{ZONE} 30 IN A {SERVER}",
    ]
    aliases = aliases_for(items)
    for item in items:
        rr = validate(item)
        if rr["Type"] == "CNAME" and alias_loop(rr["Name"], aliases[rr["Name"]], aliases):
            continue
        for value in rr["ResourceRecords"]:
            lines.append(f"{rr['Name']} {rr['TTL']} IN {rr['Type']} {value['Value']}")
    return "\n".join(lines) + "\n"


def publish(items):
    tmp = FILE.with_suffix(".tmp")
    serial = int(time.time())
    if FILE.exists():
        with FILE.open(encoding="ascii") as old:
            serial = max(serial, int(old.readline().split()[6]) + 1)
    tmp.write_text(snapshot(items, serial), encoding="ascii")
    tmp.replace(FILE)


def main():
    api = client()
    last = None
    last_ok = time.monotonic()
    while True:
        try:
            zid = zone_id(api, bootstrap=True)
            items = list(records(api, zid))
            if items != last:
                publish(items)
                print(f"Published {len(items)} lab record sets", flush=True)
                last = items
            last_ok = time.monotonic()
        except Exception as exc:
            print(f"Lab sync failed: {type(exc).__name__}", file=sys.stderr)
            if "--init" in sys.argv:
                raise SystemExit(1)
            if last != [] and time.monotonic() - last_ok > 60:
                publish([])
                last = []
        if "--init" in sys.argv:
            return
        time.sleep(5)


if __name__ == "__main__":
    main()
