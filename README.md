# thought-inbox

**Low-RTT, zero-trust multi-modal thought capture for your AI agent / LLM wiki.**

Most journaling and note-taking fails because the **round-trip time (RTT)** between having a thought and capturing it is too high: unlock phone → open app → type → organize → file. `thought-inbox` collapses capture down to **double-tapping the back of your iPhone (or pressing the Action Button)**, speaking for 10 seconds, jotting a quick note, or syncing an Apple Notes folder — with either an SSH relay or iCloud Drive feeding a local GPG inbox.

Pulls run in the background. On demand, your workstation transcribes audio, merges text directly and produces encrypted daily Markdown for your agent or wiki.

## ⚡ 2-Minute Setup with Your AI Agent

Open this checkout in Claude Code, Codex, Antigravity or OpenClaw and paste:

```text
Install thought-inbox using .agents/skills/thought-inbox-setup/SKILL.md.
Check my hardware, help me choose VPS or iCloud Drive, configure local GPG
and ASR, import the shortcuts, schedule pulls and test a synthetic note.
Keep keys and host details outside Git. Leave passphrase entry and OS approvals to me.
```

See [mode-specific prompts and human steps](INSTALL_WITH_AI.md) or audit the [setup skill](.agents/skills/thought-inbox-setup/SKILL.md).

| | Mode A · Zero-Trust VPS (default) | Mode B · Zero-VPS iCloud Drive |
|---|---|---|
| Hands-on setup estimate | ~2 minutes with an existing relay | ~60 seconds with iCloud enabled |
| Platforms | iPhone + Debian/Ubuntu VPS + Mac or Linux | iPhone + Mac with iCloud Drive |
| Latency | Online SSH receipt after encryption, then next scheduled pull | Variable iCloud sync delay, then next pull while Mac is awake |
| Plaintext exposure | Relay sees plaintext in RAM during streaming GPG encryption. Active compromise can capture it. Relay never holds the private key. | iCloud Drive temporarily holds plaintext until the Mac pulls, encrypts locally and removes the source. Recovery copies may persist. |
| Shortcuts | Capture, QuickNote, NotesSync, Backfill | Capture, QuickNote, NotesSync with the `-iCloud` suffix |

Allow extra time for downloads, permissions and sync. Both modes default to five-minute pulls in the guided setup. Mode A's save-first phone copy can also sync via iCloud before deletion. For Mode B follow the [iCloud guide](INSTALL_WITH_AI.md). The architecture, security table and manual setup below describe Mode A.

---

## Architecture

```mermaid
flowchart LR
    A["iPhone Shortcuts<br/>Voice Capture / QuickNote / NotesSync"] -->|"SSH forced-command<br/>(offline fallback to Shortcuts/thought-inbox/)"| B["Relay VPS<br/>ssh-ingest.sh"]
    B -->|"Public-key GPG encrypt<br/>(VPS CANNOT decrypt)"| C["VPS inbox/<br/>*.m4a.gpg / *.md.gpg / *.txt.gpg"]
    C -->|"cron: local/pull.sh<br/>PID lockdir + rrsync (+ optional proxy)"| D["Local Workstation inbox/<br/>ciphertext only"]
    D -->|"On-demand: run_transcribe.sh<br/>--passphrase-file (dedicated agent)"| E["local/process.py<br/>Audio -> MLX / OpenAI-API / FunASR / Whisper<br/>md/txt -> direct merge (no ASR)"]
    E -->|"Encrypted Markdown + Archive"| F["journal/YYYY/YYYY-MM-DD.md.gpg<br/>archive/YYYY/MM/*.gpg"]
    F -->|"sync_wiki.sh / weekly_digest.py"| G["AI Agent / LLM Wiki<br/>(Claude Code, Obsidian, etc.)"]
```

```text
iPhone (Voice / QuickNote / Apple Notes) ──SSH──▶ Relay VPS (public key ONLY → *.gpg, server cannot decrypt)
                                                      │
         Local Workstation ◀──rrsync──────────────────┘  pull.sh (cron, ciphertext-only, PID lockdir + optional proxy)
              │
              ▼  run_transcribe.sh --passphrase-file <secret>  (on-demand, agent TTL configured to 0)
         process.py ──┬── audio (.m4a/...) ─▶ Decrypt in 0700 tmpdir ─▶ MLX (Qwen3/MiMo) / OpenAI-API / FunASR / Whisper (lazy CAM++ >=30s on MLX/API, upfront on FunASR)
                      └── text (.md/.txt)  ─▶ Decrypt & merge directly (skips ASR / GPU model loading)
              │
              ▼
         journal/YYYY/YYYY-MM-DD.md.gpg  +  archive/YYYY/MM/*.gpg  ──▶  AI Agent / LLM Wiki
```

---

## Why This Architecture?

- **Sub-second multi-modal capture RTT**:
  - **Voice**: Double-tap the back of your iPhone (or press Action Button), speak, tap stop (`SAVED_OK_ENCRYPTED (#3 today, 84 KB)`).
  - **QuickNote**: One tap from Lock Screen or Control Center to jot a fast thought (`SAVED_OK_ENCRYPTED (#4 today, 68 B)`).
  - **Apple Notes Sync**: Write freely offline in Apple Notes (e.g. on a flight) inside a dedicated `ThoughtInbox` folder, then sync every note with its original creation timestamp and auto-move it to `ThoughtInbox-Synced` so nothing uploads twice.
- **Never loses a thought offline (save-first design)**: Both `Capture` and `QuickNote` save a uniquely timestamped `.m4a` / `.md` file to `Shortcuts/thought-inbox/` *before* calling SSH, and delete that local copy only when the server reply begins with `SAVED_OK_ENCRYPTED`. Even when an offline SSH error aborts the shortcut immediately, zero data is lost — `ThoughtInbox-Backfill` dynamically retries whitelisted files (`m4a`/`mp3`/`wav`/`aac`/`caf`/`ogg`/`opus`/`flac`/`md`/`txt`) with their original creation timestamps when network returns.
- **Public-key-only relay VPS (fail-closed at rest)**: Your cheap cloud VPS holds **only your GPG public key** and a locked-down `ssh-ingest.sh` forced command. Incoming uploads stream through an in-memory FIFO directly into GPG encryption (plaintext never touches disk, and missing/invalid public keys fail closed instead of falling back to plaintext). Because the VPS never holds your private key, a post-hoc server breach or disk leak cannot decrypt any stored or historical audio/notes. *(Honest threat-model note: because encryption happens on the VPS during ingest rather than on-device in Shortcuts, an active real-time root compromise on the VPS at the exact moment of upload could still intercept the live SSH stream before encryption.)*
- **Ciphertext-only background pull + on-demand decryption**: Your workstation cron (`local/pull.sh`) strictly pulls only `*.gpg` ciphertext into `inbox/` with optional HTTP/SOCKS5 proxy fallback. On both macOS and Linux, `mkdir` atomically creates a lock directory to prevent overlapping pulls. If the recorded PID is no longer running, the next pull reclaims the lock. Decryption and processing happen on demand via `local/run_transcribe.sh --passphrase-file <path>`, which flushes `gpg-agent` on exit. Preventing private-key passphrase caching during a run requires the dedicated `gpg-agent` configuration below with both cache TTLs set to zero. GPG’s `--no-symkey-cache` only controls symmetric passphrase caching.
- **Lazy pluggable ASR + on-demand multi-speaker diarization**: If `inbox/` contains only `.md.gpg` / `.txt.gpg` notes, `local/process.py` skips loading any ASR/GPU models completely. For audio, choose Apple Silicon native **MLX** (`mlx-audio` with `Qwen3-ASR` / `MiMo-V2.5-ASR`, freeing unified RAM on exit), zero-heavy-dep **OpenAI-compatible API** (`SGLang-Omni` / `sglang_omni_mlx` / `/v1/audio/transcriptions`), `FunASR`, or `faster-whisper`. With automatic diarization enabled, MLX and OpenAI-compatible API backends load `fsmn-vad` and `CAM++` lazily for clips of at least 30 seconds by default. FunASR loads `CAM++` upfront when initializing its default audio pipeline. Speaker matching uses your encrypted local voiceprint store (`local/voiceprints.py`) to label `[Me]` and enrolled contacts.
- **Agent / LLM Wiki native**: Outputs chronological, turn-merged daily Markdown (`journal/YYYY/YYYY-MM-DD.md.gpg`) with clear source tags (`Me`, `Note`, `Text`) plus `weekly_digest.py` and `harvest.py` ready to feed into Claude Code, Obsidian, or any personal LLM knowledge base.

---

## Security Model

| Component | Holds Private Key? | Holds Plaintext Audio/Text? | Least-Privilege Boundary |
|---|---|---|---|
| **iPhone** | No | Only briefly until upload succeeds | SSH key restricted to `command=".../ssh-ingest.sh",restrict` (no shell, no forwarding) |
| **Relay VPS** | **No** (public key only; fail-closed if missing/invalid) | **In-memory stream during ingest only** (FIFO → GPG; 0 plaintext on disk; deleted once pulled) | Dedicated `vj` user; phone key → `ssh-ingest.sh`, pull key → `rrsync` on `inbox/` only (client pulls `*.gpg` only) |
| **Local Workstation (idle)** | Yes (passphrase-protected) | **No** (`.gpg` at rest, `0700`/`0600`) | `pull.sh` never decrypts; `gpg-agent` cache TTL set to `0` |
| **Local Workstation (processing)** | Unlocked via ephemeral `--passphrase-file` | Only in memory / `0700` `TemporaryDirectory` for one file | `run_transcribe.sh` flushes `gpg-agent` and optionally shreds passphrase file on exit |

---

## Repository Layout

```text
thought-inbox/
├── INSTALL_WITH_AI.md                     # AI-assisted setup guide
├── .agents/skills/thought-inbox-setup/SKILL.md
├── .env.example                           # Local workstation configuration template
├── ios/
│   ├── assets/
│   │   ├── qr-capture.svg                 # Scan on iPhone to install ThoughtInbox-Capture
│   │   ├── qr-quicknote.svg               # Scan on iPhone to install ThoughtInbox-QuickNote
│   │   ├── qr-notessync.svg               # Scan on iPhone to install ThoughtInbox-NotesSync
│   │   └── qr-backfill.svg                # Scan on iPhone to install ThoughtInbox-Backfill
│   ├── build_shortcuts.py                 # Zero-dependency Python builder + macOS `shortcuts sign` script
│   ├── dist/
│   │   ├── icloud/                        # Signed iCloud Drive shortcuts
│   │   │   ├── ThoughtInbox-Capture-iCloud.shortcut
│   │   │   ├── ThoughtInbox-QuickNote-iCloud.shortcut
│   │   │   └── ThoughtInbox-NotesSync-iCloud.shortcut
│   │   ├── ThoughtInbox-Capture.shortcut   # Pre-signed voice capture shortcut (Import Questions)
│   │   ├── ThoughtInbox-Backfill.shortcut  # Pre-signed multi-modal offline backfill (m4a/mp3/wav/aac/caf/ogg/opus/flac/md/txt)
│   │   ├── ThoughtInbox-QuickNote.shortcut # Pre-signed quick-text capture + offline .md fallback
│   │   └── ThoughtInbox-NotesSync.shortcut # Pre-signed Apple Notes folder sync -> Synced folder
│   └── shortcuts.md                       # One-click iCloud import, source build, and manual fallback guide
├── server/
│   ├── setup-vps.sh                       # Provision VPS receiver and restricted SSH keys
│   ├── ssh-ingest.sh                      # Forced-command VPS receiver (audio + md/txt, public-key GPG)
│   └── authorized_keys.example            # Least-privilege SSH authorized_keys template
├── local/
│   ├── pull_icloud.sh                     # Encrypt local iCloud arrivals into the inbox
│   ├── pull.sh                            # Ciphertext-only rsync pull (PID lockdir + optional proxy)
│   ├── run_transcribe.sh                  # On-demand batch processing + cleanup wrapper
│   ├── process.py                         # Multi-modal processor: MLX / OpenAI-API / FunASR / Whisper + CAM++ diarization + direct md/txt merge
│   ├── voiceprints.py                     # Encrypted local voiceprint store (enroll / list / remove)
│   ├── vjcrypt.py                         # GPG encrypt/decrypt/atomic-write helper
│   ├── sync_wiki.sh                       # Mirror encrypted journals/reports into your LLM wiki
│   ├── weekly_digest.py                   # Weekly LLM synthesis script
│   └── harvest.py                         # Monthly LLM harvest script
├── tests/                                 # Shortcut builder and iCloud pull tests
│   ├── test_icloud_pull.sh
│   └── test_build_shortcuts.py
└── deploy/
    └── crontab.example                    # Example cron entry for ciphertext-only pull
```

---

## Step-by-Step Setup

### 1. Generate a Dedicated GPG Keypair (on your Local Workstation)

```bash
mkdir -p ~/.thought-inbox/gnupg && chmod 700 ~/.thought-inbox ~/.thought-inbox/gnupg

# Disable gpg-agent passphrase caching
cat > ~/.thought-inbox/gnupg/gpg-agent.conf <<'EOF'
allow-loopback-pinentry
default-cache-ttl 0
max-cache-ttl 0
EOF
chmod 600 ~/.thought-inbox/gnupg/gpg-agent.conf

# Generate a passphrase-protected Ed25519/Cv25519 keypair (back up the passphrase in your password manager!)
gpg --homedir ~/.thought-inbox/gnupg --quick-generate-key "thought-inbox" default default never

# Note your fingerprint and export ONLY the public key for the VPS
gpg --homedir ~/.thought-inbox/gnupg --list-secret-keys --with-colons | awk -F: '/^fpr:/ {print $10; exit}'
gpg --homedir ~/.thought-inbox/gnupg --armor --export "thought-inbox" > ~/.thought-inbox/recipient.asc
```

### 2. Set Up the Zero-Trust Relay VPS

For automated provisioning, run [setup-vps.sh](server/setup-vps.sh) alongside `ssh-ingest.sh` on the VPS. See [the setup skill](.agents/skills/thought-inbox-setup/SKILL.md) for key preparation and the command. For manual setup, continue below.

```bash
# On your VPS (as root)
sudo useradd -m -s /bin/bash vj
sudo apt-get update && sudo apt-get install -y gnupg rsync

# Clone this repo as user vj and copy ONLY recipient.asc (public key!) from your workstation
sudo -u vj git clone https://github.com/<your-user>/thought-inbox.git /home/vj/thought-inbox
sudo -u vj mkdir -p /home/vj/.thought-inbox /home/vj/.ssh /home/vj/thought-inbox-data/inbox
sudo -u vj chmod 700 /home/vj/.thought-inbox /home/vj/.ssh /home/vj/thought-inbox-data
```

Upload `~/.thought-inbox/recipient.asc` to `/home/vj/.thought-inbox/recipient.asc` on the VPS, then configure `/home/vj/.ssh/authorized_keys` (`chmod 600`) using [`server/authorized_keys.example`](server/authorized_keys.example):
- Phone key → `command="/home/vj/thought-inbox/server/ssh-ingest.sh",restrict ...`
- Workstation pull key (`ssh-keygen -t ed25519 -f ~/.ssh/id_ed25519_thought_pull -N ""`) → `command="/usr/bin/rrsync /home/vj/thought-inbox-data/inbox",restrict ...`. This grants rsync access within the inbox directory, including writes and deletions. Strict read-only mode (`-ro`) would block `--remove-source-files`, which removes transferred files from the relay.

### 3. Install iPhone Shortcuts (One-Click Import or Build From Source)

Import the four pre-signed shortcuts below — each opens interactive **Import Questions** (VPS Host, Port `22`, Username `vj`, plus Apple Notes folder guards for `NotesSync`) with zero manual action dragging:

| Capture (Voice) | QuickNote (Text) | NotesSync (Apple Notes) | Backfill (Offline Retry) |
| :---: | :---: | :---: | :---: |
| <img src="ios/assets/qr-capture.svg" width="140" alt="ThoughtInbox-Capture QR" /><br/>[**One-Click iCloud Install**](https://www.icloud.com/shortcuts/970ff43174604401a0d441e16899e27f)<br/>[`.shortcut`](ios/dist/ThoughtInbox-Capture.shortcut) | <img src="ios/assets/qr-quicknote.svg" width="140" alt="ThoughtInbox-QuickNote QR" /><br/>[**One-Click iCloud Install**](https://www.icloud.com/shortcuts/5ece3231730c4d3d8f9a6c0dbd3fd811)<br/>[`.shortcut`](ios/dist/ThoughtInbox-QuickNote.shortcut) | <img src="ios/assets/qr-notessync.svg" width="140" alt="ThoughtInbox-NotesSync QR" /><br/>[**One-Click iCloud Install**](https://www.icloud.com/shortcuts/0b341f1eea114568b0bacc703f5ac70c)<br/>[`.shortcut`](ios/dist/ThoughtInbox-NotesSync.shortcut) | <img src="ios/assets/qr-backfill.svg" width="140" alt="ThoughtInbox-Backfill QR" /><br/>[**One-Click iCloud Install**](https://www.icloud.com/shortcuts/7b234f35a2a3484699d866dfe64bc32f)<br/>[`.shortcut`](ios/dist/ThoughtInbox-Backfill.shortcut) |
| Save-first zero-loss voice capture | Save-first zero-loss typed `.md` note | Foreground sync `ThoughtInbox` → `ThoughtInbox-Synced` | Whitelist retry `m4a`/`mp3`/`wav`/`aac`/`caf`/`ogg`/`opus`/`flac`/`md`/`txt` with original dates |

> On iPhone, enable both **Allow Running Scripts** and **Allow Deleting Without Confirmation** under **Settings → Apps → Shortcuts → Advanced**.

Prefer to audit and sign from source? Run `python3 ios/build_shortcuts.py` on macOS. Full setup, SSH key authorization, Back Tap / Action Button bindings, and manual assembly fallback are in [`ios/shortcuts.md`](ios/shortcuts.md).

### 4. Configure Local Workstation

```bash
git clone https://github.com/<your-user>/thought-inbox.git ~/thought-inbox
cp ~/thought-inbox/.env.example ~/.thought-inbox/env
chmod 600 ~/.thought-inbox/env
# Edit ~/.thought-inbox/env with your VPS IP, SSH key path, GPG fingerprint, and optional VJ_SYNC_DIR
```

Enable ciphertext-only background pull via cron (see [`deploy/crontab.example`](deploy/crontab.example)):

```cron
*/5 * * * * /path/to/thought-inbox/local/pull.sh >> $HOME/.thought-inbox/pull.log 2>&1
```

### 5. Enroll Your Voiceprint (Optional, for Multi-Speaker Diarization)

Record 1–2 short solo voice notes (5–15 seconds each), pull them, and enroll your voiceprint anchor:

```bash
uv run --python 3.11 --with funasr --with modelscope --with "torch<2.16" --with "torchaudio<2.16" \
  python local/voiceprints.py enroll Me ~/thought-inbox-data/archive/2026/01/<sample1>.m4a.gpg
```

You can enroll additional frequent contacts anytime (even from a clean slice of a multi-person recording):

```bash
uv run --python 3.11 --with funasr --with modelscope --with "torch<2.16" --with "torchaudio<2.16" \
  python local/voiceprints.py enroll Alice ~/thought-inbox-data/archive/2026/01/<call>.m4a.gpg --start 15 --end 45
```

### 6. Run On-Demand Processing & Sync to Your LLM Wiki

```bash
# Pass your GPG passphrase via a temporary file (never on CLI args)
./local/run_transcribe.sh --passphrase-file /path/to/ephemeral-passphrase --shred-passphrase --pull-first
```

- When `inbox/` holds only `.md.gpg` / `.txt.gpg` notes, `local/process.py` runs directly without loading any ASR/GPU models.
- **ASR Backends (`VJ_BACKEND` / `--backend`)**:
  - **`mlx`** *(recommended on Apple Silicon)*: runs `mlx-audio` on-demand and releases unified memory on exit. Switch models via `VJ_MLX_MODEL` / `--mlx-model` (default `mlx-community/Qwen3-ASR-1.7B-8bit`, ~2.35 GB disk, ~3.9 GB peak Metal, ~0.06 RTF on M3 Pro; also supports `mlx-community/MiMo-V2.5-ASR-MLX-4bit`, ~6.8 GB disk incl. audio tokenizer) and optional domain hotwords (`VJ_MLX_HOTWORDS`). Clips `<30s` skip loading `fsmn-vad` + `CAM++`; clips `>=30s` lazily invoke `fsmn-vad` + `CAM++` speaker diarization.
  - **`openai-api`** *(zero heavy local deps)*: sends `POST /v1/audio/transcriptions` using Python stdlib only — works out of the box with **SGLang-Omni** (`Qwen/Qwen3-ASR-1.7B`), `sglang_omni_mlx`, vLLM, or OpenAI Audio API (`VJ_OPENAI_BASE_URL`, `VJ_OPENAI_MODEL`, optional `VJ_OPENAI_API_KEY`).
  - **`funasr`** *(Linux GPU default)*: `paraformer-zh` + `fsmn-vad` + `ct-punc` + `cam++` diarization.
  - **`whisper`**: `faster-whisper` (`VJ_WHISPER_MODEL=large-v3`).

### 7. Weekly & Monthly LLM Digests

```bash
# Weekly digest (defaults to last completed ISO week; use --this-week for current week)
VJ_GPG_PASSPHRASE_FILE=/path/to/pass python3 local/weekly_digest.py --this-week

# Monthly harvest
VJ_GPG_PASSPHRASE_FILE=/path/to/pass python3 local/harvest.py 2026-01
```

`VJ_LLM_CMD` defaults to `claude -p`, and can be swapped for any CLI that reads a prompt on `stdin` and writes Markdown to `stdout`.

---

## Output Format

All modalities — voice notes, multi-speaker conversations, quick typed notes, and synced Apple Notes — merge chronologically into one encrypted daily Markdown file:

```markdown
# 2026-01-15

## 21:30:12 +0800 · 18s · Me

Quick thought after the talk: latency crossing the psychological threshold changes the product category, not just the UX.

<!-- audio: archive/2026/01/20260115T213012+0800.m4a.gpg -->

## 21:48:05 +0800 · Note

Key questions to verify before shipping Phase 2:
- Does offline QuickNote preserve original creation timestamp on backfill? Yes.

<!-- source: archive/2026/01/20260115T214805+0800-orig.md.gpg -->

## 22:10:05 +0800 · 612s · Me, Speaker 1

**[Me]**: Let's break down the two bottlenecks we hit last week...

**[Speaker 1]**: Agreed. The first one is purely I/O bound...

<!-- audio: archive/2026/01/20260115T221005+0800.m4a.gpg -->
```

---

## Roadmap

- [x] **Phase 1 — Low-RTT Voice Capture**: Back Tap / Action Button save-first voice capture, fail-closed public-key GPG relay, local GPU ASR + `cam++` diarization, pre-signed Shortcuts.
- [x] **Phase 2 — Multi-Modal Text & Apple Notes**: Direct `.md` / `.txt` ingest in `ssh-ingest.sh` & lazy-ASR `process.py`, `ThoughtInbox-QuickNote`, `ThoughtInbox-NotesSync`, and extension-whitelisted `ThoughtInbox-Backfill`.
- [x] **iCloud One-Click Links & QR Refresh**: Published four clean QA-hardened public iCloud share links and SVG QR codes (empty host placeholders, fail-closed `NotesSync` folder filter).
- [ ] **Phase 3 — iOS Share Sheet & Optional On-Device Encryption**: Capture web links and screenshots into the same inbox, plus optional client-side encryption for full end-to-end confidentiality against active relay compromise.

---

## License

MIT — see [`LICENSE`](LICENSE).
