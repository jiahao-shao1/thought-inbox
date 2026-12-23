---
name: thought-inbox-setup
description: Install or verify thought-inbox on macOS or Linux, including ASR selection, local GPG, VPS or iCloud transport, iPhone Shortcuts and scheduled pulls.
---

# Install thought-inbox

Run from the checkout root. Read README.md, .env.example and ios/shortcuts.md. Preserve working settings and existing keys on reruns. Report which checks actually passed.

**Security boundaries** — Never commit IPs, keys, credentials, passphrases or personalized shortcuts. Never store a passphrase on disk or put it in chat, argv, logs or environment variables. Use local GPG pinentry. Never bypass OS permission prompts, disable SSH host verification, upload a private key, enable plaintext fallback or send audio to an external API without explicit authorization.

## 1. Inspect the workstation

Check `uname -s`, `uname -m`, Apple Silicon under Rosetta via `sysctl -n hw.optional.arm64` on Darwin, and `nvidia-smi -L` on Linux. Check/install Python 3, uv, GnuPG with working pinentry, ffmpeg/ffprobe and, for VPS, OpenSSH and modern rsync. Check `shortcuts` on Mac. Use native arm64 tools on Apple Silicon.

- Apple Silicon → `VJ_BACKEND=mlx`, `VJ_DEVICE=cpu`, `VJ_MLX_MODEL=mlx-community/Qwen3-ASR-1.7B-8bit`. MLX handles Metal itself.
- NVIDIA → `VJ_BACKEND=funasr`, `VJ_DEVICE=cuda:0`.
- CPU only → `VJ_BACKEND=whisper`, `VJ_DEVICE=cpu`.
- On NVIDIA or CPU, prefer `VJ_BACKEND=openai-api` if an approved endpoint is already available. Set `VJ_OPENAI_BASE_URL` and `VJ_OPENAI_MODEL` for it. Explain where audio goes.

## 2. Choose transport

Honor a mode already specified. Otherwise ask once. A (default VPS) needs SSH admin access to a Debian/Ubuntu host, sees plaintext during streaming encryption and keeps only the public key. B (Mac + iPhone) requires iCloud Drive and Shortcuts sync and leaves plaintext in iCloud until local encryption. Check for pending files in Shortcuts/thought-inbox before switching modes. Avoid running both transports on the same queue.

## 3. Prepare local encryption

Set `umask 077`. Create `~/.thought-inbox`, its `gnupg` subdirectory and the dedicated data directory with mode 0700. Follow README step 1 to set both agent cache TTLs to 0, reload the dedicated agent and generate a protected key only if missing. Have the user handle pinentry and offline backup. Verify an encryption subkey and select the primary fingerprint. Export only that public key to `~/.thought-inbox/recipient.asc` for A.

Merge selected settings into `~/.thought-inbox/env` (0600, shell-quote values, no template placeholders). Both Mode A and Mode B require `VJ_GPG_RECIPIENT` for encrypted journals and archives. Set the backend above plus:

```sh
VJ_GPG_HOME="$HOME/.thought-inbox/gnupg"
VJ_GPG_RECIPIENT="<verified primary fingerprint>"
VJ_DATA="$HOME/thought-inbox-data"
```

## 4. Mode A only

Set `VJ_TRANSPORT=vps`, `VJ_REMOTE=vj@<ssh-alias>`, `VJ_REMOTE_DIR=./` and `VJ_SSH_KEY="$HOME/.ssh/id_ed25519_thought_pull"`. Verify the alias resolves to the correct host and port with `ssh -G`. For a nonstandard port configure a dedicated SSH Host alias. Use the actual reachable hostname and port for iPhone.

If missing, generate a dedicated unattended pull key with `ssh-keygen -t ed25519 -N '' -f "$HOME/.ssh/id_ed25519_thought_pull"`. Use a different, temporary ingest key for a workstation test if needed. Stage only the two server scripts and public files in a private admin directory on the VPS. Verify host identity. Run there as admin, initially omitting the phone flag if unavailable:

```sh
sudo bash setup-vps.sh --user vj --tz UTC --pubkey-file recipient.asc \
  --pull-key-file pull.pub --ingest-key-file phone.pub
```

Reruns preserve matching restricted entries, including `from=` limits. Check any notice about a legacy bare receiver command as it uses the default data directory and UTC. A conflicting command, role, missing `restrict` or unrecognized restriction stops setup without changing authorized keys. Review the reported line manually or supply a separate key.

Check the encrypted probe receipt. Repeat `--ingest-key-file` for each additional device. After import request the iPhone Shortcuts **Share Public Key** and rerun with it. Verify each key has exactly one restricted command. Remove staging files. For Linux without Mac, use the four published links in ios/shortcuts.md directly on iPhone.

## 5. Mode B only

Skip all SSH steps. Set:

```sh
VJ_TRANSPORT=icloud
VJ_ICLOUD_DIR="$HOME/Library/Mobile Documents/iCloud~is~workflow~my~workflows/Documents/thought-inbox"
VJ_ICLOUD_MIN_AGE_S=5
VJ_ICLOUD_DELETE_AFTER_ENCRYPT=1
```

Check iCloud Drive availability and access before creating the final folder. Confirm existing contents belong to this inbox before enabling removal.

## 6. Import on Mac

Create a fresh private directory with `mkdir -m 700 /tmp/ti-setup`. If occupied, substitute a fresh `mktemp -d` path throughout. Arrange cleanup on failure. Run **one** command after replacing placeholders:

```sh
python3 ios/build_shortcuts.py --mode vps --host <IP> --port <PORT> --user vj --out-dir /tmp/ti-setup
python3 ios/build_shortcuts.py --mode icloud --out-dir /tmp/ti-setup
```

Expect Capture, QuickNote, NotesSync and Backfill for A. B produces only `ThoughtInbox-Capture-iCloud.shortcut`, `ThoughtInbox-QuickNote-iCloud.shortcut` and `ThoughtInbox-NotesSync-iCloud.shortcut`. Open each signed file with `open -a Shortcuts` and wait for **Add Shortcut**. Verify imports with `shortcuts list`, then immediately delete only the temporary directory you created. Shortcuts syncs to iPhone via iCloud. Guide the user through the NotesSync destination and **Folder is Choose** binding in INSTALL_WITH_AI.md, OS permissions and, for A, phone key enrollment above.

## 7. Schedule and verify

Install one per-user macOS LaunchAgent in ~/Library/LaunchAgents with an absolute ProgramArguments path to local/pull.sh, StartInterval 300, RunAtLoad and PATH including the package manager bin directory. Validate with plutil and bootstrap in the current GUI domain. On Linux merge the five-minute pull from deploy/crontab.example into the user's crontab with the actual absolute path. Avoid duplicate jobs. Verify the loaded job and run `local/pull.sh` in the same environment. Never schedule decryption.

Send a unique benign QuickNote through the selected shortcut. Alternatively use an authorized ingest key with SSH command `md <ISO-timestamp>` and synthetic stdin, or write a timestamped .md to the iCloud folder. Mark phone sync unverified if simulated. Expect A's SAVED_OK_ENCRYPTED or B's synced source. Pull and verify a new nonempty .md.gpg and source removal. Revoke any temporary test key by exact blob and remove its local pair.

Use a private isolated VJ_DATA with only a copy of the test ciphertext and a temporary VJ_ENV_FILE pointing to that data and the real keyring, with VJ_SYNC_DIR unset. Run `local/run_transcribe.sh -- --backend openai-api --diarize off` for the text-only test (local/process.py skips ASR). Use pinentry, verify the marker by streaming the decrypted test journal into grep -q and check archive ciphertext. Remove the isolated test directory. Report transport, schedule, backend and any pending device checks, and remind the user they can bind **ThoughtInbox-Capture** to iPhone **Back Tap (Double Tap — tapping near the rear camera module triggers most reliably)** or the **Action Button** (see `ios/shortcuts.md`). A text test does not verify audio recognition.
