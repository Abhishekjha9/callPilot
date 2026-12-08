"""Account-scoped restrictions for the FreJun test key.

The published API exposes calls, apps and virtual numbers, but no verified
destination list or credit balance. Only administrators can record a console
observation; a carrier rejection always revokes that observation.
"""
import os
import re
import hashlib
import hmac

from fastapi import HTTPException

MAX_VERIFIED_DESTINATIONS = 5
MAX_CONCURRENT_CALLS = 1
CONSOLE_URL = "https://platform.frejun.ai"


def normalize_e164(value: str) -> str:
    value = re.sub(r"[\s().-]", "", value)
    if not re.fullmatch(r"\+[1-9][0-9]{1,14}", value):
        raise ValueError("Enter a full E.164 number, including + and country code.")
    return value


def eligible(destination) -> bool:
    return (destination.verification in ("manual", "provider")
            and destination.provider_rejected_at is None
            and destination.consent_at is not None
            and destination.do_not_call_at is None)


def require_sandbox_key():
    # Explicit application guard; Teler's test key itself determines provider mode.
    if os.getenv("CALLPILOT_TELER_ENABLED") != "1":
        raise HTTPException(503, "Sandbox calling is disabled in CallPilot settings.")
    if os.getenv("CALLPILOT_TELER_KEY_MODE") != "sandbox":
        raise HTTPException(503, "Production dialing is disabled.")
    expected = os.getenv("CALLPILOT_TELER_SANDBOX_KEY_SHA256", "")
    actual = hashlib.sha256(os.getenv("TELER_API_KEY", "").encode()).hexdigest()
    if len(expected) != 64 or not hmac.compare_digest(expected, actual):
        raise HTTPException(503, "Configured API key is not the pinned sandbox test key.")
