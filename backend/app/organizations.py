"""Organizations, members, invitations, usage metering and the audit log (Phase 5A).

Role rules:
  * member: use the dashboard, operate calls, leads and appointments.
  * admin:  also configure agents, knowledge, scheduling and integrations, manage recordings, invite and manage
            members and admins.
  * owner:  also manage owners and organization settings. An organization always keeps at least one owner.
"""
import secrets
from datetime import date, datetime, time, timedelta, timezone
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, StringConstraints
from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError

from .auth import (INVITE_TTL, RANK, Context, Email, admin_required, member_required, me_view, normalize_email,
                   owner_required, signed_in, limiter)
from .database import now
from .lifecycle import sessions
from .mailer import deliver
from .models import (AuditEvent, Call, Invitation, Membership, Organization, UsageEvent, User, UserSession)
from .security import ORIGIN, digest

router = APIRouter(prefix="/api")
Role = Literal["member", "admin", "owner"]
OrgName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]


async def audit(db, organization_id, actor_id, action, target="", detail=None):
    db.add(AuditEvent(organization_id=organization_id, actor_id=actor_id, action=action, target=target[:200],
                      detail=detail or {}))


# --- Usage metering ------------------------------------------------------------------------------------------

async def record_usage(db, organization_id, kind: str, quantity: int, key: str, call_id=None, at=None):
    """Append a metering event once per source event (idempotent on key)."""
    await db.execute(insert(UsageEvent).values(
        organization_id=organization_id, kind=kind, quantity=max(0, int(quantity)), call_id=call_id,
        idempotency_key=key[:160], occurred_at=at or now()).on_conflict_do_nothing(index_elements=["idempotency_key"]))


PLANS = {
    # Billing foundations only: no prices and no payment provider. Limits of None mean "not limited by plan".
    "local": {"label": "Local (unbilled)", "included_call_minutes": None, "max_concurrent_calls": None},
}


# --- Organizations -------------------------------------------------------------------------------------------

class NewOrganization(BaseModel):
    name: OrgName


@router.post("/organizations", status_code=201)
async def create_organization(request: Request, payload: NewOrganization, context: Context = Depends(signed_in)):
    limiter.check(f"org-create:{context.user_id}", 10, window=3600)
    async with sessions(request).begin() as db:
        organization = Organization(name=payload.name)
        db.add(organization)
        await db.flush()
        db.add(Membership(organization_id=organization.id, user_id=context.user_id, role="owner"))
        session = await db.get(UserSession, context.session_id, with_for_update=True)
        session.organization_id = organization.id
        (await db.get(User, context.user_id)).last_organization_id = organization.id
        await audit(db, organization.id, context.user_id, "organization.created", payload.name)
        await db.flush()
        return await me_view(db, context.user_id, organization.id)


class OrganizationResult(BaseModel):
    id: UUID
    name: str
    plan: str
    plan_label: str
    max_concurrent_calls: int | None
    billing_email: str | None
    role: str
    created_at: datetime


async def organization_result(db, context, organization_id):
    organization = await db.get(Organization, organization_id)
    return OrganizationResult(id=organization.id, name=organization.name, plan=organization.plan,
                              plan_label=PLANS.get(organization.plan, {}).get("label", organization.plan),
                              max_concurrent_calls=organization.max_concurrent_calls,
                              billing_email=organization.billing_email, role=context.role,
                              created_at=organization.created_at)


@router.get("/organization")
async def current_organization(request: Request, context: Context = Depends(member_required)) -> OrganizationResult:
    async with sessions(request)() as db:
        return await organization_result(db, context, context.organization_id)


class OrganizationEdit(BaseModel):
    name: OrgName
    billing_email: Email | None = None


@router.put("/organization")
async def edit_organization(request: Request, payload: OrganizationEdit,
                            context: Context = Depends(owner_required)) -> OrganizationResult:
    billing = None
    if payload.billing_email:
        try:
            billing = normalize_email(payload.billing_email)
        except ValueError as error:
            raise HTTPException(422, str(error)) from None
    async with sessions(request).begin() as db:
        organization = await db.get(Organization, context.organization_id, with_for_update=True)
        organization.name, organization.billing_email, organization.updated_at = payload.name, billing, now()
        await audit(db, organization.id, context.user_id, "organization.updated", payload.name)
        await db.flush()
        return await organization_result(db, context, organization.id)


# --- Members -------------------------------------------------------------------------------------------------

class MemberRow(BaseModel):
    user_id: UUID
    email: str
    name: str
    role: str
    joined_at: datetime
    you: bool


@router.get("/organization/members")
async def members(request: Request, context: Context = Depends(member_required)) -> list[MemberRow]:
    async with sessions(request)() as db:
        rows = await db.execute(select(Membership, User).join(User, User.id == Membership.user_id).where(
            Membership.organization_id == context.organization_id).order_by(User.email))
        return [MemberRow(user_id=u.id, email=u.email, name=u.name, role=m.role, joined_at=m.created_at,
                          you=u.id == context.user_id) for m, u in rows]


async def locked_memberships(db, organization_id):
    """Lock every membership row of the organization, so owner-count checks cannot race."""
    return {m.user_id: m for m in await db.scalars(select(Membership).where(
        Membership.organization_id == organization_id).order_by(Membership.user_id).with_for_update())}


def check_change(context: Context, current: str, new: str | None):
    if RANK[current] == RANK["owner"] or (new is not None and new == "owner"):
        if not context.at_least("owner"):
            raise HTTPException(403, "Only an owner can change owners.")


class RoleChange(BaseModel):
    role: Role


@router.put("/organization/members/{user_id}")
async def change_role(request: Request, user_id: UUID, payload: RoleChange,
                      context: Context = Depends(admin_required)) -> MemberRow:
    async with sessions(request).begin() as db:
        rows = await locked_memberships(db, context.organization_id)
        membership = rows.get(user_id)
        if membership is None:
            raise HTTPException(404, "Member not found.")
        check_change(context, membership.role, payload.role)
        owners = sum(1 for m in rows.values() if m.role == "owner")
        if membership.role == "owner" and payload.role != "owner" and owners <= 1:
            raise HTTPException(409, "An organization needs at least one owner.")
        previous, membership.role = membership.role, payload.role
        user = await db.get(User, user_id)
        await audit(db, context.organization_id, context.user_id, "member.role_changed", user.email,
                    {"from": previous, "to": payload.role})
        return MemberRow(user_id=user.id, email=user.email, name=user.name, role=membership.role,
                         joined_at=membership.created_at, you=user.id == context.user_id)


@router.delete("/organization/members/{user_id}")
async def remove_member(request: Request, user_id: UUID, context: Context = Depends(member_required)):
    """Admins remove members and admins, owners remove anyone, and anyone may leave, keeping at least one owner."""
    async with sessions(request).begin() as db:
        rows = await locked_memberships(db, context.organization_id)
        membership = rows.get(user_id)
        if membership is None:
            raise HTTPException(404, "Member not found.")
        if user_id != context.user_id:
            if not context.at_least("admin"):
                raise HTTPException(403, "Your role does not allow this action.")
            check_change(context, membership.role, None)
        if membership.role == "owner" and sum(1 for m in rows.values() if m.role == "owner") <= 1:
            raise HTTPException(409, "An organization needs at least one owner.")
        await db.delete(membership)
        # Their sessions lose this organization at once (each request re-checks membership as well).
        await db.execute(update(UserSession).where(UserSession.user_id == user_id,
                                                   UserSession.organization_id == context.organization_id)
                         .values(organization_id=None))
        user = await db.get(User, user_id)
        await audit(db, context.organization_id, context.user_id, "member.removed", user.email, {"role": membership.role})
    return {"status": "removed"}


# --- Invitations ---------------------------------------------------------------------------------------------

class InvitationInput(BaseModel):
    email: Email
    role: Role = "member"


class InvitationRow(BaseModel):
    id: UUID
    email: str
    role: str
    created_at: datetime
    expires_at: datetime
    status: str


def invitation_row(invitation):
    status = ("accepted" if invitation.accepted_at else "revoked" if invitation.revoked_at
              else "expired" if invitation.expires_at <= now() else "pending")
    return InvitationRow(id=invitation.id, email=invitation.email, role=invitation.role,
                         created_at=invitation.created_at, expires_at=invitation.expires_at, status=status)


@router.get("/organization/invitations")
async def invitations(request: Request, context: Context = Depends(admin_required)) -> list[InvitationRow]:
    async with sessions(request)() as db:
        return [invitation_row(i) for i in await db.scalars(select(Invitation).where(
            Invitation.organization_id == context.organization_id).order_by(Invitation.created_at.desc()).limit(200))]


@router.post("/organization/invitations", status_code=201)
async def invite(request: Request, payload: InvitationInput, context: Context = Depends(admin_required)) -> InvitationRow:
    limiter.check(f"invite-send:{context.organization_id}", 30, window=3600)
    try:
        email = normalize_email(payload.email)
    except ValueError as error:
        raise HTTPException(422, str(error)) from None
    if payload.role == "owner" and not context.at_least("owner"):
        raise HTTPException(403, "Only an owner can invite an owner.")
    token = secrets.token_urlsafe(32)
    async with sessions(request).begin() as db:
        existing = await db.scalar(select(Membership).join(User, User.id == Membership.user_id).where(
            Membership.organization_id == context.organization_id, func.lower(User.email) == email))
        if existing is not None:
            raise HTTPException(409, "This person is already a member.")
        # A new invitation replaces any pending one for the same address.
        await db.execute(update(Invitation).where(
            Invitation.organization_id == context.organization_id, func.lower(Invitation.email) == email,
            Invitation.accepted_at.is_(None), Invitation.revoked_at.is_(None)).values(revoked_at=now()))
        invitation = Invitation(organization_id=context.organization_id, email=email, role=payload.role,
                                token_hash=digest(token), invited_by=context.user_id, expires_at=now() + INVITE_TTL)
        db.add(invitation)
        try:
            async with db.begin_nested():
                await db.flush()
        except IntegrityError:
            raise HTTPException(409, "An invitation for this address is already pending.") from None
        await audit(db, context.organization_id, context.user_id, "invitation.created", email, {"role": payload.role})
        deliver(email, f"You are invited to {context.organization_name} on CallPilot",
                f"{context.email} invited you to join {context.organization_name} on CallPilot as {payload.role}.\n\n"
                f"Open this link within 7 days to accept:\n{ORIGIN}/invite#token={token}\n")
        return invitation_row(invitation)


@router.delete("/organization/invitations/{invitation_id}")
async def revoke_invitation(request: Request, invitation_id: UUID, context: Context = Depends(admin_required)):
    async with sessions(request).begin() as db:
        invitation = await db.scalar(select(Invitation).where(
            Invitation.id == invitation_id, Invitation.organization_id == context.organization_id).with_for_update())
        if invitation is None:
            raise HTTPException(404, "Invitation not found.")
        if invitation.accepted_at is None and invitation.revoked_at is None:
            invitation.revoked_at = now()
            await audit(db, context.organization_id, context.user_id, "invitation.revoked", invitation.email)
    return {"status": "revoked"}


# --- Usage and audit -----------------------------------------------------------------------------------------

def month_bounds(month: str | None):
    today = now().date()
    try:
        first = date.fromisoformat(f"{month}-01") if month else today.replace(day=1)
    except ValueError:
        raise HTTPException(422, "Use a month in YYYY-MM form.") from None
    following = (first.replace(day=28) + timedelta(days=4)).replace(day=1)
    return (datetime.combine(first, time.min, timezone.utc), datetime.combine(following, time.min, timezone.utc), first)


@router.get("/organization/usage")
async def usage(request: Request, month: str | None = Query(None, pattern=r"^\d{4}-\d{2}$"),
                context: Context = Depends(admin_required)):
    start, end, first = month_bounds(month)
    async with sessions(request)() as db:
        totals = dict((await db.execute(select(UsageEvent.kind, func.sum(UsageEvent.quantity)).where(
            UsageEvent.organization_id == context.organization_id, UsageEvent.occurred_at >= start,
            UsageEvent.occurred_at < end).group_by(UsageEvent.kind))).all())
        calls = await db.scalar(select(func.count()).select_from(Call).where(
            Call.organization_id == context.organization_id, Call.created_at >= start, Call.created_at < end))
        organization = await db.get(Organization, context.organization_id)
    seconds = int(totals.get("call_seconds") or 0)
    return {"month": first.strftime("%Y-%m"), "plan": organization.plan,
            "plan_limits": PLANS.get(organization.plan, {}), "calls": calls,
            "call_minutes": round(seconds / 60, 1), "call_seconds": seconds,
            "recording_bytes": int(totals.get("recording_bytes") or 0),
            "summaries": int(totals.get("summary") or 0), "tool_calls": int(totals.get("tool_call") or 0)}


@router.get("/organization/audit")
async def audit_log(request: Request, context: Context = Depends(admin_required)):
    async with sessions(request)() as db:
        rows = await db.execute(select(AuditEvent, User.email).outerjoin(User, User.id == AuditEvent.actor_id).where(
            AuditEvent.organization_id == context.organization_id).order_by(AuditEvent.created_at.desc()).limit(100))
        return [{"action": e.action, "target": e.target, "detail": e.detail, "actor": email,
                 "created_at": e.created_at.isoformat()} for e, email in rows]
