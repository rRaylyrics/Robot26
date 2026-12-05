#!/usr/bin/env bash
# 创建指定大小的磁盘文件，用于验证 ROM 使用率等指标。
#
# 用法:
#   ./add_rom_file.sh SIZE_GB [OUTPUT_DIR] [DURATION_SEC]
#
# 参数:
#   SIZE_GB      文件大小（GB，支持小数，如 1.5）
#   OUTPUT_DIR   输出目录，默认 /tmp/system_monitor_test
#   DURATION_SEC 保留秒数，默认 60；0 表示直到 Ctrl+C
#
# 默认 60 秒后自动删除；Ctrl+C / SIGTERM 也会删除文件。
#
# 示例:
#   ./add_rom_file.sh 2
#   ./add_rom_file.sh 0.5 /tmp 120

set -euo pipefail

usage() {
    sed -n '2,15p' "$0"
    exit "${1:-0}"
}

if [[ $# -lt 1 ]] || [[ "${1:-}" == "-h" ]] || [[ "${1:-}" == "--help" ]]; then
    usage 0
fi

SIZE_GB="$1"
OUT_DIR="${2:-/tmp/system_monitor_test}"
DURATION="${3:-60}"

if ! [[ "$SIZE_GB" =~ ^[0-9]+([.][0-9]+)?$ ]]; then
    echo "error: SIZE_GB must be a number, got: $SIZE_GB" >&2
    exit 1
fi

if ! [[ "$DURATION" =~ ^[0-9]+$ ]]; then
    echo "error: DURATION_SEC must be a non-negative integer, got: $DURATION" >&2
    exit 1
fi

mkdir -p "$OUT_DIR"
FILE="$OUT_DIR/system_monitor_fill_$(date +%s)_${SIZE_GB}gb.bin"

cleanup() {
    if [[ -n "${FILE:-}" && -f "$FILE" ]]; then
        rm -f "$FILE"
        echo "Deleted: $FILE"
    fi
}

trap cleanup EXIT INT TERM

BYTES="$(python3 - "$SIZE_GB" <<'PY'
import sys
gb = float(sys.argv[1])
print(int(gb * 1024 * 1024 * 1024))
PY
)"

echo "Creating ${SIZE_GB} GiB file: $FILE (${BYTES} bytes)"

if command -v fallocate >/dev/null 2>&1; then
    fallocate -l "$BYTES" "$FILE"
else
    dd if=/dev/zero of="$FILE" bs=1M count=$((BYTES / 1024 / 1024)) status=progress 2>/dev/null \
        || dd if=/dev/zero of="$FILE" bs=1M count=$((BYTES / 1024 / 1024))
fi

echo "File ready. Will delete in ${DURATION}s (0=until Ctrl+C)"

if [[ "$DURATION" -gt 0 ]]; then
    sleep "$DURATION"
else
    while true; do sleep 3600; done
fi
