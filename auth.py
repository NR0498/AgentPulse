from __future__ import annotations

import base64
import json
import logging
import time
from typing import Any

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

logger = logging.getLogger("agentpulse.auth")

_JWKS_CACHE: dict[str, tuple[float, list[dict[str, Any]]]] = {}
_JWKS_TTL_SECONDS = 600.0
_CLOCK_LEEWAY_SECONDS = 10


def _b64url_decode(data: str) -> bytes:
    pad = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(data + pad)


def _b64url_to_int(data: str) -> int:
    return int.from_bytes(_b64url_decode(data), byteorder="big")


def clerk_frontend_api(publishable_key: str) -> str:
    """Decode Clerk publishable key (pk_test_... / pk_live_...) into its Frontend API domain."""
    key = (publishable_key or "").strip()
    if not key.startswith(("pk_test_", "pk_live_")):
        return ""
    encoded = key.split("_", 2)[2]
    try:
        decoded = _b64url_decode(encoded).decode("utf-8").strip().rstrip("$")
        return decoded
    except Exception:
        return ""


def clerk_jwks_endpoint(publishable_key: str, explicit_url: str = "") -> str:
    if explicit_url and explicit_url.strip():
        return explicit_url.strip()
    frontend_api = clerk_frontend_api(publishable_key)
    if not frontend_api:
        return ""
    return f"https://{frontend_api}/.well-known/jwks.json"


def _fetch_jwks(jwks_url: str, force: bool = False) -> list[dict[str, Any]]:
    now = time.time()
    cached = _JWKS_CACHE.get(jwks_url)
    if cached and not force and (now - cached[0]) < _JWKS_TTL_SECONDS:
        return cached[1]
    response = httpx.get(jwks_url, timeout=httpx.Timeout(5.0, connect=3.0))
    response.raise_for_status()
    keys = response.json().get("keys") or []
    _JWKS_CACHE[jwks_url] = (now, keys)
    return keys


def _find_jwk(keys: list[dict[str, Any]], kid: str | None) -> dict[str, Any] | None:
    if kid:
        for key in keys:
            if key.get("kid") == kid and key.get("kty") == "RSA":
                return key
    for key in keys:
        if key.get("kty") == "RSA":
            return key
    return None


def verify_clerk_token(
    token: str,
    publishable_key: str,
    jwks_url: str = "",
) -> dict[str, Any]:
    """Verify a Clerk RS256 session JWT using JWKS and return {user_id, email, claims}."""
    parts = (token or "").strip().split(".")
    if len(parts) != 3:
        raise ValueError("Malformed JWT token")

    header_b64, payload_b64, sig_b64 = parts
    try:
        header = json.loads(_b64url_decode(header_b64).decode("utf-8"))
        payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
        signature = _b64url_decode(sig_b64)
    except Exception as exc:
        raise ValueError("Unable to decode JWT segments") from exc

    if header.get("alg") != "RS256":
        raise ValueError(f"Unsupported JWT algorithm: {header.get('alg')}")

    endpoint = clerk_jwks_endpoint(publishable_key, jwks_url)
    if not endpoint:
        raise ValueError("Clerk publishable key or JWKS URL is not configured")

    kid = header.get("kid")
    try:
        keys = _fetch_jwks(endpoint, force=False)
        jwk = _find_jwk(keys, kid)
        if not jwk:
            keys = _fetch_jwks(endpoint, force=True)
            jwk = _find_jwk(keys, kid)
    except Exception as exc:
        logger.warning("Failed to fetch Clerk JWKS from %s: %s", endpoint, exc)
        raise ValueError("Unable to verify session token right now") from exc

    if not jwk or not jwk.get("n") or not jwk.get("e"):
        raise ValueError("No matching signing key found in JWKS")

    public_key = rsa.RSAPublicNumbers(
        e=_b64url_to_int(jwk["e"]),
        n=_b64url_to_int(jwk["n"]),
    ).public_key()

    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    try:
        public_key.verify(signature, signing_input, padding.PKCS1v15(), hashes.SHA256())
    except InvalidSignature as exc:
        raise ValueError("Invalid JWT signature") from exc

    now = time.time()
    exp = payload.get("exp")
    if exp is None or now > float(exp) + _CLOCK_LEEWAY_SECONDS:
        raise ValueError("Session token has expired")
    nbf = payload.get("nbf")
    if nbf is not None and now < float(nbf) - _CLOCK_LEEWAY_SECONDS:
        raise ValueError("Session token is not yet valid")

    sub = payload.get("sub")
    if not sub:
        raise ValueError("Session token is missing user subject (sub)")

    return {
        "user_id": str(sub),
        "email": str(payload.get("email") or ""),
        "claims": payload,
    }
