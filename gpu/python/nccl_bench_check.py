#!/usr/bin/env python3
# Author: Sai Kolanupaka
"""Judge an nccl-tests run against a recorded baseline.

nccl-tests (all_reduce_perf and friends) print one row per message size. For
large messages the bus bandwidth column is what the fabric and NVLink can
actually sustain, so a drop there after a driver, firmware or topology change
is the regression worth catching before researchers do. Any non-zero #wrong
means the collective returned bad data, which is worse than slow.

    ./nccl_bench.sh 8 | ./nccl_bench_check.py --record-baseline baselines/h100x8.json
    ./nccl_bench.sh 8 | ./nccl_bench_check.py --baseline baselines/h100x8.json
    ./nccl_bench_check.py --baseline baselines/h100x8.json --input run.log --tolerance 0.07

Exit 0 within tolerance, 1 regression, 2 wrong results or nothing to judge.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

# size count type redop root | time algbw busbw #wrong | time algbw busbw #wrong
ROW = re.compile(
    r"^\s*(?P<size>\d+)\s+(?P<count>\d+)\s+(?P<type>\w+)\s+(?P<redop>\w+)\s+(?P<root>-?\d+)"
    r"\s+(?P<time>[\d.]+)\s+(?P<algbw>[\d.]+)\s+(?P<busbw>[\d.]+)\s+(?P<wrong>\S+)"
    r"(?:\s+(?P<itime>[\d.]+)\s+(?P<ialgbw>[\d.]+)\s+(?P<ibusbw>[\d.]+)\s+(?P<iwrong>\S+))?"
)


def parse(text: str) -> dict[int, dict]:
    """Message size -> out-of-place and in-place bus bandwidth, and #wrong."""
    rows = {}
    for line in text.splitlines():
        if line.lstrip().startswith("#"):
            continue
        match = ROW.match(line)
        if not match:
            continue
        wrong = [w for w in (match["wrong"], match["iwrong"]) if w is not None]
        rows[int(match["size"])] = {
            "busbw": float(match["busbw"]),
            "busbw_inplace": float(match["ibusbw"]) if match["ibusbw"] else None,
            # N/A appears when -c 0 disables checking: unknown, not wrong.
            "wrong": sum(int(w) for w in wrong if w.isdigit()),
        }
    return rows


def compare(run: dict[int, dict], baseline: dict[int, float], tolerance: float,
            min_size: int) -> list[dict]:
    findings = []
    for size, row in sorted(run.items()):
        if row["wrong"]:
            findings.append({"severity": "CRITICAL", "size": size,
                             "detail": f"{row['wrong']} wrong result(s): data corruption"})
        expected = baseline.get(size)
        if size < min_size or not expected:
            continue
        got = row["busbw"]
        if got < expected * (1 - tolerance):
            findings.append({"severity": "REGRESSION", "size": size,
                             "detail": f"busbw {got:.1f} GB/s vs baseline {expected:.1f} "
                                       f"({(got / expected - 1) * 100:+.1f}%)"})
    missing = sorted(s for s in baseline if s >= min_size and s not in run)
    if missing:
        findings.append({"severity": "REGRESSION", "size": missing[0],
                         "detail": f"{len(missing)} baseline size(s) missing from this run"})
    return findings


def human(size: int) -> str:
    for unit in ("B", "KiB", "MiB", "GiB"):
        if size < 1024:
            return f"{size:g}{unit}"
        size /= 1024
    return f"{size:g}TiB"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--input", help="nccl-tests output file (default: stdin)")
    parser.add_argument("--baseline", help="baseline JSON to compare against")
    parser.add_argument("--record-baseline", help="write this run as a baseline JSON")
    parser.add_argument("--tolerance", type=float, default=0.05,
                        help="allowed busbw drop as a fraction (default 0.05)")
    parser.add_argument("--min-size", type=int, default=64 * 1024 * 1024,
                        help="only judge sizes at least this large; small ones are latency-bound")
    args = parser.parse_args(argv)

    text = Path(args.input).read_text() if args.input else sys.stdin.read()
    run = parse(text)
    if not run:
        print("no nccl-tests result rows found", file=sys.stderr)
        return 2

    if args.record_baseline:
        if any(row["wrong"] for row in run.values()):
            print("refusing to record a baseline from a run with wrong results", file=sys.stderr)
            return 2
        Path(args.record_baseline).parent.mkdir(parents=True, exist_ok=True)
        Path(args.record_baseline).write_text(json.dumps(
            {str(size): row["busbw"] for size, row in sorted(run.items())}, indent=2) + "\n")
        print(f"recorded {len(run)} sizes to {args.record_baseline}")
        return 0

    baseline = {}
    if args.baseline:
        baseline = {int(k): float(v) for k, v in json.loads(Path(args.baseline).read_text()).items()}
    findings = compare(run, baseline, args.tolerance, args.min_size)

    peak = max(run.items(), key=lambda kv: kv[1]["busbw"])
    print(f"{len(run)} sizes, peak busbw {peak[1]['busbw']:.1f} GB/s at {human(peak[0])}")
    for f in findings:
        print(f"  {f['severity']:<10} {human(f['size']):>8}  {f['detail']}")
    if any(f["severity"] == "CRITICAL" for f in findings):
        return 2
    return 1 if findings else 0


if __name__ == "__main__":
    raise SystemExit(main())
