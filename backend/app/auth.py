"""User accounts, server-side sessions and organization roles (Phase 5A).

* Passwords are hashed with scrypt (standard library) and a per-user random salt.
* A session cookie holds 32 random bytes; the database stores only its SHA-256 digest, so a database leak does
  not leak usable sessions. Sessions expire after 12 idle hours or 7 days, and are revoked on logout, password
  change and password reset.
* The active organization lives in the server-side session. It is changed only through an explicit switch that
  checks membership, and every request re-checks the membership, so a removed member loses access immediately.
  Request bodies, query strings and headers never select the organization.
* Roles: member < admin < owner. Route dependencies enforce the minimum role.
"""
import asyncio
import base64
import hashlib
import hmac
import os
import re
import secrets
import time as clock
from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import timedelta
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field, StringConstraints, field_validator
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError

from .database import now
from .lifecycle import sessions
from .mailer import deliver
from .models import DEFAULT_ORG_ID, Invitation, Membership, Organization, PasswordReset, User, UserSession
from .security import ORIGIN, check_origin, digest

COOKIE = "callpilot_session"
IDLE = timedelta(hours=12)
ABSOLUTE = timedelta(days=7)
RESET_TTL = timedelta(minutes=30)
INVITE_TTL = timedelta(days=7)
LOCK_AFTER = 5
LOCK_FOR = timedelta(minutes=15)
RANK = {"member": 1, "admin": 2, "owner": 3}
EMAIL = re.compile(r"^[^\s@]{1,64}@[^\s@]+\.[^\s@]{2,}$")

router = APIRouter(prefix="/api/auth")


# --- Passwords -----------------------------------------------------------------------------------------------

def _scrypt(password: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    return hashlib.scrypt(password.encode(), salt=salt, n=n, r=r, p=p, maxmem=128 * 1024 * 1024, dklen=32)


def hash_password(password: str) -> str:
    n = int(os.getenv("CALLPILOT_SCRYPT_N", str(2 ** 15)))  # tests may lower the cost; the default is production
    salt = secrets.token_bytes(16)
    encode = lambda raw: base64.urlsafe_b64encode(raw).decode().rstrip("=")
    return f"scrypt${n}$8$1${encode(salt)}${encode(_scrypt(password, salt, n, 8, 1))}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, n, r, p, salt, expected = stored.split("$")
        decode = lambda text: base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
        if scheme != "scrypt":
            return False
        return hmac.compare_digest(_scrypt(password, decode(salt), int(n), int(r), int(p)), decode(expected))
    except (ValueError, TypeError):
        return False


_DUMMY: list[str] = []


def dummy_hash() -> str:
    """Verified against when the email is unknown, so response time does not reveal whether an account exists."""
    if not _DUMMY:
        _DUMMY.append(hash_password(secrets.token_urlsafe(16)))
    return _DUMMY[0]


def password_problem(password: str, email: str = "") -> str | None:
    if len(password) < 12:
        return "Use at least 12 characters."
    if len(password) > 256:
        return "Use at most 256 characters."
    if len(set(password)) < 5:
        return "Use a less repetitive password."
    if email and password.casefold() in {email.casefold(), email.split("@")[0].casefold()}:
        return "The password must not be your email address."
    return None


def normalize_email(value: str) -> str:
    value = value.strip().lower()
    if not EMAIL.match(value) or len(value) > 254:
        raise ValueError("Enter a valid email address.")
    return value


Email = Annotated[str, StringConstraints(strip_whitespace=True, max_length=254)]
Password = Annotated[str, StringConstraints(max_length=256)]
Name = Annotated[str, StringConstraints(strip_whitespace=True, max_length=120)]


# --- Rate limiting -------------------------------------------------------------------------------------------

class RateLimiter:
    """In-process sliding window. Adequate for one local backend process; a shared store is needed for several."""

    def __init__(self):
        self.hits: dict[str, deque] = defaultdict(deque)

    def check(self, key: str, limit: int, window: float = 60.0):
        scale = int(os.getenv("CALLPILOT_AUTH_RATE_SCALE", "1"))  # tests raise this; never lowers protection
        stamp, hits = clock.monotonic(), self.hits[key]
        while hits and hits[0] <= stamp - window:
            hits.popleft()
        if len(hits) >= limit * max(1, scale):
            raise HTTPException(429, "Too many attempts. Try again later.", headers={"Retry-After": str(int(window))})
        hits.append(stamp)

    def reset(self):
        self.hits.clear()


limiter = RateLimiter()


def client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


# --- Sessions and the request context ------------------------------------------------------------------------

@dataclass(frozen=True)
class Context:
    user_id: UUID
    email: str
    name: str
    session_id: UUID
    organization_id: UUID | None
    organization_name: str | None
    role: str | None

    def at_least(self, role: str) -> bool:
        return self.role is not None and RANK[self.role] >= RANK[role]


def unauthorized():
    return HTTPException(401, "Sign in to continue.")


async def authenticate(request: Request) -> Context:
    """Resolve the session cookie. Cached per request. Raises 401 for a missing, expired or revoked session."""
    cached = getattr(request.state, "auth", None)
    if cached is not None:
        return cached
    token = request.cookies.get(COOKIE, "")
    if not token or len(token) > 200:
        raise unauthorized()
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        check_origin(request)  # cookie-authenticated writes must come from the dashboard origin
    async with sessions(request).begin() as db:
        row = (await db.execute(select(UserSession, User).join(User, User.id == UserSession.user_id).where(
            UserSession.token_hash == digest(token), UserSession.revoked_at.is_(None), UserSession.expires_at > now(),
        ).with_for_update(of=UserSession))).first()
        if row is None or row[1].disabled_at is not None:
            raise unauthorized()
        session, user = row
        membership = organization = None
        if session.organization_id is not None:
            membership = await db.get(Membership, (session.organization_id, user.id))
            if membership is None:
                session.organization_id = None  # removed from that organization since signing in
            else:
                organization = await db.get(Organization, session.organization_id)
        stamp = now()
        if stamp - session.last_seen_at > timedelta(minutes=1):
            session.last_seen_at = stamp
            session.expires_at = min(session.created_at + ABSOLUTE, stamp + IDLE)
        context = Context(user.id, user.email, user.name, session.id, organization.id if organization else None,
                          organization.name if organization else None, membership.role if membership else None)
    request.state.auth = context
    return context


async def signed_in(request: Request) -> Context:
    return await authenticate(request)


def require(role: str):
    async def dependency(request: Request) -> Context:
        context = await authenticate(request)
        if context.organization_id is None:
            raise HTTPException(409, "Choose or create an organization first.")
        expected = request.headers.get("X-CallPilot-Organization")
        if expected is not None and expected != str(context.organization_id):
            raise HTTPException(409, "The active organization has changed. Reload this page.")
        if not context.at_least(role):
            raise HTTPException(403, "Your role does not allow this action.")
        return context
    return dependency


member_required = require("member")
admin_required = require("admin")
owner_required = require("owner")
dashboard_required = member_required  # every dashboard route needs at least membership of the active organization


def tenant(request: Request) -> UUID:
    """The active organization of the authenticated request. Only ever derived from the server-side session."""
    context = getattr(request.state, "auth", None)
    if context is None or context.organization_id is None:
        raise HTTPException(401, "Sign in to continue.")
    return context.organization_id


def actor(request: Request) -> Context:
    context = getattr(request.state, "auth", None)
    if context is None:
        raise unauthorized()
    return context


async def start_session(db, request: Request, response: Response, user: User, organization_id: UUID | None):
    token = secrets.token_urlsafe(32)
    stamp = now()
    db.add(UserSession(token_hash=digest(token), user_id=user.id, organization_id=organization_id,
                       created_at=stamp, last_seen_at=stamp, expires_at=stamp + IDLE,
                       user_agent=request.headers.get("user-agent", "")[:200]))
    if organization_id is not None:
        user.last_organization_id = organization_id
    response.set_cookie(COOKIE, token, max_age=int(ABSOLUTE.total_seconds()), httponly=True, samesite="strict",
                        secure=ORIGIN.startswith("https://"), path="/api")


async def revoke_sessions(db, user_id: UUID, *, keep: UUID | None = None):
    query = update(UserSession).where(UserSession.user_id == user_id, UserSession.revoked_at.is_(None))
    if keep is not None:
        query = query.where(UserSession.id != keep)
    await db.execute(query.values(revoked_at=now()))


async def first_organization(db, user: User) -> UUID | None:
    memberships = {m.organization_id: m for m in await db.scalars(select(Membership).where(Membership.user_id == user.id))}
    if DEFAULT_ORG_ID in memberships:
        return DEFAULT_ORG_ID
    if user.last_organization_id in memberships:
        return user.last_organization_id
    oldest = sorted(memberships.values(), key=lambda m: m.created_at)
    return oldest[0].organization_id if oldest else None


# --- API -----------------------------------------------------------------------------------------------------

class OrganizationView(BaseModel):
    id: UUID
    name: str
    role: str


class Me(BaseModel):
    user: dict
    organization: OrganizationView | None
    organizations: list[OrganizationView]


async def me_view(db, context_user_id: UUID, active: UUID | None) -> Me:
    user = await db.get(User, context_user_id)
    rows = (await db.execute(select(Organization, Membership.role).join(
        Membership, Membership.organization_id == Organization.id).where(Membership.user_id == user.id)
        .order_by(Organization.name, Organization.id))).all()
    views = [OrganizationView(id=o.id, name=o.name, role=role) for o, role in rows]
    return Me(user={"id": str(user.id), "email": user.email, "name": user.name},
              organization=next((v for v in views if v.id == active), None), organizations=views)


@router.get("/me")
async def me(request: Request, context: Context = Depends(signed_in)) -> Me:
    async with sessions(request)() as db:
        return await me_view(db, context.user_id, context.organization_id)


@router.post("/local-demo")
async def local_demo(request: Request, response: Response) -> Me:
    """Opt-in loopback-only session for the existing business; normal auth stays intact."""
    from ipaddress import ip_address

    try:
        remote = ip_address(client_ip(request)).is_loopback
    except ValueError:
        remote = False
    if (os.getenv("CALLPILOT_LOCAL_DEMO") != "1" or os.getenv("CALLPILOT_ENV", "") not in {"local", "development"}
            or not remote or request.url.hostname not in {"localhost", "127.0.0.1", "::1"}
            or any(request.headers.get(name) for name in ("forwarded", "x-forwarded-for", "x-real-ip"))):
        raise HTTPException(404, "Not found.")
    check_origin(request)
    limiter.check(f"local-demo:{client_ip(request)}", 10)
    async with sessions(request).begin() as db:
        owner = await db.scalar(select(User).join(Membership, Membership.user_id == User.id).where(
            Membership.organization_id == DEFAULT_ORG_ID, Membership.role == "owner", User.disabled_at.is_(None)
        ).order_by(Membership.created_at, User.id).limit(1))
        if owner is None:
            raise HTTPException(404, "The local business owner is unavailable.")
        await start_session(db, request, response, owner, DEFAULT_ORG_ID)
        await db.flush()
        return await me_view(db, owner.id, DEFAULT_ORG_ID)


class Credentials(BaseModel):
    email: Email
    password: Password


@router.post("/login")
async def login(request: Request, response: Response, payload: Credentials) -> Me:
    check_origin(request)
    limiter.check(f"login-ip:{client_ip(request)}", 20)
    try:
        email = normalize_email(payload.email)
    except ValueError:
        raise HTTPException(401, "The email or password is incorrect.") from None
    limiter.check(f"login-email:{email}", 10)
    failure = None
    async with sessions(request).begin() as db:
        user = await db.scalar(select(User).where(func.lower(User.email) == email).with_for_update())
        valid = await asyncio.to_thread(verify_password, payload.password, user.password_hash if user else dummy_hash())
        if user is None or user.disabled_at is not None:
            failure = HTTPException(401, "The email or password is incorrect.")
        elif user.locked_until and user.locked_until > now():
            failure = HTTPException(429, "Too many attempts. Try again later.")
        elif not valid:
            user.failed_logins += 1  # committed with this block; the error is raised after it
            if user.failed_logins >= LOCK_AFTER:
                user.failed_logins, user.locked_until = 0, now() + LOCK_FOR
            failure = HTTPException(401, "The email or password is incorrect.")
        else:
            user.failed_logins, user.locked_until = 0, None
            organization_id = await first_organization(db, user)
            await start_session(db, request, response, user, organization_id)
            await db.flush()
            result = await me_view(db, user.id, organization_id)
    if failure is not None:
        raise failure
    return result


@router.post("/logout")
async def logout(request: Request, response: Response):
    check_origin(request)
    token = request.cookies.get(COOKIE, "")
    if token:
        async with sessions(request).begin() as db:
            await db.execute(update(UserSession).where(UserSession.token_hash == digest(token),
                                                       UserSession.revoked_at.is_(None)).values(revoked_at=now()))
    response.delete_cookie(COOKIE, path="/api")
    return {"signedIn": False}


class Signup(BaseModel):
    name: Name = ""
    email: Email
    password: Password
    organization_name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]


def signups_open() -> bool:
    return os.getenv("CALLPILOT_SIGNUP", "open").lower() == "open"


@router.post("/signup", status_code=201)
async def signup(request: Request, response: Response, payload: Signup) -> Me:
    check_origin(request)
    if not signups_open():
        raise HTTPException(403, "New accounts are by invitation only.")
    limiter.check(f"signup-ip:{client_ip(request)}", 5)
    try:
        email = normalize_email(payload.email)
    except ValueError as error:
        raise HTTPException(422, str(error)) from None
    if problem := password_problem(payload.password, email):
        raise HTTPException(422, problem)
    password_hash = await asyncio.to_thread(hash_password, payload.password)
    async with sessions(request).begin() as db:
        user = User(email=email, name=payload.name, password_hash=password_hash)
        organization = Organization(name=payload.organization_name)
        db.add_all([user, organization])
        try:
            async with db.begin_nested():
                await db.flush()
        except IntegrityError:
            raise HTTPException(409, "An account with this email already exists. Sign in instead.") from None
        db.add(Membership(organization_id=organization.id, user_id=user.id, role="owner"))
        await start_session(db, request, response, user, organization.id)
        await db.flush()
        return await me_view(db, user.id, organization.id)


class Switch(BaseModel):
    organization_id: UUID


@router.post("/organization")
async def switch(request: Request, payload: Switch, context: Context = Depends(signed_in)) -> Me:
    """Change the active organization of this session. Membership is required."""
    async with sessions(request).begin() as db:
        if await db.get(Membership, (payload.organization_id, context.user_id)) is None:
            raise HTTPException(404, "Organization not found.")
        session = await db.get(UserSession, context.session_id, with_for_update=True)
        session.organization_id = payload.organization_id
        (await db.get(User, context.user_id)).last_organization_id = payload.organization_id
        await db.flush()
        return await me_view(db, context.user_id, payload.organization_id)


class PasswordChange(BaseModel):
    current_password: Password
    new_password: Password


@router.post("/password/change")
async def change_password(request: Request, payload: PasswordChange, context: Context = Depends(signed_in)):
    limiter.check(f"change:{context.user_id}", 10)
    async with sessions(request).begin() as db:
        user = await db.get(User, context.user_id, with_for_update=True)
        if not await asyncio.to_thread(verify_password, payload.current_password, user.password_hash):
            raise HTTPException(403, "The current password is incorrect.")
        if problem := password_problem(payload.new_password, user.email):
            raise HTTPException(422, problem)
        user.password_hash = await asyncio.to_thread(hash_password, payload.new_password)
        user.password_changed_at = now()
        await revoke_sessions(db, user.id, keep=context.session_id)  # sign out every other browser
    return {"status": "changed"}


class Forgot(BaseModel):
    email: Email


@router.post("/password/forgot", status_code=202)
async def forgot_password(request: Request, payload: Forgot):
    """Always 202, whether or not the account exists. The reset link goes to the local mail outbox."""
    check_origin(request)
    limiter.check(f"forgot-ip:{client_ip(request)}", 5)
    try:
        email = normalize_email(payload.email)
    except ValueError:
        return {"status": "sent"}
    limiter.check(f"forgot-email:{email}", 3, window=3600)
    async with sessions(request).begin() as db:
        user = await db.scalar(select(User).where(func.lower(User.email) == email))
        if user is None or user.disabled_at is not None:
            return {"status": "sent"}
        token = secrets.token_urlsafe(32)
        db.add(PasswordReset(user_id=user.id, token_hash=digest(token), expires_at=now() + RESET_TTL))
        deliver(user.email, "Reset your CallPilot password",
                "Someone asked to reset the password for this CallPilot account.\n\n"
                f"Open this link within 30 minutes to choose a new password:\n{ORIGIN}/reset-password#token={token}\n\n"
                "If this was not you, ignore this message. Your password has not changed.\n")
    return {"status": "sent"}


class Reset(BaseModel):
    token: Annotated[str, StringConstraints(min_length=20, max_length=200)]
    password: Password


@router.post("/password/reset")
async def reset_password(request: Request, payload: Reset):
    check_origin(request)
    limiter.check(f"reset-ip:{client_ip(request)}", 10)
    async with sessions(request).begin() as db:
        query = select(PasswordReset).where(PasswordReset.token_hash == digest(payload.token))
        user_id = await db.scalar(query.with_only_columns(PasswordReset.user_id))
        user = await db.get(User, user_id, with_for_update=True) if user_id is not None else None
        reset = await db.scalar(query.with_for_update()) if user is not None else None
        if reset is None or reset.used_at is not None or reset.expires_at <= now():
            raise HTTPException(400, "This reset link is invalid or has expired. Request a new one.")
        if problem := password_problem(payload.password, user.email):
            raise HTTPException(422, problem)
        user.password_hash = await asyncio.to_thread(hash_password, payload.password)
        user.password_changed_at, user.failed_logins, user.locked_until = now(), 0, None
        reset.used_at = now()
        # Any other outstanding links for this account stop working, and every session is signed out.
        await db.execute(update(PasswordReset).where(PasswordReset.user_id == user.id, PasswordReset.used_at.is_(None))
                         .values(used_at=now()))
        await revoke_sessions(db, user.id)
    return {"status": "reset"}


# --- Invitations (accepting) ---------------------------------------------------------------------------------

class InvitationToken(BaseModel):
    token: Annotated[str, StringConstraints(min_length=20, max_length=200)]


async def open_invitation(db, token: str, lock=False) -> Invitation:
    query = select(Invitation).where(Invitation.token_hash == digest(token))
    invitation = await db.scalar(query.with_for_update() if lock else query)
    if invitation is None or invitation.accepted_at or invitation.revoked_at or invitation.expires_at <= now():
        raise HTTPException(400, "This invitation is invalid or has expired. Ask for a new one.")
    return invitation


@router.post("/invitations/preview")
async def preview_invitation(request: Request, payload: InvitationToken):
    check_origin(request)
    limiter.check(f"invite-ip:{client_ip(request)}", 20)
    async with sessions(request)() as db:
        invitation = await open_invitation(db, payload.token)
        organization = await db.get(Organization, invitation.organization_id)
        exists = await db.scalar(select(User.id).where(func.lower(User.email) == invitation.email.lower()))
        return {"organization_name": organization.name, "email": invitation.email, "role": invitation.role,
                "account_exists": exists is not None}


class Accept(InvitationToken):
    name: Name = ""
    password: Password | None = None


@router.post("/invitations/accept")
async def accept_invitation(request: Request, response: Response, payload: Accept) -> Me:
    """Join the inviting organization. An existing account must be signed in as the invited email; a new account
    is created with the given password (the emailed link proves control of the address)."""
    check_origin(request)
    limiter.check(f"invite-ip:{client_ip(request)}", 20)
    try:
        context = await authenticate(request)
    except HTTPException:
        context = None
    async with sessions(request).begin() as db:
        invitation = await open_invitation(db, payload.token, lock=True)
        email = invitation.email.lower()
        user = await db.scalar(select(User).where(func.lower(User.email) == email))
        if user is not None:
            if context is None or context.user_id != user.id:
                raise HTTPException(409, "Sign in as the invited email address to accept this invitation.")
        else:
            if context is not None:
                raise HTTPException(409, "This invitation is for a different email address. Sign out first.")
            problem = password_problem(payload.password, email) if payload.password else "Choose a password."
            if problem:
                raise HTTPException(422, problem)
            user = User(email=email, name=payload.name, password_hash=await asyncio.to_thread(hash_password, payload.password))
            db.add(user)
            await db.flush()
        if await db.get(Membership, (invitation.organization_id, user.id)) is None:
            db.add(Membership(organization_id=invitation.organization_id, user_id=user.id, role=invitation.role))
        invitation.accepted_at = now()
        from .organizations import audit  # deferred: organizations imports this module
        await audit(db, invitation.organization_id, user.id, "invitation.accepted", email, {"role": invitation.role})
        if context is None:
            await start_session(db, request, response, user, invitation.organization_id)
        else:
            session = await db.get(UserSession, context.session_id, with_for_update=True)
            session.organization_id = user.last_organization_id = invitation.organization_id
        await db.flush()
        return await me_view(db, user.id, invitation.organization_id)
