from __future__ import annotations

import hashlib
import hmac
import secrets
from typing import Any

MIN_PASSWORD_LEN = 4
PBKDF2_ITERATIONS = 120_000
MASK_PLACEHOLDER = "****"


def hash_settings_password(password: str, salt_hex: str | None = None) -> tuple[str, str]:
    """Hash a settings lock password using PBKDF2-HMAC-SHA256."""
    pw = str(password or "")
    if len(pw) < MIN_PASSWORD_LEN:
        raise ValueError(f"Parol kamida {MIN_PASSWORD_LEN} ta belgidan iborat bo‘lishi kerak.")
    if salt_hex is None:
        salt = secrets.token_hex(16)
    else:
        salt = str(salt_hex).strip().lower()
        bytes.fromhex(salt)
    digest = hashlib.pbkdf2_hmac(
        "sha256",
        pw.encode("utf-8"),
        bytes.fromhex(salt),
        PBKDF2_ITERATIONS,
    ).hex()
    return salt, digest


def verify_settings_password(password: str, salt_hex: str, hash_hex: str) -> bool:
    """Safely verify a candidate password against stored PBKDF2 salt and hash."""
    pw = str(password or "")
    salt = str(salt_hex or "").strip().lower()
    expected = str(hash_hex or "").strip().lower()
    if not pw or not salt or not expected:
        return False
    try:
        salt_bytes = bytes.fromhex(salt)
    except ValueError:
        return False
    actual = hashlib.pbkdf2_hmac(
        "sha256",
        pw.encode("utf-8"),
        salt_bytes,
        PBKDF2_ITERATIONS,
    ).hex()
    return hmac.compare_digest(actual, expected)


def has_settings_password(cfg: dict[str, Any]) -> bool:
    """Return True when config has both non-empty salt and hash."""
    if not isinstance(cfg, dict):
        return False
    return bool(
        str(cfg.get("settings_password_salt") or "").strip()
        and str(cfg.get("settings_password_hash") or "").strip()
    )


def set_settings_password_in_cfg(cfg: dict[str, Any], password: str) -> dict[str, Any]:
    """Set salted PBKDF2 hash in cfg and strip any plaintext settings_password key."""
    salt, digest = hash_settings_password(password)
    cfg["settings_password_salt"] = salt
    cfg["settings_password_hash"] = digest
    cfg.pop("settings_password", None)
    return cfg
