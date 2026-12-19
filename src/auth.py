"""Signed account tokens (real auth behind a config flag).

AUTH_MODE=off (default): legacy email-claim behaviour, for local dev only.
AUTH_MODE=token: /convert and /billing/status require
``Authorization: Bearer <token>`` where the token was minted for that exact
email. Anyone can still *claim* an email, but they cannot use another
account's quota or Pro plan without its token.

Token format: base64url(email).expiry_unix.base64url(hmac_sha256)
Secret: AUTH_SECRET env var (required in token mode, never commit it).

Mint a token (operator only, e.g. after a Stripe checkout is verified):
    AUTH_SECRET=... python -m src.auth mint user@example.com

Delivery of tokens to users (magic-link email) needs an email provider
account; until then tokens are issued by the operator. See DEPLOYMENT.md.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import sys
import time

DEFAULT_TTL_DAYS = 365


def auth_mode() -> str:
    return os.environ.get("AUTH_MODE", "off").strip().lower()


def _secret() -> bytes:
    secret = os.environ.get("AUTH_SECRET", "")
    if not secret:
        raise RuntimeError("AUTH_SECRET is not set (required when AUTH_MODE=token).")
    return secret.encode()


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def mint_token(email: str, ttl_days: int = DEFAULT_TTL_DAYS) -> str:
    email = email.strip().lower()
    expiry = str(int(time.time()) + ttl_days * 86400)
    payload = f"{_b64(email.encode())}.{expiry}"
    sig = hmac.new(_secret(), payload.encode(), hashlib.sha256).digest()
    return f"{payload}.{_b64(sig)}"


def verify_token(token: str, expected_email: str) -> bool:
    """True iff token is well-signed, unexpired, and issued for expected_email."""
    try:
        email_b64, expiry, sig_b64 = token.split(".")
        payload = f"{email_b64}.{expiry}"
        expected_sig = hmac.new(_secret(), payload.encode(), hashlib.sha256).digest()
        if not hmac.compare_digest(expected_sig, _unb64(sig_b64)):
            return False
        if int(expiry) < int(time.time()):
            return False
        return _unb64(email_b64).decode() == expected_email.strip().lower()
    except Exception:
        return False


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "mint":
        print(mint_token(sys.argv[2]))
    else:
        print("usage: AUTH_SECRET=... python -m src.auth mint user@example.com")
        raise SystemExit(2)
