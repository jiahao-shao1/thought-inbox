#!/bin/sh
# Sync thought-inbox journals and digest reports into your AI agent / LLM wiki directory.
# Preserves at-rest encryption (.md.gpg) if encryption is enabled.
# Config: ~/.thought-inbox/env (VJ_DATA, VJ_SYNC_DIR)
set -eu
ENV_FILE="${VJ_ENV_FILE:-$HOME/.thought-inbox/env}"
if [ -f "$ENV_FILE" ]; then
  set -a; . "$ENV_FILE"; set +a
fi

VJ_DATA="${VJ_DATA:-$HOME/thought-inbox-data}"
if [ -z "${VJ_SYNC_DIR:-}" ]; then
  echo "VJ_SYNC_DIR is not set; skipping sync." >&2
  exit 0
fi

mkdir -p "$VJ_SYNC_DIR/journal" "$VJ_SYNC_DIR/reports"
chmod 700 "$VJ_SYNC_DIR" "$VJ_SYNC_DIR/journal" "$VJ_SYNC_DIR/reports"

if [ -d "$VJ_DATA/journal" ]; then
  rsync -a "$VJ_DATA/journal/" "$VJ_SYNC_DIR/journal/"
fi
if [ -d "$VJ_DATA/reports" ]; then
  rsync -a "$VJ_DATA/reports/" "$VJ_SYNC_DIR/reports/"
fi
find "$VJ_SYNC_DIR" -type d -exec chmod 700 {} +
find "$VJ_SYNC_DIR" -type f -exec chmod 600 {} +
