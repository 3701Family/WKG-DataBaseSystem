"""Python-side authenticated randomized encryption for SQL column functions.

The construction uses only the Python standard library: HMAC-SHA256 as a
PRF-driven keystream (encrypt-then-MAC).  Every ciphertext has a fresh random
nonce and an authentication tag; a wrong key or changed byte is rejected.
"""

from __future__ import annotations

import base64
import binascii
import hmac
import os
import struct
from hashlib import sha256

_MAGIC = b"WKC1"
_NONCE_BYTES = 16
_TAG_BYTES = 32
_KEY_BYTES = 32


def _subkey(master: bytes, label: bytes, nonce: bytes) -> bytes:
    return hmac.new(master, label + nonce, sha256).digest()


def _keystream(key: bytes, nonce: bytes, length: int) -> bytes:
    output = bytearray()
    counter = 0
    while len(output) < length:
        output.extend(
            hmac.new(key, nonce + struct.pack(">Q", counter), sha256).digest()
        )
        counter += 1
    return bytes(output[:length])


def encryption_key_from_base64(text: str) -> bytes:
    try:
        raw = base64.b64decode(text.encode("ascii"), validate=True)
    except (UnicodeEncodeError, binascii.Error, ValueError) as exc:
        raise ValueError("column encryption key must be base64") from exc
    if len(raw) != _KEY_BYTES:
        raise ValueError("column encryption key must decode to exactly 32 bytes")
    return raw


def encrypt_column_text(key: bytes, plaintext: str) -> bytes:
    if len(key) != _KEY_BYTES:
        raise ValueError("encryption key must be 32 bytes")
    if not isinstance(plaintext, str):
        raise TypeError("plaintext must be str")
    data = plaintext.encode("utf-8")
    nonce = os.urandom(_NONCE_BYTES)
    enc_key = _subkey(key, b"WKGDB-ENC", nonce)
    mac_key = _subkey(key, b"WKGDB-MAC", nonce)
    stream = _keystream(enc_key, nonce, len(data))
    ciphertext = bytes(a ^ b for a, b in zip(data, stream))
    tag = hmac.new(mac_key, _MAGIC + nonce + ciphertext, sha256).digest()
    return _MAGIC + nonce + tag + ciphertext


def decrypt_column_text(key: bytes, ciphertext: bytes) -> str:
    if len(key) != _KEY_BYTES:
        raise ValueError("encryption key must be 32 bytes")
    if not isinstance(ciphertext, (bytes, bytearray)):
        raise TypeError("ciphertext must be bytes")
    blob = bytes(ciphertext)
    header = len(_MAGIC) + _NONCE_BYTES + _TAG_BYTES
    if len(blob) < header or blob[: len(_MAGIC)] != _MAGIC:
        raise ValueError("invalid ciphertext")
    nonce_start = len(_MAGIC)
    tag_start = nonce_start + _NONCE_BYTES
    data_start = tag_start + _TAG_BYTES
    nonce = blob[nonce_start:tag_start]
    tag = blob[tag_start:data_start]
    data = blob[data_start:]
    mac_key = _subkey(key, b"WKGDB-MAC", nonce)
    expected = hmac.new(mac_key, _MAGIC + nonce + data, sha256).digest()
    if not hmac.compare_digest(tag, expected):
        raise ValueError("ciphertext authentication failed")
    enc_key = _subkey(key, b"WKGDB-ENC", nonce)
    stream = _keystream(enc_key, nonce, len(data))
    plain = bytes(a ^ b for a, b in zip(data, stream))
    try:
        return plain.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("invalid plaintext encoding") from exc


class ColumnKeyProvider:
    def __init__(self, keys: dict[str, bytes] | None = None) -> None:
        self._keys = dict(keys or {})

    @classmethod
    def from_config(cls, raw: dict[str, str]) -> "ColumnKeyProvider":
        keys = {
            str(name): encryption_key_from_base64(value)
            for name, value in (raw or {}).items()
        }
        return cls(keys)

    @property
    def enabled(self) -> bool:
        return bool(self._keys)

    def has_key(self, name: str) -> bool:
        return name in self._keys

    def encrypt(self, key_name: str, plaintext: str) -> bytes:
        key = self._keys.get(key_name)
        if key is None:
            raise KeyError(key_name)
        return encrypt_column_text(key, plaintext)

    def decrypt(self, key_name: str, ciphertext: bytes) -> str:
        key = self._keys.get(key_name)
        if key is None:
            raise KeyError(key_name)
        return decrypt_column_text(key, ciphertext)
