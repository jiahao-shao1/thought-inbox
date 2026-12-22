"""Offline integration tests using only disposable data, keys and executables."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

LOCAL = Path(__file__).resolve().parents[1] / "local"
RECIPIENT = "fixture@example.invalid"
NOTE = "20260105T101010.md"


class LocalSecurity(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        keys = tempfile.TemporaryDirectory(dir="/tmp")
        cls.addClassCleanup(keys.cleanup)
        cls.keys = keys.name
        cls.addClassCleanup(subprocess.run, ["gpgconf", "--homedir", cls.keys, "--kill", "all"])
        subprocess.run(["gpg", "--homedir", cls.keys, "--batch", "--pinentry-mode",
                        "loopback", "--passphrase", "", "--quick-gen-key", RECIPIENT,
                        "rsa2048", "encrypt", "1d"], check=True, capture_output=True)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.data = self.home / "data"
        self.inbox = self.data / "inbox"
        self.inbox.mkdir(parents=True)
        self.day = self.data / "journal/2026/2026-01-05.md"
        self.wiki = self.home / "wiki"
        self.env = dict(PATH=os.environ["PATH"], HOME=str(self.home),
                        VJ_DATA=str(self.data), VJ_GPG_HOME=self.keys,
                        GNUPGHOME=self.keys, VJ_LLM_CMD="cat", PYTHONPATH=str(LOCAL))

    def invoke(self, *args, success=True, **env):
        result = subprocess.run(args, cwd=self.home, env={**self.env, **env},
                                capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode == 0, success, result)
        return result.stdout + result.stderr

    def process(self, *args, **kwargs):
        return self.invoke(sys.executable, LOCAL / "process.py", *args, **kwargs)

    def test_fail_closed_and_explicit_plaintext(self):
        note = self.inbox / NOTE
        note.write_text("fixture")
        for env in ({}, {"VJ_ALLOW_PLAINTEXT": "0"}, {"VJ_ALLOW_PLAINTEXT": "true"}):
            self.assertIn("VJ_GPG_RECIPIENT", self.process(success=False, **env))
            self.assertTrue(note.exists())
            self.assertFalse(self.day.parent.exists())
            self.assertFalse((self.data / "archive").exists())
        self.process(VJ_ALLOW_PLAINTEXT="1")
        self.assertIn("fixture", self.day.read_text())
        self.assertTrue((self.data / "archive/2026/01" / NOTE).exists())

    def test_reports_voiceprints_and_real_encryption(self):
        (self.inbox / NOTE).write_text("fixture")
        self.process(VJ_GPG_RECIPIENT=RECIPIENT, VJ_ALLOW_PLAINTEXT="0")
        for args in [(LOCAL / "weekly_digest.py", "2026-W02"),
                     ("-c", "import voiceprints; voiceprints.save_voiceprint('test', [{'embedding':[1]}])")]:
            self.assertIn("VJ_GPG_RECIPIENT", self.invoke(sys.executable, *args, success=False))
            self.invoke(sys.executable, *args, VJ_GPG_RECIPIENT=RECIPIENT, VJ_ALLOW_PLAINTEXT="1")
        files = list(self.home.rglob("*.gpg"))
        self.assertEqual(len(files), 4)
        self.assertFalse(list(self.home.rglob("*.md")))
        self.assertFalse(list(self.home.rglob("*.json")))
        for path in files:
            self.assertTrue(self.invoke("gpg", "--batch", "--decrypt", path))

    def test_sync_modes_and_permissions(self):
        self.env["VJ_SYNC_DIR"] = str(self.wiki)
        run = self.wiki / "other/run"
        run.parent.mkdir(parents=True)
        run.touch(mode=0o755)
        run.chmod(0o755)
        for sub in ("journal/2026", "reports/weekly"):
            src = self.data / sub
            src.mkdir(parents=True)
            (src / "old.md").write_text("private")
            (src / "new.md.gpg").write_bytes(b"ciphertext")
        for env in ({}, dict(VJ_ALLOW_PLAINTEXT="1", VJ_GPG_RECIPIENT=RECIPIENT)):
            self.invoke(LOCAL / "sync_wiki.sh", **env)
            self.assertFalse(list(self.wiki.rglob("*.md")))
            encrypted = list(self.wiki.rglob("*.gpg"))
            self.assertEqual(len(encrypted), 2)
            for file in encrypted:
                self.assertEqual(file.stat().st_mode & 0o777, 0o600)
                self.assertEqual(file.parent.stat().st_mode & 0o777, 0o700)
        self.invoke(LOCAL / "sync_wiki.sh", VJ_ALLOW_PLAINTEXT="1")
        self.assertEqual(len(list(self.wiki.rglob("*.md"))), 2)
        self.assertEqual(run.stat().st_mode & 0o777, 0o755)

    def test_passphrase_identity(self):
        local = self.home / "local"
        local.mkdir()
        script = shutil.copy(LOCAL / "run_transcribe.sh", local)
        decoy = local / "pass file"
        decoy.write_text("unrelated")
        original = self.home / decoy.name
        uv = self.home / "uv"
        uv.write_text("""#!/bin/sh
set -eu
test "$VJ_GPG_PASSPHRASE_FILE" = "$HOME/pass file"
if [ -n "${REPLACE:-}" ]; then
  rm "$VJ_GPG_PASSPHRASE_FILE"
  echo replacement > "$VJ_GPG_PASSPHRASE_FILE"
fi
""")
        uv.chmod(0o700)
        self.env["UV"] = str(uv)
        args = ("bash", script, "--passphrase-file", original.name, "--shred-passphrase")
        original.write_text("dummy")
        self.invoke(*args)
        self.assertFalse(original.exists())
        original.write_text("dummy")
        self.invoke(*args, REPLACE="1", success=False)
        self.assertEqual(original.read_text().strip(), "replacement")
        original.unlink()
        original.symlink_to(decoy)
        self.invoke(*args, success=False)
        self.assertEqual(decoy.read_text(), "unrelated")

    def test_corrupt_input_and_partial_rebuild(self):
        self.env["VJ_GPG_RECIPIENT"] = RECIPIENT
        (self.inbox / NOTE).write_text("good")
        bad = "20260105T111111.txt.gpg"
        (self.inbox / bad).write_bytes(b"corrupt")
        self.process(success=False)
        day = self.day.with_suffix(".md.gpg")
        before = day.read_bytes()
        (self.data / "failed" / bad).rename(self.data / "archive/2026/01" / bad)
        for flag in ("--fill-missing-archive", "--rebuild", "--retranscribe-archive"):
            self.process(flag, success=False)
            self.assertEqual(day.read_bytes(), before)
        self.process("--rebuild", "--allow-partial-rebuild", success=False)
        self.assertNotEqual(day.read_bytes(), before)
        self.assertIn("good", self.invoke("gpg", "--batch", "--decrypt", day))

    def test_journal_failure(self):
        self.env["VJ_GPG_RECIPIENT"] = RECIPIENT
        self.day.parent.mkdir(parents=True)
        self.day.with_suffix(".md.gpg").write_bytes(b"corrupt")
        (self.inbox / NOTE).write_text("fixture")
        self.assertIn("JOURNAL WRITE FAILED", self.process(success=False))

    def test_transport_policy_without_network(self):
        self.env.update(VJ_ALLOW_PLAINTEXT="1", VJ_OPENAI_API_KEY="key-secret")
        args = ("--backend", "openai-api", "--openai-base-url")
        for url in ("http://localhost", "http://127.0.0.1:80", "http://[::1]", "https://example.invalid"):
            self.process(*args, url)
        for url in ("http://localhost.example.invalid/secret", "http://user:secret@example.invalid",
                    "https://example.invalid/?key=secret", "http://example.invalid:secret"):
            output = self.process(*args, url, success=False)
            self.assertNotIn("secret", output)
        self.process(*args, "http://example.invalid", VJ_ALLOW_INSECURE_HTTP="1")
