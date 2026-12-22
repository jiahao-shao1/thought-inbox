#!/usr/bin/env bash
set -euo pipefail
root=$(cd "$(dirname "$0")/.." && pwd)
pull="$root/local/pull.sh"
icloud="$root/local/pull_icloud.sh"
tmp=$(mktemp -d /tmp/thought-test.XXXXXXXX)
tmp=$(cd "$tmp" && pwd -P)
export HOME="$tmp" GNUPGHOME="$tmp/keys" TZ=UTC0
export VJ_ENV_FILE="$tmp/env" VJ_DATA="$tmp/data" VJ_GPG_HOME="$GNUPGHOME"
export VJ_ICLOUD_DIR="$tmp/mock Cloud" VJ_TRANSPORT=icloud
export VJ_ALLOW_PLAINTEXT=0 VJ_ICLOUD_DELETE_AFTER_ENCRYPT=1 VJ_ICLOUD_MIN_AGE_S=0
export VJ_ICLOUD_ALLOW_UNVERIFIED_DELETE=0 VJ_ICLOUD_SETTLE_S=0 VJ_ALLOW_PUBKEY_ONLY=0
unset VJ_PUBKEY VJ_GPG_RECIPIENT
trap 'gpgconf --kill gpg-agent || true; rm -rf "$tmp"' EXIT
trap 'echo "FAIL line $LINENO" >&2' ERR
cloud="$VJ_ICLOUD_DIR"
inbox="$VJ_DATA/inbox"
mkdir -p "$GNUPGHOME" "$HOME/.local/bin" "$cloud"
chmod 700 "$GNUPGHOME" "$HOME/.local/bin" "$cloud"
printf '#!/bin/sh\nexit 0\n' > "$HOME/.local/bin/brctl"
chmod +x "$HOME/.local/bin/brctl"
export PATH="$HOME/.local/bin:$PATH"
gpg --batch --pinentry-mode loopback --passphrase '' --quick-generate-key \
  'Isolated Test <test@example.invalid>' rsa2048 encr 0
key=$(gpg --batch --with-colons --list-keys | awk -F: '$1=="fpr"{print $10;exit}')
[[ -n "$key" ]]
shopt -s nullglob
count_files() {
  local files=("$inbox"/* "$inbox"/.[!.]*)
  [[ ${#files[@]} == "$1" ]]
}
printf 'keep me' > "$cloud/check.md"
for recipient in '' invalid@example.invalid; do
  export VJ_GPG_RECIPIENT="$recipient"
  if "$icloud" 2>"$tmp/error"; then exit 1; else [[ $? == 1 ]]; fi
  count_files 0
  [[ $(cat "$cloud/check.md") == 'keep me' ]]
done
rm "$cloud/check.md"
echo 'PASS missing and invalid keys'
export VJ_GPG_RECIPIENT="$key"
dd if=/dev/urandom of="$tmp/audio" bs=1024 count=1 2>/dev/null
printf 'x' > "$tmp/note"
printf 'with spaces\n' > "$tmp/text"
cp "$tmp/audio" "$cloud/20261222T153000+0800.m4a"
cp "$tmp/note" "$cloud/20261222T153001.md"
cp "$tmp/text" "$cloud/a [note] with spaces.TXT"
touch -t 202501021234.56 "$cloud/a [note] with spaces.TXT"
"$pull"
count_files 3
[[ -z $(ls -A "$cloud") ]]
check_payload() {
  gpg --batch --quiet --decrypt "$2" | cmp - "$tmp/$1"
}
check_payload audio "$inbox"/20261222T153000+0800-orig-????????.m4a.gpg
check_payload note "$inbox"/20261222T153001+0000-orig-????????.md.gpg
check_payload text "$inbox"/20250102T123456+0000-orig-????????.txt.gpg
python3 -B - "$root/local" "$inbox" <<'PY'
import sys, re
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import process
for path in Path(sys.argv[2]).iterdir():
    assert re.fullmatch(r'\d{8}T\d{6}[+-]\d{4}-orig-[a-f0-9]{8}\.\w+\.gpg', path.name)
    assert process.recorded_at(path).strftime('%Y%m%dT%H%M%S%z') == path.name[:20]
PY
echo 'PASS routing, timestamps, byte-for-byte decryption and deletion'
for name in .sample.m4a.icloud sample.pdf sample.exe .hidden.md tiny.m4a; do
  printf 1234567890 > "$cloud/$name"
done
touch "$cloud/empty.md"
mkdir "$cloud/folder.md"
ln -s "$tmp/text" "$cloud/link.md"
cp -R "$cloud" "$tmp/before"
"$icloud"
diff -r "$tmp/before" "$cloud"
count_files 3
echo 'PASS ignored files and placeholders'
if VJ_TRANSPORT=bogus "$pull" 2>"$tmp/error"; then exit 1; fi
grep -q bogus "$tmp/error"
echo 'PASS unknown transport'
for i in 1 2; do
  echo "$i" > "$cloud/20261222T154000 $i.md"
done
"$icloud"
count_files 5
for file in "$inbox"/20261222T154000*.gpg; do
  gpg --batch --quiet --decrypt "$file"
done | sort > "$tmp/duplicates"
printf '1\n2\n' | cmp - "$tmp/duplicates"
echo 'PASS same-second uploads'
gpg --export "$key" > "$tmp/public.gpg"
cp "$tmp/text" "$cloud/20261222T160000.txt"
expect_failure() {
  if "$@" 2>"$tmp/error"; then exit 1; else [[ $? == 1 ]]; fi
  grep -Fq "$expected" "$tmp/error"
}
mkdir -m 700 "$tmp/public"
gpg --homedir "$tmp/public" --batch --quiet --import "$tmp/public.gpg"
expected='Missing encryption secret key'
VJ_GPG_HOME="$tmp/public" expect_failure "$icloud"
count_files 5
cmp "$tmp/text" "$cloud/20261222T160000.txt"
VJ_GPG_HOME="$tmp/public" VJ_ALLOW_PUBKEY_ONLY=1 "$icloud"
[[ ! -e "$cloud/20261222T160000.txt" ]]
check_payload text "$inbox"/20261222T160000*.txt.gpg
rm "$inbox"/20261222T160000*.txt.gpg
gpgconf --homedir "$tmp/public" --kill gpg-agent
echo 'PASS public-only keyring refused by default and explicit opt-out decrypts'

# Snapshot the old secret subkey, then import only the public rotation.
rotated="$tmp/rotated"
mkdir -m 700 "$rotated"
generate() {
  gpg --batch --pinentry-mode loopback --passphrase '' "$@"
}
generate --quick-generate-key 'Rotation <rotation@example.invalid>' ed25519 cert 0
primary=$(gpg --with-colons --list-keys rotation@example.invalid | awk -F: '$1=="fpr"{print $10;exit}')
generate --quick-add-key "$primary" cv25519 encr 0
generate --export-secret-keys "$primary" | gpg --homedir "$rotated" --batch --quiet --import
sleep 1
generate --quick-add-key "$primary" cv25519 encr 0
gpg --export "$primary" | gpg --homedir "$rotated" --batch --quiet --import
gpg --homedir "$rotated" --with-colons --list-secret-keys "$primary" |
  awk -F: '$1=="ssb" {n++; stub[n]=$15} END {exit !(n==2 && stub[1]=="+" && stub[2]=="#")}'
cp "$tmp/note" "$cloud/20261222T160001.md"
VJ_GPG_HOME="$rotated" VJ_GPG_RECIPIENT="$primary" expect_failure "$icloud"
count_files 5
cmp "$tmp/note" "$cloud/20261222T160001.md"
VJ_GPG_HOME="$rotated" VJ_GPG_RECIPIENT="$primary" VJ_ALLOW_PUBKEY_ONLY=1 "$icloud"
[[ ! -e "$cloud/20261222T160001.md" ]]
check_payload note "$inbox"/20261222T160001*.md.gpg
rm "$inbox"/20261222T160001*.md.gpg
gpgconf --homedir "$rotated" --kill gpg-agent
echo 'PASS rotated public-only encryption subkey refused unless explicitly allowed'

# Modify the source deterministically between samples, then close it before lsof.
cat > "$HOME/.local/bin/sleep" <<'WRAPPER'
#!/bin/sh
[ "$1" = 1 ] || exit 2
printf 'second' >> "$VJ_ICLOUD_DIR/writing.md"
exec /bin/sleep "$1"
WRAPPER
chmod +x "$HOME/.local/bin/sleep"
printf first > "$cloud/writing.md"
VJ_ICLOUD_SETTLE_S=1 "$icloud"
rm "$HOME/.local/bin/sleep"
count_files 5
[[ $(cat "$cloud/writing.md") == firstsecond ]]
if command -v lsof >/dev/null 2>&1; then
  exec 8>> "$cloud/writing.md"
  PATH=/usr/bin:/bin "$pull" 8>&-
  printf third >&8
  exec 8>&-
  count_files 5
  [[ $(cat "$cloud/writing.md") == firstsecondthird ]]
  echo 'PASS minimal PATH open writer preserved'
fi
grep -q '^export PATH=.*:/usr/sbin:' "$root/local/run_transcribe.sh"
# Hide both lookup mechanisms in an isolated copy, including absolute paths.
mkdir "$tmp/no-lsof"
cp "$pull" "$tmp/no-lsof/"
sed -e 's/command -v lsof/command -v nonexistent-lsof/' \
    -e "s|/usr/sbin/lsof /usr/bin/lsof|$tmp/no-lsof/lsof|" \
    "$icloud" > "$tmp/no-lsof/pull_icloud.sh"
chmod +x "$tmp/no-lsof/pull_icloud.sh"
cp "$cloud/writing.md" "$tmp/writing"
PATH=/usr/bin:/bin "$tmp/no-lsof/pull.sh" 2>"$tmp/error"
grep -q 'lsof unavailable' "$tmp/error"
cmp "$tmp/writing" "$cloud/writing.md"
count_files 5
echo 'PASS missing lsof preserves source and dispatcher PATH includes /usr/sbin'
rm "$cloud/writing.md"
echo 'PASS modification during settle window preserved'

cp "$tmp/text" "$cloud/20261222T160000.txt"
expected=VJ_GPG_RECIPIENT
VJ_GPG_RECIPIENT='' VJ_PUBKEY="$tmp/public.gpg" expect_failure "$icloud"
count_files 5
cmp "$tmp/text" "$cloud/20261222T160000.txt"
VJ_ICLOUD_DELETE_AFTER_ENCRYPT=0 "$icloud"
check_payload text "$inbox"/20261222T160000*.txt.gpg
cmp "$tmp/text" "$cloud/20261222T160000.txt"
echo 'PASS public key alone rejected and retention'

lock="$VJ_DATA/.pull.lockdir"
expected=symlink
mkdir "$tmp/target"
cp "$tmp/text" "$tmp/target/sentinel.md"
for path in "$cloud" "$inbox" "$VJ_DATA" "$lock" "$VJ_DATA/.pull.lock"; do
  if [[ -e "$path" ]]; then mv "$path" "$tmp/saved"; fi
  target="$tmp/target"
  if [[ "$path" == "$VJ_DATA/.pull.lock" ]]; then target="$target/sentinel.md"; fi
  ln -s "$target" "$path"
  for entry in "$pull" "$icloud"; do
    expect_failure "$entry"
    [[ -L "$path" && $(ls -A "$tmp/target") == sentinel.md ]]
    cmp "$tmp/text" "$tmp/target/sentinel.md"
  done
  rm "$path"
  if [[ -e "$tmp/saved" ]]; then mv "$tmp/saved" "$path"; fi
done
ln -s "$tmp/target" "$tmp/link"
ln -s "$tmp/target" "$tmp/dlink"
mkdir "$lock"
ln -s "$tmp/target/sentinel.md" "$lock/pid"
for entry in "$pull" "$icloud"; do expect_failure "$entry"; done
rm "$lock/pid"
rmdir "$lock"
for entry in "$pull" "$icloud"; do
  VJ_ICLOUD_DIR="$tmp/link/" expect_failure "$entry"
  VJ_DATA="$tmp/dlink///" expect_failure "$entry"
  VJ_DATA="$tmp/dlink/subdir" expect_failure "$entry"
  VJ_ICLOUD_DIR="$tmp/link/subdir" expect_failure "$entry"
  [[ $(ls -A "$tmp/target") == sentinel.md ]]
  cmp "$tmp/text" "$tmp/target/sentinel.md"
done
echo 'PASS symlink guards on both entry points'

mkdir "$lock"
echo "$$" > "$lock/pid"
for entry in "$pull" "$icloud"; do
  "$entry"
  count_files 6
  [[ $(cat "$lock/pid") == "$$" ]]
done
(true) &
dead=$!
wait "$dead"
if kill -0 "$dead" 2>/dev/null; then exit 1; fi
echo "$dead" > "$lock/pid"
VJ_ALLOW_PLAINTEXT=1 "$icloud"
count_files 7
[[ ! -e "$lock" ]]
cmp "$tmp/text" "$inbox"/20261222T160000*.txt
mkdir "$lock"
"$pull"
[[ ! -e "$lock" ]]
echo 'PASS live, dead and missing PID locks and explicit plaintext mode'
VJ_ICLOUD_DIR="$tmp/missing" VJ_ALLOW_PLAINTEXT=0 VJ_GPG_RECIPIENT='' "$pull"
echo 'PASS absent iCloud directory'

age_test() {
  cp "$tmp/text" "$cloud/fresh.md"
  cp "$tmp/text" "$cloud/aged.md"
  touch -t 202501021235.56 "$cloud/aged.md"
  VJ_ICLOUD_MIN_AGE_S=5 "$icloud" > "$tmp/stdout"
  [[ ! -s "$tmp/stdout" && ! -e "$cloud/aged.md" ]]
  cmp "$tmp/text" "$cloud/fresh.md"
  check_payload text "$inbox"/20250102T123556*.md.gpg
  rm "$cloud/fresh.md" "$inbox"/20250102T123556*.md.gpg
  count_files 7
}
age_test
echo 'PASS fresh and aged files'
gnu=/opt/homebrew/opt/coreutils/libexec/gnubin/stat
if command -v gstat >/dev/null; then gnu=$(command -v gstat); fi
if [[ -x "$gnu" ]]; then
  ln -s "$gnu" "$HOME/.local/bin/stat"
  age_test
  rm "$HOME/.local/bin/stat"
  echo 'PASS GNU stat with native date'
elif stat -c '%Y' "$inbox" >/dev/null 2>&1; then
  echo 'PASS native GNU stat'
else
  echo 'SKIP GNU stat unavailable'
fi

bad="$cloud/20269999T999999.md"
cp "$tmp/text" "$bad"
cp "$tmp/note" "$cloud/20270101T123456.md"
expected='Invalid timestamp'
expect_failure "$pull"
cmp "$tmp/text" "$bad"
[[ ! -e "$cloud/20270101T123456.md" ]]
check_payload note "$inbox"/20270101T123456*.md.gpg
rm "$bad"
echo 'PASS malformed timestamp does not block queue'

REAL_GPG=$(command -v gpg)
export REAL_GPG
export REPLACE_SRC="$cloud/20270101T123457.md"
cp "$tmp/note" "$REPLACE_SRC"
cat > "$HOME/.local/bin/gpg" <<'WRAPPER'
#!/bin/sh
set -eu
for input do
  if [ "${input##*/}" = probe.gpg ] || [ "$input" = --list-keys ] || [ "$input" = --list-secret-keys ]; then
    [ -f "$REPLACE_SRC" ]
    exec "$REAL_GPG" "$@"
  fi
done
case "$input" in "$VJ_ICLOUD_DIR"/.ti-claim-*.tmp) ;; *) exit 2 ;; esac
[ ! -e "$REPLACE_SRC" ]
if [ "${BLOCK_GPG:-0}" = 1 ]; then
  echo "$PPID $$" > "$HOME/ready.tmp"
  mv "$HOME/ready.tmp" "$HOME/ready"
  exec sleep 30
fi
printf y > "$REPLACE_SRC.new"
touch -r "$input" "$REPLACE_SRC.new"
mv "$REPLACE_SRC.new" "$REPLACE_SRC"
exec "$REAL_GPG" "$@"
WRAPPER
chmod +x "$HOME/.local/bin/gpg"
"$icloud"

[[ $(cat "$REPLACE_SRC") == y ]]
check_payload note "$inbox"/20270101T123457*.md.gpg
count_files 9
echo 'PASS atomic replacement with identical size and mtime retained'

BLOCK_GPG=1 "$pull" &
owner=$!
for ((i=0; i<200; i++)); do
  [[ ! -f "$tmp/ready" ]] || break
  sleep 0.05
done
read -r parent worker < "$tmp/ready"
[[ "$parent" == "$owner" && $(cat "$lock/pid") == "$owner" ]]
[[ ! -e "$REPLACE_SRC" ]]
"$pull"
[[ $(cat "$lock/pid") == "$owner" ]]
kill -TERM "$owner"
if wait "$owner"; then exit 1; else [[ $? == 1 ]]; fi
if kill -0 "$worker" 2>/dev/null; then exit 1; fi
[[ ! -e "$lock" && $(cat "$REPLACE_SRC") == y ]]
count_files 9
rm "$HOME/.local/bin/gpg"
"$pull"
"$pull"
count_files 10
[[ ! -e "$REPLACE_SRC" ]]
echo 'PASS exec PID ownership, concurrent exclusion, TERM rollback and single retry'
