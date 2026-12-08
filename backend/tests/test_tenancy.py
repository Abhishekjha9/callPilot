"""Phase 5A: accounts, sessions, roles, invitations, metering and cross-tenant isolation."""
import asyncio
import os
import re
import tempfile
import unittest
from email import message_from_bytes
from pathlib import Path
from unittest.mock import patch
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from backend.app.auth import limiter
from backend.app.database import open_database
from backend.app.main import ORIGIN, app
from backend.app.models import (ALEX_ID, DEFAULT_ORG_ID, Appointment, Call, Lead, LeadCall, Recording,
                                 UsageEvent)
from backend.tests.support import TEST_PASSWORD, create_user, reset_test_database, sign_in

PASSWORD = "a-new-synthetic-password-9"
SERVICE = {"Authorization": "Bearer tenancy-service"}


class Browser:
    def __init__(self, root):
        self.root, self.cookies = root, type(root.cookies)()

    def request(self, method, url, **kwargs):
        self.root.cookies = self.cookies
        try:
            return self.root.request(method, url, **kwargs)
        finally:
            self.cookies = type(self.cookies)(self.root.cookies)

    def get(self, url, **kwargs):
        return self.request("GET", url, **kwargs)

    def post(self, url, **kwargs):
        return self.request("POST", url, **kwargs)

    def put(self, url, **kwargs):
        return self.request("PUT", url, **kwargs)

    def delete(self, url, **kwargs):
        return self.request("DELETE", url, **kwargs)

    def patch(self, url, **kwargs):
        return self.request("PATCH", url, **kwargs)


def run_db(work):
    async def runner():
        engine, factory = open_database()
        try:
            return await work(factory)
        finally:
            await engine.dispose()
    return asyncio.run(runner())


@unittest.skipUnless(os.getenv("CALLPILOT_TEST_DATABASE_URL"), "Set a dedicated PostgreSQL test URL.")
class TenancyBase(unittest.TestCase):
    def setUp(self):
        url = reset_test_database()
        limiter.reset()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.mail = Path(folder.name) / "mail"
        env = patch.dict(os.environ, {
            "DATABASE_URL": url, "LIVEKIT_URL": "ws://127.0.0.1:7880", "LIVEKIT_API_KEY": "tenancy-key",
            "LIVEKIT_API_SECRET": "tenancy-secret-with-sufficient-length", "CALLPILOT_SERVICE_KEY": "tenancy-service",
            "RECORDING_DIR": str(Path(folder.name) / "recordings"), "CALLPILOT_MAIL_DIR": str(self.mail)})
        env.start()
        self.addCleanup(env.stop)

    def client(self):
        """A separate browser (own cookie jar) on the one running app, so every request shares one event loop."""
        if not hasattr(self, "root"):
            self.root = TestClient(app)
            self.root.__enter__()
            self.addCleanup(self.root.__exit__, None, None, None)
        return Browser(self.root)

    def signup(self, client, email, organization):
        response = client.post("/api/auth/signup", json={
            "name": "Synthetic", "email": email, "password": PASSWORD, "organization_name": organization})
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()

    def last_link(self, kind):
        newest = sorted(self.mail.glob("*.eml"))[-1]
        body = message_from_bytes(newest.read_bytes()).get_payload(decode=True).decode()
        return re.search(rf"/{kind}#token=([A-Za-z0-9_\-]+)", body).group(1)


class AccountTests(TenancyBase):
    def test_local_demo_opt_in_and_public_block(self):
        create_user("demo-owner@example.test")
        with TestClient(app, base_url="http://localhost:8000", client=("127.0.0.1", 41234)) as local:
            self.assertEqual(local.get("/api/auth/me").status_code, 401)
            with patch.dict(os.environ, {"CALLPILOT_LOCAL_DEMO": "0"}):
                self.assertEqual(local.post("/api/auth/local-demo").status_code, 404)
            with patch.dict(os.environ, {"CALLPILOT_LOCAL_DEMO": "1", "CALLPILOT_ENV": "local"}):
                with TestClient(app, base_url="http://public.example", client=("203.0.113.5", 41234)) as public:
                    self.assertEqual(public.post("/api/auth/local-demo").status_code, 404)
                    self.assertEqual(public.get("/api/agents").status_code, 401)
                response = local.post("/api/auth/local-demo", headers={"origin": ORIGIN})
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()["organization"]["id"], str(DEFAULT_ORG_ID))
                self.assertEqual(local.get("/api/auth/me").status_code, 200)
                self.assertEqual(local.get("/api/agents").status_code, 200)

    def test_signup_login_logout_and_session_cookie(self):
        client = self.client()
        me = self.signup(client, "Founder@Example.test", "Acme Dental")
        self.assertEqual(me["user"]["email"], "founder@example.test")
        self.assertEqual((me["organization"]["name"], me["organization"]["role"]), ("Acme Dental", "owner"))
        cookie = next(c for c in client.cookies.jar if c.name == "callpilot_session")
        self.assertTrue(cookie.has_nonstandard_attr("HttpOnly"))
        self.assertEqual(cookie.path, "/api")
        self.assertEqual(client.get("/api/auth/me").status_code, 200)
        # The database stores only a digest of the session token.
        stored = run_db(lambda f: self._scalar(f, "SELECT token_hash FROM user_sessions"))
        self.assertNotEqual(stored, cookie.value)
        self.assertEqual(client.post("/api/auth/logout").status_code, 200)
        self.assertEqual(client.get("/api/auth/me").status_code, 401)
        # A copied cookie stops working once the session is revoked.
        client.cookies.set("callpilot_session", cookie.value, path="/api")
        self.assertEqual(client.get("/api/auth/me").status_code, 401)
        self.assertEqual(self.client().post("/api/auth/signup", json={
            "email": "founder@example.test", "password": PASSWORD, "organization_name": "Again"}).status_code, 409)

    @staticmethod
    async def _scalar(factory, sql, **params):
        async with factory() as db:
            return await db.scalar(text(sql), params)

    def test_password_rules_wrong_password_and_lockout(self):
        client = self.client()
        weak = client.post("/api/auth/signup", json={"email": "x@example.test", "password": "short",
                                                     "organization_name": "X"})
        self.assertEqual(weak.status_code, 422)
        self.signup(client, "lock@example.test", "Lock Co")
        client.post("/api/auth/logout")
        for _ in range(5):
            self.assertEqual(client.post("/api/auth/login", json={"email": "lock@example.test",
                                                                  "password": "wrong-password-xyz"}).status_code, 401)
        # Locked now, even with the right password; unknown accounts get the same answer as wrong passwords.
        self.assertEqual(client.post("/api/auth/login", json={"email": "lock@example.test", "password": PASSWORD}).status_code, 429)
        self.assertEqual(client.post("/api/auth/login", json={"email": "nobody@example.test", "password": PASSWORD}).status_code, 401)

    def test_login_rate_limit(self):
        with patch.dict(os.environ, {"CALLPILOT_AUTH_RATE_SCALE": "1"}):
            client = self.client()
            codes = [client.post("/api/auth/login", json={"email": f"u{i}@example.test", "password": "x" * 12}).status_code
                     for i in range(21)]
        self.assertEqual(codes[:20], [401] * 20)
        self.assertEqual(codes[20], 429)

    def test_password_reset_is_single_use_and_signs_out_everywhere(self):
        first, second = self.client(), self.client()
        self.signup(first, "reset@example.test", "Reset Co")
        self.assertEqual(second.post("/api/auth/login", json={"email": "reset@example.test", "password": PASSWORD}).status_code, 200)
        anonymous = self.client()
        self.assertEqual(anonymous.post("/api/auth/password/forgot", json={"email": "unknown@example.test"}).status_code, 202)
        self.assertEqual(list(self.mail.glob("*.eml")), [])  # nothing is sent for unknown accounts
        self.assertEqual(anonymous.post("/api/auth/password/forgot", json={"email": "reset@example.test"}).status_code, 202)
        token = self.last_link("reset-password")
        self.assertEqual(anonymous.post("/api/auth/password/reset", json={"token": token, "password": "tiny"}).status_code, 422)
        new = "a-brand-new-password-42"
        self.assertEqual(anonymous.post("/api/auth/password/reset", json={"token": token, "password": new}).status_code, 200)
        self.assertEqual(anonymous.post("/api/auth/password/reset", json={"token": token, "password": new}).status_code, 400)
        self.assertEqual(first.get("/api/auth/me").status_code, 401)
        self.assertEqual(second.get("/api/auth/me").status_code, 401)
        self.assertEqual(anonymous.post("/api/auth/login", json={"email": "reset@example.test", "password": PASSWORD}).status_code, 401)
        self.assertEqual(anonymous.post("/api/auth/login", json={"email": "reset@example.test", "password": new}).status_code, 200)

    def test_password_change_keeps_this_session_only(self):
        first, second = self.client(), self.client()
        self.signup(first, "change@example.test", "Change Co")
        second.post("/api/auth/login", json={"email": "change@example.test", "password": PASSWORD}).raise_for_status()
        self.assertEqual(first.post("/api/auth/password/change", json={
            "current_password": "wrong-password-xyz", "new_password": "another-password-77"}).status_code, 403)
        self.assertEqual(first.post("/api/auth/password/change", json={
            "current_password": PASSWORD, "new_password": "another-password-77"}).status_code, 200)
        self.assertEqual(first.get("/api/auth/me").status_code, 200)
        self.assertEqual(second.get("/api/auth/me").status_code, 401)

    def test_cookie_writes_require_the_dashboard_origin(self):
        client = self.client()
        self.signup(client, "origin@example.test", "Origin Co")
        self.assertEqual(client.post("/api/organizations", json={"name": "Evil"},
                                     headers={"origin": "https://attacker.example"}).status_code, 403)
        self.assertEqual(client.post("/api/organizations", json={"name": "Fine"}, headers={"origin": ORIGIN}).status_code, 201)


class MembershipTests(TenancyBase):
    def test_invitation_roles_and_last_owner(self):
        owner = self.client()
        organization = self.signup(owner, "owner@acme.test", "Acme")["organization"]["id"]
        invite = owner.post("/api/organization/invitations", json={"email": "Admin@Acme.test", "role": "admin"})
        self.assertEqual(invite.status_code, 201, invite.text)
        token = self.last_link("invite")
        newcomer = self.client()
        preview = newcomer.post("/api/auth/invitations/preview", json={"token": token}).json()
        self.assertEqual((preview["organization_name"], preview["role"], preview["account_exists"]), ("Acme", "admin", False))
        joined = newcomer.post("/api/auth/invitations/accept", json={"token": token, "name": "Ada", "password": PASSWORD})
        self.assertEqual(joined.status_code, 200, joined.text)
        self.assertEqual(joined.json()["organization"]["role"], "admin")
        self.assertEqual(newcomer.post("/api/auth/invitations/accept", json={"token": token, "password": PASSWORD}).status_code, 400)

        # Admins invite members and admins, but never owners, and cannot change owners.
        self.assertEqual(newcomer.post("/api/organization/invitations", json={"email": "o@acme.test", "role": "owner"}).status_code, 403)
        newcomer.post("/api/organization/invitations", json={"email": "member@acme.test", "role": "member"}).raise_for_status()
        member = self.client()
        member.post("/api/auth/invitations/accept", json={"token": self.last_link("invite"), "password": PASSWORD}).raise_for_status()
        members = {m["email"]: m for m in owner.get("/api/organization/members").json()}
        owner_id, admin_id, member_id = (members[e]["user_id"] for e in ("owner@acme.test", "admin@acme.test", "member@acme.test"))
        self.assertEqual(newcomer.put(f"/api/organization/members/{owner_id}", json={"role": "member"}).status_code, 403)
        self.assertEqual(newcomer.put(f"/api/organization/members/{member_id}", json={"role": "owner"}).status_code, 403)
        # Members cannot manage anyone or configure the organization.
        self.assertEqual(member.post("/api/organization/invitations", json={"email": "z@acme.test"}).status_code, 403)
        self.assertEqual(member.delete(f"/api/organization/members/{admin_id}").status_code, 403)
        self.assertEqual(member.post("/api/agents", json={}).status_code, 403)
        self.assertEqual(member.get("/api/integrations").status_code, 403)
        self.assertEqual(member.get("/api/calls").status_code, 200)
        # The only owner cannot leave or be demoted; after promoting another owner they can.
        self.assertEqual(owner.put(f"/api/organization/members/{owner_id}", json={"role": "admin"}).status_code, 409)
        self.assertEqual(owner.delete(f"/api/organization/members/{owner_id}").status_code, 409)
        owner.put(f"/api/organization/members/{admin_id}", json={"role": "owner"}).raise_for_status()
        self.assertEqual(owner.put(f"/api/organization/members/{owner_id}", json={"role": "member"}).status_code, 200)
        # Removing a member takes effect on their very next request.
        self.assertEqual(newcomer.delete(f"/api/organization/members/{member_id}").status_code, 200)
        self.assertEqual(member.get("/api/calls").status_code, 409)
        self.assertIsNone(member.get("/api/auth/me").json()["organization"])
        actions = [entry["action"] for entry in newcomer.get("/api/organization/audit").json()]
        self.assertIn("member.removed", actions)
        self.assertIn("invitation.accepted", actions)
        self.assertEqual(UUID(organization), UUID(newcomer.get("/api/organization").json()["id"]))

    def test_existing_account_must_sign_in_to_accept(self):
        acme, globex = self.client(), self.client()
        self.signup(acme, "boss@acme.test", "Acme")
        self.signup(globex, "pat@globex.test", "Globex")
        acme.post("/api/organization/invitations", json={"email": "pat@globex.test"}).raise_for_status()
        token = self.last_link("invite")
        anonymous = self.client()
        self.assertEqual(anonymous.post("/api/auth/invitations/accept", json={"token": token, "password": PASSWORD}).status_code, 409)
        self.assertEqual(acme.post("/api/auth/invitations/accept", json={"token": token}).status_code, 409)  # wrong user
        joined = globex.post("/api/auth/invitations/accept", json={"token": token}).json()
        self.assertEqual(sorted(o["name"] for o in joined["organizations"]), ["Acme", "Globex"])
        self.assertEqual(joined["organization"]["name"], "Acme")

    def test_switching_requires_membership_and_ignores_client_org_ids(self):
        acme, globex = self.client(), self.client()
        acme_org = self.signup(acme, "a@acme.test", "Acme")["organization"]["id"]
        globex_org = self.signup(globex, "g@globex.test", "Globex")["organization"]["id"]
        self.assertEqual(acme.post("/api/auth/organization", json={"organization_id": globex_org}).status_code, 404)
        acme.post("/api/agents", json=agent_body("Acme agent")).raise_for_status()
        # Organization ids in query strings, headers or bodies never select the tenant.
        for response in (globex.get("/api/agents", params={"organization_id": acme_org}),
                         globex.get("/api/agents", headers={"X-Organization-Id": acme_org})):
            self.assertEqual(response.json(), [])
        created = globex.post("/api/agents", json=agent_body("Globex agent") | {"organization_id": acme_org})
        self.assertIn(created.status_code, (201, 422))
        self.assertEqual([a["name"] for a in acme.get("/api/agents").json()], ["Acme agent"])

        second = acme.post("/api/organizations", json={"name": "Acme Two"}).json()
        self.assertEqual(second["organization"]["name"], "Acme Two")
        self.assertEqual(acme.post("/api/agents", headers={"X-CallPilot-Organization": acme_org},
                                   json=agent_body("Stale tab")).status_code, 409)
        self.assertEqual(acme.get("/api/agents").json(), [])
        acme.post("/api/auth/organization", json={"organization_id": acme_org}).raise_for_status()
        self.assertEqual(len(acme.get("/api/agents").json()), 1)


def agent_body(name, **extra):
    return {"name": name, "organization": "Synthetic Business", "system_prompt": "Help callers briefly.",
            "greeting": "Hello.", "voice": "en_US-lessac-medium"} | extra


class IsolationTests(TenancyBase):
    """Organization B must not read, change or link to anything that belongs to organization A."""

    def setUp(self):
        super().setUp()
        self.a, self.b = self.client(), self.client()
        self.org_a = UUID(self.signup(self.a, "owner@a.test", "Tenant A")["organization"]["id"])
        self.org_b = UUID(self.signup(self.b, "owner@b.test", "Tenant B")["organization"]["id"])
        # Tenant A: agent with scheduling, knowledge, integration, a call with a recording, a lead and an appointment.
        self.source = self.a.post("/api/knowledge", params={"name": "A secrets", "filename": "a.txt"},
                                  content=b"Tenant A private onboarding phrase zebra.").json()["id"]
        self.agent = self.a.post("/api/agents", json=agent_body("A agent", knowledge_ids=[self.source], tools=[
            "check_availability", "propose_appointment", "confirm_appointment", "capture_lead"])).json()["id"]
        self.a.put(f"/api/agents/{self.agent}/scheduling", json={
            "timezone": "UTC", "duration_minutes": 30, "min_notice_minutes": 0, "horizon_days": 30,
            "pending_ttl_seconds": 120, "exceptions": [],
            "rules": [{"weekday": d, "start_time": "09:00", "end_time": "17:00"} for d in range(7)]}).raise_for_status()
        self.integration = self.a.post("/api/integrations", json={
            "name": "A hook", "url": "http://127.0.0.1:9/a", "events": ["call.ended", "lead.captured"]}).json()["id"]
        session = self.a.post("/api/livekit/token", json={"agent_id": self.agent, "recording_consent": True}).json()
        self.call = session["callId"]
        upload = self.a.put(f"/api/calls/{self.call}/recording", content=b"\x1aE\xdf\xa3tenant-a-audio", headers={
            "Authorization": "Bearer " + session["recordingToken"], "Content-Type": "audio/webm", "X-Recording-Duration": "3"})
        self.assertEqual(upload.status_code, 200, upload.text)
        self.room = run_db(lambda f: self._room(f))

        async def seed(factory):
            async with factory.begin() as db:
                call = await db.get(Call, UUID(self.call))
                lead = Lead(organization_id=self.org_a, agent_id=call.agent_id, name="Private Person")
                db.add(lead)
                await db.flush()
                db.add(LeadCall(organization_id=self.org_a, call_id=call.id, lead_id=lead.id))
                from datetime import timedelta
                from backend.app.database import now
                start = (now() + timedelta(days=2)).replace(hour=10, minute=0, second=0, microsecond=0)
                appointment = Appointment(organization_id=self.org_a, agent_id=call.agent_id, call_id=call.id,
                                          lead_id=lead.id, starts_at=start, ends_at=start + timedelta(minutes=30),
                                          timezone="UTC", idempotency_key="reschedule:shared-client-key")
                db.add(appointment)
                await db.flush()
                return str(lead.id), str(appointment.id)
        self.lead, self.appointment = run_db(seed)
        # Tenant B has its own agent and integration.
        self.b_agent = self.b.post("/api/agents", json=agent_body("B agent")).json()["id"]
        self.b_integration = self.b.post("/api/integrations", json={
            "name": "B hook", "url": "http://127.0.0.1:9/b", "events": ["call.ended", "lead.captured"]}).json()["id"]

    async def _room(self, factory):
        async with factory() as db:
            return (await db.get(Call, UUID(self.call))).livekit_room_name

    def test_reads_of_another_tenant_are_not_found(self):
        b = self.b
        for path in (f"/api/agents/{self.agent}", f"/api/agents/{self.agent}/scheduling",
                     f"/api/agents/{self.agent}/availability?date=2030-01-01", f"/api/knowledge/{self.source}",
                     f"/api/calls/{self.call}", f"/api/calls/{self.call}/transcript", f"/api/calls/{self.call}/summary",
                     f"/api/calls/{self.call}/tools", f"/api/calls/{self.call}/recording",
                     f"/api/calls/{self.call}/recording/download", f"/api/leads/{self.lead}",
                     f"/api/leads/{self.lead}/calls", f"/api/appointments/{self.appointment}"):
            self.assertEqual(b.get(path).status_code, 404, path)
        self.assertEqual(self.a.get(f"/api/calls/{self.call}/recording").status_code, 200)
        # Lists and analytics contain only B's own data.
        self.assertEqual([a["name"] for a in b.get("/api/agents").json()], ["B agent"])
        self.assertEqual(b.get("/api/knowledge").json(), [])
        self.assertEqual(b.get("/api/calls").json()["total"], 0)
        self.assertEqual(b.get("/api/leads").json()["total"], 0)
        self.assertEqual(b.get("/api/appointments?scope=all").json()["total"], 0)
        self.assertEqual([i["name"] for i in b.get("/api/integrations").json()], ["B hook"])
        overview = b.get("/api/dashboard/overview").json()
        self.assertEqual((overview["total"], overview["recent"]), (0, []))
        self.assertEqual(b.get("/api/dashboard/activity").json(), [])
        self.assertEqual(b.get("/api/organization/usage").json()["recording_bytes"], 0)
        self.assertGreater(self.a.get("/api/organization/usage").json()["recording_bytes"], 0)

    def test_writes_to_another_tenant_are_rejected(self):
        b = self.b
        self.assertEqual(b.put(f"/api/agents/{self.agent}", json=agent_body("Hijack")).status_code, 404)
        self.assertEqual(b.post(f"/api/agents/{self.agent}/duplicate").status_code, 404)
        self.assertEqual(b.post(f"/api/agents/{self.agent}/archive").status_code, 404)
        self.assertEqual(b.put(f"/api/agents/{self.agent}/scheduling", json={
            "timezone": "UTC", "duration_minutes": 30, "min_notice_minutes": 0, "horizon_days": 30,
            "pending_ttl_seconds": 120}).status_code, 404)
        self.assertEqual(b.put(f"/api/knowledge/{self.source}", params={"name": "x", "filename": "x.txt"},
                               content=b"overwrite").status_code, 404)
        self.assertEqual(b.put(f"/api/knowledge/{self.source}/agents", json={"agent_ids": [self.b_agent]}).status_code, 404)
        self.assertEqual(b.delete(f"/api/knowledge/{self.source}").status_code, 404)
        # B cannot attach A's knowledge to its own agent, or A's agent to its own knowledge.
        self.assertEqual(b.put(f"/api/agents/{self.b_agent}", json=agent_body("B agent", knowledge_ids=[self.source])).status_code, 422)
        b_source = b.post("/api/knowledge", params={"name": "B doc", "filename": "b.txt"}, content=b"Tenant B text.").json()["id"]
        self.assertEqual(b.put(f"/api/knowledge/{b_source}/agents", json={"agent_ids": [self.agent]}).status_code, 422)
        self.assertEqual(b.put(f"/api/leads/{self.lead}", json={"name": "Changed"}).status_code, 404)
        self.assertEqual(b.post(f"/api/appointments/{self.appointment}/cancel", json={}).status_code, 404)
        self.assertEqual(b.post(f"/api/appointments/{self.appointment}/reschedule", json={
            "date": "2030-01-01", "time": "10:00"}, headers={"Idempotency-Key": "shared-client-key"}).status_code, 404)
        self.assertEqual(b.delete(f"/api/calls/{self.call}/recording").status_code, 404)
        self.assertEqual(b.post(f"/api/calls/{self.call}/summary/retry").status_code, 409)
        for method, path in (("put", f"/api/integrations/{self.integration}"), ("post", f"/api/integrations/{self.integration}/rotate-secrets"),
                             ("post", f"/api/integrations/{self.integration}/test")):
            body = {"name": "x", "url": "http://127.0.0.1:9/x", "events": ["call.ended"]} if method == "put" else None
            self.assertEqual(getattr(b, method)(path, json=body).status_code, 404, path)
        # A's agent cannot be called with B's session, even as a test call.
        self.assertEqual(b.post("/api/livekit/token", json={"agent_id": self.agent, "test": True}).status_code, 404)
        # A's untouched data is still there.
        self.assertEqual(self.a.get(f"/api/agents/{self.agent}").json()["name"], "A agent")
        self.assertEqual(self.a.get(f"/api/appointments/{self.appointment}").json()["status"], "confirmed")

    def test_database_rejects_cross_tenant_links(self):
        async def link(factory):
            async with factory.begin() as db:
                db.add(LeadCall(organization_id=self.org_b, call_id=UUID(self.call),
                                lead_id=(await db.scalar(select(Lead.id).where(Lead.organization_id == self.org_a)))))
        with self.assertRaises(IntegrityError):
            run_db(link)

        async def foreign_call(factory):
            async with factory.begin() as db:
                db.add(Call(organization_id=self.org_b, agent_id=UUID(self.agent), livekit_room_name="x-" + uuid4().hex,
                            participant_identity="y-" + uuid4().hex))
        with self.assertRaises(IntegrityError):
            run_db(foreign_call)

    def test_worker_routes_and_events_stay_in_the_call_tenant(self):
        internal = f"/api/internal/calls/{self.room}"
        # Knowledge search during A's call only sees A's sources.
        b_source = self.b.post("/api/knowledge", params={"name": "B zebra", "filename": "b.txt"},
                               content=b"Tenant B zebra onboarding phrase.").json()["id"]
        found = self.a.post(internal + "/knowledge", headers=SERVICE, json={"query": "zebra onboarding phrase"}).json()
        self.assertEqual([hit["source"] for hit in found], ["A secrets"])
        self.assertTrue(b_source)
        # Ending A's call queues delivery to A's integration only, and meters A's usage only.
        ended = self.a.post(f"/api/internal/calls/{self.room}/events", headers=SERVICE, json={
            "kind": "ended", "timestamp": "2030-01-01T00:00:00Z", "status": "completed"})
        self.assertEqual(ended.status_code, 200, ended.text)
        a_deliveries = self.a.get("/api/integrations/deliveries").json()["items"]
        self.assertEqual({d["integration_id"] for d in a_deliveries}, {self.integration})
        self.assertEqual(self.b.get("/api/integrations/deliveries").json()["total"], 0)

        async def usage(factory):
            async with factory() as db:
                return {row.organization_id for row in await db.scalars(select(UsageEvent))}
        self.assertEqual(run_db(usage), {self.org_a})

    def test_default_line_requires_membership_in_its_organization(self):
        anonymous = self.client()
        self.assertEqual(anonymous.post("/api/livekit/token").status_code, 401)
        self.assertEqual(self.b.post("/api/livekit/token", json={"agent_id": str(ALEX_ID)}).status_code, 404)
        sign_in(anonymous)
        public = anonymous.post("/api/livekit/token", json={"recording_consent": True}).json()

        async def owner(factory):
            async with factory() as db:
                call = await db.get(Call, UUID(public["callId"]))
                recording = await db.scalar(select(Recording).where(Recording.call_id == call.id))
                return call.organization_id, call.agent_id, recording.organization_id
        self.assertEqual(run_db(owner), (DEFAULT_ORG_ID, ALEX_ID, DEFAULT_ORG_ID))
        self.assertEqual(self.b.get(f"/api/calls/{public['callId']}").status_code, 404)
        self.assertEqual(anonymous.get(f"/api/calls/{public['callId']}").status_code, 200)

    def test_per_organization_call_limit(self):
        async def limit(factory):
            async with factory.begin() as db:
                await db.execute(text("UPDATE organizations SET max_concurrent_calls = 1 WHERE id = :id"), {"id": self.org_b})
        run_db(limit)
        self.b.post("/api/livekit/token", json={"agent_id": self.b_agent, "test": True}).raise_for_status()
        self.assertEqual(self.b.post("/api/livekit/token", json={"agent_id": self.b_agent, "test": True}).status_code, 503)
        self.assertEqual(self.a.post("/api/livekit/token", json={"agent_id": self.agent}).status_code, 200)


@unittest.skipUnless(os.getenv("CALLPILOT_TEST_DATABASE_URL"), "Set a dedicated PostgreSQL test URL.")
class MigrationTests(unittest.TestCase):
    """Data that existed before 5a is preserved and lands in the default organization."""

    def test_existing_rows_move_to_the_default_organization(self):
        from alembic import command
        from alembic.config import Config
        url = reset_test_database()
        config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
        with patch.dict(os.environ, {"DATABASE_URL": url}):
            command.downgrade(config, "4e_recording_unavailable")
            try:
                async def legacy(factory):
                    async with factory.begin() as db:
                        await db.execute(text(
                            "INSERT INTO calls (id, agent_id, livekit_room_name, participant_identity, duration_seconds, status, "
                            "recording_status, created_at) VALUES (:id, :agent, 'legacy-room', 'legacy-caller', 42, 'completed', "
                            "'ready', now())"), {"id": CALL, "agent": ALEX_ID})
                        await db.execute(text("INSERT INTO recordings (id, call_id, storage_path, status, duration_seconds, "
                                              "size_bytes, consent_status, created_at) VALUES (:id, :call, 'legacy.webm', "
                                              "'ready', 42, 10, 'granted', now())"), {"id": uuid4(), "call": CALL})
                        await db.execute(text("INSERT INTO transcripts (id, call_id, event_id, speaker, content, timestamp, "
                                              "sequence_number, is_final) VALUES (:id, :call, 'e1', 'caller', 'legacy words', "
                                              "now(), 1, true)"), {"id": uuid4(), "call": CALL})
                        await db.execute(text("INSERT INTO leads (id, agent_id, status, follow_up_required, summary, notes, "
                                              "manually_edited, created_at, updated_at) VALUES (:id, :agent, 'new', false, '', "
                                              "'', false, now(), now())"), {"id": uuid4(), "agent": ALEX_ID})
                with patch.dict(os.environ, {"DATABASE_URL": url}):
                    run_db(legacy)
            finally:
                command.upgrade(config, "head")

        async def check(factory):
            async with factory() as db:
                rows = {}
                for table in ("agents", "calls", "recordings", "leads"):
                    rows[table] = (await db.execute(text(f"SELECT count(*), count(*) FILTER (WHERE organization_id = :o) "
                                                         f"FROM {table}"), {"o": DEFAULT_ORG_ID})).one()
                words = await db.scalar(text("SELECT content FROM transcripts WHERE call_id = :c"), {"c": CALL})
                name = await db.scalar(text("SELECT name FROM organizations WHERE id = :o"), {"o": DEFAULT_ORG_ID})
                return rows, words, name
        with patch.dict(os.environ, {"DATABASE_URL": url}):
            rows, words, name = run_db(check)
        for table, (total, scoped) in rows.items():
            self.assertGreater(total, 0, table)
            self.assertEqual(total, scoped, table)
        self.assertEqual(words, "legacy words")
        self.assertEqual(name, "Vertexx Studio")


CALL = uuid4()


if __name__ == "__main__":
    unittest.main()
