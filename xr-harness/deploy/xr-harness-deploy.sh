#!/bin/sh
# Compatibility entry point for the pinned main deployment.
set -eu
exec "$(dirname "$0")/../xr-harness" install "$@"
