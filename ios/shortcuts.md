# iPhone Shortcuts Setup (Voice, QuickNote, Apple Notes & Offline Backfill)

Capture a voice thought, jot a quick note, or sync an Apple Notes folder over one least-privilege SSH + public-key GPG channel — with **save-first, zero-loss offline persistence** so an offline SSH timeout can never drop a recording or typed note.

> **No manual drag-and-drop required**: import the pre-built signed `.shortcut` files below (they prompt you for VPS Host, Port, Username, and Notes folders on import), or audit and build them yourself from [`ios/build_shortcuts.py`](build_shortcuts.py).

---

## Option 1: One-Click Import (Recommended)

### 1. Import the Shortcuts onto Your iPhone

| Shortcut | Purpose | iCloud One-Click Link | Pre-Built Signed File |
|---|---|---|---|
| **ThoughtInbox-Capture** | Voice (zero-loss): Record → save `<ts>.m4a` locally → SSH upload (`m4a <ISO>`) → delete local copy + receipt notification if reply begins with `SAVED_OK_ENCRYPTED` | [Add via iCloud](https://www.icloud.com/shortcuts/970ff43174604401a0d441e16899e27f) | [`ios/dist/ThoughtInbox-Capture.shortcut`](dist/ThoughtInbox-Capture.shortcut) |
| **ThoughtInbox-QuickNote** | Text (zero-loss): Multi-line prompt (skips blank/whitespace-only) → save `<ts>.md` locally → SSH upload (`md <ISO>`) → delete local copy + receipt notification if reply begins with `SAVED_OK_ENCRYPTED` | [Add via iCloud](https://www.icloud.com/shortcuts/5ece3231730c4d3d8f9a6c0dbd3fd811) | [`ios/dist/ThoughtInbox-QuickNote.shortcut`](dist/ThoughtInbox-QuickNote.shortcut) |
| **ThoughtInbox-NotesSync** | Apple Notes (foreground): Fail-closed `Find Notes` (`Folder is Choose` — tap once after import to bind `ThoughtInbox`, plus folder-name guard + explicit `Body` extraction skipping blank/attachment-only notes) → SSH upload (`md <Creation Date>`) → move synced notes to destination folder if reply begins with `SAVED_OK_ENCRYPTED` | [Add via iCloud](https://www.icloud.com/shortcuts/0b341f1eea114568b0bacc703f5ac70c) | [`ios/dist/ThoughtInbox-NotesSync.shortcut`](dist/ThoughtInbox-NotesSync.shortcut) |
| **ThoughtInbox-Backfill** | Offline retry: Read `Shortcuts/thought-inbox/` → whitelist-filter (`m4a`/`mp3`/`wav`/`aac`/`caf`/`ogg`/`opus`/`flac`/`md`/`txt`) → upload `<ext> <Creation Date>` → delete local copy if reply begins with `SAVED_OK_ENCRYPTED` | [Add via iCloud](https://www.icloud.com/shortcuts/7b234f35a2a3484699d866dfe64bc32f) | [`ios/dist/ThoughtInbox-Backfill.shortcut`](dist/ThoughtInbox-Backfill.shortcut) |

To install from the pre-signed `.shortcut` files, transfer them to your iPhone (via **AirDrop**, **iCloud Drive / Files**, or GitHub raw download) and tap each file. Apple Shortcuts walks you through the **Import Questions**:

- **All 4 shortcuts**:
  1. **Relay VPS host or IP address** (e.g. `203.0.113.10`)
  2. **VPS SSH port** (default: `22`)
  3. **VPS SSH username** (default: `vj`)
- **ThoughtInbox-NotesSync (2 additional questions)**:
  4. **Expected source Apple Notes folder name** (safety guard; default: `ThoughtInbox`) — create this folder in Apple Notes first.
  5. **Destination Apple Notes folder for synced notes** (e.g. `ThoughtInbox-Synced`) — pick your synced archive folder directly from the Apple Notes picker so synced notes are moved (never deleted) and never re-uploaded.

> **Why save-first?** On iOS, `Run Script Over SSH` aborts immediately when the device is offline or times out (an `Otherwise` branch after SSH is unreachable). Saving `<timestamp>.m4a` / `<timestamp>.md` into `Shortcuts/thought-inbox/` *before* SSH — and deleting that local copy only when the server reply begins with `SAVED_OK_ENCRYPTED` — guarantees zero lost thoughts offline and prevents deletion on unencrypted or error responses.

> **Zero manual Files folder setup**: `Capture`, `QuickNote`, and `Backfill` all use the portable `Shortcuts/thought-inbox/` location (`WFFileLocationType = Shortcuts`). `Capture` and `QuickNote` create `Shortcuts/thought-inbox/` automatically, and `Backfill` silently exits if the folder does not exist yet.

### 2. Enable Required iOS Shortcuts Advanced Permissions (One-Time)

On your iPhone, open **Settings → Apps → Shortcuts → Advanced** (iOS「设置 → App → 快捷指令 → 高级」) and turn **ON** both switches:
- **Allow Running Scripts**（允许运行脚本） — required for `Run Script Over SSH`
- **Allow Deleting Without Confirmation**（允许删除而不确认） — required so `Capture`, `QuickNote`, and `Backfill` can automatically clean up local copies after receiving `SAVED_OK_ENCRYPTED` without popping up confirmation dialogs

### 3. Authorize Your iPhone's Shortcuts SSH Key on the VPS (One-Time)

Apple Shortcuts stores its SSH key locally inside the iPhone Secure Enclave/Keychain (it cannot be pre-populated in a shared `.shortcut` file):

1. Open **ThoughtInbox-Capture** in the Shortcuts app → tap **…** → expand the **Run Script Over SSH** action.
2. Confirm **Authentication** is set to **SSH Key** → tap **ed25519 Key** → **Share Public Key**.
3. Append that public key to `/home/vj/.ssh/authorized_keys` (`chmod 600`) on your VPS with a strict forced command (no shell, no forwarding):
   ```text
   command="/home/vj/thought-inbox/server/ssh-ingest.sh",restrict ssh-ed25519 AAAA... iphone-shortcuts
   ```
4. All four shortcuts reuse the same built-in Shortcuts `ed25519` key automatically.

### 4. Bind Hardware Triggers & Automations

- **Back Tap (all modern iPhones)**: Settings → Accessibility → Touch → **Back Tap** → **Double Tap** → select **ThoughtInbox-Capture** *(Tip: double-tapping near the rear camera module triggers much more reliably than tapping the middle or lower back.)*
- **Action Button (iPhone 15 Pro / 16+)**: Settings → **Action Button** → Shortcut → select **ThoughtInbox-Capture**.
- **Lock Screen / Control Center**: Add **ThoughtInbox-QuickNote** for silent environments where speaking isn't convenient.
- **Backfill Automation**: Open **Shortcuts → Automation → +** → choose **Charger: Is Connected** (or a daily schedule) → **Run Immediately** → run **ThoughtInbox-Backfill**.
- **NotesSync (Foreground Trigger Recommended)**: Apple Notes' `Move Notes to Folder` action declares `openAppWhenRun: true` (it brings Notes to the foreground), so **trigger `ThoughtInbox-NotesSync` manually in the foreground** (e.g. from your Home Screen or Control Center after a flight) rather than from a locked-screen silent automation.
  - **One-time source folder binding (fail-closed by design)**: Apple's `Find Notes` filter parameter cannot be populated via Import Questions and rejects dynamic `Ask Each Time` / `Text` variables at runtime (`ActionRowProcessing Code=1`). Therefore `Find Notes` ships with `Folder is Choose` (unset), which **fails closed with 0 notes** so it can never touch your personal notes before setup. After importing `ThoughtInbox-NotesSync`, open it once in the Shortcuts editor, tap **Choose** in **Find Note where Folder is Choose**, and select your `ThoughtInbox` folder. An additional `Expected source folder name` check inside the loop blocks notes from differently named folders (pinning the exact `FolderEntity` also avoids ambiguity if you keep identically named folders across multiple Notes accounts).
  - **Mac → iPhone via iCloud**. On iOS 26, a Notes folder (`FolderEntity`) selected on Mac may fail to resolve on iPhone and cause a `ToolDialogHandler` error. Open `ThoughtInbox-NotesSync` in the iPhone editor once and reselect `ThoughtInbox` in **Find Notes** and `ThoughtInbox-Synced` in **Move Notes to Folder**.

---

## Option 2: Audit & Build From Source

Don't trust pre-built `.shortcut` binaries? Inspect [`ios/build_shortcuts.py`](build_shortcuts.py) (zero third-party dependencies — pure Python `plistlib`, zero hardcoded IPs/keys) and build + sign all four shortcuts yourself on macOS 12+:

```bash
# Build and sign all 4 shortcuts with Apple's `shortcuts sign --mode anyone`
python3 ios/build_shortcuts.py
# Output:
#   ios/dist/ThoughtInbox-Capture.shortcut
#   ios/dist/ThoughtInbox-Backfill.shortcut
#   ios/dist/ThoughtInbox-QuickNote.shortcut
#   ios/dist/ThoughtInbox-NotesSync.shortcut
```

To inspect the raw binary plists without signing (works on Linux or macOS):

```bash
python3 ios/build_shortcuts.py --unsigned-only --out-dir /tmp/thought-inbox-unsigned
plutil -p /tmp/thought-inbox-unsigned/ThoughtInbox-Capture.shortcut   # macOS
```

---

## Option 3: Manual Assembly (Fallback)

If you prefer building the actions by hand in the Shortcuts editor:

### Shortcut A: "ThoughtInbox-Capture" (Save-First Zero-Loss)

1. **Record Audio** — Start Recording: **Immediately**, Finish Recording: **On Tap**
2. **Date** (`Current Date`) → **Format Date** (`Custom`: `yyyyMMdd'T'HHmmss`) & **Format Date** (`ISO 8601`, Include Time)
3. **Set Name** of *Recorded Audio* to `<FileTS>.m4a` (Don't Include File Extension ON)
4. **Create Folder** `thought-inbox` in `Shortcuts` → **Save File** *Renamed Item* to `Shortcuts/thought-inbox/` (Ask Where to Save OFF)
5. **Run Script Over SSH** (Host / Port `22` / User `vj`, Authentication **SSH Key**, Input **Saved File**, Script `m4a <ISO>`)
6. **If** *Shell Script Result* (as Text) **begins with** `SAVED_OK_ENCRYPTED`:
   - **Delete Files**: *Saved File* (**Delete Immediately** ON)
   - **Show Notification**: Title `Thought Inbox`, Body *Shell Script Result*
7. **Otherwise**:
   - **Show Notification**: Title `Thought Inbox`, Body `Upload failed — saved locally for backfill`
8. **End If**

### Shortcut B: "ThoughtInbox-Backfill"

1. **Get File from Folder**: `Shortcuts` → path `thought-inbox` (turn OFF **Error If Not Found**)
2. **If** *File* **has any value**:
   - **Get Contents of Folder**: *File*
   - **Repeat with Each** item in *Folder Contents*:
     - **Get Details of Files**: *File Extension* of **Repeat Item**
     - **Replace Text** in *File Extension* with an empty string using `\A(?!(?:m4a|mp3|wav|aac|caf|ogg|opus|flac|md|txt)\z)[\s\S]*\z` (Regular Expression ON, Case Sensitive OFF)
     - **Count** characters in *Updated Text*
     - **If** *Count* **is greater than 0**:
       - **Get Details of Files**: *Creation Date* of **Repeat Item** → **Format Date** (`ISO 8601`, Include Time)
       - **Run Script Over SSH** (Input **Repeat Item**, Script `<File Extension> <Formatted Date>`)
       - **If** *Shell Script Result* (as Text) **begins with** `SAVED_OK_ENCRYPTED`:
         - **Delete Files**: *Repeat Item* (**Delete Immediately** ON)
       - **End If**
     - **End If**
   - **End Repeat**
3. **End If**

### Shortcut C: "ThoughtInbox-QuickNote" (Save-First Zero-Loss)

1. **Ask for Input** (Text, Allow Multiple Lines): `Quick thought for Thought Inbox`
2. **Replace Text** (`[\s\p{Z}\u200b\u200c\u200d\ufeff\ufffc]+` → `""`, regex ON) → **Count** (*Characters*)
3. **If** *Count* **is greater than** `0`:
   - **Date** (`Current Date`) → **Format Date** (`Custom`: `yyyyMMdd'T'HHmmss`) & **Format Date** (`ISO 8601`, Include Time)
   - **Set Name** of *Provided Input* to `<FileTS>.md` (Don't Include File Extension ON)
   - **Create Folder** `thought-inbox` in `Shortcuts` → **Save File** *Renamed Item* to `Shortcuts/thought-inbox/` (Ask Where to Save OFF)
   - **Run Script Over SSH** (Input **Saved File**, Script `md <ISO>`)
   - **If** *Shell Script Result* (as Text) **begins with** `SAVED_OK_ENCRYPTED`:
     - **Delete Files**: *Saved File* (**Delete Immediately** ON)
     - **Show Notification**: Title `Thought Inbox`, Body *Shell Script Result*
   - **Otherwise**:
     - **Show Notification**: `Upload failed — note saved locally for backfill`
   - **End If**
4. **End If**

### Shortcut D: "ThoughtInbox-NotesSync"

1. **Text**: `ThoughtInbox` *(expected source Apple Notes folder name — safety guard)*
2. **Find Notes** where *Folder* **is** `ThoughtInbox` *(pick your concrete `FolderEntity` — do not use `Ask Each Time` or a Text variable, which fail at runtime with `ActionRowProcessing Code=1`)*, sorted by *Creation Date* (**Oldest First**)
3. **Repeat with Each** note in *Notes*:
   - **If** *Repeat Item's Folder* (as Text) **is** *Text*:
     - **Text**: *Repeat Item's Body* (`contents`) → **Replace Text** (`[\s\p{Z}\u200b\u200c\u200d\ufeff\ufffc]+` → `""`, regex ON) → **Count** (*Characters*)
     - **If** *Count* **is greater than** `0`:
       - **Format Date**: *Creation Date* of **Repeat Item** (`ISO 8601`, Include Time)
       - **Run Script Over SSH** (Input *Body Text*, Script `md <Formatted Date>`)
       - **If** *Shell Script Result* (as Text) **begins with** `SAVED_OK_ENCRYPTED`:
         - **Move Notes to Folder**: move **Repeat Item** to `ThoughtInbox-Synced`
         - **Add to Variable**: `SyncedNotes`
       - **End If**
     - **End If**
   - **End If**
4. **End Repeat**
5. **Count** items in `SyncedNotes` → **If** *Count* **is greater than** `0` → **Show Notification**: `Synced <Count> note(s) to Thought Inbox`

### Preserving Original Recording & Note Timestamps
- **Automatic for Apple Voice Memos (`.m4a`)**: `local/process.py` reads the embedded `creation_time` container tag via `ffprobe`; if it is more than 5 minutes older than the upload time, it automatically files the transcript under the original recording date & time.
- **Explicit timestamp (`Capture`, `QuickNote`, `Backfill`, `NotesSync`)**: Passing `<ext> 2026-01-15T21:30:00+08:00` (ISO 8601) or Unix epoch seconds as the SSH Script field causes `server/ssh-ingest.sh` (requires GNU `date` on Linux VPS or `gdate` on macOS) to strictly validate both the extension whitelist and timestamp and tag the filename with `-orig-<nonce>`, which `local/process.py` trusts directly. Invalid or unparseable timestamps are rejected with a non-zero exit code instead of falling back to the current time.

---

## First Test

Trigger **ThoughtInbox-Capture**, speak for 5 seconds, and tap to stop. Within a few seconds you should see:

> `SAVED_OK_ENCRYPTED (#1 today, 72 KB)`

Or trigger **ThoughtInbox-QuickNote**, type a short line, and tap Done:

> `SAVED_OK_ENCRYPTED (#2 today, 42 B)`

Try turning on **Airplane Mode** and running either shortcut: SSH will report a connection error, and your recording/note remains safely saved in `Shortcuts/thought-inbox/` until **ThoughtInbox-Backfill** uploads and cleans it up once back online.
