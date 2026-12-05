#!/usr/bin/env bash
set -euo pipefail
export PYTHONDONTWRITEBYTECODE=1

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# GUI-launched MCP hosts do not necessarily inherit the Plan service key.
# Load it from a private local file only when the environment did not provide it.
PLAN_KEY_FILE="${WALLX_VLM_API_KEY_FILE:-$HOME/.config/robot_mcp/wallx_vlm_api_key}"
if [[ -z "${WALLX_VLM_API_KEY:-}" && -r "$PLAN_KEY_FILE" ]]; then
  IFS= read -r WALLX_VLM_API_KEY < "$PLAN_KEY_FILE" || true
  export WALLX_VLM_API_KEY
fi

# Always load this client bundle's source. The selected Python environment may
# contain an editable install of another robot-toolset checkout.
export PYTHONPATH="$SCRIPT_DIR/src${PYTHONPATH:+:$PYTHONPATH}"
PYTHON_BIN="${CEREBELLUM_ROBOT_CLIENT_PYTHON:-}"

if [[ -z "$PYTHON_BIN" ]]; then
  for candidate in \
    "$HOME/miniforge3/envs/enpire/bin/python" \
    "$HOME/miniconda3/envs/enpire/bin/python"; do
    if [[ -x "$candidate" ]]; then
      PYTHON_BIN="$candidate"
      break
    fi
  done
fi

if [[ -z "$PYTHON_BIN" ]]; then
  VENV_DIR="$SCRIPT_DIR/.venv"
  if [[ ! -x "$VENV_DIR/bin/python" ]]; then
    echo "Creating standalone MCP environment at $VENV_DIR" >&2
    python3 -m venv "$VENV_DIR"
  fi
  PYTHON_BIN="$VENV_DIR/bin/python"
fi

if ! "$PYTHON_BIN" -c 'import mcp, cerebellum_robot.server' >/dev/null 2>&1; then
  echo "Installing robot-toolset MCP dependencies with $PYTHON_BIN" >&2
  "$PYTHON_BIN" -m pip install -e "$SCRIPT_DIR" >&2
  # Setuptools creates this source metadata during editable installation. The
  # installed dist-info and editable path hook are sufficient at runtime.
  rm -rf \
    "$SCRIPT_DIR/build" \
    "$SCRIPT_DIR/src/cerebellum_robot.egg-info"
fi

CONFIG="${CEREBELLUM_ROBOT_CONFIG:-$SCRIPT_DIR/robot.yaml}"
TRANSPORT="${1:-}"

args=(--config "$CONFIG")
if [[ -n "$TRANSPORT" ]]; then
  args+=(--transport "$TRANSPORT")
fi

exec "$PYTHON_BIN" -m cerebellum_robot.server \
  "${args[@]}"
