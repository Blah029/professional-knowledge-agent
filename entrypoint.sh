#!/bin/sh
# pk-processor entrypoint.
# Resolves the project root (PK_ROOT, default /workspace) and hands control to
# the repository CLI. The Pi agent configuration (models.json etc.) is shared
# from the host via the PK_PI_AGENT_DIR mount, not baked into the image.
set -eu

PK_ROOT="${PK_ROOT:-/workspace}"
exec "$PK_ROOT/scripts/pk" "$@"
