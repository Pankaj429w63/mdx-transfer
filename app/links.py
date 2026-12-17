"""Signed, expiring download links.

See decisions.md Q4 for exactly what the signature covers and why.
"""
import hashlib
import hmac
import secrets
import time

from app.config import settings


def make_token(file_id: str, expires_at: int) -> str:
    """token = random_id.expiry.signature

    The signature covers the file id, the random id and the expiry
    together, so an attacker cannot reuse a valid signature for a
    different file or push the expiry out.
    """
    random_id = secrets.token_urlsafe(16)
    payload = f"{file_id}.{random_id}.{expires_at}"
    sig = hmac.new(
        settings.link_signing_secret.encode(), payload.encode(), hashlib.sha256
    ).hexdigest()
    return f"{random_id}.{expires_at}.{sig}"


def verify_token(file_id: str, token: str) -> bool:
    try:
        random_id, expires_at_str, sig = token.split(".")
        expires_at = int(expires_at_str)
    except (ValueError, AttributeError):
        return False
    payload = f"{file_id}.{random_id}.{expires_at}"
    expected = hmac.new(
        settings.link_signing_secret.encode(), payload.encode(), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(expected, sig):
        return False
    if time.time() > expires_at:
        return False
    return True
