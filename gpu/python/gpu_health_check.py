#!/usr/bin/env python3
# Author: Sai Kolanupaka
"""GPU node health: decide whether a node should keep taking work.

Reads what the driver already knows, on the node itself:

    nvidia-smi --query-gpu         temperature, power, ECC, throttling, PCIe link
    nvidia-smi --query-remapped-rows   pending and failed HBM row remaps
    kernel log (journalctl -k)     NVIDIA Xid events, classified by what they mean

and turns them into one verdict per node:

    HEALTHY    nothing to do
    DEGRADED   keep running, schedule a reset or a look (exit 1)
    DRAIN      stop scheduling onto it (exit 2); --cordon does that in Kubernetes

The judgement calls are in the tables below, with the reason for each, so the
policy can be argued about in review rather than buried in code.

    ./gpu_health_check.py --expect-gpus 8
    ./gpu_health_check.py --expect-gpus 8 --node gpu-node-17 --cordon --yes
    ./gpu_health_check.py --from-dir fixtures/node17    # captured output, no GPU
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import re
import socket
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

GPU_FIELDS = (
    "index", "pci.bus_id", "name", "serial", "temperature.gpu", "power.draw",
    "clocks_throttle_reasons.active", "ecc.errors.uncorrected.volatile.total",
    "ecc.errors.uncorrected.aggregate.total", "pcie.link.gen.current",
    "pcie.link.gen.max", "pcie.link.width.current", "pcie.link.width.max",
)
REMAP_FIELDS = ("gpu_bus_id", "remapped_rows.pending", "remapped_rows.failure")

HEALTHY, DEGRADED, DRAIN = "HEALTHY", "DEGRADED", "DRAIN"
RANK = {HEALTHY: 0, DEGRADED: 1, DRAIN: 2}

# Xid -> (verdict, meaning). Anything not listed is reported as DEGRADED so an
# unfamiliar code gets a human look instead of being ignored.
XID_POLICY = {
    13: (HEALTHY, "graphics engine exception, usually the application"),
    31: (HEALTHY, "GPU memory page fault, usually the application"),
    43: (HEALTHY, "GPU stopped processing, usually the application"),
    45: (HEALTHY, "preemptive cleanup after an earlier error"),
    48: (DRAIN, "double-bit ECC error"),
    63: (DEGRADED, "ECC page retirement or row remap recorded; reset when idle"),
    64: (DRAIN, "ECC page retirement or row remap failed to record"),
    74: (DRAIN, "NVLink error"),
    79: (DRAIN, "GPU has fallen off the bus"),
    92: (DEGRADED, "high single-bit ECC error rate"),
    94: (DEGRADED, "contained ECC error; the affected application was stopped"),
    95: (DRAIN, "uncontained ECC error; GPU needs a reset"),
    119: (DRAIN, "GSP firmware RPC timeout"),
    120: (DRAIN, "GSP firmware error"),
}
XID_LINE = re.compile(r"NVRM: Xid \(PCI:(?P<bus>[0-9A-Fa-f:.]+)\): (?P<xid>\d+)")

# Clock throttle reason bits that mean hardware trouble. Idle, application
# clocks and the software power cap are normal operation.
THROTTLE_BITS = {
    0x8: "HW slowdown",
    0x20: "SW thermal slowdown",
    0x40: "HW thermal slowdown",
    0x80: "HW power brake",
}


@dataclass
class Finding:
    verdict: str
    gpu: str
    check: str
    detail: str


@dataclass
class Report:
    node: str
    findings: list[Finding] = field(default_factory=list)

    @property
    def verdict(self) -> str:
        return max((f.verdict for f in self.findings), key=RANK.get, default=HEALTHY)

    def add(self, verdict: str, gpu: str, check: str, detail: str) -> None:
        self.findings.append(Finding(verdict, gpu, check, detail))


def number(value: str) -> float | None:
    """nvidia-smi writes [N/A] or [Not Supported] where a GPU lacks a field."""
    value = (value or "").strip()
    if not value or value.startswith("["):
        return None
    try:
        return float(int(value, 16)) if value.lower().startswith("0x") else float(value)
    except ValueError:
        return None


def parse_csv(text: str, fields: tuple[str, ...]) -> list[dict[str, str]]:
    rows = []
    for record in csv.reader(io.StringIO(text), skipinitialspace=True):
        if record:
            # Short rows (older drivers) leave trailing fields unset rather than failing.
            rows.append(dict(zip(fields, (v.strip() for v in record), strict=False)))
    return rows


def normalise_bus(bus_id: str) -> str:
    """00000000:3B:00.0 and 0000:3b:00 name the same device."""
    parts = bus_id.lower().split(":")
    if len(parts) >= 3:
        parts[0] = parts[0][-4:]
    return ":".join(parts).split(".")[0]


def check_gpus(report: Report, gpus: list[dict[str, str]], args) -> None:
    if args.expect_gpus is not None and len(gpus) < args.expect_gpus:
        report.add(DRAIN, "-", "count",
                   f"{len(gpus)} of {args.expect_gpus} GPUs visible; one may have fallen off the bus")

    for gpu in gpus:
        name = f"GPU{gpu.get('index', '?')} {gpu.get('pci.bus_id', '')}".strip()

        volatile = number(gpu.get("ecc.errors.uncorrected.volatile.total", ""))
        if volatile:
            report.add(DRAIN, name, "ecc", f"{volatile:.0f} uncorrected ECC error(s) since the last reset")
        aggregate = number(gpu.get("ecc.errors.uncorrected.aggregate.total", ""))
        if aggregate and not volatile:
            report.add(DEGRADED, name, "ecc",
                       f"{aggregate:.0f} uncorrected ECC error(s) over its lifetime; watch for recurrence")

        temperature = number(gpu.get("temperature.gpu", ""))
        if temperature is not None and temperature >= args.temp_critical:
            report.add(DRAIN, name, "thermal", f"{temperature:.0f}C, at or above {args.temp_critical}C")
        elif temperature is not None and temperature >= args.temp_warn:
            report.add(DEGRADED, name, "thermal", f"{temperature:.0f}C, at or above {args.temp_warn}C")

        reasons = number(gpu.get("clocks_throttle_reasons.active", ""))
        active = [label for bit, label in THROTTLE_BITS.items() if reasons and int(reasons) & bit]
        if active:
            report.add(DEGRADED, name, "throttle", "clocks held down by " + ", ".join(active))

        # Width does not change at idle, so a narrower link is a seating, riser
        # or cable fault. Generation does drop at idle to save power, so a
        # lower generation alone is not reported.
        width, width_max = (number(gpu.get(f"pcie.link.width.{k}", "")) for k in ("current", "max"))
        if width and width_max and width < width_max:
            report.add(DEGRADED, name, "pcie",
                       f"link trained at x{width:.0f} of x{width_max:.0f}; reseat or check the riser")


def check_remaps(report: Report, remaps: list[dict[str, str]]) -> None:
    for row in remaps:
        bus = row.get("gpu_bus_id", "?")
        if row.get("remapped_rows.failure", "").lower() in ("yes", "1"):
            report.add(DRAIN, bus, "row-remap", "row remapping failed; the GPU needs replacing")
        elif row.get("remapped_rows.pending", "").lower() in ("yes", "1"):
            report.add(DEGRADED, bus, "row-remap", "row remap pending; takes effect on the next GPU reset")


def check_xids(report: Report, kernel_log: str, gpus: list[dict[str, str]]) -> None:
    names = {normalise_bus(g.get("pci.bus_id", "")): f"GPU{g.get('index', '?')}" for g in gpus}
    seen: dict[tuple[str, int], int] = {}
    for match in XID_LINE.finditer(kernel_log or ""):
        key = (normalise_bus(match["bus"]), int(match["xid"]))
        seen[key] = seen.get(key, 0) + 1

    for (bus, xid), count in sorted(seen.items()):
        verdict, meaning = XID_POLICY.get(xid, (DEGRADED, "not in the policy table; look it up"))
        if verdict == HEALTHY:
            continue
        report.add(verdict, f"{names.get(bus, 'GPU?')} {bus}", f"xid {xid}",
                   f"{meaning} ({count}x)")


def run(argv: list[str]) -> tuple[int, str]:
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 255, str(exc)
    return proc.returncode, proc.stdout if proc.returncode == 0 else proc.stderr


def collect(args) -> tuple[list[dict], list[dict], str, list[str]]:
    """Gather inputs live, or from files captured earlier with the same commands."""
    problems = []
    if args.from_dir:
        base = Path(args.from_dir)

        def read(name):
            path = base / name
            return path.read_text() if path.exists() else ""

        return (parse_csv(read("gpus.csv"), GPU_FIELDS), parse_csv(read("remapped.csv"), REMAP_FIELDS),
                read("kernel.log"), problems)

    rc, out = run([args.nvidia_smi, f"--query-gpu={','.join(GPU_FIELDS)}",
                   "--format=csv,noheader,nounits"])
    if rc != 0:
        problems.append(f"nvidia-smi failed: {out.strip()[:200]}")
        out = ""
    gpus = parse_csv(out, GPU_FIELDS)

    # Pre-Ampere GPUs have no row remapping; the query fails there and that is fine.
    rc, remap_out = run([args.nvidia_smi, f"--query-remapped-rows={','.join(REMAP_FIELDS)}",
                         "--format=csv,noheader"])
    remaps = parse_csv(remap_out, REMAP_FIELDS) if rc == 0 else []

    rc, log = run(["journalctl", "-k", "--no-pager", "-o", "cat", "--since", args.since])
    if rc != 0:
        rc, log = run(["dmesg"])
    if rc != 0:
        problems.append("could not read the kernel log; Xid events not checked")
        log = ""
    return gpus, remaps, log, problems


def cordon(node: str, report: Report, assume_yes: bool) -> int:
    reason = "; ".join(f"{f.gpu} {f.check}" for f in report.findings if f.verdict == DRAIN)[:200]
    commands = [
        ["kubectl", "cordon", node],
        ["kubectl", "taint", "nodes", node, "gpu-health=drain:NoSchedule", "--overwrite"],
        ["kubectl", "annotate", "node", node, f"gpu-health/reason={reason}", "--overwrite"],
    ]
    if not assume_yes:
        # stderr, so --format json on stdout stays parseable
        for command in commands:
            print("would run:", " ".join(command), file=sys.stderr)
        print("dry run; pass --yes to cordon", file=sys.stderr)
        return 0
    for command in commands:
        rc, out = run(command)
        if rc != 0:
            print(f"failed: {' '.join(command)}: {out.strip()}", file=sys.stderr)
            return 2
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--expect-gpus", type=int, help="GPUs this node should have")
    parser.add_argument("--temp-warn", type=int, default=85, help="degraded at or above, C")
    parser.add_argument("--temp-critical", type=int, default=92, help="drain at or above, C")
    parser.add_argument("--since", default="-24h", help="kernel log window, journalctl syntax")
    parser.add_argument("--nvidia-smi", default="nvidia-smi")
    parser.add_argument("--from-dir", help="read gpus.csv, remapped.csv, kernel.log from here")
    parser.add_argument("--node", default=None, help="Kubernetes node name (default: hostname)")
    parser.add_argument("--cordon", action="store_true", help="cordon and taint the node on DRAIN")
    parser.add_argument("--yes", action="store_true", help="actually run the kubectl commands")
    parser.add_argument("--format", choices=("table", "json"), default="table")
    args = parser.parse_args(argv)

    node = args.node or socket.gethostname()
    gpus, remaps, log, problems = collect(args)
    report = Report(node)
    for problem in problems:
        report.add(DEGRADED, "-", "collect", problem)
    if not gpus and not args.from_dir and not problems:
        report.add(DEGRADED, "-", "collect", "nvidia-smi listed no GPUs")
    check_gpus(report, gpus, args)
    check_remaps(report, remaps)
    check_xids(report, log, gpus)

    findings = sorted(report.findings, key=lambda f: (-RANK[f.verdict], f.gpu))
    if args.format == "json":
        print(json.dumps({"node": node, "verdict": report.verdict, "gpus": len(gpus),
                          "findings": [f.__dict__ for f in findings]}, indent=2))
    else:
        print(f"{node}: {report.verdict} ({len(gpus)} GPU(s))")
        for f in findings:
            print(f"  {f.verdict:<8} {f.gpu:<26} {f.check:<10} {f.detail}")

    if report.verdict == DRAIN and args.cordon and cordon(node, report, args.yes) != 0:
        return 2
    return RANK[report.verdict]


if __name__ == "__main__":
    raise SystemExit(main())
