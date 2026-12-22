"""Default at-rest public-key encryption with GnuPG.

Set VJ_GPG_RECIPIENT (key ID / fingerprint) to enable encryption, and VJ_GPG_HOME
if the keyring lives in a dedicated directory.

Encryption requires ONLY the public key (so the upload VPS can encrypt without
ever being able to decrypt). Decryption requires the private key and an optional
passphrase file (VJ_GPG_PASSPHRASE_FILE) passed via loopback without caching.
"""
import os
import subprocess
from pathlib import Path


def enabled() -> bool:
    if os.environ.get("VJ_GPG_RECIPIENT", "").strip():
        return True
    if os.environ.get("VJ_ALLOW_PLAINTEXT") == "1":
        return False
    raise RuntimeError("Set VJ_GPG_RECIPIENT or explicitly opt into VJ_ALLOW_PLAINTEXT=1")


def _gpg(*args: str, for_decrypt: bool = False) -> list[str]:
    cmd = ["gpg", "--batch", "--yes", "--quiet", "--trust-model", "always"]
    if os.environ.get("VJ_GPG_HOME"):
        cmd += ["--homedir", os.path.expanduser(os.environ["VJ_GPG_HOME"])]
    if for_decrypt:
        cmd += ["--no-symkey-cache"]
        pw_file = os.environ.get("VJ_GPG_PASSPHRASE_FILE")
        if pw_file:
            cmd += ["--pinentry-mode", "loopback", "--passphrase-file", pw_file]
    return cmd + list(args)


def encrypt_bytes(data: bytes) -> bytes:
    return subprocess.run(
        _gpg("--encrypt", "--recipient", os.environ["VJ_GPG_RECIPIENT"]),
        input=data, capture_output=True, check=True,
    ).stdout


def decrypt_bytes(data: bytes) -> bytes:
    return subprocess.run(
        _gpg("--decrypt", for_decrypt=True),
        input=data, capture_output=True, check=True,
    ).stdout


def decrypt_file(src: Path, dst: Path):
    subprocess.run(
        _gpg("--output", str(dst), "--decrypt", str(src), for_decrypt=True),
        check=True, capture_output=True,
    )


def write_atomic(path: Path, data: bytes):
    if enabled() and path.suffix != ".gpg":
        raise ValueError("Encrypted output requires a .gpg destination")
    tmp = path.with_name("." + path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    tmp.replace(path)


def read_text(path: Path) -> str:
    """Read a plaintext .md/.json or encrypted .gpg file as UTF-8 text."""
    raw = path.read_bytes()
    return (decrypt_bytes(raw) if path.suffix == ".gpg" else raw).decode()
