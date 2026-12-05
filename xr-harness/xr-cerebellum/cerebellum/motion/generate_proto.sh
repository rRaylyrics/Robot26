#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PYTHON_BIN="${PROTOC_PYTHON:-python3}"

cd "$SCRIPT_DIR"
"$PYTHON_BIN" -m grpc_tools.protoc \
  -I. \
  --python_out=. \
  --grpc_python_out=. \
  motion.proto \
  robocontrol_service.proto

for generated in motion_pb2.py robocontrol_service_pb2.py; do
"$PYTHON_BIN" - "$SCRIPT_DIR/$generated" <<'PY'
from pathlib import Path
import re
import sys

path = Path(sys.argv[1])
source = path.read_text()
source = source.replace(
    "from google.protobuf import runtime_version as _runtime_version\n",
    "try:\n"
    "  from google.protobuf import runtime_version as _runtime_version\n"
    "except ImportError:\n"
    "  # Vendor protobuf omits this optional generated-code version helper.\n"
    "  _runtime_version = None\n",
    1,
)
pattern = re.compile(
    r"_runtime_version\.ValidateProtobufRuntimeVersion\(\n"
    r"(?P<body>(?:    .*\n)+?)"
    r"\)\n"
)
match = pattern.search(source)
if match is None:
    raise SystemExit("unexpected generated runtime-version block")
body = "".join("  " + line for line in match.group("body").splitlines(True))
guarded = (
    "if _runtime_version is not None:\n"
    "  _runtime_version.ValidateProtobufRuntimeVersion(\n"
    f"{body}"
    "  )\n"
)
path.write_text(source[:match.start()] + guarded + source[match.end():])
PY
done

# robot 镜像同步：cerebellum_robot 是 import 包，_grpc  stubs 的平铺
# `import motion_pb2` 在包内解析不到（2026-09-19 实锤：robot 集成测试
# collection 直接 ModuleNotFoundError）——镜像后必须把它改成包相对导入。
ROBOT_MIRROR="$SCRIPT_DIR/../robot/src/cerebellum_robot"
if [ -d "$ROBOT_MIRROR" ]; then
cp "$SCRIPT_DIR/motion_pb2.py" "$ROBOT_MIRROR/motion_pb2.py"
cp "$SCRIPT_DIR/motion_pb2_grpc.py" "$ROBOT_MIRROR/motion_pb2_grpc.py"
"$PYTHON_BIN" - "$ROBOT_MIRROR/motion_pb2_grpc.py" <<'PY'
from pathlib import Path
import sys

path = Path(sys.argv[1])
source = path.read_text()
patched = source.replace(
    "import motion_pb2 as motion__pb2",
    "from . import motion_pb2 as motion__pb2",
    1,
)
if patched == source:
    raise SystemExit("robot mirror grpc import line not found as expected")
path.write_text(patched)
PY
echo "Robot mirror synced (motion_pb2 + motion_pb2_grpc, package-relative import patched)."
fi

echo "Regenerated motion and legacy RPC stubs with vendor runtime compatibility."
