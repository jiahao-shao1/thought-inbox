#!/bin/sh
# Inbox pull script (safe to run from cron every 5 minutes):
#   */5 * * * * /path/to/thought-inbox/local/pull.sh >> ~/.thought-inbox/pull.log 2>&1
#
# Pulls encrypted uploads (*.gpg) from the upload VPS into $VJ_DATA/inbox/
# using a portable shared PID lockdir (prevents overlapping cron runs) and an optional local proxy
# (HTTP CONNECT or SOCKS5, with automatic fallback to direct SSH).
#
# Never decrypts or runs ASR in the background; use run_transcribe.sh on demand.
set -eu
umask 077
ENV_FILE="${VJ_ENV_FILE:-$HOME/.thought-inbox/env}"
if [ -f "$ENV_FILE" ]; then
  set -a
  # shellcheck source=/dev/null
  . "$ENV_FILE"
  set +a
fi

VJ_TRANSPORT="${VJ_TRANSPORT:-vps}"
if [ "${1:-}" = --icloud-standalone ]; then VJ_TRANSPORT=icloud; fi
case "$VJ_TRANSPORT" in
  vps) export PATH="$HOME/.local/bin:$HOME/.cargo/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin" ;;
  icloud)
    if [ "${1:-}" != --icloud-standalone ]; then
      export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"
    fi
    export VJ_ICLOUD_DIR="${VJ_ICLOUD_DIR:-$HOME/Library/Mobile Documents/iCloud~is~workflow~my~workflows/Documents/thought-inbox}" ;;
  *) echo "Unknown VJ_TRANSPORT: $VJ_TRANSPORT (expected vps or icloud)" >&2; exit 1 ;;
esac

export VJ_DATA="${VJ_DATA:-$HOME/thought-inbox-data}"
strip_slashes() {
  p=$1
  while [ "$p" != "/" ] && [ "${p%/}" != "$p" ]; do
    p=${p%/}
  done
  printf '%s' "$p"
}

VJ_DATA=$(strip_slashes "$VJ_DATA")
VJ_ICLOUD_DIR=$(strip_slashes "${VJ_ICLOUD_DIR:-}")
INBOX=$(strip_slashes "$VJ_DATA/inbox")
LOCKDIR=$(strip_slashes "$VJ_DATA/.pull.lockdir")
for path in "$VJ_ICLOUD_DIR" "$VJ_DATA" "$INBOX" "$VJ_DATA/.pull.lock" "$LOCKDIR" "$LOCKDIR/pid"; do
  while [ -n "$path" ]; do
    if [ -L "$path" ]; then
      echo "Refusing symlink: $path" >&2
      exit 1
    fi
    case "$path" in
      */*) path=$(strip_slashes "${path%/*}") ;;
      *) break ;;
    esac
    [ "$path" != / ] || break
  done
done
if [ "$VJ_TRANSPORT" = icloud ] && [ ! -d "$VJ_ICLOUD_DIR" ]; then exit 0; fi
mkdir -p "$INBOX"
chmod 700 "$VJ_DATA" "$INBOX"

# Pin the directory while inspecting its owner so competing stale-lock
# recoveries cannot unlink the PID in a newly created directory.
recover_lock() (
  CDPATH="" cd -P "$LOCKDIR" || exit 1
  if [ ! -s pid ]; then sleep 1; fi
  old_pid=
  if [ -f pid ] && [ ! -L pid ]; then
    IFS= read -r old_pid < pid || :
  fi
  case "$old_pid" in
    ''|*[!0-9]*|0*) ;;
    *) if kill -0 "$old_pid" 2>/dev/null; then exit 2; fi ;;
  esac
  if [ -f pid ]; then rm pid || exit 1; fi
  rmdir "$PWD"
)
if ! mkdir "$LOCKDIR" 2>/dev/null; then
  recover_lock || {
    [ "$?" = 2 ] && exit 0
    echo "Cannot recover pull lock: $LOCKDIR" >&2
    exit 1
  }
  if ! mkdir "$LOCKDIR" 2>/dev/null; then
    [ -d "$LOCKDIR" ] && [ ! -L "$LOCKDIR" ] && exit 0
    echo "Cannot create pull lock: $LOCKDIR" >&2
    exit 1
  fi
fi
trap 'rm -f "$LOCKDIR/pid"; rmdir "$LOCKDIR"' EXIT
trap 'exit 1' INT TERM HUP
printf '%s\n' "$$" > "$LOCKDIR/pid"

if [ "$VJ_TRANSPORT" = icloud ]; then
  SCRIPT_DIR=$(dirname "$0")
  exec "$SCRIPT_DIR/pull_icloud.sh" --env-loaded --locked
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
    # shellcheck disable=SC2086
    rsync $RSYNC_ARGS $RSYNC_FILTER -e "$SSH_BASE" \
      "$VJ_REMOTE:${VJ_REMOTE_DIR:-./}" "$VJ_DATA/inbox/"
  fi
else
  # shellcheck disable=SC2086
  rsync $RSYNC_ARGS $RSYNC_FILTER -e "$SSH_BASE" \
    "$VJ_REMOTE:${VJ_REMOTE_DIR:-./}" "$VJ_DATA/inbox/"
fi
