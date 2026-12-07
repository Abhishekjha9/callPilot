import hashlib
import hmac
import os

from fastapi import HTTPException, Request


ORIGIN = os.getenv("FRONTEND_ORIGIN", "http://localhost:3000")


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
