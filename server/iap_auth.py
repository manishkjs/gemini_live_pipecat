"""Cloud IAP JWT verification and shared pooled HTTP client helpers.

Google Cloud IAP signs ``X-Goog-IAP-JWT-Assertion`` with ES256 keys published
at ``https://www.gstatic.com/iap/verify/public_key``. Verifying that assertion
inside Cloud Run prevents callers who bypass the HTTPS Load Balancer (via the
raw ``*.run.app`` URL) from invoking browser/API endpoints or spoofing
``X-Goog-Authenticated-User-Email``.
"""
from __future__ import annotations

import os
import threading
import time
from typing import Dict, Mapping, Optional

import httpx
from google.auth import jwt as google_jwt
from loguru import logger

IAP_CERTS_URL = "https://www.gstatic.com/iap/verify/public_key"
IAP_ISSUER = "https://cloud.google.com/iap"
IAP_JWT_HEADER = "x-goog-iap-jwt-assertion"
_ALLOWED_IAP_ALGS = frozenset({"ES256"})
_CERT_TTL_SECS = 3600.0
_CERT_REFRESH_MIN_INTERVAL_SECS = 30.0
_EMPTY_CACHE_BACKOFF_SECS = 10.0
_CERT_FETCH_TIMEOUT_SECS = 3.0
_CLOCK_SKEW_SECS = 5
_HTTP_LIMITS = httpx.Limits(
    max_connections=32,
    max_keepalive_connections=16,
    keepalive_expiry=60.0,
)

_http_lock = threading.Lock()
_http_client: Optional[httpx.Client] = None

_certs_lock = threading.Lock()
_cached_certs: Dict[str, str] = {}
_certs_expires_at = 0.0
_last_fetch_attempt_at = 0.0


def get_shared_http_client() -> httpx.Client:
    """Return a process-wide pooled, thread-safe ``httpx.Client``."""
    global _http_client
    with _http_lock:
        if _http_client is None or _http_client.is_closed:
            _http_client = httpx.Client(limits=_HTTP_LIMITS, timeout=5.0)
        return _http_client


def close_shared_http_client() -> None:
    """Close and clear the process-wide pooled ``httpx.Client``."""
    global _http_client
    with _http_lock:
        client = _http_client
        _http_client = None
    if client is not None and not client.is_closed:
        try:
            client.close()
        except Exception:
            pass


def get_iap_audience() -> str:
    """Return the configured Cloud IAP expected audience, or ``""`` if unset."""
    return (os.environ.get("IAP_AUDIENCE") or "").strip()


def is_unauth_cloud_run_allowed() -> bool:
    """Return True only when unauthenticated Cloud Run startup is explicitly opted in."""
    return (os.environ.get("ALLOW_UNAUTHENTICATED_CLOUD_RUN") or "").strip().lower() in (
        "1",
        "true",
        "yes",
    )


def is_iap_enforced() -> bool:
    """Return True when Cloud IAP JWT verification audience is configured."""
    return bool(get_iap_audience())


def is_iap_required() -> bool:
    """Return True whenever IAP auth must pass (configured, or on Cloud Run without opt-out)."""
    if is_iap_enforced():
        return True
    return bool((os.environ.get("K_SERVICE") or "").strip()) and not is_unauth_cloud_run_allowed()


def has_cached_certs() -> bool:
    """Return True if at least one IAP signing certificate is currently cached."""
    with _certs_lock:
        return bool(_cached_certs)


def reset_iap_cert_cache() -> None:
    """Clear cached IAP public keys (intended for tests)."""
    global _cached_certs, _certs_expires_at, _last_fetch_attempt_at
    with _certs_lock:
        _cached_certs = {}
        _certs_expires_at = 0.0
        _last_fetch_attempt_at = 0.0


def _fetch_iap_certs() -> Dict[str, str]:
    resp = get_shared_http_client().get(IAP_CERTS_URL, timeout=_CERT_FETCH_TIMEOUT_SECS)
    resp.raise_for_status()
    data = resp.json()
    if not isinstance(data, dict):
        return {}
    return {
        str(k): str(v)
        for k, v in data.items()
        if isinstance(k, str) and isinstance(v, str) and "BEGIN PUBLIC KEY" in v
    }


def get_iap_certs(*, force_refresh: bool = False) -> Dict[str, str]:
    """Return cached IAP ES256 PEM certificates with backoff on both warm and empty misses."""
    global _cached_certs, _certs_expires_at, _last_fetch_attempt_at
    now = time.monotonic()
    with _certs_lock:
        cache_fresh = bool(_cached_certs) and now < _certs_expires_at
        if cache_fresh and not force_refresh:
            return dict(_cached_certs)
        if _last_fetch_attempt_at > 0.0:
            cooldown = (
                _CERT_REFRESH_MIN_INTERVAL_SECS if _cached_certs else _EMPTY_CACHE_BACKOFF_SECS
            )
            if (now - _last_fetch_attempt_at) < cooldown:
                return dict(_cached_certs)
        _last_fetch_attempt_at = now
        try:
            fetched = _fetch_iap_certs()
        except Exception as exc:
            logger.warning("[IAP] cert_fetch_failed: {}", type(exc).__name__)
            return dict(_cached_certs) if _cached_certs else {}
        if fetched:
            _cached_certs = fetched
            _certs_expires_at = now + _CERT_TTL_SECS
        else:
            logger.warning("[IAP] cert_fetch_empty")
        return dict(_cached_certs)


def warm_iap_certs() -> None:
    """Best-effort warm of IAP signing keys during startup."""
    if is_iap_enforced():
        get_iap_certs()


def _header_value(headers: Mapping[str, str], target_lower: str) -> str:
    for key, value in headers.items():
        if str(key).lower() == target_lower:
            return str(value or "").strip()
    return ""


def _normalize_email(raw: object) -> Optional[str]:
    text = str(raw or "").strip()
    if not text:
        return None
    if ":" in text:
        text = text.rsplit(":", 1)[1].strip()
    text = text.lower()
    if "@" not in text or len(text) > 254 or any(ch.isspace() for ch in text):
        return None
    return text


def verify_iap_assertion(assertion: str, audience: str) -> Optional[str]:
    """Verify a raw IAP JWT assertion and return its normalized email, or None."""
    token = (assertion or "").strip()
    aud = (audience or "").strip()
    if not token:
        logger.warning("[IAP] reject reason=missing_token")
        return None
    if not aud:
        logger.warning("[IAP] reject reason=missing_audience")
        return None
    try:
        header = google_jwt.decode_header(token)
    except Exception:
        logger.warning("[IAP] reject reason=invalid_header")
        return None
    if not isinstance(header, Mapping) or header.get("alg") not in _ALLOWED_IAP_ALGS:
        logger.warning("[IAP] reject reason=disallowed_alg")
        return None
    kid = header.get("kid")
    if not isinstance(kid, str) or not kid:
        logger.warning("[IAP] reject reason=missing_kid")
        return None

    certs = get_iap_certs()
    if kid not in certs:
        certs = get_iap_certs(force_refresh=True)
    if not certs:
        logger.warning("[IAP] reject reason=certs_unavailable")
        return None
    if kid not in certs:
        logger.warning("[IAP] reject reason=unknown_kid kid={}", kid[:32])
        return None

    try:
        claims = google_jwt.decode(
            token,
            certs={kid: certs[kid]},
            audience=aud,
            clock_skew_in_seconds=_CLOCK_SKEW_SECS,
        )
    except Exception as exc:
        logger.warning("[IAP] reject reason=jwt_decode_failed err={}", type(exc).__name__)
        return None
    if not isinstance(claims, Mapping) or claims.get("iss") != IAP_ISSUER:
        logger.warning("[IAP] reject reason=invalid_issuer")
        return None
    email = _normalize_email(claims.get("email"))
    if not email:
        logger.warning("[IAP] reject reason=invalid_email")
        return None
    return email


def verify_iap_request(headers: Mapping[str, str], audience: Optional[str] = None) -> Optional[str]:
    """Verify the IAP JWT header on an incoming request mapping, or return None."""
    aud = get_iap_audience() if audience is None else audience.strip()
    if not aud:
        logger.warning("[IAP] reject reason=missing_audience")
        return None
    assertion = _header_value(headers, IAP_JWT_HEADER)
    if not assertion:
        logger.warning("[IAP] reject reason=missing_header")
        return None
    return verify_iap_assertion(assertion, aud)
