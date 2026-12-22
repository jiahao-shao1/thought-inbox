#!/usr/bin/env bash
# Run as root from a trusted copy alongside ssh-ingest.sh on Debian/Ubuntu.
set -euo pipefail
umask 077

usage() {
    cat <<'HELP'
Usage: setup-vps.sh --pubkey-file recipient.asc --pull-key-file pull.pub [options]
  --user NAME              Dedicated account (default vj)
  --pubkey-file FILE       One armored OpenPGP public key
  --ingest-key-file FILE   One bare SSH public key (repeat for each device)
  --pull-key-file FILE     Separate workstation SSH public key
  --tz ZONE                Upload timezone (default UTC)
  --data-dir PATH          Dedicated absolute path (default /home/vj/thought-inbox-data)
  --dry-run                Print plan without reading keys or changing the host
  --help                   Show this help
HELP
}
die() { echo "setup-vps: $*" >&2; exit 1; }

account=vj zone=UTC data='' pub='' pull='' dry=0
ingest=()
while (($#)); do
    case $1 in
        --help) usage; exit 0 ;;
        --dry-run) dry=1; shift; continue ;;
        --user|--pubkey-file|--ingest-key-file|--pull-key-file|--tz|--data-dir)
            [[ -n ${2:-} && $2 != --* ]] || die "missing value for $1" ;;
        *) die "unknown option: $1" ;;
    esac
    case $1 in
        --user) account=$2 ;;
        --pubkey-file) pub=$2 ;;
        --ingest-key-file) ingest+=("$2") ;;
        --pull-key-file) pull=$2 ;;
        --tz) zone=$2 ;;
        --data-dir) data=$2 ;;
    esac
    shift 2
done
[[ $account =~ ^[a-z_][a-z0-9_-]{0,31}$ && $account != root ]] || die 'invalid account'
home=/home/$account
data=${data:-$home/thought-inbox-data}
[[ $data =~ ^(/[a-zA-Z0-9_+-][a-zA-Z0-9_.+-]*)+$ ]] || die 'invalid data directory'
[[ $zone =~ ^[a-zA-Z0-9_+/-]+$ && -f /usr/share/zoneinfo/$zone ]] || die 'invalid timezone'
if ((dry)); then
    echo "Dry run: install gnupg rsync openssh-server python3, prepare $account and $data/inbox"
    echo "Validate recipient.asc, install ssh-ingest.sh (TZ=$zone), restrict ${#ingest[@]} ingest key(s) and one rrsync pull key, probe encryption"
    exit 0
fi
((EUID == 0)) || die 'run as root'
[[ -n $pub && -n $pull ]] || die 'required: --pubkey-file and --pull-key-file'
receiver="$(cd "$(dirname "$0")" && pwd)/ssh-ingest.sh"
for file in "$receiver" "$pub" "$pull" "${ingest[@]}"; do
    [[ -f $file && -s $file ]] || die "missing or empty file: $file"
done
command -v apt-get >/dev/null || die 'requires Debian/Ubuntu with apt-get'
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y gnupg rsync openssh-server python3
# Stage trusted inputs outside the account's writable home. Never write there as root.
stage=$(mktemp -d /tmp/ti-install.XXXXXXXX)
trap 'rm -rf -- "$stage"' EXIT
rr=$(command -v rrsync || true)
if [[ -z $rr ]]; then
    for script in /usr/share/doc/rsync/scripts/rrsync{,.gz}; do
        [[ -f $script ]] || continue
        rr=/usr/local/bin/rrsync
        gzip -cdf "$script" > "$stage/rrsync"
        install -m 0755 "$stage/rrsync" "$rr"
        break
    done
fi
[[ $rr =~ ^/[a-zA-Z0-9_./-]+$ && -x $rr ]] || die 'install rrsync from the rsync package'

install -m 0644 "$receiver" "$stage/receiver"
install -m 0644 "$pub" "$stage/recipient.asc"
grep -qx -- '-----BEGIN PGP PUBLIC KEY BLOCK-----' "$stage/recipient.asc" || die 'expected armored public key'
if grep -q 'PRIVATE KEY' "$stage/recipient.asc"; then die 'private keys forbidden'; fi
cat > "$stage/keys.py" <<'PY'
import base64
import binascii
from pathlib import Path
import re
import subprocess
import sys


def entry(path, command):
    line = Path(path).read_bytes()
    if line.endswith(b"\n"):
        line = line[:-1]
    fields = line.split(b" ", 2)
    if len(fields) < 2 or re.search(rb"[\x00-\x1f\x7f]", line):
        sys.exit("Expected one bare SSH public key without control characters")
    kind, blob = fields[:2]
    try:
        raw = base64.b64decode(blob, validate=True)
    except binascii.Error:
        sys.exit("Invalid SSH public key encoding")
    # Check the wire type too. ssh-keygen can otherwise accept a mismatched label.
    if (not kind or not raw.startswith(len(kind).to_bytes(4, "big") + kind)
            or base64.b64encode(raw) != blob):
        sys.exit("Invalid SSH public key type or encoding")
    key = kind + b" " + blob
    if subprocess.run(["ssh-keygen", "-lf", "-"], input=key + b"\n",
                      stdout=subprocess.DEVNULL).returncode:
        sys.exit("Invalid SSH public key")
    sys.stdout.buffer.write(b'command="' + command.encode() + b'",restrict ' + key + b"\n")


# One option at a time. Spaces and commas inside quoted values are literal.
flags = {
    b"restrict", b"no-port-forwarding", b"no-X11-forwarding",
    b"no-agent-forwarding", b"no-pty", b"no-user-rc",
}
# Recognize unquoted assignments too so unsupported options cannot hide a matching key.
option = re.compile(rb'[a-zA-Z0-9-]+(?:=(?:"(?:[^"\\]|\\.)*"|[^,"\s]*))?')


def parse(line):
    line = line.lstrip(b" \t")
    if not line or line.startswith(b"#"):
        return None, []
    # Bare keys start with the algorithm. Otherwise consume exactly one
    # comma-separated options field, never scanning the trailing comment.
    if line.startswith((b"ssh-", b"ecdsa-", b"sk-", b"rsa-sha2-")):
        return tuple(line.split(None, 2)[:2]), []
    options = []
    pos = 0
    while True:
        match = option.match(line, pos)
        if not match:
            return None, []
        options.append(match.group())
        pos = match.end()
        if line[pos:pos+1] != b",":
            break
        pos += 1
    if line[pos:pos+1] not in (b" ", b"\t"):
        return None, []
    fields = line[pos:].split(None, 2)
    return tuple(fields[:2]), options


def merge(entries, existing, receiver):
    wanted = {}
    for line in Path(entries).read_bytes().splitlines():
        key, options = parse(line)
        if key in wanted and wanted[key][0] != line:
            sys.exit("Use separate ingest and pull keys")
        wanted[key] = line, options[0]

    original = Path(existing).read_bytes()
    seen = set()
    for number, line in enumerate(original.split(b"\n"), 1):
        key, options = parse(line)
        if key not in wanted:
            continue
        desired, command = wanted[key]
        seen.add(key)
        if line == desired:
            continue
        # The legacy receiver without environment overrides uses the default data and TZ.
        allowed = [command]
        if command.endswith(b" " + receiver.encode() + b'"'):
            allowed.append(b'command="' + receiver.encode() + b'"')
        commands = [o for o in options if o.startswith(b"command=")]
        for item in options:
            if item not in flags and not item.startswith((b'command="', b'from="', b'expiry-time="')):
                sys.exit(f"authorized_keys line {number}: unsupported SSH option "
                         f"{item.split(b'=', 1)[0].decode()}. No keys changed.")
        if len(commands) != 1 or commands[0] not in allowed or b"restrict" not in options:
            sys.exit(f"authorized_keys line {number}: conflicting command or restrictions. "
                     "Review manually or use a separate key. No keys changed.")
        print(f"Notice: preserving authorized_keys line {number} with existing command "
              "and restrictions. Verify data directory and timezone.", file=sys.stderr)

    output = sys.stdout.buffer
    output.write(original)
    pending = [line for key, (line, _) in wanted.items() if key not in seen]
    if pending and original and not original.endswith(b"\n"):
        output.write(b"\n")
    for line in pending:
        output.write(line + b"\n")


if sys.argv[1] == "entry":
    entry(*sys.argv[2:])
else:
    merge(*sys.argv[2:])
PY
chmod 644 "$stage/keys.py"
make_entry() {
    python3 -I "$stage/keys.py" entry "$1" "$2"
}
make_entry "$pull" "$rr $data/inbox" > "$stage/entries"
for file in "${ingest[@]}"; do
    make_entry "$file" "VJ_DATA=$data VJ_TZ=$zone $home/thought-inbox/server/ssh-ingest.sh" >> "$stage/entries"
done
chmod 644 "$stage/entries"
if ! id "$account" >/dev/null 2>&1; then
    useradd -m -U -s /bin/bash "$account"
fi
[[ $(id -u "$account") -ge 1000 && $(id -gn "$account") == "$account" &&
   $(getent passwd "$account" | cut -d: -f6) == "$home" ]] || die 'expected dedicated account with matching group and home'
# Create only a new custom data root. Never chown an existing system directory.
if [[ ! -e $data && $data != "$home/"* ]]; then
    (umask 022; mkdir -p -- "$(dirname "$data")")
    mkdir -- "$data"
    chown -h "$account:$account" "$data"
fi
chgrp "$account" "$stage"
chmod 710 "$stage"
runuser -u "$account" -- env -i HOME="$home" PATH=/usr/local/bin:/usr/bin:/bin \
    bash -s -- "$stage" "$data" "$zone" <<'SETUP'
set -euo pipefail
umask 077
cd "$HOME"
stage=$1 data=$2 zone=$3
[[ ! -e $data || ( -O $data && ! -L $data ) ]] || { echo 'Need dedicated user-owned data directory' >&2; exit 1; }
mkdir -p .ssh .thought-inbox/gnupg thought-inbox/server "$data/inbox"
chmod 700 .ssh .thought-inbox .thought-inbox/gnupg "$data" "$data/inbox"
exec 9>.thought-inbox/setup.lock
flock -x 9
work=$(mktemp -d "$HOME/.ssh/.setup.XXXXXXXX")
trap 'rm -rf -- "$work"' EXIT
GNUPGHOME="$HOME/.thought-inbox/gnupg" \
gpg --batch --no-default-keyring --show-keys --with-colons "$stage/recipient.asc" |
    awk -F: '$1=="pub" {n++} $1=="sec" || $1=="ssb" {bad=1} END {exit (bad || n!=1)}'

# Use a disposable HOME and inbox so concurrent uploads and daily counts are untouched.
receiver="$HOME/thought-inbox/server/ssh-ingest.sh"
auth=.ssh/authorized_keys
[[ ! -L $auth && ( ! -e $auth || -f $auth ) ]] || exit 1
existing=/dev/null
if [[ -f $auth ]]; then existing=$auth; fi
python3 -I "$stage/keys.py" merge "$stage/entries" "$existing" "$receiver" > "$work/authorized_keys"
chmod 600 "$work/authorized_keys"

install -m 0755 "$stage/receiver" "$receiver"
receipt=$(printf 'setup probe\n' | HOME="$work" GNUPGHOME="$work/.thought-inbox/gnupg" VJ_DATA="$work/data" VJ_TZ="$zone" \
    VJ_PUBKEY="$stage/recipient.asc" SSH_ORIGINAL_COMMAND="md $(date -u +%FT%TZ)" "$receiver")
[[ $receipt == SAVED_OK_ENCRYPTED* && -s $work/.thought-inbox/uploads.log ]]
files=("$work"/data/inbox/*-orig-*.md.gpg)
[[ ${#files[@]} == 1 && -s ${files[0]} ]]

install -m 0600 "$stage/recipient.asc" .thought-inbox/recipient.asc
mv -fT "$work/authorized_keys" "$auth"
echo "Probe: $receipt"
SETUP
