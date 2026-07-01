"""
Admin session management — itsdangerous signed httpOnly session cookie.
Stores the broker JWT; signature protects against tampering.
Never expose secrets; the cookie itself never contains plaintext credentials.
"""
from __future__ import annotations

import json

from fastapi import Request, Response
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

_COOKIE_NAME = "admin_session"
_COOKIE_MAX_AGE = 3600  # 1 hour


def _serializer(secret: str) -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(secret, salt="admin-session-v1")


def set_admin_session(response: Response, token: str, client_id: str, secret: str) -> None:
    """Sign and set the admin session cookie (httpOnly)."""
    payload = json.dumps({"token": token, "client_id": client_id})
    signed = _serializer(secret).dumps(payload)
    response.set_cookie(
        _COOKIE_NAME,
        signed,
        httponly=True,
        max_age=_COOKIE_MAX_AGE,
        path="/admin",
        samesite="lax",
    )


def get_admin_session(request: Request, secret: str) -> dict | None:
    """Verify and return the session dict, or None if absent/invalid."""
    raw = request.cookies.get(_COOKIE_NAME)
    if not raw:
        return None
    try:
        payload_str = _serializer(secret).loads(raw, max_age=_COOKIE_MAX_AGE)
        return json.loads(payload_str)
    except (BadSignature, SignatureExpired):
        return None


def clear_admin_session(response: Response) -> None:
    response.delete_cookie(_COOKIE_NAME, path="/admin")
