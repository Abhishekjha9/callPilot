"""WebM recordings get duration and seek metadata on upload, without changing their audio."""
import asyncio
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import av
import numpy as np
from fastapi.testclient import TestClient
from sqlalchemy import select

from backend.app.database import open_database
from backend.app.models import Recording
from backend.app.recordings import finalize_webm
from backend.tests.support import reset_test_database

CUES = b"\x1cS\xbbk"


class _Pipe(io.RawIOBase):
    """A non-seekable sink: the muxer then writes a live-style WebM with no duration or Cues, like MediaRecorder."""

    def __init__(self):
        self.buffer = bytearray()

    def writable(self):
        return True

    def seekable(self):
        return False

    def write(self, data):
        self.buffer.extend(data)
        return len(data)


def streaming_webm(seconds=3, rate=48000) -> bytes:
    pipe = _Pipe()
    with av.open(pipe, mode="w", format="webm") as output:
        stream = output.add_stream("libopus", rate=rate)
        stream.layout = "mono"
        tone = (0.2 * np.sin(2 * np.pi * 440 * np.arange(seconds * rate) / rate) * 32767).astype(np.int16)
        for start in range(0, len(tone), 960):
            frame = av.AudioFrame.from_ndarray(tone[None, start:start + 960], format="s16", layout="mono")
            frame.sample_rate, frame.pts = rate, start
            for packet in stream.encode(frame):
                output.mux(packet)
        for packet in stream.encode(None):
            output.mux(packet)
    return bytes(pipe.buffer)


def decode(data: bytes) -> np.ndarray:
    with av.open(io.BytesIO(data)) as container:
        return np.concatenate([frame.to_ndarray().reshape(-1) for frame in container.decode(audio=0)])


def duration(data: bytes):
    with av.open(io.BytesIO(data)) as container:
        return container.duration


class FinalizeTests(unittest.TestCase):
    def test_adds_duration_and_cues_without_changing_audio(self):
        original = streaming_webm()
        self.assertIsNone(duration(original))
        self.assertNotIn(CUES, original)
        fixed, seconds = finalize_webm(original)
        self.assertAlmostEqual(seconds, 3.0, delta=0.1)
        self.assertIn(CUES, fixed)
        self.assertAlmostEqual(duration(fixed) / 1_000_000, 3.0, delta=0.1)
        self.assertTrue(np.array_equal(decode(original), decode(fixed)))

    def test_keeps_original_bytes_when_remux_fails(self):
        broken = b"\x1aE\xdf\xa3" + b"\x00" * 64
        with self.assertLogs("callpilot.recordings", "WARNING"):
            self.assertEqual(finalize_webm(broken), (broken, None))


@unittest.skipUnless(os.getenv("CALLPILOT_TEST_DATABASE_URL"), "Set a dedicated PostgreSQL test URL.")
class UploadTests(unittest.TestCase):
    def setUp(self):
        url = reset_test_database()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        env = patch.dict(os.environ, {
            "DATABASE_URL": url, "RECORDING_DIR": str(self.root), "LIVEKIT_URL": "ws://127.0.0.1:7880",
            "LIVEKIT_API_KEY": "webm-key", "LIVEKIT_API_SECRET": "webm-secret-with-sufficient-length",
            "DASHBOARD_KEY": "webm-dashboard"})
        env.start()
        self.addCleanup(env.stop)

    def stored(self):
        async def run():
            engine, factory = open_database()
            try:
                async with factory() as db:
                    return await db.scalar(select(Recording))
            finally:
                await engine.dispose()
        return asyncio.run(run())

    def test_upload_is_finalized_and_backfill_keeps_originals(self):
        from backend.app.recording_admin import finalize_existing
        original = streaming_webm(seconds=4)
        from backend.tests.support import sign_in
        with TestClient(app_module()) as client:
            sign_in(client)
            session = client.post("/api/livekit/token", json={"recording_consent": True}).json()
            response = client.put(f"/api/calls/{session['callId']}/recording", content=original, headers={
                "Authorization": "Bearer " + session["recordingToken"], "Content-Type": "audio/webm",
                "X-Recording-Duration": "9"})
            self.assertEqual(response.status_code, 200, response.text)
        row = self.stored()
        saved = (self.root / row.storage_path).read_bytes()
        self.assertIn(CUES, saved)
        self.assertEqual((row.duration_seconds, row.size_bytes), (4, len(saved)))  # measured, not the client's 9 s
        self.assertTrue(np.array_equal(decode(original), decode(saved)))

        # An older upload without metadata is repaired by the backfill, and its original is kept.
        (self.root / row.storage_path).write_bytes(original)

        async def backfill(apply):
            engine, factory = open_database()
            try:
                return await finalize_existing(factory, apply)
            finally:
                await engine.dispose()
        preview = asyncio.run(backfill(False))
        self.assertEqual(preview["fixed"], [str(row.call_id)])
        self.assertEqual((self.root / row.storage_path).read_bytes(), original)  # dry run changed nothing
        asyncio.run(backfill(True))
        self.assertIn(CUES, (self.root / row.storage_path).read_bytes())
        self.assertEqual((self.root / ".originals" / row.storage_path).read_bytes(), original)
        self.assertEqual(asyncio.run(backfill(True))["already_seekable"], [str(row.call_id)])


def app_module():
    from backend.app.main import app
    return app


if __name__ == "__main__":
    unittest.main()
