#!/bin/sh
# Import top-level Shortcuts files into the local inbox.
set -eu
umask 077
# Standalone calls share the dispatcher's environment, path checks and lock.
if [ "${1:-}" != --env-loaded ] || [ "${2:-}" != --locked ]; then
  exec "$(dirname "$0")/pull.sh" --icloud-standalone
fi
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
WORK=
CLAIMED=
CLAIMED_ORIG=
GPG_PID=
restore_claim() {
  if [ -n "$CLAIMED" ] && [ -e "$CLAIMED" ] && [ -n "$CLAIMED_ORIG" ]; then
    if [ ! -e "$CLAIMED_ORIG" ] && [ ! -L "$CLAIMED_ORIG" ]; then
      mv -n "$CLAIMED" "$CLAIMED_ORIG" || :
    fi
    if [ -e "$CLAIMED" ]; then echo "Unpublished source retained at $CLAIMED" >&2; fi
  fi
  CLAIMED=
  CLAIMED_ORIG=
}
# Invoked indirectly by the EXIT trap.
# shellcheck disable=SC2329
cleanup() {
  if [ -n "$GPG_PID" ]; then
    kill "$GPG_PID" 2>/dev/null || :
    wait "$GPG_PID" 2>/dev/null || :
  fi
  restore_claim
  if [ -n "$WORK" ]; then rm -rf "$WORK"; fi
  if [ ! -L "$LOCKDIR" ] && [ ! -L "$LOCKDIR/pid" ] &&
      [ "$(cat "$LOCKDIR/pid" 2>/dev/null)" = "$$" ]; then
    rm -f "$LOCKDIR/pid"
    rmdir "$LOCKDIR"
  fi
}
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
trap 'cleanup' EXIT
trap 'exit 1' INT TERM HUP
if stat -c '%Y' "$INBOX" >/dev/null 2>&1; then STAT_FLAVOR=gnu; else STAT_FLAVOR=bsd; fi
file_mtime() {
  if [ "$STAT_FLAVOR" = gnu ]; then stat -c '%Y' "$1"; else stat -f '%m' "$1"; fi
}
file_state() {
  if [ "$STAT_FLAVOR" = gnu ]; then
    stat -c '%s:%i:%y' "$1"
  else
    stat -f '%z:%i:%.9Fm' "$1"
  fi
}
unchanged() {
  [ -f "$1" ] && [ ! -L "$1" ] || return 1
  if [ -n "$LSOF" ]; then
    # Exit 1 with no diagnostics means no matching open descriptors.
    rc=0
    "$LSOF" -nP -Fa -- "$1" > "$WORK/open" 2> "$WORK/lsof.err" || rc=$?
    if [ "$rc" -gt 1 ] || [ -s "$WORK/lsof.err" ]; then
      echo "Cannot inspect open writers for $1, skipping" >&2
      return 1
    fi
    if grep -Eq '^a[wu]$' "$WORK/open"; then return 1; fi
  fi
  [ "$(file_state "$1")" = "$2" ]
}
VJ_ICLOUD_SETTLE_S=${VJ_ICLOUD_SETTLE_S:-2}
case "$VJ_ICLOUD_SETTLE_S" in
  *[!0-9]*) echo "Invalid VJ_ICLOUD_SETTLE_S: $VJ_ICLOUD_SETTLE_S" >&2; exit 1 ;;
esac
VJ_GPG_HOME="${VJ_GPG_HOME:-$HOME/.thought-inbox/gnupg}"
VJ_ICLOUD_DELETE_AFTER_ENCRYPT="${VJ_ICLOUD_DELETE_AFTER_ENCRYPT:-1}"
LSOF=$(command -v lsof || :)
if [ -z "$LSOF" ]; then
  for candidate in /usr/sbin/lsof /usr/bin/lsof; do
    if [ -x "$candidate" ]; then LSOF=$candidate; break; fi
  done
fi
if [ -z "$LSOF" ] && [ "$VJ_ICLOUD_DELETE_AFTER_ENCRYPT" = 1 ] &&
    [ "${VJ_ICLOUD_ALLOW_UNVERIFIED_DELETE:-0}" != 1 ]; then
  echo "lsof unavailable, skipping iCloud pull to preserve originals" >&2
  exit 0
fi
VJ_ICLOUD_MIN_AGE_S="${VJ_ICLOUD_MIN_AGE_S:-5}"
case "$VJ_ICLOUD_MIN_AGE_S" in
  ''|*[!0-9]*)
    echo "Invalid VJ_ICLOUD_MIN_AGE_S: $VJ_ICLOUD_MIN_AGE_S" >&2
    exit 1 ;;
esac
suffix=.gpg
if [ "${VJ_ALLOW_PLAINTEXT:-0}" = 1 ]; then
  suffix=
elif [ -z "${VJ_GPG_RECIPIENT:-}" ]; then
  echo 'iCloud pull requires VJ_GPG_RECIPIENT' >&2
  exit 1
fi
WORK=$(mktemp -d "$INBOX/.icloud-pull.XXXXXX")
if [ -n "$suffix" ]; then
  mkdir -p "$VJ_GPG_HOME"
  if [ "${VJ_ALLOW_PUBKEY_ONLY:-0}" = 1 ]; then
    gpg --batch --homedir "$VJ_GPG_HOME" --list-keys -- "$VJ_GPG_RECIPIENT" >/dev/null 2>&1 || {
      echo "Unknown VJ_GPG_RECIPIENT" >&2
      exit 1
    }
  else
    # Let GPG choose the encryption subkey. An older secret subkey may
    # still be present after rotation. List recipients without decrypting.
    if ! printf probe | gpg --batch --yes --quiet --auto-key-locate local --trust-model always --homedir "$VJ_GPG_HOME" \
          --recipient "$VJ_GPG_RECIPIENT" --output "$WORK/probe.gpg" --encrypt ||
        ! gpg --batch --quiet --homedir "$VJ_GPG_HOME" --status-fd 1 --list-only \
          --decrypt "$WORK/probe.gpg" > "$WORK/status" ||
        ! gpg --batch --homedir "$VJ_GPG_HOME" --with-colons --keyid-format long \
          --list-secret-keys -- "$VJ_GPG_RECIPIENT" > "$WORK/keys" ||
        ! awk 'FILENAME == ARGV[1] {
            split($0, k, ":")
            if ((k[1]=="sec" || k[1]=="ssb") && k[12] ~ /e/ && k[15] != "#") secret[k[5]]=1
            next
          }
          $1=="[GNUPG:]" && $2=="ENC_TO" {seen=1; if (!secret[$3]) missing=1}
          END {exit (!seen || missing)}' "$WORK/keys" "$WORK/status"; then
      echo "Missing encryption secret key for the selected VJ_GPG_RECIPIENT key in $VJ_GPG_HOME (split-key setups only: VJ_ALLOW_PUBKEY_ONLY=1)" >&2
      exit 1
    fi
  fi
fi

# Use the offset on the recording date (including daylight saving time).
stamp_for() {
  prefix=$(printf '%s\n' "${1##*/}" |
    sed -En '1s/^([0-9]{8}T[0-9]{6}([+-][0-9]{4})?).*/\1/p')
  if [ -n "$prefix" ]; then
    local_time=${prefix%[+-]????}
    wall=$(echo "$local_time" | sed -E 's/(.{8})T(..)(..)(..)/\1 \2:\3:\4/')
    parsed=$(date -j -f '%Y%m%dT%H%M%S' "$local_time" '+%Y%m%dT%H%M%S%z' 2>/dev/null ||
      date -d "$wall" '+%Y%m%dT%H%M%S%z' 2>/dev/null) || return 1
    [ "${parsed%?????}" = "$local_time" ] || return 1
    case "${prefix#"$local_time"}" in
      '') echo "$parsed" ;;
      [+-][01][0-9][0-5][0-9]|[+-]2[0-3][0-5][0-9]) echo "$prefix" ;;
      *) return 1 ;;
    esac
    return
  fi
  epoch=$(file_mtime "$1") || return 1
  date -r "$epoch" '+%Y%m%dT%H%M%S%z' 2>/dev/null ||
    date -d "@$epoch" '+%Y%m%dT%H%M%S%z'
}

HAD_ERRORS=0
for src in "$VJ_ICLOUD_DIR"/.[!.]* "$VJ_ICLOUD_DIR"/*; do
  [ -f "$src" ] && [ ! -L "$src" ] || continue
  case "${src##*/}" in
    *.icloud)
      if command -v brctl >/dev/null 2>&1; then
        brctl download "$src" >/dev/null 2>&1 &
      fi
      continue ;;
    .*) continue ;;
  esac
  case "${src##*.}" in *[!a-zA-Z0-9]*) continue ;; esac
  ext=$(printf '%s' "${src##*.}" | tr '[:upper:]' '[:lower:]')
  case "$ext" in
    md|txt) minimum=1 ;;
    m4a|mp3|wav|aac|caf|ogg|opus|flac) minimum=1024 ;;
    *) continue ;;
  esac
  orig_name=${src##*/}
  state=$(file_state "$src") || continue
  bytes=${state%%:*}
  [ "$bytes" -ge "$minimum" ] || continue
  if [ "$VJ_ICLOUD_MIN_AGE_S" -gt 0 ]; then
    mtime=$(file_mtime "$src")
    now=$(date +%s)
    [ $((now - mtime)) -ge "$VJ_ICLOUD_MIN_AGE_S" ] || continue
  fi
  if ! stamp=$(stamp_for "$src"); then
    echo "Invalid timestamp: $src" >&2
    HAD_ERRORS=1
    continue
  fi
  while :; do
    nonce=$(od -An -N4 -tx1 /dev/urandom | tr -d '[:space:]')
    [ "${#nonce}" = 8 ] || exit 1
    dest="$INBOX/$stamp-orig-$nonce.$ext$suffix"
    claimed="$VJ_ICLOUD_DIR/.ti-claim-$$-$nonce.tmp"
    if [ -e "$claimed" ] || [ -L "$claimed" ]; then continue; fi
    [ -e "$dest" ] || [ -L "$dest" ] || break
  done
  sleep "$VJ_ICLOUD_SETTLE_S"
  unchanged "$src" "$state" || continue
  input=$src
  if [ "$VJ_ICLOUD_DELETE_AFTER_ENCRYPT" = 1 ]; then
    CLAIMED_ORIG="$VJ_ICLOUD_DIR/$orig_name"
    CLAIMED=$claimed
    if ! mv "$src" "$claimed"; then
      CLAIMED=
      CLAIMED_ORIG=
      if [ ! -e "$src" ]; then continue; fi
      exit 1
    fi
    [ -f "$claimed" ] && [ ! -L "$claimed" ] || exit 1
    input=$claimed
  fi
  payload="$WORK/payload$suffix"
  if [ -n "$suffix" ]; then
    gpg --batch --yes --quiet --auto-key-locate local --trust-model always --homedir "$VJ_GPG_HOME" \
      --recipient "$VJ_GPG_RECIPIENT" --output "$payload" --encrypt "$input" &
    GPG_PID=$!
    wait "$GPG_PID" || exit 1
    GPG_PID=
  else
    cp "$input" "$payload"
  fi
  [ -s "$payload" ] || exit 1
  # A writer may have reopened the source during encryption.
  if ! unchanged "$input" "$state"; then
    rm -f "$payload"
    restore_claim
    continue
  fi
  mv "$payload" "$dest"
  CLAIMED_ORIG=
  if [ -n "$CLAIMED" ]; then
    rm -f "$CLAIMED"
    CLAIMED=
  fi
done
exit "$HAD_ERRORS"
