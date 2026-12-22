#!/bin/sh
# Sync thought-inbox journals and digest reports into your AI agent / LLM wiki directory.
# Preserves at-rest encryption (.md.gpg) if encryption is enabled.
# Config: ~/.thought-inbox/env (VJ_DATA, VJ_SYNC_DIR)
set -eu
ENV_FILE="${VJ_ENV_FILE:-$HOME/.thought-inbox/env}"
if [ -f "$ENV_FILE" ]; then
  # shellcheck disable=SC1090
  set -a; . "$ENV_FILE"; set +a
fi

VJ_DATA="${VJ_DATA:-$HOME/thought-inbox-data}"
if [ -z "${VJ_SYNC_DIR:-}" ]; then
  echo "VJ_SYNC_DIR is not set; skipping sync." >&2
  exit 0
fi

umask 077
set -- -rt
if [ -n "${VJ_GPG_RECIPIENT:-}" ] || [ "${VJ_ALLOW_PLAINTEXT:-0}" != 1 ]; then
  set -- "$@" --include='*/' --include='*.gpg' --exclude='*'
fi
for subdir in journal reports; do
  src="$VJ_DATA/$subdir"
  dst="$VJ_SYNC_DIR/$subdir"
  [ -d "$src" ] || continue
  if [ -L "$dst" ]; then
    echo "Refusing to sync into a symlink" >&2
    exit 1
  fi
  mkdir -p "$dst"
  rsync "$@" "$src/" "$dst/"
  find "$dst" -type d -exec chmod 700 {} +
  find "$dst" -type f -exec chmod 600 {} +
done
