#!/usr/bin/env bash
# 对指定路径制造持续磁盘读写，用于验证 disk_io 指标。
#
# 用法:
#   ./add_rom_io_load.sh [TARGET_DIR] [DURATION_SEC] [WRITE_MB_PER_SEC]
#
# 参数:
#   TARGET_DIR         读写目录（应在真实磁盘分区上），默认 /tmp/system_monitor_io
#   DURATION_SEC       持续秒数，默认 60；0 表示直到 Ctrl+C
#   WRITE_MB_PER_SEC   写入吞吐目标（MiB/s），默认 32
#
# 退出或 Ctrl+C 时会删除临时文件。
#
# 示例:
#   ./add_rom_io_load.sh
#   ./add_rom_io_load.sh /var/tmp 120 64

set -euo pipefail

usage() {
    sed -n '2,14p' "$0"
    exit "${1:-0}"
}

if [[ "${1:-}" == "-h" ]] || [[ "${1:-}" == "--help" ]]; then
    usage 0
fi

TARGET_DIR="${1:-/tmp/system_monitor_io}"
DURATION="${2:-60}"
WRITE_MBPS="${3:-32}"

if ! [[ "$DURATION" =~ ^[0-9]+$ ]]; then
    echo "error: DURATION_SEC must be a non-negative integer, got: $DURATION" >&2
    exit 1
fi

if ! [[ "$WRITE_MBPS" =~ ^[0-9]+$ ]] || [[ "$WRITE_MBPS" -lt 1 ]]; then
    echo "error: WRITE_MB_PER_SEC must be a positive integer, got: $WRITE_MBPS" >&2
    exit 1
fi

mkdir -p "$TARGET_DIR"
IO_FILE="$TARGET_DIR/system_monitor_io_$$.bin"
BLOCK_MB=64

cleanup() {
    rm -f "$IO_FILE"
    echo "Stopped disk I/O load, removed: $IO_FILE"
}

trap cleanup EXIT INT TERM

echo "Disk I/O load: dir=$TARGET_DIR, ~${WRITE_MBPS} MiB/s write+read, duration=${DURATION}s (0=until Ctrl+C)"

if ! command -v dd >/dev/null 2>&1; then
    echo "error: dd is required" >&2
    exit 1
fi

end_ts=0
if [[ "$DURATION" -gt 0 ]]; then
    end_ts=$((SECONDS + DURATION))
fi

while true; do
    dd if=/dev/zero of="$IO_FILE" bs=1M count="$BLOCK_MB" conv=fdatasync status=none 2>/dev/null \
        || dd if=/dev/zero of="$IO_FILE" bs=1M count="$BLOCK_MB" status=none

    dd if="$IO_FILE" of=/dev/null bs=1M status=none 2>/dev/null || true

    # 粗略限速：每 BLOCK_MB 写入后 sleep，使平均吞吐接近 WRITE_MBPS
    sleep_sec="$(python3 - "$BLOCK_MB" "$WRITE_MBPS" <<'PY'
import sys
block, target = int(sys.argv[1]), int(sys.argv[2])
print(max(0.0, block / target - 0.05))
PY
)"
    sleep "$sleep_sec"

    if [[ "$DURATION" -gt 0 && "$SECONDS" -ge "$end_ts" ]]; then
        break
    fi
done
