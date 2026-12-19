from __future__ import annotations

import base64
import hashlib
import os
from pathlib import Path
from typing import Optional

from cryptography.fernet import Fernet, InvalidToken


class SecretBox:
    """Encrypts and decrypts sensitive settings (cookies, API keys) at rest."""

    def __init__(self, key_path: Path, env_secret: Optional[str] = None) -> None:
        self._key_path = Path(key_path)
        self._fernet = Fernet(self._resolve_key(env_secret))

    def _resolve_key(self, env_secret: Optional[str]) -> bytes:
        raw = (env_secret or "").strip()
        if raw:
            try:
                raw_bytes = raw.encode("utf-8")
                Fernet(raw_bytes)
                return raw_bytes
            except Exception:
                digest = hashlib.sha256(raw.encode("utf-8")).digest()
                return base64.urlsafe_b64encode(digest)

        self._key_path.parent.mkdir(parents=True, exist_ok=True)
        if self._key_path.exists():
            stored = self._key_path.read_bytes().strip()
            if stored:
                return stored

        generated = Fernet.generate_key()
        fd = os.open(
            str(self._key_path),
            os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
            0o600,
        )
        try:
            os.write(fd, generated)
        finally:
            os.close(fd)
        return generated

    def encrypt(self, plaintext: str) -> str:
        return self._fernet.encrypt(plaintext.encode("utf-8")).decode("utf-8")

    def decrypt(self, token: str) -> Optional[str]:
        if not token:
            return None
        try:
            return self._fernet.decrypt(token.encode("utf-8")).decode("utf-8")
        except InvalidToken:
            return None
