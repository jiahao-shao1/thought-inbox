#!/usr/bin/env bash
# On-demand batch transcription for thought-inbox (local GPU ASR + speaker diarization).
#
# Usage:
#   ./local/run_transcribe.sh [--passphrase-file /path/to/pass] [--shred-passphrase] [--pull-first] [-- <process.py args>]
#
# Security guarantees:
#   - Passphrase is read only from --passphrase-file (never passed on CLI args or saved to disk)
#     and forwarded to gpg via --pinentry-mode loopback --passphrase-file --no-symkey-cache.
#   - Flushes gpg-agent memory cache on exit so the passphrase never lingers.
#   - Optionally shreds the passphrase file on exit (--shred-passphrase).
#   - Decrypted audio exists only inside a 0700 TemporaryDirectory during transcription.
set -euo pipefail

ENV_FILE="${VJ_ENV_FILE:-$HOME/.thought-inbox/env}"
if [ -f "$ENV_FILE" ]; then
  # shellcheck disable=SC1090
  set -a; . "$ENV_FILE"; set +a
fi
export VJ_DATA VJ_GPG_HOME VJ_GPG_RECIPIENT VJ_DEVICE VJ_SYNC_DIR VJ_BACKEND \
       VJ_MLX_MODEL VJ_MLX_LANGUAGE VJ_MLX_MAX_TOKENS VJ_MLX_HOTWORDS \
       VJ_OPENAI_BASE_URL VJ_OPENAI_API_KEY VJ_OPENAI_MODEL VJ_OPENAI_TIMEOUT \
       VJ_DIARIZE VJ_DIARIZE_MIN_S VJ_SPK_THRESHOLD VJ_CLUSTER_THRESHOLD
export PATH="$HOME/.local/bin:$HOME/.cargo/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"

PASS_FILE=""
SHRED_PASS=0
PULL_FIRST=0
EXTRA_ARGS=()

while [ $# -gt 0 ]; do
  case "$1" in
    --passphrase-file)
      PASS_FILE="${2:?missing path for --passphrase-file}"
      shift 2
      ;;
    --shred-passphrase)
      SHRED_PASS=1
      shift
      ;;
    --pull-first)
      PULL_FIRST=1
      shift
      ;;
    --)
      shift
      EXTRA_ARGS+=("$@")
      break
      ;;
    *)
      EXTRA_ARGS+=("$1")
      shift
      ;;
  esac
done

cleanup() {
  if [ -n "${VJ_GPG_HOME:-}" ] && command -v gpgconf >/dev/null 2>&1; then
    gpgconf --homedir "$VJ_GPG_HOME" --reload gpg-agent 2>/dev/null || true
  fi
  if [ "$SHRED_PASS" -eq 1 ] && [ -n "$PASS_FILE" ]; then
    # FD 9 pins the original inode even if the name is removed and reused.
    python3 - "$PASS_FILE" <<'PYTHON'
import os
import stat
import sys

path = sys.argv[1]
original = os.fstat(9)
def verify(current):
    if not (stat.S_ISREG(current.st_mode) and current.st_nlink == 1
            and os.path.samestat(original, current)):
        sys.exit("Refusing to shred a replaced or linked passphrase file")

verify(os.lstat(path))
with os.fdopen(os.open(path, os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "wb") as out:
    verify(os.fstat(out.fileno()))
    remaining = original.st_size
    while remaining:
        remaining -= out.write(os.urandom(min(remaining, 65536)))
    out.flush()
    os.fsync(out.fileno())
verify(os.lstat(path))
os.unlink(path)
PYTHON
  fi
}

if [ -n "$PASS_FILE" ]; then
  if [ ! -f "$PASS_FILE" ] || [ -L "$PASS_FILE" ] || [ ! -r "$PASS_FILE" ]; then
    echo "Expected a readable regular passphrase file" >&2
    exit 1
  fi
  # A sentinel preserves trailing newlines through command substitution.
  PASS_FILE="$(python3 -c 'import os, sys; sys.stdout.write(os.path.realpath(sys.argv[1]) + ".")' "$PASS_FILE")"
  PASS_FILE=${PASS_FILE%.}
  if [ "$SHRED_PASS" -eq 1 ]; then
    exec 9< "$PASS_FILE"
  fi
  export VJ_GPG_PASSPHRASE_FILE="$PASS_FILE"
fi
trap cleanup EXIT
HERE="$(cd "$(dirname "$0")" && pwd)"

if [ "$PULL_FIRST" -eq 1 ]; then
  "$HERE/pull.sh"
fi

UV_BIN="${UV:-$(command -v uv || echo "$HOME/.local/bin/uv")}"
BACKEND="${VJ_BACKEND:-funasr}"
DIARIZE="${VJ_DIARIZE:-auto}"

# Honor CLI overrides (--backend / --diarize) passed in EXTRA_ARGS so the
# correct dependency environment is selected before launching process.py.
# (Loop form is safe under macOS Bash 3.2 with `set -u` even when EXTRA_ARGS is empty.)
EXPECT_VAL=""
for arg in ${EXTRA_ARGS[@]+"${EXTRA_ARGS[@]}"}; do
  if [ -n "$EXPECT_VAL" ]; then
    if [ "$EXPECT_VAL" = "backend" ]; then
      BACKEND="$arg"
    elif [ "$EXPECT_VAL" = "diarize" ]; then
      DIARIZE="$arg"
    fi
    EXPECT_VAL=""
    continue
  fi
  case "$arg" in
    --backend)   EXPECT_VAL="backend" ;;
    --backend=*) BACKEND="${arg#--backend=}" ;;
    --diarize)   EXPECT_VAL="diarize" ;;
    --diarize=*) DIARIZE="${arg#--diarize=}" ;;
  esac
done

cd "$HERE"

case "$BACKEND" in
  mlx)
    if [ "$DIARIZE" = "off" ]; then
      "$UV_BIN" run -q --python 3.11 --with mlx-audio \
        python process.py --backend mlx --device "${VJ_DEVICE:-cpu}" --diarize off ${EXTRA_ARGS[@]+"${EXTRA_ARGS[@]}"}
    else
      "$UV_BIN" run -q --python 3.11 --with mlx-audio --with funasr --with modelscope \
        --with "torch<2.16" --with "torchaudio<2.16" \
        python process.py --backend mlx --device "${VJ_DEVICE:-cpu}" --diarize "$DIARIZE" ${EXTRA_ARGS[@]+"${EXTRA_ARGS[@]}"}
    fi
    ;;
  openai-api)
    if [ "$DIARIZE" = "off" ] || [ "${VJ_OPENAI_WITH_DIARIZE:-0}" = "0" ]; then
      if [ -x "$UV_BIN" ]; then
        "$UV_BIN" run -q --python 3.11 \
          python process.py --backend openai-api --device "${VJ_DEVICE:-cpu}" --diarize "$DIARIZE" ${EXTRA_ARGS[@]+"${EXTRA_ARGS[@]}"}
      else
        python3 process.py --backend openai-api --device "${VJ_DEVICE:-cpu}" --diarize "$DIARIZE" ${EXTRA_ARGS[@]+"${EXTRA_ARGS[@]}"}
      fi
    else
      "$UV_BIN" run -q --python 3.11 --with funasr --with modelscope \
        --with "torch<2.16" --with "torchaudio<2.16" \
        python process.py --backend openai-api --device "${VJ_DEVICE:-cpu}" --diarize "$DIARIZE" ${EXTRA_ARGS[@]+"${EXTRA_ARGS[@]}"}
    fi
    ;;
  whisper)
    "$UV_BIN" run -q --python 3.11 --with faster-whisper \
      python process.py --backend whisper --device "${VJ_DEVICE:-cuda}" --diarize "$DIARIZE" ${EXTRA_ARGS[@]+"${EXTRA_ARGS[@]}"}
    ;;
  *)
    "$UV_BIN" run -q --python 3.11 --with funasr --with modelscope \
      --with "torch<2.16" --with "torchaudio<2.16" \
      python process.py --backend funasr --device "${VJ_DEVICE:-cuda:0}" --diarize "$DIARIZE" ${EXTRA_ARGS[@]+"${EXTRA_ARGS[@]}"}
    ;;
esac

if [ -n "${VJ_SYNC_DIR:-}" ] && [ -x "$HERE/sync_wiki.sh" ]; then
  "$HERE/sync_wiki.sh"
fi
