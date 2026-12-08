from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

from aiohttp import ClientSession

from backend.app import sip_outbound
from backend.app.config import Settings
from backend.app.database import now
from backend.app.models import Call
from backend.tests.test_tenancy import TenancyBase, agent_body, run_db


real_provider = sip_outbound.provider


class SipOutboundTests(TenancyBase):
    def setUp(self):
        super().setUp()
        self.client_a = self.client()
        org = self.signup(self.client_a, "sip@a.test", "SIP A")["organization"]["id"]
        self.agent = self.client_a.post("/api/agents", json=agent_body("Phone test")).raise_for_status().json()["id"]
        self.contact = self.client_a.post("/api/outbound/contacts", json={"extension": "4401"}).raise_for_status().json()["id"]
        self.payload = {"contact_id": self.contact, "agent_id": self.agent, "request_id": str(uuid4()),
                        "confirm_real_call": True, "recipient": "+919999000003"}
        env = patch.dict("os.environ", {
            "CALLPILOT_SIP_ENABLED": "1", "CALLPILOT_SIP_ORGANIZATION_ID": org,
            "CALLPILOT_SIP_NETWORK_VERIFIED": "1", "CALLPILOT_MAX_CONCURRENT_CALLS": "1",
            "VOBIZ_SIP_DOMAIN": "fake123.sip.vobiz.ai", "VOBIZ_SIP_USERNAME": "mock",
            "VOBIZ_SIP_PASSWORD": "mock-secret", "VOBIZ_SIP_CALLER_ID": "+919999000001",
            "VOBIZ_SIP_TEST_RECIPIENT": "+919999000002",
        })
        env.start()
        self.addCleanup(env.stop)
        self.provider = MagicMock()
        self.provider.__aenter__.return_value = self.provider
        self.provider.sip.create_sip_outbound_trunk = AsyncMock(return_value=SimpleNamespace(sip_trunk_id="ST_fake"))
        self.provider.sip.create_sip_participant = AsyncMock()
        self.provider.sip.delete_sip_trunk = AsyncMock()
        self.provider.sip.list_sip_outbound_trunk = AsyncMock()
        self.provider.sip.list_outbound_trunk = AsyncMock()
        self.provider.room.create_room = AsyncMock()
        self.provider.room.delete_room = AsyncMock()
        self.provider.agent_dispatch.create_dispatch = AsyncMock()
        transport = patch.object(sip_outbound, "provider", return_value=self.provider)
        transport.start()
        self.addCleanup(transport.stop)
        bridge = patch.object(sip_outbound, "check_bridge", new_callable=AsyncMock)
        bridge.start()
        self.addCleanup(bridge.stop)

    def test_manual_dial_allowlist_duration_idempotency_and_hangup(self):
        denied = self.client_a.post("/api/outbound/sip/start", json={**self.payload, "confirm_real_call": False})
        self.assertEqual(denied.status_code, 422)
        self.provider.sip.create_sip_participant.assert_not_awaited()
        self.assertTrue(self.client_a.get("/api/outbound/sip/readiness").json()["ready"])
        dial = self.client_a.post("/api/outbound/sip/start", json=self.payload).raise_for_status().json()
        request = self.provider.sip.create_sip_participant.await_args.args[0]
        self.assertEqual(request.sip_call_to, "+919999000002")
        self.assertEqual(request.max_call_duration.seconds, 120)
        self.assertTrue(request.wait_until_answered)
        self.provider.agent_dispatch.create_dispatch.assert_awaited_once()
        replay = self.client_a.post("/api/outbound/sip/start", json=self.payload).raise_for_status().json()
        self.assertEqual(replay["call_id"], dial["call_id"])
        self.provider.sip.create_sip_participant.assert_awaited_once()
        self.assertEqual(self.client_a.get("/api/outbound/sip/current").json()["status"], "answered")
        other = self.client()
        self.signup(other, "sip@b.test", "SIP B")
        self.assertEqual(other.get("/api/outbound/sip/calls/" + dial["call_id"]).status_code, 404)
        self.client_a.post("/api/outbound/sip/calls/" + dial["call_id"] + "/hangup").raise_for_status()
        run_db(lambda factory: sip_outbound.reconcile_sip(factory, self.provider))
        self.assertEqual(self.client_a.get("/api/outbound").json()["contacts"][0]["status"], "cancelled")

    def test_busy_is_terminal_without_automatic_retry(self):
        self.provider.sip.create_sip_participant.side_effect = sip_outbound.api.SipCallError(
            "failed_precondition", "busy", status=412, metadata={"sip_status_code": "486"})
        self.client_a.post("/api/outbound/sip/start", json=self.payload).raise_for_status()
        self.assertEqual(self.client_a.get("/api/outbound/sip/current").json()["status"], "busy")
        run_db(lambda factory: sip_outbound.reconcile_sip(factory, self.provider))
        self.assertEqual(self.client_a.get("/api/outbound").json()["contacts"][0]["status"], "failed")
        self.provider.sip.create_sip_participant.assert_awaited_once()
        self.provider.sip.delete_sip_trunk.assert_awaited_once()

    def test_worker_enforces_duration_and_recovers_trunk_cleanup(self):
        self.provider.sip.delete_sip_trunk.side_effect = [TimeoutError(), None]
        dial = self.client_a.post("/api/outbound/sip/start", json=self.payload).raise_for_status().json()
        self.provider.room.get_participant = AsyncMock(return_value=SimpleNamespace(attributes={"sip.callStatus": "active"}))

        async def expire(factory):
            async with factory.begin() as db:
                call = await db.get(Call, UUID(dial["call_id"]))
                call.started_at = now() - timedelta(seconds=121)
            await sip_outbound.reconcile_sip(factory, self.provider)
        run_db(expire)
        self.assertEqual(self.client_a.get("/api/outbound").json()["contacts"][0]["status"], "in_progress")
        run_db(lambda factory: sip_outbound.reconcile_sip(factory, self.provider))

        current = self.client_a.get("/api/outbound/sip/current").json()
        self.assertEqual((current["status"], current["reason"]), ("completed", "sip_duration_limit"))
        self.assertEqual(self.client_a.get("/api/outbound").json()["contacts"][0]["status"], "completed")
        self.assertEqual(self.provider.sip.delete_sip_trunk.await_count, 2)
        self.provider.sip.create_sip_participant.assert_awaited_once()

    def test_provider_errors_are_redacted_and_classified(self):
        for code, reason in (("480", "sip_no_answer"), ("403", "sip_caller_or_credentials_rejected"),
                             ("404", "sip_trunk_domain_or_destination_rejected")):
            error = sip_outbound.api.SipCallError("failed_precondition", "secret detail", status=412,
                                                   metadata={"sip_status_code": code})
            self.assertEqual(sip_outbound.provider_reason(error), reason)

    def cloud_settings(self, country):
        trunk = sip_outbound.api.SIPOutboundTrunkInfo(
            sip_trunk_id="ST_existing", address="test.sip.vobiz.ai",
            destination_country=country, numbers=["+919999000001"])
        self.provider.sip.list_outbound_trunk.return_value = sip_outbound.api.ListSIPOutboundTrunkResponse(
            items=[trunk])
        return (patch.object(self.root.app.state, "livekit", Settings(
                    "wss://project.livekit.cloud", "mock", "mock-secret")),
                patch.dict("os.environ", {"CALLPILOT_SIP_OUTBOUND_TRUNK_ID": "ST_existing"}))

    def test_cloud_reuses_existing_trunk_without_local_bridge_or_trunk_cleanup(self):
        settings, env = self.cloud_settings("in")
        with settings, env, patch.object(sip_outbound, "check_bridge", new_callable=AsyncMock) as bridge:
            self.assertTrue(self.client_a.get("/api/outbound/sip/readiness").json()["ready"])
            dial = self.client_a.post("/api/outbound/sip/start", json=self.payload).raise_for_status().json()
            self.client_a.post("/api/outbound/sip/calls/" + dial["call_id"] + "/hangup").raise_for_status()
            run_db(lambda factory: sip_outbound.reconcile_sip(factory, self.provider, cloud=True))
            bridge.assert_not_awaited()
        self.assertEqual(self.provider.sip.list_outbound_trunk.await_args.args[0].trunk_ids, ["ST_existing"])
        self.assertEqual(self.provider.sip.create_sip_participant.await_args.args[0].sip_trunk_id, "ST_existing")
        self.provider.sip.create_sip_outbound_trunk.assert_not_awaited()
        self.provider.sip.delete_sip_trunk.assert_not_awaited()

    def test_cloud_rejects_missing_or_wrong_destination_country_before_dial(self):
        for country in ("", "US"):
            settings, env = self.cloud_settings(country)
            with self.subTest(country=country), settings, env:
                self.assertFalse(self.client_a.get("/api/outbound/sip/readiness").json()["ready"])
                self.assertEqual(self.client_a.post("/api/outbound/sip/start", json=self.payload).status_code, 503)
        self.provider.sip.create_sip_participant.assert_not_awaited()

    def test_cloud_dial_timeout_is_not_retried_and_reconciliation_preserves_guard(self):
        settings, env = self.cloud_settings("in")
        dial_response = MagicMock()
        dial_response.__aenter__.side_effect = TimeoutError

        def provider(settings, *, failover=True):
            return self.provider if failover else real_provider(settings, failover=False)

        next_contact = self.client_a.post("/api/outbound/contacts", json={"extension": "4402"}).raise_for_status().json()
        with settings, env, patch.object(sip_outbound, "provider", side_effect=provider):
            with patch.object(ClientSession, "post", return_value=dial_response) as post, \
                    patch.object(ClientSession, "get") as get:
                first = self.client_a.post("/api/outbound/sip/start", json=self.payload).raise_for_status().json()
                post.assert_called_once()
                self.assertTrue(post.call_args.args[0].endswith("/CreateSIPParticipant"))
                self.assertIn("X-Livekit-Request-Id", post.call_args.kwargs["headers"])
                get.assert_not_called()
                replay = self.client_a.post("/api/outbound/sip/start", json=self.payload).raise_for_status().json()
                self.assertEqual(replay["call_id"], first["call_id"])
                self.assertEqual((replay["status"], replay["reason"]), ("failed", "sip_provider_unavailable"))
                run_db(lambda factory: sip_outbound.reconcile_sip(factory, self.provider, cloud=True))
                self.assertEqual(self.client_a.get("/api/outbound").json()["contacts"][0]["status"], "failed")
                blocked = self.client_a.post("/api/outbound/sip/start", json={
                    **self.payload, "request_id": str(uuid4()), "contact_id": next_contact["id"]})
                self.assertEqual(blocked.status_code, 409)
                post.assert_called_once()
        self.provider.room.delete_room.assert_awaited()
        self.provider.agent_dispatch.create_dispatch.assert_not_awaited()
        self.provider.sip.delete_sip_trunk.assert_not_awaited()

    def test_disabled_sip_never_reaches_provider(self):
        with patch.dict("os.environ", {"CALLPILOT_SIP_ENABLED": "0"}), \
                patch.object(sip_outbound, "provider") as provider:
            self.assertFalse(self.client_a.get("/api/outbound/sip/readiness").json()["ready"])
            self.assertEqual(self.client_a.post("/api/outbound/sip/start", json=self.payload).status_code, 503)
            provider.assert_not_called()

    def test_network_confirmation_gate(self):
        with patch.dict("os.environ", {"CALLPILOT_SIP_NETWORK_VERIFIED": "0"}):
            self.assertEqual(self.client_a.post("/api/outbound/sip/start", json=self.payload).status_code, 503)
        self.provider.sip.create_sip_participant.assert_not_awaited()
