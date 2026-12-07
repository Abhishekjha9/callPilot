import hashlib
import hmac
import os
from datetime import timedelta

import jwt
from fastapi import HTTPException, Request

from .database import now

ORIGIN = os.getenv("FRONTEND_ORIGIN", "http://localhost:3000")
COOKIE = "callpilot_dashboard"


def check_origin(request: Request):
    if request.headers.get("origin") not in (None, ORIGIN):
        raise HTTPException(403, "This browser origin is not allowed.")


def digest(value: str):
    return hashlib.sha256(value.encode()).hexdigest()


def matches(value: str, expected: str):
    return bool(expected) and hmac.compare_digest(digest(value), digest(expected))


def service_required(request: Request):
    bearer = request.headers.get("authorization", "").removeprefix("Bearer ")
    if not matches(bearer, os.getenv("CALLPILOT_SERVICE_KEY", "")):
        raise HTTPException(401, "Service authentication required.")


def dashboard_required(request: Request):
    key = os.getenv("DASHBOARD_KEY", "")
    try:
        jwt.decode(request.cookies.get(COOKIE, ""), digest(key), algorithms=["HS256"],
                   audience="callpilot-dashboard", options={"require": ["exp", "aud"]})
    except jwt.InvalidTokenError:
        raise HTTPException(401, "Sign in to the dashboard.") from None
    if not key:
        raise HTTPException(401, "Sign in to the dashboard.")


def dashboard_cookie():
    return jwt.encode({"aud": "callpilot-dashboard", "exp": now() + timedelta(hours=8)},
                      digest(os.environ["DASHBOARD_KEY"]), algorithm="HS256")
