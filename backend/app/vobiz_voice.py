"""Manual Voice API control. Carrier callbacks live in a separate ASGI app."""
import hashlib
import hmac
import os
import re
from dataclasses import dataclass, field
from datetime import timedelta
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from sqlalchemy import select

from .auth import admin_required, tenant
from .call_sessions import max_concurrent_calls
from .config import Settings
from .database import now
from .lifecycle import OPEN, close_call, sessions
from .models import Call, OutboundContact
from .sip_outbound import DialInput, GUARD, RING_SECONDS, VOICE_MAX_SECONDS, VOICE_PREFIX, reserve_real_call, result

router = APIRouter(prefix="/api/outbound/voice", dependencies=[Depends(admin_required)])
LOCAL_GATEWAY = "http://127.0.0.1:8910"
AUTH_ROOT = "https://api.vobiz.ai/api/v1/Account"
HANGUP = {"USER_BUSY": "sip_busy", "NO_ANSWER": "sip_no_answer", "NO_USER_RESPONSE": "sip_no_answer"}


@dataclass(frozen=True)
class VoiceConfig:
    account: str
    token: str = field(repr=False)
    caller: str
    recipient: str
    public_url: str
    secret: str = field(repr=False)
    rtc: Settings = field(repr=False)

    @property
    def account_url(self):
        return f"{AUTH_ROOT}/{self.account}"

    @property
    def headers(self):
        return {"X-Auth-ID": self.account, "X-Auth-Token": self.token}


def gateway_settings():
    rtc_url = os.getenv("VOBIZ_VOICE_LIVEKIT_URL", "").strip()
    rtc_key = os.getenv("VOBIZ_VOICE_LIVEKIT_API_KEY", "").strip()
    rtc_secret = os.getenv("VOBIZ_VOICE_LIVEKIT_API_SECRET", "").strip()
    secret = os.getenv("VOBIZ_VOICE_CALLBACK_SECRET", "").strip()
    if (not re.fullmatch(r"ws://127\.0\.0\.1:[0-9]{1,5}", rtc_url)
            or not 0 < int(rtc_url.rsplit(":", 1)[1]) <= 65535
            or not rtc_key or len(rtc_secret) < 32 or len(secret) < 32):
        raise HTTPException(503, "Check private RTC settings and the gateway signing secret.")
    return Settings(rtc_url, rtc_key, rtc_secret), secret


def gateway_proof(kind):
    _, secret = gateway_settings()
    return sign(secret, kind, "connectivity")


def configuration(org):
    if os.getenv("CALLPILOT_VOBIZ_VOICE_ENABLED") != "1":
        raise HTTPException(503, "Vobiz Voice API is disabled.")
    if os.getenv("CALLPILOT_VOBIZ_VOICE_ORGANIZATION_ID") != str(org):
        raise HTTPException(403, "Vobiz Voice API is unavailable for this business.")
    if os.getenv("CALLPILOT_VOBIZ_VOICE_ORGANIZATION_ID", "") == "":
        raise HTTPException(503, "Set the authorized business UUID.")
    rtc, secret = gateway_settings()
    account, token, caller, recipient, public = (
        os.getenv(name, "").strip() for name in (
            "VOBIZ_AUTH_ID", "VOBIZ_AUTH_TOKEN", "VOBIZ_SIP_CALLER_ID", "VOBIZ_SIP_TEST_RECIPIENT",
            "VOBIZ_VOICE_PUBLIC_URL",
        ))
    try:
        url = urlsplit(public)
        valid_public = (url.scheme == "https" and bool(re.fullmatch(r"[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+",
                        url.netloc)) and url.path in ("", "/") and not url.query and not url.fragment)
    except ValueError:
        valid_public = False
    if (max_concurrent_calls() != 1 or not valid_public or not re.fullmatch(r"[A-Za-z0-9_-]+", account)
            or not token or not re.fullmatch(r"\+91[1-9][0-9]{9}", caller)
            or not re.fullmatch(r"\+91[6-9][0-9]{9}", recipient) or caller == recipient):
        raise HTTPException(503, "Check Voice API credentials, HTTPS callback, private RTC and single-call limit.")
    return VoiceConfig(account, token, caller, recipient, public.rstrip("/"), secret, rtc)


def signature(cfg, kind, value):
    return sign(cfg.secret, kind, value)


def sign(secret, kind, value):
    return hmac.new(secret.encode(), f"v1:{kind}:{value}".encode(), hashlib.sha256).hexdigest()


def callback_url(cfg, kind, call_id):
    base = cfg.public_url if kind != "media" else "wss://" + cfg.public_url.removeprefix("https://")
    return f"{base}/vobiz/{kind}/{call_id}/{signature(cfg, kind, call_id)}"


def client():
    return httpx.AsyncClient(timeout=httpx.Timeout(8, connect=3), follow_redirects=False,
                             transport=httpx.AsyncHTTPTransport(retries=0))


async def check_gateway():
    try:
        async with client() as http:
            response = await http.get(LOCAL_GATEWAY + "/ready", headers={
                "Authorization": "Bearer " + gateway_proof("ready")})
            response.raise_for_status()
    except httpx.HTTPError:
        raise HTTPException(503, "The private Voice API gateway or dedicated RTC service is unavailable.") from None


async def owned(db, org, call_id):
    call = await db.scalar(select(Call).where(Call.id == call_id, Call.organization_id == org,
                         Call.livekit_room_name.startswith(VOICE_PREFIX)).with_for_update())
    if not call:
        raise HTTPException(404, "Voice test call not found.")
    return call


async def finish(db, call, status, reason):
    if call.status in OPEN:
        await close_call(db, call, status, reason)
    contact = await db.scalar(select(OutboundContact).where(OutboundContact.call_id == call.id,
                              OutboundContact.organization_id == call.organization_id,
                              OutboundContact.state == "in_progress").with_for_update())
    if contact:
        contact.state = "completed" if call.status == "completed" else (
            "cancelled" if call.disconnect_reason == "sip_cancelled" else "failed")


async def hangup_carrier(cfg, carrier_id):
    async with client() as http:
        response = await http.delete(f"{cfg.account_url}/Call/{carrier_id}/", headers=cfg.headers)
        if response.status_code != 404:
            response.raise_for_status()


def valid_carrier_id(value):
    try:
        return str(UUID(str(value)))
    except ValueError:
        return None


async def dial(factory, cfg, call_id):
    async with factory.begin() as db:
        call = await db.get(Call, call_id, with_for_update=True)
        if call.status not in OPEN or call.agent_snapshot.get("_voice_origination_started"):
            return
        if now() > call.created_at + timedelta(seconds=5):
            await finish(db, call, "failed", "voice_uncertain")
            return
        call.agent_snapshot = {**call.agent_snapshot, "_voice_origination_started": True}
    # This is the only origination POST. Timeouts are ambiguous and never replayed.
    body = {"from": cfg.caller, "to": cfg.recipient, "answer_url": callback_url(cfg, "answer", call_id),
            "answer_method": "POST", "ring_url": callback_url(cfg, "ring", call_id), "ring_method": "POST",
            "hangup_url": callback_url(cfg, "hangup", call_id), "hangup_method": "POST",
            "ring_timeout": RING_SECONDS, "hangup_on_ring": RING_SECONDS, "time_limit": VOICE_MAX_SECONDS}
    carrier_id = None
    reason = "voice_uncertain"
    try:
        async with client() as http:
            response = await http.post(f"{cfg.account_url}/Call/", headers=cfg.headers, json=body)
            if response.status_code in {400, 401, 403, 404, 422}:
                reason = "voice_rejected"
            response.raise_for_status()
            carrier_id = valid_carrier_id(response.json().get("request_uuid"))
    except (httpx.HTTPError, ValueError):
        pass
    cancel = False
    async with factory.begin() as db:
        call = await db.get(Call, call_id, with_for_update=True)
        previous = call.agent_snapshot.get("_voice_carrier_id")
        if carrier_id and (not previous or previous == carrier_id):
            call.agent_snapshot = {**call.agent_snapshot, "_voice_carrier_id": carrier_id}
            cancel = not previous and call.status not in OPEN
        elif not previous:
            await finish(db, call, "failed", reason)
    if cancel:
        try:
            await hangup_carrier(cfg, carrier_id)
        except httpx.HTTPError:
            pass  # The provider's hard limit and the uncertain-call guard still apply.


@router.get("/readiness")
async def readiness(request: Request):
    try:
        configuration(tenant(request))
        await check_gateway()
    except HTTPException as exc:
        return {"ready": False, "message": exc.detail}
    return {"ready": True, "message": "Private gateway and RTC reachable. One manual Voice API test is available."}


@router.post("/start", status_code=202)
async def start(request: Request, payload: DialInput, tasks: BackgroundTasks):
    if not payload.confirm_real_call:
        raise HTTPException(422, "Confirm the manual call to the configured test mobile.")
    org = tenant(request)
    cfg = configuration(org)
    await check_gateway()
    factory = sessions(request)
    response, call = await reserve_real_call(factory, org, payload, VOICE_PREFIX)
    if call:
        tasks.add_task(dial, factory, cfg, call.id)
    return response


@router.get("/current")
async def current(request: Request):
    async with sessions(request)() as db:
        call = await db.scalar(select(Call).where(Call.organization_id == tenant(request),
                               Call.livekit_room_name.startswith(VOICE_PREFIX)).order_by(Call.created_at.desc()).limit(1))
        return result(call) if call else None


@router.post("/calls/{call_id}/hangup")
async def hangup(request: Request, call_id: UUID):
    org = tenant(request)
    cfg = configuration(org)
    async with sessions(request).begin() as db:
        call = await owned(db, org, call_id)
        carrier_id = call.agent_snapshot.get("_voice_carrier_id") if call.status in OPEN else None
        await finish(db, call, "interrupted", "sip_cancelled")
        response = result(call)
    if carrier_id:
        try:
            await hangup_carrier(cfg, carrier_id)
        except httpx.HTTPError:
            raise HTTPException(502, "Carrier hangup is unconfirmed. The 45-second limit remains active.") from None
    return response


async def reconcile_voice(factory):
    async with factory.begin() as db:
        # Never re-originate a lost or stale call. Keep the queue guarded until the carrier deadline.
        calls = await db.scalars(select(Call).where(Call.livekit_room_name.startswith(VOICE_PREFIX),
                    Call.created_at <= now() - GUARD,
                    (Call.status.in_(OPEN)) | (Call.id.in_(select(OutboundContact.call_id)
                      .where(OutboundContact.state == "in_progress")))).with_for_update(skip_locked=True))
        for call in calls:
            await finish(db, call, "failed", "voice_uncertain")
