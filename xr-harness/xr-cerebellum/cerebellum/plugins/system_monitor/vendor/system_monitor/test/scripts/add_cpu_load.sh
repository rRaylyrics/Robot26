#!/usr/bin/env bash
# 按「全核平均负载」制造 CPU 压力，用于验证 system_monitor CPU 指标。
#
# 用法:
#   ./add_cpu_load.sh PERCENT [DURATION_SEC]
#
# 参数:
#   PERCENT      0~100+，表示所有逻辑核的平均占用目标（100 ≈ 打满全部核心）
#   DURATION_SEC 持续秒数；省略或 0 表示直到 Ctrl+C
#
# 示例:
#   ./add_cpu_load.sh 50        # 全核平均约 50%，Ctrl+C 停止
#   ./add_cpu_load.sh 100 30    # 全核 100% 持续 30 秒

set -euo pipefail

usage() {
    sed -n '2,12p' "$0"
    exit "${1:-0}"
}

if [[ $# -lt 1 ]] || [[ "${1:-}" == "-h" ]] || [[ "${1:-}" == "--help" ]]; then
    usage 0
fi

PERCENT="$1"
DURATION="${2:-0}"

if ! [[ "$PERCENT" =~ ^[0-9]+([.][0-9]+)?$ ]]; then
    echo "error: PERCENT must be a number, got: $PERCENT" >&2
    exit 1
fi

if ! [[ "$DURATION" =~ ^[0-9]+$ ]]; then
    echo "error: DURATION_SEC must be a non-negative integer, got: $DURATION" >&2
    exit 1
fi

if ! command -v python3 >/dev/null 2>&1; then
    echo "error: python3 is required" >&2
    exit 1
fi

NCORES="$(nproc)"
echo "Starting CPU load: target=${PERCENT}% (all ${NCORES} cores), duration=${DURATION}s (0=until Ctrl+C)"

python3 - "$PERCENT" "$DURATION" "$NCORES" <<'PY'
import multiprocessing as mp
import sys
import time


def cpu_worker(load_percent: float) -> None:
    window = 0.05
    busy = window * min(max(load_percent, 0.0), 100.0) / 100.0
    idle = window - busy
    while True:
        end = time.time() + busy
        while time.time() < end:
            pass
        if idle > 0:
            time.sleep(idle)


def main() -> None:
    percent = float(sys.argv[1])
    duration = int(sys.argv[2])
    ncores = int(sys.argv[3])

    procs: list[mp.Process] = []
    for _ in range(ncores):
        p = mp.Process(target=cpu_worker, args=(percent,), daemon=True)
        p.start()
        procs.append(p)

    try:
        if duration > 0:
            time.sleep(duration)
        else:
            while True:
                time.sleep(3600)
    except KeyboardInterrupt:
        pass
    finally:
        for p in procs:
            if p.is_alive():
                p.terminate()
        for p in procs:
            p.join(timeout=1)


if __name__ == "__main__":
    main()
PY

echo "CPU load stopped."
