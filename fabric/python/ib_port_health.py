#!/usr/bin/env python3
# Author: Sai Kolanupaka
"""InfiniBand and RoCE port health from sysfs, on the node itself.

A training job is only as fast as its worst link. A port that trained at
half rate, or that is quietly retrying on symbol errors, slows every
collective that crosses it while every dashboard stays green. This reads
each RDMA port twice, --interval seconds apart, and judges the change
rather than the since-boot totals, which mostly measure uptime.

    state / phys_state      ACTIVE and LinkUp, or the port is down
    rate                    against --expect-rate, catches a degraded link
    error counters          link_downed, symbol and receive errors, discards
    RoCE hw_counters        retransmits, sequence errors, ack timeouts

No tools needed beyond sysfs, so it runs on any node with the driver loaded.

    ./ib_port_health.py --expect-rate 400
    ./ib_port_health.py --interval 30 --format json
    ./ib_port_health.py --sysfs-root /tmp/captured-sysfs --interval 0

Exit 0 healthy, 1 warnings, 2 critical.
"""

from __future__ import annotations

import argparse
import json
import re
import time
from pathlib import Path

SEVERITY = {"OK": 0, "WARN": 1, "CRITICAL": 2}

# Counter -> (severity when it moves during the sample, what it means).
COUNTERS = {
    "link_downed": ("CRITICAL", "link went down and retrained"),
    "link_error_recovery": ("WARN", "link retrained without going down"),
    "symbol_error": ("WARN", "bit errors on the wire; optics, cable or dirt"),
    "port_rcv_errors": ("WARN", "malformed packets received"),
    "port_rcv_remote_physical_errors": ("WARN", "errors from the far end of the link"),
    "local_link_integrity_errors": ("WARN", "local physical errors over threshold"),
    "excessive_buffer_overrun_errors": ("WARN", "receive buffer overruns"),
    "port_xmit_discards": ("WARN", "packets discarded on transmit, often congestion"),
    "VL15_dropped": ("WARN", "subnet management packets dropped"),
}
# RoCE (Ethernet link layer) retransmit and ordering counters.
HW_COUNTERS = {
    "local_ack_timeout_err": ("WARN", "remote did not acknowledge in time"),
    "rnr_nak_retry_err": ("WARN", "receiver not ready, retries exhausted"),
    "packet_seq_err": ("WARN", "packets arrived out of sequence"),
    "out_of_sequence": ("WARN", "out-of-sequence packets received"),
    "roce_adp_retrans": ("WARN", "adaptive retransmissions"),
}


def read(path: Path) -> str:
    try:
        return path.read_text().strip()
    except OSError:
        return ""


def read_counters(directory: Path, names) -> dict[str, int]:
    values = {}
    for name in names:
        raw = read(directory / name)
        if raw.isdigit():
            values[name] = int(raw)
    return values


def snapshot(root: Path) -> dict[str, dict]:
    """Every RDMA port under root, keyed device/port."""
    ports = {}
    for port_dir in sorted(root.glob("*/ports/*")):
        key = f"{port_dir.parent.parent.name}/{port_dir.name}"
        ports[key] = {
            "state": read(port_dir / "state"),
            "phys_state": read(port_dir / "phys_state"),
            "rate": read(port_dir / "rate"),
            "link_layer": read(port_dir / "link_layer") or "InfiniBand",
            "counters": read_counters(port_dir / "counters", COUNTERS),
            "hw_counters": read_counters(port_dir / "hw_counters", HW_COUNTERS),
        }
    return ports


def rate_gbps(rate: str) -> float | None:
    """'400 Gb/sec (4X NDR)' -> 400.0."""
    match = re.match(r"\s*([\d.]+)\s*Gb/sec", rate or "")
    return float(match.group(1)) if match else None


def judge(before: dict, after: dict, args) -> list[dict]:
    rows = []

    def add(severity, port, check, detail):
        rows.append({"severity": severity, "port": port, "check": check, "detail": detail})

    for port, now in sorted(after.items()):
        if args.device and not port.startswith(tuple(f"{d}/" for d in args.device)):
            continue
        state = now["state"].split(":")[-1].strip()
        phys = now["phys_state"].split(":")[-1].strip()
        if state != "ACTIVE" or phys != "LinkUp":
            add("CRITICAL", port, "state", f"state {state or '?'}, physical {phys or '?'}")
            continue

        speed = rate_gbps(now["rate"])
        if args.expect_rate and speed is not None and speed < args.expect_rate:
            add("CRITICAL", port, "rate",
                f"running at {now['rate']}, expected {args.expect_rate:g} Gb/sec")

        then = before.get(port, now)
        for group, table in (("counters", COUNTERS), ("hw_counters", HW_COUNTERS)):
            for name, value in now[group].items():
                previous = then[group].get(name, value)
                delta = value - previous
                if delta < 0:
                    add("OK", port, name, "counter reset or wrapped during the sample")
                    continue
                severity, meaning = table[name]
                per_minute = delta * 60 / args.interval if args.interval else delta
                if delta and (severity == "CRITICAL" or per_minute >= args.warn_per_minute):
                    add(severity, port, name, f"+{delta} in {args.interval:g}s: {meaning}")
        if not any(r["port"] == port and r["severity"] != "OK" for r in rows):
            add("OK", port, "port", f"{now['link_layer']} {now['rate'] or 'rate unknown'}")
    return rows


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--sysfs-root", default="/sys/class/infiniband")
    parser.add_argument("--device", action="append", help="only these devices (repeatable)")
    parser.add_argument("--interval", type=float, default=10, help="seconds between samples")
    parser.add_argument("--expect-rate", type=float, help="link rate every port should run at, Gb/sec")
    parser.add_argument("--warn-per-minute", type=float, default=1,
                        help="error counter increase per minute that is worth a warning")
    parser.add_argument("--format", choices=("table", "json"), default="table")
    args = parser.parse_args(argv)

    root = Path(args.sysfs_root)
    before = snapshot(root)
    if not before:
        print(f"no RDMA ports under {root}")
        return 2
    if args.interval:
        time.sleep(args.interval)
    rows = judge(before, snapshot(root), args)

    rows.sort(key=lambda r: (-SEVERITY[r["severity"]], r["port"], r["check"]))
    if args.format == "json":
        print(json.dumps(rows, indent=2))
    else:
        for r in rows:
            print(f"{r['severity']:<9} {r['port']:<14} {r['check']:<32} {r['detail']}")
    return max((SEVERITY[r["severity"]] for r in rows), default=0)


if __name__ == "__main__":
    raise SystemExit(main())
