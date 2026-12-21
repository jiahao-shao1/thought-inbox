# Contributing to thought-inbox

Contributions are welcome!

## Principles
- **Zero-trust by default**: The relay server must never require or hold decryption keys.
- **Minimal dependencies**: Shell scripts should remain POSIX/bash portable; local Python helpers should run cleanly via `uv run` without heavy project scaffolding.
- **No personal data in PRs**: Never commit real IP addresses, GPG keys/fingerprints, audio samples, or personal transcripts.

## Quick Checks Before Opening a PR
```bash
sh -n server/ssh-ingest.sh local/pull.sh local/sync_wiki.sh
bash -n local/run_transcribe.sh
python3 -m py_compile local/*.py ios/build_shortcuts.py
```
