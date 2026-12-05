"""Encryption at rest for CODRA's credential stores.

What this protects
------------------
``data/secrets.json`` (operator provider keys) and ``data/user_secrets.json``
(each user's own keys) are stored as Fernet tokens — AES-128-CBC with an
HMAC-SHA256 authenticator, from the well-reviewed ``cryptography`` package; no
home-made cryptography. Copying, syncing, backing up or accidentally sharing
those files does not reveal a key, and a tampered file is detected, not
half-read.

What it does NOT protect
------------------------
The server must be able to decrypt, so the key has to be available to it:

* ``HELIX_SECRET_KEY`` (environment / secret manager), when set, is used and is
  never written to disk. This keeps the key away from the ciphertext.
* Otherwise a random key is generated once into ``data/secret.key`` (mode 0600
  where the OS supports it). Anyone able to read the whole data directory as
  the server's user can then decrypt the stores. That is the honest limit of
  local, password-less encryption at rest.

Safety rules (security-sensitive)
---------------------------------
* A store that exists but cannot be decrypted or parsed raises
  :class:`SecretStoreError` and is **never overwritten**: losing the key must
  not silently turn into deleting every credential on the next save.
* Legacy plaintext stores (earlier releases) are read and re-written encrypted
  in place, atomically, so upgrading keeps every configured key.
* Key material, plaintext and tokens are never logged or put in exceptions.
"""
from __future__ import annotations

import base64
import binascii
import functools
import hashlib
import json
import logging
import os
import tempfile
from pathlib import Path
from typing import Any

log = logging.getLogger("helix.secretbox")

FORMAT = "helix-secretbox-v1"
KEY_FILE = "secret.key"
_KDF_SALT = b"codra-helix-secretbox-v1"
_KDF_ITERATIONS = 390_000


class SecretStoreError(RuntimeError):
    """A credential store exists but cannot be read. It is left untouched."""


def encryption_available() -> bool:
    try:
        import cryptography.fernet  # noqa: F401
    except Exception:
        return False
    return True


@functools.lru_cache(maxsize=4)
def _derive_from_passphrase(material: str) -> bytes:
    # A real 32-byte Fernet key is used as-is; anything else is treated as a
    # passphrase and stretched (PBKDF2-HMAC-SHA256), cached per process.
    try:
        raw = base64.urlsafe_b64decode(material.encode("ascii"))
        if len(raw) == 32:
            return material.encode("ascii")
    except (binascii.Error, ValueError, UnicodeEncodeError):
        pass
    digest = hashlib.pbkdf2_hmac("sha256", material.encode("utf-8"), _KDF_SALT,
                                 _KDF_ITERATIONS, dklen=32)
    return base64.urlsafe_b64encode(digest)


def _key(data_dir: Path, *, create: bool) -> bytes | None:
    env = os.environ.get("HELIX_SECRET_KEY", "").strip()
    if env:
        return _derive_from_passphrase(env)
    path = Path(data_dir) / KEY_FILE
    try:
        return path.read_bytes().strip()
    except FileNotFoundError:
        if not create:
            return None
    from cryptography.fernet import Fernet
    Path(data_dir).mkdir(parents=True, exist_ok=True)
    key = Fernet.generate_key()
    try:
        # O_EXCL: if another process created it first, use theirs.
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return path.read_bytes().strip()
    with os.fdopen(fd, "wb") as fh:
        fh.write(key)
    return key


def key_source(data_dir: Path) -> str:
    if os.environ.get("HELIX_SECRET_KEY", "").strip():
        return "environment"
    return "key_file" if (Path(data_dir) / KEY_FILE).exists() else "key_file (created on first save)"


def _fernet(data_dir: Path, *, create: bool):
    from cryptography.fernet import Fernet
    key = _key(data_dir, create=create)
    if key is None:
        return None
    try:
        return Fernet(key)
    except (ValueError, binascii.Error):
        raise SecretStoreError("the credential encryption key is malformed")


def load(path: Path, data_dir: Path) -> tuple[dict[str, Any], bool]:
    """Return ``(payload, is_legacy_plaintext)``. Missing file -> ``({}, False)``.

    Raises :class:`SecretStoreError` when the file exists but cannot be
    decrypted or parsed (wrong/missing key, tampering, corruption).
    """
    try:
        raw = Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}, False
    except (OSError, ValueError):
        raise SecretStoreError(f"credential store {Path(path).name} cannot be read")
    if not raw.strip():
        return {}, False
    try:
        outer = json.loads(raw)
    except ValueError:
        raise SecretStoreError(f"credential store {Path(path).name} is corrupt")
    if not isinstance(outer, dict):
        raise SecretStoreError(f"credential store {Path(path).name} is corrupt")
    if outer.get("format") != FORMAT:
        return outer, True                       # legacy plaintext store
    if not encryption_available():
        raise SecretStoreError("credential store is encrypted but the 'cryptography' "
                               "package is not installed (pip install -r requirements.txt)")
    from cryptography.fernet import InvalidToken
    box = _fernet(data_dir, create=False)
    if box is None:
        raise SecretStoreError(f"credential store {Path(path).name} is encrypted and its key "
                               f"({KEY_FILE} or HELIX_SECRET_KEY) is unavailable")
    try:
        inner = json.loads(box.decrypt(str(outer.get("token", "")).encode("ascii")))
    except (InvalidToken, ValueError, UnicodeEncodeError):
        raise SecretStoreError(f"credential store {Path(path).name} cannot be decrypted "
                               "with the configured key (wrong key or tampered file)")
    if not isinstance(inner, dict):
        raise SecretStoreError(f"credential store {Path(path).name} is corrupt")
    return inner, False


def save(path: Path, data_dir: Path, payload: dict[str, Any], *, prefix: str) -> bool:
    """Atomically write ``payload``; encrypted whenever possible. Returns encrypted?"""
    path = Path(path)
    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    plaintext = json.dumps(payload, indent=2)
    encrypted = encryption_available()
    if encrypted:
        box = _fernet(data_dir, create=True)
        token = box.encrypt(plaintext.encode("utf-8")).decode("ascii")
        body = json.dumps({"format": FORMAT, "token": token})
    else:
        # Loud, never silent: startup and --check-config report this state.
        log.warning("credential store %s written WITHOUT encryption: the 'cryptography' "
                    "package is not installed", path.name)
        body = plaintext
    fd, tmp = tempfile.mkstemp(dir=str(data_dir), prefix=prefix)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(body)
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass  # no-op on Windows; the data dir is never served or committed
        os.replace(tmp, path)
    finally:
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except OSError:
            pass
    return encrypted


def status(paths: list[Path], data_dir: Path) -> dict[str, Any]:
    """Non-secret summary for health checks and ``--check-config``."""
    files: dict[str, str] = {}
    for p in paths:
        p = Path(p)
        if not p.exists():
            files[p.name] = "absent"
            continue
        try:
            outer = json.loads(p.read_text(encoding="utf-8") or "{}")
            files[p.name] = "encrypted" if (isinstance(outer, dict)
                                            and outer.get("format") == FORMAT) else "plaintext"
        except (OSError, ValueError):
            files[p.name] = "unreadable"
    return {"encryption_available": encryption_available(), "key_source": key_source(data_dir),
            "files": files}
