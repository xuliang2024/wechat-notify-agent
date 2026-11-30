"""Secret encryption (AES-256-GCM) and API key / password hashing."""
from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import uuid

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

_ALPHABET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"


def _aad(purpose: str, channel_id: uuid.UUID) -> bytes:
    # Binding the ciphertext to its row stops a copied blob from decrypting under another channel.
    return f"wecom-notify|{purpose}|v1|{channel_id}".encode()


def encrypt(master_keys: dict[int, bytes], version: int, plain: str, purpose: str, channel_id: uuid.UUID) -> bytes:
    nonce = os.urandom(12)
    return nonce + AESGCM(master_keys[version]).encrypt(nonce, plain.encode(), _aad(purpose, channel_id))


def decrypt(master_keys: dict[int, bytes], version: int, blob: bytes, purpose: str, channel_id: uuid.UUID) -> str:
    if version not in master_keys:
        raise RuntimeError(f"master key version {version} is not configured")
    nonce, ct = blob[:12], blob[12:]
    return AESGCM(master_keys[version]).decrypt(nonce, ct, _aad(purpose, channel_id)).decode()


def fingerprint(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()[:16]


# ------------------------------------------------------------------ API keys
def _base62(raw: bytes) -> str:
    n = int.from_bytes(raw, "big")
    out = []
    while n:
        n, r = divmod(n, 62)
        out.append(_ALPHABET[r])
    return "".join(reversed(out)) or "0"


def new_api_key(env: str = "live") -> str:
    return f"wk_{env}_{_base62(secrets.token_bytes(32))}"


def hash_token(raw: str) -> bytes:
    return hashlib.sha256(raw.encode()).digest()


# ------------------------------------------------------------------ passwords
def hash_password(password: str) -> str:
    salt = os.urandom(16)
    dk = hashlib.scrypt(password.encode(), salt=salt, n=2 ** 14, r=8, p=1, dklen=32)
    return f"scrypt${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, salt_hex, dk_hex = stored.split("$")
    except ValueError:
        return False
    if algo != "scrypt":
        return False
    dk = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt_hex), n=2 ** 14, r=8, p=1, dklen=32)
    return hmac.compare_digest(dk.hex(), dk_hex)
