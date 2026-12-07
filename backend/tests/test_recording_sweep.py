"""The recording orphan sweep must never delete files that belong to another database."""
import asyncio
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from backend.app.database import open_database
from backend.app.recordings import LocalRecordingStorage
from backend.app.worker import database_identity, maintain_recordings
from backend.tests.support import reset_test_database


@unittest.skipUnless(os.getenv("CALLPILOT_TEST_DATABASE_URL"), "Set a dedicated PostgreSQL test URL.")
class RecordingSweepTests(unittest.TestCase):
    def setUp(self):
        url = reset_test_database()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        env = patch.dict(os.environ, {"DATABASE_URL": url, "RECORDING_DIR": str(self.root)})
        env.start()
        self.addCleanup(env.stop)

    def old_file(self, name):
        path = self.root / name
        path.write_bytes(b"synthetic audio")
        stale = time.time() - 7200
        os.utime(path, (stale, stale))
        return path

    def sweep(self):
        async def run():
            engine, factory = open_database()
            try:
                await maintain_recordings(factory, sweep=True)
                async with factory() as db:
                    return await database_identity(db)
            finally:
                await engine.dispose()
        return asyncio.run(run())

    def test_foreign_files_are_never_swept(self):
        foreign = self.old_file("production-call.webm")  # unknown to this database, e.g. another database's recording
        self.sweep()
        self.assertTrue(foreign.exists())
        self.assertFalse((self.root / LocalRecordingStorage.OWNER).exists())  # a directory with unknown files is not claimed

    def test_directory_owned_by_another_database_is_left_alone(self):
        (self.root / LocalRecordingStorage.OWNER).write_text("someone-else:callpilot\n")
        orphan = self.old_file("orphan.webm")
        self.sweep()
        self.assertTrue(orphan.exists())

    def test_owner_sweeps_its_own_orphans(self):
        identity = self.sweep()  # empty directory: claimed by this database
        self.assertEqual((self.root / LocalRecordingStorage.OWNER).read_text().strip(), identity)
        orphan = self.old_file("orphan.webm")
        fresh = self.root / "uploading.webm"
        fresh.write_bytes(b"synthetic audio")
        self.sweep()
        self.assertFalse(orphan.exists())
        self.assertTrue(fresh.exists())  # files younger than an hour are kept
        self.assertTrue((self.root / LocalRecordingStorage.OWNER).exists())


if __name__ == "__main__":
    unittest.main()
