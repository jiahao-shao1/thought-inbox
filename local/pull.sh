#!/bin/sh
# Ciphertext-only pull script (safe to run from cron every 5 minutes):
#   */5 * * * * /path/to/thought-inbox/local/pull.sh >> ~/.thought-inbox/pull.log 2>&1
#
# Pulls encrypted uploads (*.gpg) from the upload VPS into $VJ_DATA/inbox/
# using flock (prevents overlapping cron runs) and an optional local proxy
# (HTTP CONNECT or SOCKS5, with automatic fallback to direct SSH).
#
# Never decrypts or runs ASR in the background; use run_transcribe.sh on demand.
set -eu
ENV_FILE="${VJ_ENV_FILE:-$HOME/.thought-inbox/env}"
if [ -f "$ENV_FILE" ]; then
  set -a; . "$ENV_FILE"; set +a
fi

VJ_DATA="${VJ_DATA:-$HOME/thought-inbox-data}"
export VJ_DATA
export PATH="$HOME/.local/bin:$HOME/.cargo/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"

mkdir -p "$VJ_DATA/inbox"
chmod 700 "$VJ_DATA" "$VJ_DATA/inbox"

# Prevent overlapping cron runs (which would collide with remote rrsync lock).
exec 9>"$VJ_DATA/.pull.lock"
if ! flock -n 9; then
  exit 0
fi

# Optional local proxy (e.g. VJ_SSH_PROXY=http://127.0.0.1:7890 or socks5://127.0.0.1:7891).
# Automatically falls back to direct connection if the proxy port is not listening.
PROXY_OPT=""
if [ -n "${VJ_SSH_PROXY:-}" ] && command -v nc >/dev/null 2>&1; then
  case "$VJ_SSH_PROXY" in
    socks5://*) PROTO="5"; ADDR="${VJ_SSH_PROXY#socks5://}" ;;
    http://*)   PROTO="connect"; ADDR="${VJ_SSH_PROXY#http://}" ;;
    *)          PROTO="connect"; ADDR="$VJ_SSH_PROXY" ;;
  esac
  P_HOST="${ADDR%:*}"
  P_PORT="${ADDR##*:}"
  if nc -z -w 2 "$P_HOST" "$P_PORT" 2>/dev/null; then
    PROXY_OPT="-o ProxyCommand='nc -X $PROTO -x $ADDR %h %p'"
  fi
fi

SSH_BASE="ssh -o BatchMode=yes -o ConnectTimeout=15 -o ServerAliveInterval=30 -o ServerAliveCountMax=3${VJ_SSH_KEY:+ -o IdentitiesOnly=yes -i $VJ_SSH_KEY}"

# By default, strictly pull only finished *.gpg ciphertext files (never hidden
# temp files and never unencrypted plaintext) and delete remote copies only
# after arrival. Opt into plaintext pulls only with VJ_ALLOW_PLAINTEXT=1.
RSYNC_ARGS="-a --timeout=120 --remove-source-files"
if [ "${VJ_ALLOW_PLAINTEXT:-0}" = "1" ]; then
  RSYNC_FILTER="--exclude=.*"
else
  RSYNC_FILTER="--exclude=.* --include=*.gpg --exclude=*"
fi
# If the proxy tunnel fails (e.g. node blocks port 22), automatically fall back
# to a direct SSH connection.
if [ -n "$PROXY_OPT" ]; then
  # shellcheck disable=SC2086
  if ! rsync $RSYNC_ARGS $RSYNC_FILTER -e "$SSH_BASE $PROXY_OPT" \
      "$VJ_REMOTE:${VJ_REMOTE_DIR:-./}" "$VJ_DATA/inbox/"; then
    rsync $RSYNC_ARGS $RSYNC_FILTER -e "$SSH_BASE" \
      "$VJ_REMOTE:${VJ_REMOTE_DIR:-./}" "$VJ_DATA/inbox/"
  fi
else
  # shellcheck disable=SC2086
  rsync $RSYNC_ARGS $RSYNC_FILTER -e "$SSH_BASE" \
    "$VJ_REMOTE:${VJ_REMOTE_DIR:-./}" "$VJ_DATA/inbox/"
fi
