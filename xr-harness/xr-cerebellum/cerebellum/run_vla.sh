#!/usr/bin/env bash
# Compatibility entrypoint kept for the historical bare-metal command
# `bash cerebellum/run_vla.sh "<instruction>" [cycles]`.
# Implementation lives in cerebellum/scripts/run_vla.sh.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec bash "$SCRIPT_DIR/scripts/run_vla.sh" "$@"
