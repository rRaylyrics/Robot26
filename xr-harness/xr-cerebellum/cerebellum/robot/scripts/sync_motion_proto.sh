#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CLIENT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
DEFAULT_RPC_DIR="$(cd "$CLIENT_DIR/.." && pwd)/motion"
RPC_DIR="${1:-${CEREBELLUM_MOTION_ROOT:-$DEFAULT_RPC_DIR}}"
OUTPUT_DIR="$CLIENT_DIR/src/cerebellum_robot"
PROTO_FILE="$RPC_DIR/motion.proto"

if [[ ! -f "$PROTO_FILE" ]]; then
  echo "Robocontrol proto not found: $PROTO_FILE" >&2
  echo "Pass the server checkout or set CEREBELLUM_MOTION_ROOT." >&2
  exit 1
fi

cp "$RPC_DIR/motion_pb2.py" "$OUTPUT_DIR/"
cp "$RPC_DIR/motion_pb2_grpc.py" "$OUTPUT_DIR/"

python3 - "$OUTPUT_DIR/motion_pb2_grpc.py" <<'PY'
from pathlib import Path
import sys

path = Path(sys.argv[1])
text = path.read_text(encoding="utf-8")
text = text.replace(
    "import motion_pb2 as motion__pb2",
    "from . import motion_pb2 as motion__pb2",
)
path.write_text(text, encoding="utf-8")
PY

echo "Updated $OUTPUT_DIR/motion_pb2*.py"
