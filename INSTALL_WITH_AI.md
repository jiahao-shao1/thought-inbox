# Install thought-inbox with your AI agent

Open this checkout in Claude Code, Codex, Antigravity or OpenClaw on your workstation. Paste one prompt. Budget about a minute of hands-on time for iCloud or two for an existing VPS. Package installs, Apple approvals, sync and first model downloads can take longer.

## Mode A · Zero-Trust VPS

Use an existing Debian/Ubuntu relay with SSH admin access and a Mac or Linux workstation. Give the agent a local SSH alias for the server. The relay sees live plaintext in RAM during encryption and stores ciphertext. A compromised relay can intercept new uploads. The phone's save-first copy may also sync via iCloud before cleanup.

```text
Install thought-inbox in Mode A using .agents/skills/thought-inbox-setup/SKILL.md.
Use my existing SSH configuration. Ask for the relay alias if needed.
Keep the GPG private key local, provision the relay with server/setup-vps.sh,
import the four VPS shortcuts, schedule pulls and verify a synthetic note.
Keep all host details and keys outside Git. Report any untested steps.
```

## Mode B · Zero-VPS iCloud Drive (Mac + iPhone in 60s)

Enable iCloud Drive and Shortcuts sync on both devices with the same Apple Account. Files in iCloud Drive remain plaintext to apps with access until the Mac syncs, encrypts and removes them. A sleeping Mac extends this window. Deletion cannot guarantee removal from backups or Recently Deleted.

```text
Install thought-inbox in Mode B using .agents/skills/thought-inbox-setup/SKILL.md.
Use iCloud Drive, no VPS or SSH. Import the three iCloud shortcuts,
schedule local encryption and verify a synthetic note is encrypted before
its source disappears. Keep credentials outside Git. Report any untested steps.
```

## What happens next

The agent checks dependencies and hardware, selects an ASR backend, configures local GPG and a private env file, builds shortcuts outside Git, opens them for import, configures the chosen transport and schedules pulls. It checks the encrypted inbox, journal and archive. Processing remains on demand.

**Your part**

1. Enter the GPG passphrase only in the local pinentry dialog. Keep a secure offline backup of the protected private key and a separate passphrase backup.
2. Tap **Add Shortcut** for each import and approve the required OS prompts. For NotesSync, create `ThoughtInbox` and `ThoughtInbox-Synced` in Notes, select the destination on import and bind **Find Notes → Folder is → Choose** to `ThoughtInbox` once. With Linux, use the [four iPhone links](ios/shortcuts.md) and fill in the relay settings.
3. **Mode A only** — On iPhone, open Capture → **… → Run Script Over SSH → SSH Key → Share Public Key**. Give the agent only that public key. Review the [Shortcuts permissions](ios/shortcuts.md) and verify the server host key before connecting.

For a device check, run QuickNote with a harmless test line. Mode A returns `SAVED_OK_ENCRYPTED`. In Mode B a save confirms only the iCloud write. Check for a new `.md.gpg` after the next Mac pull.

**Optional 1-tap hardware trigger:** Bind **Settings → Accessibility → Touch → Back Tap → Double Tap** (or the **Action Button**) to **ThoughtInbox-Capture** — double-tapping near the rear camera module triggers much more reliably than the lower back. See [ios/shortcuts.md](ios/shortcuts.md#4-bind-hardware-triggers--automations) for Lock Screen widgets and charger-triggered Backfill automation.
