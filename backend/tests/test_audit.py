"""Functional audit regressions: contacts, Teler campaign workflow, call outcomes and Teler config.

No carrier request is made: the private gateway is mocked at the HTTP boundary the worker uses.
"""
from datetime import timedelta
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

from backend.app.agents import snapshot
from backend.app.call_sessions import save_call
from backend.app.database import now, open_database
from backend.app.lifecycle import close_call
from backend.app.models import ALEX_ID, DEFAULT_ORG_ID, Transcript
from backend.app.outbound import process_outbound
from backend.app.teler_voice import telephone_test_config
from backend.tests.support import sign_in
from backend.tests.test_tenancy import TenancyBase, run_db

CONFIGURED = "+919000000077"


class ContactAndCampaignAudit(TenancyBase):
    def setUp(self):
        super().setUp()
        self.browser = self.client()
        sign_in(self.browser, "owner@audit.test", organization_id=DEFAULT_ORG_ID)

    def add(self, phone, name="Person", eligible=True):
        row = self.browser.post("/api/sandbox/contacts", json={"phone": phone, "name": name}).raise_for_status().json()
        if eligible:
            for action in ("confirm", "consent"):
                self.browser.post(f"/api/sandbox/contacts/{row['id']}/{action}", json={"enabled": True}).raise_for_status()
        return row["id"]

    def test_configured_number_import_is_idempotent_unverified_and_never_infers_consent(self):
        with patch.dict("os.environ", {"TELER_TO_NUMBER": CONFIGURED}):
            caps = self.browser.get("/api/sandbox/capabilities").json()
            self.assertFalse(caps["configured_destination_imported"])
            self.assertNotIn(CONFIGURED, str(caps))  # only a masked form is exposed
            first = self.browser.post("/api/sandbox/contacts/import-configured").raise_for_status().json()
            again = self.browser.post("/api/sandbox/contacts/import-configured").raise_for_status().json()
            self.assertTrue(first["created"])
            self.assertFalse(again["created"])
            self.assertEqual(first["contact"]["id"], again["contact"]["id"])
            contact = first["contact"]
            self.assertEqual(contact["name"], "Personal test number")
            self.assertEqual((contact["verification_source"], contact["consent"], contact["eligible"]),
                             ("unverified", False, False))
            self.assertTrue(contact["configured"])
            caps = self.browser.get("/api/sandbox/capabilities").json()
            self.assertTrue(caps["configured_destination_imported"])
            self.assertEqual((caps["contacts"], caps["eligible_destinations"]), (1, 0))
        with patch.dict("os.environ", {"TELER_TO_NUMBER": ""}):
            self.assertEqual(self.browser.post("/api/sandbox/contacts/import-configured").status_code, 404)

    def test_contact_rename_delete_and_campaign_history_protection(self):
        unused = self.add("+919000000081", eligible=False)
        used = self.add("+919000000082")
        renamed = self.browser.patch(f"/api/sandbox/contacts/{unused}", json={"name": "Renamed"}).raise_for_status()
        self.assertEqual(renamed.json()["name"], "Renamed")
        self.browser.post("/api/sandbox/campaigns", json={
            "name": "History", "agent_id": str(ALEX_ID), "destination_ids": [used], "transport": "mock",
        }).raise_for_status()
        self.assertEqual(self.browser.delete(f"/api/sandbox/contacts/{used}").status_code, 409)
        self.assertEqual(self.browser.delete(f"/api/sandbox/contacts/{unused}").status_code, 200)
        self.assertEqual([row["id"] for row in self.browser.get("/api/sandbox/contacts").json()], [used])
        caps = self.browser.get("/api/sandbox/capabilities").json()
        self.assertEqual((caps["contacts"], caps["eligible_destinations"]), (1, 1))

    def test_start_calling_drives_the_teler_gateway_once_and_records_provider_confirmation(self):
        first, second = self.add("+919000000091"), self.add("+919000000092")
        campaign = self.browser.post("/api/sandbox/campaigns", json={
            "name": "Teler", "agent_id": str(ALEX_ID), "destination_ids": [first, second], "max_calls": 2,
        }).raise_for_status().json()
        self.assertEqual(campaign["transport"], "teler")
        targets = [UUID(t["id"]) for t in campaign["targets"]]
        local = {}

        async def gateway(method, path, payload=None):
            # Stand-in for the private gateway; it creates the local call row exactly as the real one does.
            if path == "/api/internal/teler/start":
                engine, factory = open_database()
                try:
                    async with factory.begin() as db:
                        config = await snapshot(db, ALEX_ID, organization_id=DEFAULT_ORG_ID)
                        call, _ = await save_call(db, DEFAULT_ORG_ID, ALEX_ID, config,
                                                  "callpilot-sip-voice-teler-" + uuid4().hex, "caller-teler-" + uuid4().hex, False)
                        local[payload["target_id"]] = call.id
                finally:
                    await engine.dispose()
                return {"status": "accepted", "call_id": "provider-" + payload["target_id"][:8],
                        "local_call_id": str(local[payload["target_id"]])}
            if path == "/api/internal/teler/current":
                target = next(iter(local))
                return {"target_id": target, "state": "call.completed", "media_claimed": True, "media_closed": True,
                        "reason": "normal", "local_call_id": str(local[target])}
            return {"released": True}

        env = {"CALLPILOT_TELER_ENABLED": "1"}
        with patch.dict("os.environ", env), patch("backend.app.sandbox.require_sandbox_key"), \
                patch("backend.app.sandbox_worker.require_sandbox_key"), \
                patch("backend.app.sandbox_worker.is_test_environment", return_value=False), \
                patch("backend.app.sandbox_worker.gateway", new_callable=AsyncMock, side_effect=gateway) as sent:
            # Nothing is dialled before Start Calling.
            run_db(process_outbound)
            sent.assert_not_awaited()
            self.browser.post(f"/api/sandbox/campaigns/{campaign['id']}/start").raise_for_status()
            run_db(process_outbound)  # claim and initiate the first target only
            starts = [c for c in sent.await_args_list if c.args[1] == "/api/internal/teler/start"]
            self.assertEqual([c.args[2]["target_id"] for c in starts], [str(targets[0])])
            run_db(process_outbound)  # provider reports completion; slot is released and the target settled
            after = next(c for c in self.browser.get("/api/sandbox/campaigns").json() if c["id"] == campaign["id"])
            self.assertEqual([t["status"] for t in after["targets"]], ["completed", "queued"])
            self.assertEqual(after["targets"][0]["call_id"], str(local[str(targets[0])]))
            # Pause holds the second destination; nothing new is initiated while paused.
            self.browser.post(f"/api/sandbox/campaigns/{campaign['id']}/pause").raise_for_status()
            local.clear()
            run_db(process_outbound)
            self.assertEqual(len([c for c in sent.await_args_list if c.args[1] == "/api/internal/teler/start"]), 1)
        contacts = {row["id"]: row for row in self.browser.get("/api/sandbox/contacts").json()}
        self.assertEqual(contacts[first]["verification_source"], "provider")
        self.assertEqual(contacts[first]["campaign_calls"], 1)
        self.assertEqual(contacts[second]["verification_source"], "manual")


class CallOutcomeAudit(TenancyBase):
    def test_connected_calls_without_dialogue_are_not_counted_as_ai_conversations(self):
        browser = self.client()
        sign_in(browser, "owner@outcomes.test", organization_id=DEFAULT_ORG_ID)
        before = browser.get("/api/dashboard/overview").json()

        async def seed(factory):
            ids = {}
            async with factory.begin() as db:
                config = await snapshot(db, ALEX_ID, organization_id=DEFAULT_ORG_ID)
                for key, room, lines, status in (
                        ("ai", "callpilot-sip-voice-teler-a", [("agent", "Hello"), ("caller", "Hi")], "completed"),
                        ("silent", "callpilot-sip-voice-teler-b", [], "completed"),
                        ("one_sided", "callpilot-browser-c", [("agent", "Hello")], "completed"),
                        ("failed", "callpilot-browser-d", [("agent", "Hello"), ("caller", "Hi")], "failed")):
                    call, _ = await save_call(db, DEFAULT_ORG_ID, ALEX_ID, config, room + uuid4().hex,
                                              "caller-" + uuid4().hex, False)
                    call.started_at = now() - timedelta(seconds=30)
                    for number, (speaker, text) in enumerate(lines, 1):
                        db.add(Transcript(call_id=call.id, event_id=f"e{number}", speaker=speaker, content=text,
                                          timestamp=now(), sequence_number=number, is_final=True))
                    await close_call(db, call, status, "test")
                    ids[key] = str(call.id)
            return ids
        ids = run_db(seed)
        rows = {row["id"]: row for row in browser.get("/api/calls", params={"page_size": 100}).json()["items"]}
        self.assertEqual({k: rows[v]["outcome"] for k, v in ids.items()},
                         {"ai": "ai_conversation", "silent": "no_conversation", "one_sided": "no_conversation",
                          "failed": "failed"})
        self.assertEqual((rows[ids["ai"]]["channel"], rows[ids["ai"]]["provider"]), ("telephone", "FreJun Teler sandbox"))
        self.assertEqual(rows[ids["one_sided"]]["channel"], "browser")
        filtered = browser.get("/api/calls", params={"outcome": "ai_conversation", "channel": "telephone"}).json()
        self.assertEqual([row["id"] for row in filtered["items"]], [ids["ai"]])
        after = browser.get("/api/dashboard/overview").json()
        self.assertEqual(after["ai_conversations"] - before["ai_conversations"], 1)
        self.assertEqual(after["connected_without_conversation"] - before["connected_without_conversation"], 2)
        self.assertEqual(after["telephone_calls"] - before["telephone_calls"], 2)
        self.assertEqual(after["completed"] - before["completed"], 3)


class TelerConfigAudit(TenancyBase):
    def test_saved_greeting_and_instructions_survive_telephone_configuration(self):
        config = {"name": "Riya", "organization": "Acme", "greeting": "Namaste, this is Riya from Acme.",
                  "system_prompt": "Qualify the lead.", "max_duration_seconds": 900}
        result = telephone_test_config(dict(config))
        self.assertEqual(result["greeting"], config["greeting"])
        self.assertTrue(result["system_prompt"].startswith("Qualify the lead."))
        self.assertLessEqual(result["max_duration_seconds"], 600)
