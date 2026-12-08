"""One persisted sandbox attempt at a time; ambiguous outcomes never redial."""
import os
from datetime import timedelta
from uuid import UUID, uuid4

import httpx
from sqlalchemy import func, select, text, update

from .agents import snapshot
from .call_sessions import admit, save_call
from .database import now
from .lifecycle import OPEN
from .models import Call, SandboxCampaign, SandboxCampaignTarget, SandboxDestination
from .sandbox_capabilities import eligible, require_sandbox_key
from fastapi import HTTPException
from .storage_guard import is_test_environment
from .telephony import guided_call
from .vobiz_voice import LOCAL_GATEWAY

TERMINAL = {"call.completed", "call.failed", "rejected"}


def headers():
    return {"Authorization": "Bearer " + os.getenv("CALLPILOT_SERVICE_KEY", "")}


async def gateway(method, path, payload=None):
    async with httpx.AsyncClient(base_url=LOCAL_GATEWAY, timeout=12) as client:
        response = await client.request(method, path, headers=headers(), json=payload)
        response.raise_for_status()
        return response.json()


async def settle(factory, target_id, report):
    async with factory.begin() as db:
        target = await db.get(SandboxCampaignTarget, target_id, with_for_update=True)
        if not target or target.state != "accepted":
            return
        target.state = "completed" if report["state"] == "call.completed" else "failed"
        target.error = None if target.state == "completed" else str(report.get("reason") or "provider_failed")[:240]
        if report.get("local_call_id"):
            target.call_id = UUID(report["local_call_id"])
        campaign = await db.get(SandboxCampaign, target.campaign_id, with_for_update=True)
        if report["state"] == "call.failed" and target.error == "number_not_verified":
            destination = await db.get(SandboxDestination, target.destination_id, with_for_update=True)
            destination.verification, destination.verified_at, destination.provider_rejected_at = "unverified", None, now()
        elif report["state"] == "call.completed":
            # The FreJun sandbox only connects verified numbers, so a completed carrier call is provider evidence.
            destination = await db.get(SandboxDestination, target.destination_id, with_for_update=True)
            if destination and destination.provider_rejected_at is None and destination.verification != "provider":
                destination.verification, destination.verified_at = "provider", now()
        if campaign.state == "stopped":
            return


async def process_sandbox(factory):
    # One database lock and one active-slot index cover every campaign in this FreJun account.
    async with factory.begin() as db:
        await db.execute(text("SELECT pg_advisory_xact_lock(720006)"))
        active = await db.scalar(select(SandboxCampaignTarget).where(
            SandboxCampaignTarget.state.in_(("claimed", "accepted"))).order_by(SandboxCampaignTarget.id).limit(1)
            .with_for_update())
        if active:
            target_id, state = active.id, active.state
            if state == "claimed" and active.claimed_at and active.claimed_at < now() - timedelta(seconds=30):
                active.state, active.error = "failed", "Initiation outcome uncertain after worker restart; no redial."
                campaign = await db.get(SandboxCampaign, active.campaign_id, with_for_update=True)
                if campaign.state != "stopped":
                    campaign.state = "paused"
            elif state == "claimed":
                return
        else:
            target_id = None
    if target_id:
        if state == "claimed":
            return
        try:
            report = await gateway("GET", "/api/internal/teler/current")
        except (httpx.HTTPError, ValueError):
            return  # Never infer provider termination from gateway unavailability.
        if not report or str(report.get("target_id")) != str(target_id):
            async with factory.begin() as db:
                target = await db.get(SandboxCampaignTarget, target_id, with_for_update=True)
                if target and target.state == "accepted":
                    local = await db.get(Call, target.call_id) if target.call_id else None
                    if (report is None and local and local.status not in OPEN
                            and (local.agent_snapshot or {}).get("_teler_provider_terminated") is True):
                        target.state = "completed" if local.status == "completed" else "failed"
                        target.error = None if target.state == "completed" else local.disconnect_reason
                    else:
                        campaign = await db.get(SandboxCampaign, target.campaign_id, with_for_update=True)
                        campaign.state = "paused"
                        target.error = "Gateway lost call state; reconcile with FreJun console before continuing."
            return
        if report.get("state") in TERMINAL and (not report.get("media_claimed") or report.get("media_closed")):
            try:
                await gateway("POST", "/api/internal/teler/release", {"target_id": str(target_id)})
            except (httpx.HTTPError, ValueError):
                return
            await settle(factory, target_id, report)
        return

    async with factory.begin() as db:
        await db.execute(text("SELECT pg_advisory_xact_lock(720006)"))
        campaigns = (await db.scalars(select(SandboxCampaign).where(SandboxCampaign.state == "running")
                                      .order_by(SandboxCampaign.created_at, SandboxCampaign.id).with_for_update())).all()
        selected = None
        for campaign in campaigns:
            if campaign.transport == "teler":
                try:
                    require_sandbox_key()
                except HTTPException:
                    campaign.state = "paused"
                    continue
            targets = (await db.scalars(select(SandboxCampaignTarget).where(
                SandboxCampaignTarget.campaign_id == campaign.id).order_by(
                    SandboxCampaignTarget.created_at, SandboxCampaignTarget.id))).all()
            attempted = sum(t.attempt_count for t in targets)
            used = await db.scalar(select(func.coalesce(func.sum(Call.duration_seconds), 0)).select_from(
                SandboxCampaignTarget).join(Call, Call.id == SandboxCampaignTarget.call_id).where(
                    SandboxCampaignTarget.campaign_id == campaign.id))
            if attempted >= campaign.max_calls or used + 30 > campaign.max_usage_seconds:
                campaign.state = "completed"
                for target in targets:
                    if target.state == "queued":
                        target.state, target.error = "blocked", "Campaign call-count or usage limit reached."
                continue
            for target in targets:
                if target.state != "queued":
                    continue
                destination = await db.get(SandboxDestination, target.destination_id, with_for_update=True)
                if not destination or not eligible(destination):
                    target.state, target.error = "blocked", "Destination verification, consent or do-not-call status changed."
                    continue
                target.state, target.attempt_count, target.claimed_at = "claimed", 1, now()
                selected = (target.id, campaign.id, campaign.agent_id, campaign.organization_id, campaign.transport)
                break
            if selected:
                break
            if all(t.state != "queued" for t in targets):
                campaign.state = "completed"
    if not selected:
        return
    target_id, campaign_id, agent_id, org, transport = selected
    if transport == "mock":
        if not (is_test_environment() or os.getenv("CALLPILOT_SANDBOX_MOCK_MODE") == "1"):
            raise RuntimeError("Mock sandbox transport is disabled outside tests.")
        async with factory.begin() as db:
            target = await db.get(SandboxCampaignTarget, target_id, with_for_update=True)
            config = await snapshot(db, agent_id, organization_id=org)
            await admit(db, org)
            call, _ = await save_call(db, org, agent_id, config, "callpilot-mock-sandbox-" + uuid4().hex,
                                      "caller-mock-" + uuid4().hex, False, mock_outbound=True)
            await guided_call(db, call, config)
            target.call_id, target.state = call.id, "completed"
        return
    if is_test_environment():
        raise RuntimeError("Real Teler calls are disabled in the test environment.")
    require_sandbox_key()
    try:
        response = await gateway("POST", "/api/internal/teler/start", {"target_id": str(target_id)})
    except (httpx.HTTPError, ValueError) as exc:
        async with factory.begin() as db:
            target = await db.get(SandboxCampaignTarget, target_id, with_for_update=True)
            target.state, target.error = "failed", f"Initiation outcome uncertain: {type(exc).__name__}; no redial."
            campaign = await db.get(SandboxCampaign, campaign_id, with_for_update=True)
            if campaign.state != "stopped":
                campaign.state = "paused"
        return
    async with factory.begin() as db:
        target = await db.get(SandboxCampaignTarget, target_id, with_for_update=True)
        target.call_id = UUID(response["local_call_id"]) if response.get("local_call_id") else None
        target.provider_call_id = response.get("call_id")
        target.state = "accepted" if response.get("status") == "accepted" else "failed"
        if target.state == "failed":
            target.error = str(response.get("provider_body") or "Provider rejected initiation.")[:240]
            campaign = await db.get(SandboxCampaign, campaign_id, with_for_update=True)
            if campaign.state != "stopped":
                campaign.state = "paused"
            if "number_not_verified" in target.error or '"code":1018' in target.error.replace(" ", ""):
                dest = await db.get(SandboxDestination, target.destination_id, with_for_update=True)
                dest.verification, dest.verified_at, dest.provider_rejected_at = "unverified", None, now()
        elif target.state == "accepted":
            campaign = await db.get(SandboxCampaign, campaign_id)
            stopped = campaign.state == "stopped"
    if response.get("status") == "accepted" and stopped:
        try:
            await gateway("POST", "/api/internal/teler/hangup", {"target_id": str(target_id)})
        except (httpx.HTTPError, ValueError):
            pass  # The accepted slot remains held until provider termination is observed.
