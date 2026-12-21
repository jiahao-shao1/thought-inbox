#!/bin/sh
# Forced command for the phone's SSH key on the upload VPS:
# streams one audio recording or text/Markdown note from stdin directly into
# public-key GPG encryption (never writing plaintext temp files to disk) and
# drops the ciphertext into inbox/. The VPS never holds the private key.
#
# ~vj/.ssh/authorized_keys:
#   command="/home/vj/thought-inbox/server/ssh-ingest.sh",restrict ssh-ed25519 AAAA... iphone-shortcuts
#
# Replies with a machine-readable one-line receipt ("SAVED_OK_ENCRYPTED ...")
# so iOS Shortcuts can verify encrypted receipt before deleting local copies.
set -eu
umask 077
DATA="${VJ_DATA:-$HOME/thought-inbox-data}"
INBOX="$DATA/inbox"
mkdir -p "$INBOX" "$HOME/.thought-inbox/gnupg"

# Client arguments via SSH_ORIGINAL_COMMAND (strictly required; empty is rejected):
#   "m4a"                             -> current time (live voice recording)
#   "md"                              -> current time (quick text / Markdown note)
#   "m4a 2026-01-15T21:30:00+08:00"   -> backfill with explicit original timestamp
#   "md 2026-01-15T21:30:00+08:00"    -> note sync with explicit creation timestamp
#   "m4a 20260115T213000+0800"        -> backfill with compact timestamp
#   "m4a 1768483800"                  -> backfill with unix epoch seconds
ORIG="${SSH_ORIGINAL_COMMAND-}"
RAW_EXT=$(printf '%s' "$ORIG" | awk '{print $1}')
RAW_TS=$(printf '%s' "$ORIG" | awk '{$1=""; sub(/^[ \t]+/, ""); print}')

# Strictly enforce whitelisted extensions so empty commands or timestamps
# accidentally passed as $1 fail fast instead of falling back to m4a.
EXT=$(printf '%s' "$RAW_EXT" | tr '[:upper:]' '[:lower:]')
case "$EXT" in
  m4a|mp3|wav|aac|caf|ogg|opus|flac|md|txt) ;;
  *)
    echo "Unsupported extension: ${RAW_EXT:-<empty>}"
    exit 1
    ;;
esac

# Prefer GNU date (required for explicit timestamp parsing; gdate on macOS if installed).
DATE_BIN="date"
if ! date -d "@0" +%s >/dev/null 2>&1; then
  if command -v gdate >/dev/null 2>&1 && gdate -d "@0" +%s >/dev/null 2>&1; then
    DATE_BIN="gdate"
  else
    DATE_BIN=""
  fi
fi

TZ_NAME="${VJ_TZ:-UTC}"
STAMP=""
TS_TAG=""
if [ -n "$RAW_TS" ]; then
  if [ -z "$DATE_BIN" ]; then
    echo "GNU date required to parse explicit timestamp: $RAW_TS"
    exit 1
  fi
  CLEAN_TS=$(printf '%s' "$RAW_TS" | tr -cd '0-9A-Za-zT:+ -')
  if [ "$CLEAN_TS" != "$RAW_TS" ]; then
    echo "Invalid timestamp: $RAW_TS"
    exit 1
  fi
  if printf '%s' "$CLEAN_TS" | grep -Eq '^[0-9]{9,11}$'; then
    STAMP=$(TZ="$TZ_NAME" "$DATE_BIN" -d "@$CLEAN_TS" +%Y%m%dT%H%M%S%z 2>/dev/null || true)
  elif printf '%s' "$CLEAN_TS" | grep -Eq '^[0-9]{8}T[0-9]{6}([+-][0-9]{4})?$'; then
    ISO=$(printf '%s' "$CLEAN_TS" | sed -E 's/^([0-9]{4})([0-9]{2})([0-9]{2})T([0-9]{2})([0-9]{2})([0-9]{2})(.*)$/\1-\2-\3T\4:\5:\6\7/')
    STAMP=$(TZ="$TZ_NAME" "$DATE_BIN" -d "$ISO" +%Y%m%dT%H%M%S%z 2>/dev/null || true)
  else
    STAMP=$(TZ="$TZ_NAME" "$DATE_BIN" -d "$CLEAN_TS" +%Y%m%dT%H%M%S%z 2>/dev/null || true)
  fi
  if [ -z "$STAMP" ]; then
    echo "Invalid timestamp: $RAW_TS"
    exit 1
  fi
  TS_TAG="-orig"
else
  STAMP=$(TZ="$TZ_NAME" date +%Y%m%dT%H%M%S%z)
fi

case "$EXT" in
  md|txt) MIN_BYTES=1; KIND="text" ;;
  *)      MIN_BYTES=1024; KIND="audio" ;;
esac

# Fail-closed encryption by default: require a valid public key unless the
# operator explicitly opts in via VJ_ALLOW_PLAINTEXT=1.
PUB="${VJ_PUBKEY:-$HOME/.thought-inbox/recipient.asc}"
ALLOW_PLAINTEXT="${VJ_ALLOW_PLAINTEXT:-0}"
ENCRYPT=1
if [ ! -f "$PUB" ] || [ ! -s "$PUB" ]; then
  if [ "$ALLOW_PLAINTEXT" = "1" ]; then
    ENCRYPT=0
  else
    echo "Encryption public key missing: $PUB"
    exit 1
  fi
fi
if [ "$ENCRYPT" -eq 1 ]; then
  if ! gpg --batch --no-default-keyring --show-keys "$PUB" >/dev/null 2>&1; then
    echo "Invalid GPG public key: $PUB"
    exit 1
  fi
fi

# Isolated 0700 working directory cleaned on ANY exit/signal so no .part or FIFO leaks.
WORK=$(mktemp -d "$INBOX/.ingest.XXXXXX")
cleanup() {
  rm -rf "$WORK"
}
trap cleanup EXIT INT TERM

NONCE=$(od -An -tx1 -N4 /dev/urandom | tr -d ' \n')
OUT_TMP="$WORK/payload"
SUFFIX=""

if [ "$ENCRYPT" -eq 1 ]; then
  # Stream stdin through a kernel-buffered FIFO directly into GPG so plaintext
  # never touches disk, while counting exact input bytes simultaneously.
  FIFO="$WORK/in.fifo"
  mkfifo -m 600 "$FIFO"
  OUT_TMP="$WORK/payload.gpg"
  SUFFIX=".gpg"
  gpg --batch --yes --quiet --trust-model always --no-default-keyring \
      --homedir "$HOME/.thought-inbox/gnupg" --recipient-file "$PUB" \
      --output "$OUT_TMP" --encrypt < "$FIFO" &
  GPG_PID=$!
  set +e
  RAW_SIZE=$(
    (
      tee "$FIFO"
      printf '%s' "$?" > "$WORK/tee.rc"
    ) | (
      wc -c
      printf '%s' "$?" > "$WORK/wc.rc"
    )
  )
  PIPE_RC=$?
  wait "$GPG_PID"
  GPG_RC=$?
  set -e
  TEE_RC=$(cat "$WORK/tee.rc" 2>/dev/null || echo 1)
  WC_RC=$(cat "$WORK/wc.rc" 2>/dev/null || echo 1)
  SIZE=$(printf '%s' "$RAW_SIZE" | tr -d ' \t\r\n')
  if [ "$GPG_RC" -ne 0 ] || [ "$TEE_RC" -ne 0 ] || [ "$WC_RC" -ne 0 ] || [ "$PIPE_RC" -ne 0 ]; then
    echo "Encryption failed (tee=$TEE_RC, wc=$WC_RC, gpg=$GPG_RC)"
    exit 1
  fi
  if ! printf '%s' "$SIZE" | grep -Eq '^[0-9]+$'; then
    echo "Invalid byte count: ${SIZE:-<empty>}"
    exit 1
  fi
else
  cat > "$OUT_TMP"
  RAW_SIZE=$(wc -c < "$OUT_TMP")
  SIZE=$(printf '%s' "$RAW_SIZE" | tr -d ' \t\r\n')
  if ! printf '%s' "$SIZE" | grep -Eq '^[0-9]+$'; then
    echo "Invalid byte count: ${SIZE:-<empty>}"
    exit 1
  fi
fi

if [ "$SIZE" -lt "$MIN_BYTES" ]; then
  echo "No ${KIND} received (${SIZE} bytes)"
  exit 1
fi

DEST="$INBOX/${STAMP}${TS_TAG}-${NONCE}.${EXT}${SUFFIX}"
while [ -e "$DEST" ]; do
  NONCE=$(od -An -tx1 -N4 /dev/urandom | tr -d ' \n')
  DEST="$INBOX/${STAMP}${TS_TAG}-${NONCE}.${EXT}${SUFFIX}"
done
mv "$OUT_TMP" "$DEST"

# Files leave this server once pulled, so count daily uploads in a small log instead.
DAY=$(TZ="$TZ_NAME" date +%Y%m%d)
echo "$DAY" >> "$HOME/.thought-inbox/uploads.log"
N=$(grep -c "^$DAY\$" "$HOME/.thought-inbox/uploads.log" || true)
if [ "$SIZE" -lt 1024 ]; then
  SIZE_STR="${SIZE} B"
else
  SIZE_STR="$((SIZE / 1024)) KB"
fi
if [ "$ENCRYPT" -eq 1 ]; then
  echo "SAVED_OK_ENCRYPTED (#${N} today, ${SIZE_STR})"
else
  echo "SAVED_OK_PLAINTEXT (#${N} today, ${SIZE_STR})"
fi
