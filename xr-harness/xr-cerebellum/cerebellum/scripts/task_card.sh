#!/bin/sh
set -eu
exec "${PYTHON:-python3}" "$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)/task_card_cli.py" "$@"
