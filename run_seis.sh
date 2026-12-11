#!/usr/bin/env bash
#
# Runs the SEIS pipeline container.
# Usage: run_seis.sh [download|upload]   (default: download)

set -euo pipefail

KEY_DIR="/home/data_admin/keys"
IMAGE="seis-connector"

# --- Optional mode argument; main.py rejects anything but download or upload ---
MODE="${1:-download}"

# --- Prevent overlapping runs of the same mode ---
LOCK_FILE="/tmp/run_seis_${MODE}.lock"
exec 9> "$LOCK_FILE"
if ! flock -n 9; then
    echo "Another $MODE run is still in progress; skipping." >&2
    exit 0
fi

/usr/bin/docker run --rm \
    -v "$KEY_DIR/seis_pipeline:/root/.ssh/seis_pipeline:ro" \
    -v "$KEY_DIR/seis_known_hosts:/root/.ssh/known_hosts:ro" \
    "$IMAGE" "$MODE"
