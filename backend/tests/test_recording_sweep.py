"""Test workers can never remove production recordings, and cleanup is non-destructive and dry-runnable.

"Production" here is a stand-in directory inside a temporary folder (storage_guard.PRODUCTION_RECORDINGS is
patched), so these tests never read or touch the real .callpilot/recordings directory.
"""
import asyncio
import json
import os
import tempfile
import time
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from sqlalchemy import select

from backend.app import storage_guard
from backend.app.database import now, open_database
from backend.app.models import Agent, Call, Recording, StorageClaim
from backend.app.storage_guard import (MARKER, ORPHANS, UnsafeEnvironment, database_identity, enforce_environment,
                                       environment_problems, maintain_recordings)
from backend.tests.support import reset_test_database

SYNTHETIC_AUDIO = b"synthetic audio bytes"


@unittest.skipUnless(os.getenv("CALLPILOT_TEST_DATABASE_URL"), "Set a dedicated PostgreSQL test URL.")
class RecordingIsolationTests(unittest.TestCase):
    def setUp(self):
        self.url = reset_test_database()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        base = Path(directory.name)
        self.production = base / "production" / ".callpilot" / "recordings"
        self.production.mkdir(parents=True)
        self.root = base / "test-recordings"
        self.root.mkdir()
        patches = [
            patch.object(storage_guard, "PRODUCTION_RECORDINGS", self.production.resolve()),
            patch.object(storage_guard, "PRODUCTION_SECRET_FILE", (self.production.parent / "integration-secrets.json").resolve()),
            patch.dict(os.environ, {"DATABASE_URL": self.url, "RECORDING_DIR": str(self.root),
                                    "CALLPILOT_SECRET_FILE": str(base / "test-secrets.json"),
                                    "CALLPILOT_SECRETS_KEY_FILE": str(base / "keys" / "secrets.key")}),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        os.environ.pop("RECORDING_RETENTION_ENABLED", None)
        os.environ.pop("RECORDING_CLEANUP_DRY_RUN", None)

    def file(self, directory, name=None, age_hours=2.0):
        path = directory / (name or f"{uuid4()}.webm")
        path.write_bytes(SYNTHETIC_AUDIO)
        stamp = time.time() - age_hours * 3600
        os.utime(path, (stamp, stamp))
        return path

    def run_async(self, work):
        async def run():
            engine, factory = open_database()
            try:
                return await work(factory)
            finally:
                await engine.dispose()
        return asyncio.run(run())

    def sweep(self, dry_run=False):
        return self.run_async(lambda factory: maintain_recordings(factory, sweep=True, dry_run=dry_run))

    def snapshot(self, directory):
        return sorted((p.relative_to(directory).as_posix(), p.read_bytes()) for p in directory.rglob("*") if p.is_file())

    # --- startup validation -------------------------------------------------------------------------------------

    def test_test_database_cannot_start_with_production_paths(self):
        enforce_environment()  # the isolated configuration is accepted
        for override in ({"RECORDING_DIR": str(self.production)},
                         {"RECORDING_DIR": str(self.production / "nested")},
                         {"RECORDING_DIR": str(self.production.parent)}):
            with patch.dict(os.environ, override), self.assertRaises(UnsafeEnvironment):
                enforce_environment()
        with patch.dict(os.environ, {}):
            del os.environ["RECORDING_DIR"]  # default would be the production directory
            self.assertTrue(any("explicit RECORDING_DIR" in p for p in environment_problems()))
        with patch.dict(os.environ, {"CALLPILOT_SECRET_FILE": str(storage_guard.PRODUCTION_SECRET_FILE)}):
            self.assertRaises(UnsafeEnvironment, enforce_environment)
        with patch.dict(os.environ, {"CALLPILOT_SECRETS_KEY_FILE": str(storage_guard.production_key_file())}):
            self.assertRaises(UnsafeEnvironment, enforce_environment)
        with patch.dict(os.environ, {"CALLPILOT_ENV": "test", "DATABASE_URL": self.url.replace("_test", "")}):
            self.assertTrue(any("CALLPILOT_ENV=test" in p for p in environment_problems()))

    def test_directory_claimed_by_production_is_refused_at_startup(self):
        (self.root / MARKER).write_text(json.dumps({"kind": "recordings", "database": "7:callpilot", "token": "x"}))
        self.assertRaises(UnsafeEnvironment, enforce_environment)
        with patch.dict(os.environ, {"DATABASE_URL": self.url.replace("_test", "_prod"), "CALLPILOT_ENV": ""}):
            (self.root / MARKER).write_text(json.dumps({"database": "7:callpilot_test", "token": "x"}))
            self.assertRaises(UnsafeEnvironment, enforce_environment)  # and a production database refuses test storage

    # --- cleanup cannot remove production files -----------------------------------------------------------------

    def test_cleanup_with_production_directory_leaves_every_file(self):
        """Even if startup validation were bypassed, cleanup refuses a directory it does not own."""
        for _ in range(3):
            self.file(self.production)
        (self.production / MARKER).write_text("1234:callpilot\n")  # legacy production marker
        before = self.snapshot(self.production)
        with patch.dict(os.environ, {"RECORDING_DIR": str(self.production)}):
            report = self.sweep()
        self.assertEqual(self.snapshot(self.production), before)
        self.assertIn("another database", report.sweep)
        self.assertEqual(report.orphans, [])

    def test_unclaimed_directory_with_unknown_files_is_never_claimed(self):
        foreign = self.file(self.root)
        report = self.sweep()
        self.assertTrue(foreign.exists())
        self.assertFalse((self.root / MARKER).exists())
        self.assertIn("does not reference", report.sweep)

    def test_marker_alone_is_not_enough(self):
        self.sweep()  # claims the empty directory: marker file plus database row
        marker = json.loads((self.root / MARKER).read_text())
        orphan = self.file(self.root)

        forged = dict(marker, token="0" * 64)  # a copied or edited marker without the matching database row
        (self.root / MARKER).write_text(json.dumps(forged))
        self.assertIn("does not match", self.sweep().sweep)
        self.assertTrue(orphan.exists())

        (self.root / MARKER).write_text(json.dumps(marker))
        self.run_async(lambda factory: self._drop_claim(factory))  # marker present, database half gone
        self.assertIn("another database", self.sweep().sweep)
        self.assertTrue(orphan.exists())

    async def _drop_claim(self, factory):
        async with factory.begin() as db:
            await db.delete(await db.get(StorageClaim, "recordings"))

    # --- owned cleanup is non-destructive and dry-runnable ------------------------------------------------------

    def test_owner_moves_orphans_aside_and_dry_run_changes_nothing(self):
        first = self.sweep()
        self.assertEqual(first.sweep, "claimed")
        identity = self.run_async(lambda factory: self._identity(factory))
        self.assertEqual(json.loads((self.root / MARKER).read_text())["database"], identity)

        orphan = self.file(self.root)
        fresh = self.file(self.root, age_hours=0)  # an upload in progress
        before = self.snapshot(self.root)
        preview = self.sweep(dry_run=True)
        self.assertEqual((preview.dry_run, preview.orphans), (True, [orphan.name]))
        self.assertEqual(self.snapshot(self.root), before)

        self.sweep()
        self.assertFalse(orphan.exists())
        self.assertEqual((self.root / ORPHANS / orphan.name).read_bytes(), SYNTHETIC_AUDIO)  # moved, not deleted
        self.assertTrue(fresh.exists())

        old = self.root / ORPHANS / orphan.name
        stamp = time.time() - (storage_guard.ORPHAN_GRACE_DAYS + 1) * 86400
        os.utime(old, (stamp, stamp))
        self.assertEqual(self.sweep(dry_run=True).purged, [orphan.name])
        self.assertTrue(old.exists())
        self.assertEqual(self.sweep().purged, [orphan.name])  # only after the grace period, and only by the owner
        self.assertFalse(old.exists())

    async def _identity(self, factory):
        async with factory() as db:
            return await database_identity(db)

    def test_retention_is_disabled_by_default_in_tests(self):
        kept = self.file(self.root, age_hours=24 * 400)
        self.run_async(lambda factory: self._old_recording(factory, kept.name))
        report = self.run_async(lambda factory: maintain_recordings(factory))
        self.assertEqual((report.retention_enabled, report.expired), (False, []))
        self.assertTrue(kept.exists())
        with patch.dict(os.environ, {"RECORDING_RETENTION_ENABLED": "1"}):
            preview = self.run_async(lambda factory: maintain_recordings(factory, dry_run=True))
        self.assertEqual(len(preview.expired), 1)
        self.assertTrue(kept.exists())  # dry run

    async def _old_recording(self, factory, key, days=400):
        async with factory.begin() as db:
            agent = await db.scalar(select(Agent).limit(1))
            call = Call(agent_id=agent.id, agent_snapshot={}, livekit_room_name="room-" + uuid4().hex,
                        participant_identity="caller-" + uuid4().hex, status="completed",
                        recording_status="ready", recording_consent="granted", ended_at=now() - timedelta(days=days))
            db.add(call)
            await db.flush()
            db.add(Recording(call_id=call.id, status="ready", storage_path=key, mime_type="audio/webm",
                             size_bytes=len(SYNTHETIC_AUDIO), created_at=now() - timedelta(days=days)))


    def test_dashboard_reports_missing_file_without_changing_status(self):
        from fastapi.testclient import TestClient
        from backend.app.main import app
        present = self.file(self.root)
        self.run_async(lambda factory: self._old_recording(factory, present.name, days=1))
        missing_key = f"{uuid4()}.webm"  # a "ready" row whose file is gone
        self.run_async(lambda factory: self._old_recording(factory, missing_key, days=1))
        env = {"LIVEKIT_URL": "ws://127.0.0.1:7880", "LIVEKIT_API_KEY": "isolation-key",
               "LIVEKIT_API_SECRET": "isolation-secret-with-sufficient-length", "DASHBOARD_KEY": "isolation-dashboard"}
        with patch.dict(os.environ, env), TestClient(app) as client:
            client.post("/api/dashboard/login", json={"key": "isolation-dashboard"}).raise_for_status()
            rows = {row["id"]: row for row in client.get("/api/calls?page_size=50").json()["items"]}
            keys = self.run_async(lambda factory: self._keys(factory))
            for call_id, key in keys.items():
                row = client.get(f"/api/calls/{call_id}").json()
                self.assertEqual(row["recording_status"], "ready")  # never changed by the check
                self.assertEqual(row["recording_file_available"], key == present.name)
                self.assertEqual(rows[call_id]["recording_file_available"], key == present.name)
                status = client.get(f"/api/calls/{call_id}/recording").status_code
                self.assertEqual(status, 200 if key == present.name else 404)
        self.assertEqual(sorted(self.run_async(lambda factory: self._statuses(factory))), ["ready", "ready"])

    async def _keys(self, factory):
        async with factory() as db:
            return {str(r.call_id): r.storage_path for r in await db.scalars(select(Recording))}

    async def _statuses(self, factory):
        async with factory() as db:
            return list(await db.scalars(select(Recording.status)))


    def test_mark_unavailable_keeps_rows_and_never_touches_files(self):
        from backend.app.recording_admin import mark_unavailable
        from backend.app.models import Summary, Transcript
        present = self.file(self.root)
        self.run_async(lambda factory: self._old_recording(factory, present.name, days=400))
        self.run_async(lambda factory: self._old_recording(factory, f"{uuid4()}.webm", days=400))
        keys = self.run_async(lambda factory: self._keys(factory))
        lost = next(UUID_(c) for c, k in keys.items() if k != present.name)
        kept = next(UUID_(c) for c, k in keys.items() if k == present.name)
        before = self.snapshot(self.root)

        preview = self.run_async(lambda factory: mark_unavailable(factory, [lost, kept], "Synthetic loss.", apply=False))
        self.assertEqual((preview["marked"], preview["skipped"]), ([str(lost)], {str(kept): "file is present"}))
        self.assertEqual(sorted(self.run_async(lambda factory: self._statuses(factory))), ["ready", "ready"])

        applied = self.run_async(lambda factory: mark_unavailable(factory, [lost], "Synthetic loss.", apply=True))
        self.assertEqual(applied["marked"], [str(lost)])
        again = self.run_async(lambda factory: mark_unavailable(factory, [lost], "x", apply=True))
        self.assertEqual(again["skipped"], {str(lost): "status is unavailable"})
        self.assertEqual(self.snapshot(self.root), before)  # no file was created, moved or removed

        with patch.dict(os.environ, {"RECORDING_RETENTION_ENABLED": "1"}):
            report = self.run_async(lambda factory: maintain_recordings(factory, dry_run=True))
        self.assertNotIn(str(lost), report.expired)  # retention never converts a lost recording to "deleted"

        from fastapi.testclient import TestClient
        from backend.app.main import app
        env = {"LIVEKIT_URL": "ws://127.0.0.1:7880", "LIVEKIT_API_KEY": "isolation-key",
               "LIVEKIT_API_SECRET": "isolation-secret-with-sufficient-length", "DASHBOARD_KEY": "isolation-dashboard"}
        with patch.dict(os.environ, env), TestClient(app) as client:
            client.post("/api/dashboard/login", json={"key": "isolation-dashboard"}).raise_for_status()
            row = client.get(f"/api/calls/{lost}").json()
            self.assertEqual((row["recording_status"], row["recording_unavailable_reason"], row["recording_file_available"]),
                             ("unavailable", "Synthetic loss.", None))
            self.assertEqual(client.get(f"/api/calls/{lost}/recording").status_code, 404)
            self.assertEqual(client.get(f"/api/calls/{lost}/transcript").status_code, 200)


def UUID_(value):
    from uuid import UUID
    return UUID(value)


if __name__ == "__main__":
    unittest.main()
