#!/bin/sh
# Compatibility entrypoint kept for `bash cerebellum/task_card.sh`.
# Implementation lives in cerebellum/scripts/task_card.sh.
set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
exec sh "$SCRIPT_DIR/scripts/task_card.sh" "$@"
