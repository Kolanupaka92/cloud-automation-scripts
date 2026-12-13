#!/usr/bin/env bash
# Author: Sai Kolanupaka
#
# Run nccl-tests all_reduce_perf across this node's GPUs and print its output,
# ready to pipe into nccl_bench_check.py.
#
#   ./nccl_bench.sh 8 | ../python/nccl_bench_check.py --baseline baselines/h100x8.json
#   NCCL_TESTS_DIR=/opt/nccl-tests/build ./nccl_bench.sh 8 -b 1M -e 4G
#
# Multi-node runs go through your launcher (mpirun or srun) with the same
# binary and flags; this script is the single-node smoke test after a driver,
# firmware or NCCL change.

set -euo pipefail

gpus="${1:-}"
if [[ -z "$gpus" || ! "$gpus" =~ ^[0-9]+$ ]]; then
    echo "usage: $0 <gpus-per-node> [extra all_reduce_perf flags]" >&2
    exit 2
fi
shift

bin="${NCCL_TESTS_DIR:-/opt/nccl-tests/build}/all_reduce_perf"
if [[ ! -x "$bin" ]]; then
    echo "all_reduce_perf not found at $bin; set NCCL_TESTS_DIR" >&2
    exit 2
fi

visible="$(nvidia-smi --list-gpus 2>/dev/null | wc -l | tr -d ' ')"
if (( visible < gpus )); then
    echo "only $visible GPU(s) visible, asked for $gpus; run gpu_health_check.py first" >&2
    exit 2
fi

# 8 bytes to 8 GiB, doubling; 5 warmup and 20 timed iterations; check results
# (-c 1) so a corrupting collective shows up as #wrong rather than as speed.
# Caller flags come last so they override these defaults.
exec "$bin" -g "$gpus" -b 8 -e 8G -f 2 -w 5 -n 20 -c 1 "$@"
