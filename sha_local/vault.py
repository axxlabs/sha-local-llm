# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""Encryption at rest for the data folder (SPEC §3.8.17-31).

One 256-bit data key per computer, unsealed by root from a TPM-bound credential and handed to the agent as a
read-only file. Each file has its own key, HKDF(data key, its path in the data folder), so files can't be
swapped. The AEAD is ChaCha20-Poly1305 with a 24-byte random nonce: its first 16 bytes derive a subkey, the last
8 complete the cipher's nonce, so random nonces never repeat in practice.

- Whole files: b"SHAR1" | nonce(24) | ciphertext, written to a temporary file and renamed.
- Append-only logs: b"SHAL1", then records: length(4, big-endian) | nonce(24) | ciphertext, with the record's
  number as associated data. A record cut short at the end (a crash mid-write) is ignored and overwritten.

A file that doesn't decrypt is an error, never read as plaintext.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import secrets
import struct
from collections.abc import Iterable, Iterator
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

log = logging.getLogger("sha.vault")
WHOLE = b"SHAR1"
LOG = b"SHAL1"
NONCE = 24
KEY_BYTES = 32
FORMAT_FILE = "format.json"
DAMAGED = ".damaged"
# Not encrypted (SPEC §3.8.17-31): the format marker, the socket, exports (the person's own plaintext copy),
# temporary files.


class RestError(Exception):
    """A data file that is missing its encryption, altered, or under another key."""


def _hkdf(key: bytes, info: bytes) -> bytes:
    return HKDF(hashes.SHA256(), KEY_BYTES, None, info).derive(key)


def recovery_code(key: bytes) -> str:
    text = base64.b32encode(key).decode().rstrip("=")
    return " ".join(text[i : i + 4] for i in range(0, len(text), 4))


def parse_recovery_code(code: str) -> bytes:
    text = "".join(code.split()).replace("-", "").upper()
    try:
        key = base64.b32decode(text + "=" * (-len(text) % 8))
    except ValueError as e:
        raise ValueError("that isn't a recovery code") from e
    if len(key) != KEY_BYTES:
        raise ValueError("that isn't a recovery code")
    return key


class Vault:
    def __init__(self, root: Path, key: bytes) -> None:
        if len(key) != KEY_BYTES:
            raise RestError("the data key must be 32 bytes")
        self.root = root
        self._key = key
        self._file_keys: dict[str, bytes] = {}
        self._logs: dict[Path, tuple[int, int]] = {}  # valid end offset, record count
        self._starts: dict[Path, list[int]] = {}
        self._skipped: set[tuple[Path, int]] = set()

    @classmethod
    def open(cls, root: Path, key_file: Path) -> Vault:
        """The vault for the data folder, brought to today's storage version first (SPEC §3.8.32-37): the migrations
        run before anything reads it."""
        if not key_file.exists():
            raise RestError(
                f"no data key at {key_file}: sha-key.service unseals it from /etc/sha/<account>/data-key.cred at boot "
                "(run `sha install` to create one)"
            )
        vault = cls(root, key_file.read_bytes())
        from .migrations import upgrade

        upgrade(vault)
        return vault

    # ---- keys and AEAD

    def _rel(self, path: Path) -> str:
        try:
            return path.resolve().relative_to(self.root.resolve()).as_posix()
        except ValueError as e:
            raise RestError(f"{path} is outside the data folder") from e

    def _file_key(self, path: Path) -> bytes:
        rel = self._rel(path)
        if rel not in self._file_keys:
            self._file_keys[rel] = _hkdf(self._key, b"sha-rest-v1|" + rel.encode())
        return self._file_keys[rel]

    @staticmethod
    def _cipher(file_key: bytes, nonce: bytes) -> tuple[ChaCha20Poly1305, bytes]:
        sub = _hkdf(file_key, b"sha-rest-v1-sub|" + nonce[:16])
        return ChaCha20Poly1305(sub), b"\0\0\0\0" + nonce[16:]

    def _seal(self, file_key: bytes, data: bytes, ad: bytes) -> bytes:
        nonce = secrets.token_bytes(NONCE)
        aead, n = self._cipher(file_key, nonce)
        return nonce + aead.encrypt(n, data, ad)

    def _open(self, file_key: bytes, blob: bytes, ad: bytes, path: Path) -> bytes:
        if len(blob) < NONCE + 16:
            raise RestError(f"{self._rel(path)} doesn't decrypt (too short)")
        aead, n = self._cipher(file_key, blob[:NONCE])
        try:
            return aead.decrypt(n, blob[NONCE:], ad)
        except InvalidTag as e:
            raise RestError(f"{self._rel(path)} doesn't decrypt (altered, moved, or another computer's key)") from e

    # ---- whole files

    def read(self, path: Path) -> bytes | None:
        if not path.exists():
            return None
        raw = path.read_bytes()
        if not raw.startswith(WHOLE):
            raise RestError(f"{self._rel(path)} isn't encrypted")
        return self._open(self._file_key(path), raw[len(WHOLE) :], WHOLE, path)

    def read_json(self, path: Path, default=None):
        data = self.read(path)
        return default if data is None else json.loads(data)

    def write(self, path: Path, data: bytes) -> None:
        blob = WHOLE + self._seal(self._file_key(path), data, WHOLE)
        path.parent.mkdir(parents=True, exist_ok=True)
        self._replace_synced(path, blob)

    def read_json_or_set_aside(self, path: Path):
        try:
            return self.read_json(path)
        except (RestError, ValueError):
            aside = path.with_name(path.name + DAMAGED)
            path.replace(aside)
            log.warning("%s doesn't read: set aside as %s", self._rel(path), aside.name)
            return None

    def write_json(self, path: Path, data) -> None:
        self.write(path, json.dumps(data, ensure_ascii=False, indent=1).encode())

    def create(self, path: Path, data: bytes) -> None:
        """Write a file that must not exist yet (keys)."""
        if path.exists():
            raise FileExistsError(path)
        self.write(path, data)

    # ---- append-only logs

    def _scan(self, path: Path) -> tuple[int, int]:
        if path in self._logs:
            return self._logs[path]
        starts: list[int] = []
        if not path.exists():
            state = (0, 0)
        else:
            raw = path.read_bytes()
            if not raw.startswith(LOG):
                raise RestError(f"{self._rel(path)} isn't an encrypted log")
            offset = len(LOG)
            while offset + 4 <= len(raw):
                (n,) = struct.unpack(">I", raw[offset : offset + 4])
                if offset + 4 + n > len(raw):
                    break  # cut short at the end
                starts.append(offset)
                offset += 4 + n
            state = (offset, len(starts))
        self._logs[path], self._starts[path] = state, starts
        return state

    def append(self, path: Path, data: bytes) -> None:
        offset, count = self._scan(path)
        record = self._seal(self._file_key(path), data, struct.pack(">Q", count))
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        with os.fdopen(fd, "r+b") as f:
            if offset == 0:
                f.write(LOG)
                offset = len(LOG)
            f.seek(offset)
            f.write(struct.pack(">I", len(record)) + record)
            f.truncate()
            self._logs[path] = (f.tell(), count + 1)
            self._starts[path].append(offset)

    def count(self, path: Path) -> int:
        return self._scan(path)[1]

    def numbered(self, path: Path, numbers: Iterable[int] | None = None) -> Iterator[tuple[int, bytes]]:
        if not path.exists():
            return
        _, count = self._scan(path)
        starts, key = self._starts[path], self._file_key(path)
        with path.open("rb") as f:
            for i in range(count) if numbers is None else numbers:
                f.seek(starts[i])
                (n,) = struct.unpack(">I", f.read(4))
                try:
                    yield i, self._open(key, f.read(n), struct.pack(">Q", i), path)
                except RestError:
                    if (path, i) not in self._skipped:
                        self._skipped.add((path, i))
                        log.warning("skipped record %d of %s: it doesn't decrypt", i, self._rel(path))

    def records(self, path: Path) -> list[bytes]:
        return [record for _, record in self.numbered(path)]

    def rewrite(self, path: Path, records: list[bytes]) -> None:
        """Replace a log with these records, sealed again at their new positions (SPEC §3.8.16)."""
        if not records:
            path.unlink(missing_ok=True)
            self._logs.pop(path, None)
            self._starts.pop(path, None)
            return
        key = self._file_key(path)
        blob, starts = bytearray(LOG), []
        for i, data in enumerate(records):
            record = self._seal(key, data, struct.pack(">Q", i))
            starts.append(len(blob))
            blob += struct.pack(">I", len(record)) + record
        path.parent.mkdir(parents=True, exist_ok=True)
        self._replace_synced(path, bytes(blob))
        self._logs[path], self._starts[path] = (len(blob), len(records)), starts

    def forget(self, path: Path) -> None:
        """Drop cached log state for files removed from disk (account deletion)."""
        for p in [p for p in self._logs if p == path or path in p.parents]:
            del self._logs[p]
            self._starts.pop(p, None)

    @staticmethod
    def _replace_synced(path: Path, blob: bytes) -> None:
        tmp = path.with_name(path.name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(blob)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        dfd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)


def load_or_create_instance_key(vault: Vault, path: Path):
    """The computer's Ed25519 instance key (SPEC §6.4), encrypted at rest. Lives here, not in certs.py, because
    certs.py is shared byte-for-byte with the gateway."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    raw = vault.read(path)
    if raw is not None:
        return Ed25519PrivateKey.from_private_bytes(raw)
    key = Ed25519PrivateKey.generate()
    vault.create(
        path,
        key.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption()),
    )
    return key
