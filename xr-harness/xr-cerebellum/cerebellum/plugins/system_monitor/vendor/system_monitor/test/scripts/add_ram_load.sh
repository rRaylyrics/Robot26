#!/usr/bin/env bash
# 分配并占用指定大小的内存，用于验证 system_monitor 内存指标。
#
# 用法:
#   ./add_ram_load.sh SIZE [DURATION_SEC]
#
# 参数:
#   SIZE         内存大小，支持后缀 M/m/G/g（如 512M、2G、1536M）
#   DURATION_SEC 持续秒数；省略或 0 表示直到 Ctrl+C
#
# 示例:
#   ./add_ram_load.sh 2G
#   ./add_ram_load.sh 512M 60

set -euo pipefail

usage() {
    sed -n '2,12p' "$0"
    exit "${1:-0}"
}

parse_size_bytes() {
    local raw="$1"
    if [[ "$raw" =~ ^([0-9]+)[Mm]$ ]]; then
        echo $((${BASH_REMATCH[1]} * 1024 * 1024))
    elif [[ "$raw" =~ ^([0-9]+)[Gg]$ ]]; then
        echo $((${BASH_REMATCH[1]} * 1024 * 1024 * 1024))
    elif [[ "$raw" =~ ^[0-9]+$ ]]; then
        # 纯数字默认 MB
        echo $(($raw * 1024 * 1024))
    else
        echo "error: invalid SIZE '$raw', use e.g. 512M or 2G" >&2
        return 1
    fi
}

if [[ $# -lt 1 ]] || [[ "${1:-}" == "-h" ]] || [[ "${1:-}" == "--help" ]]; then
    usage 0
fi

SIZE="$1"
DURATION="${2:-0}"
BYTES="$(parse_size_bytes "$SIZE")" || exit 1

if ! [[ "$DURATION" =~ ^[0-9]+$ ]]; then
    echo "error: DURATION_SEC must be a non-negative integer, got: $DURATION" >&2
    exit 1
fi

if ! command -v python3 >/dev/null 2>&1; then
    echo "error: python3 is required" >&2
    exit 1
fi

MB=$((BYTES / 1024 / 1024))
echo "Allocating ~${MB} MiB RAM, duration=${DURATION}s (0=until Ctrl+C)"

python3 - "$BYTES" "$DURATION" <<'PY'
import sys
import time


def main() -> None:
    size = int(sys.argv[1])
    duration = int(sys.argv[2])

    print(f"touching {size} bytes ...", flush=True)
    buf = bytearray(size)
    step = 4096
    for i in range(0, size, step):
        buf[i] = 1
    print("memory held", flush=True)

    try:
        if duration > 0:
            time.sleep(duration)
        else:
            while True:
                time.sleep(3600)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
PY

echo "RAM load released."
