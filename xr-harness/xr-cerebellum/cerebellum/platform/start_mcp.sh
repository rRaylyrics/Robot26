#!/usr/bin/env bash
set -euo pipefail

# Standalone control-plane MCP launcher.  It intentionally does not import the
# robot/hardware MCP server and does not install packages behind the operator's
# back.  Install the optional dependency once in the selected environment:
#   python3 -m pip install 'mcp>=1.27,<2'

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PYTHON_BIN="${CEREBELLUM_PLATFORM_MCP_PYTHON:-python3}"

if ! "$PYTHON_BIN" -c 'import mcp' >/dev/null 2>&1; then
  echo "具身联调平台 MCP 需要可选依赖 mcp>=1.27,<2。请先执行：" >&2
  echo "  $PYTHON_BIN -m pip install 'mcp>=1.27,<2'" >&2
  exit 2
fi

exec "$PYTHON_BIN" "$SCRIPT_DIR/platform_mcp.py" "$@"
