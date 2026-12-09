"""Synthetic Teler media probe. No carrier API is called; uses an isolated test database/RTC."""
import asyncio
import audioop
import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import suppress
from pathlib import Path
from secrets import token_hex
from urllib.parse import urlsplit, urlunsplit
from uuid import UUID

import httpx
import uvicorn
import websockets
from dotenv import dotenv_values
from sqlalchemy import select

ROOT = Path(__file__).resolve().parents[1]


async def wait_health(url, *, seconds=25):
    async with httpx.AsyncClient() as client:
        for _ in range(seconds * 5):
            try:
                response = await client.get(url, timeout=1)
                if response.is_success:
                    return response.json()
            except httpx.HTTPError:
                pass
            await asyncio.sleep(0.2)
    raise RuntimeError(f"Local service unavailable at {url}")


async def wait_worker(log_path, rtc_url, *, seconds=25):
    for _ in range(seconds * 5):
        if log_path.exists() and any(
            '"message": "registered worker"' in line and f'"url": "{rtc_url}"' in line
            for line in log_path.read_text().splitlines()
        ):
            return
        await asyncio.sleep(0.2)
    raise RuntimeError("Private worker did not register on the isolated RTC")


async def run():
    values = dotenv_values(ROOT / ".env")
    url = urlsplit(values["DATABASE_URL"])
    test_url = urlunsplit((url.scheme, url.netloc, url.path + "_test", url.query, url.fragment))
    scratch = Path(tempfile.mkdtemp(prefix="callpilot-audio-probe-"))
    env = os.environ.copy()
    env.update({k: v for k, v in values.items() if v is not None})
    env.update(DATABASE_URL=test_url, CALLPILOT_TEST_DATABASE_URL=test_url,
               CALLPILOT_ENV="test", CALLPILOT_TELER_ENABLED="0",
               CALLPILOT_VOBIZ_VOICE_ENABLED="0", CALLPILOT_SIP_ENABLED="0",
               CALLPILOT_API_URL="http://127.0.0.1:18001",
               CALLPILOT_INFERENCE_MODE="cloud", CALLPILOT_MAX_CONCURRENT_CALLS="1",
               RECORDING_DIR=str(scratch / "recordings"),
               CALLPILOT_SECRET_FILE=str(scratch / "secrets.json"),
               CALLPILOT_SECRETS_KEY_FILE=str(scratch / "keys" / "key"),
               CALLPILOT_MAIL_DIR=str(scratch / "mail"),
               VOBIZ_VOICE_LIVEKIT_URL="ws://127.0.0.1:17903",
               VOBIZ_VOICE_LIVEKIT_API_KEY="probe", VOBIZ_VOICE_LIVEKIT_API_SECRET="synthetic-audio-probe-secret-1234567890")
    if not env.get("CALLPILOT_SERVICE_KEY") or not env.get("DEEPGRAM_API_KEY") or not env.get("GROQ_API_KEY"):
        raise RuntimeError("Service and cloud inference keys are required")
    os.environ.update(env)
    from backend.tests.support import reset_test_database
    from backend.app.agents import snapshot
    from backend.app.call_sessions import save_call
    from backend.app.database import open_database
    from backend.app.models import ALEX_ID, DEFAULT_ORG_ID, Transcript
    from backend.app import teler_voice
    from backend.app.vobiz_gateway import app as gateway_app

    await asyncio.to_thread(reset_test_database)
    os.environ["DATABASE_URL"] = test_url
    os.environ["CALLPILOT_MAX_CONCURRENT_CALLS"] = "1"
    engine, sessions = open_database()
    nonce = token_hex(12)
    room_name = "callpilot-sip-voice-teler-" + nonce
    async with sessions.begin() as db:
        config = await snapshot(db, ALEX_ID, organization_id=DEFAULT_ORG_ID)
        config["tools"] = []
        config["max_duration_seconds"] = 45
        local, _ = await save_call(db, DEFAULT_ORG_ID, ALEX_ID, config, room_name,
                                   "caller-teler-" + nonce, False)
        call_id = str(local.id)
    teler_voice.active_call = teler_voice.SandboxCall(
        "synthetic-probe", nonce, time.monotonic(), state="call.completed", local_id=call_id,
        max_duration_seconds=45, recipient="+910000000000")
    rtc_config = scratch / "livekit.json"
    rtc_config.write_text(json.dumps({"port": 17903, "keys": {"probe": env["VOBIZ_VOICE_LIVEKIT_API_SECRET"]},
        "rtc": {"node_ip": "127.0.0.1", "use_external_ip": False, "tcp_port": 0,
                "udp_port": 17904, "enable_loopback_candidate": True,
                "ips": {"includes": ["127.0.0.1/32"]}}}))
    children = []
    server = None
    gateway_task = None
    try:
        for name, command in [
            ("rtc", [shutil.which("livekit-server"), "--bind", "127.0.0.1", "--config", str(rtc_config)]),
            ("backend", [sys.executable, "-m", "uvicorn", "backend.app.main:app", "--host", "127.0.0.1", "--port", "18001"]),
            ("agent", [sys.executable, "-m", "scripts.vobiz_agent"]),
        ]:
            log = (scratch / f"{name}.log").open("w")
            children.append((name, subprocess.Popen(command, cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT), log))
        health = await wait_health("http://127.0.0.1:18001/health")
        assert health["testEnvironment"] is True
        await wait_worker(scratch / "agent.log", env["VOBIZ_VOICE_LIVEKIT_URL"])
        endpoint = f"http://127.0.0.1:18001/api/internal/calls/{room_name}/configuration"
        async with httpx.AsyncClient() as client:
            unauth = await client.get(endpoint)
            auth = await client.get(endpoint, headers={"Authorization": "Bearer " + env["CALLPILOT_SERVICE_KEY"]})
        assert unauth.status_code == 401 and auth.status_code == 200
        assert auth.json()["voice"] == config["voice"]
        print("authenticated_config: 401 without key, 200 with key; selected voice:", config["voice"], flush=True)
        server = uvicorn.Server(uvicorn.Config(gateway_app, host="127.0.0.1", port=18911, log_level="warning", lifespan="on"))
        gateway_task = asyncio.create_task(server.serve())
        await asyncio.sleep(0.5)
        # The gateway's ready route requires production inference settings; direct media handshake is the probe.
        secret = env["TELER_WEBHOOK_SECRET"]
        media = f"ws://127.0.0.1:18911/teler/media/{nonce}/{teler_voice.proof(secret, nonce, 'media')}"
        from piper_tts import PiperVoice
        model = ROOT / "voice-agent/models/en_US-amy-low.onnx"
        voice = await asyncio.to_thread(PiperVoice.load, model)
        spoken = b"".join(chunk.audio_int16_bytes for chunk in voice.synthesize(
            "Hello, I need a website for my brand. Can you help me?"))
        sample_rate = voice.config.sample_rate
        pcm, _ = audioop.ratecv(spoken, 2, 1, sample_rate, 8000, None)
        frame_bytes = 320
        outgoing = bytearray()
        packets = 0
        chunks = set()
        first_outgoing = asyncio.Event()
        async with websockets.connect(media, max_size=2**20) as ws:
            await ws.send(json.dumps({"type": "start", "call_id": "synthetic-probe", "stream_id": "synthetic-stream",
                "data": {"encoding": "audio/l16", "sample_rate": 8000, "channels": 1}}))
            async def receive():
                nonlocal packets
                while True:
                    try:
                        message = json.loads(await ws.recv())
                    except websockets.ConnectionClosed:
                        break
                    if message.get("type") == "audio":
                        assert "audio_b64" in message and "audio_b64" not in message.get("data", {})
                        assert message["chunk_id"] not in chunks
                        chunks.add(message["chunk_id"])
                        outgoing.extend(base64.b64decode(message["audio_b64"]))
                        packets += 1
                        first_outgoing.set()
            receiver = asyncio.create_task(receive())
            await asyncio.wait_for(first_outgoing.wait(), 18)
            await asyncio.sleep(5)
            for _ in range(50):
                await ws.send(json.dumps({"type": "audio", "stream_id": "synthetic-stream",
                    "data": {"audio_b64": base64.b64encode(bytes(frame_bytes)).decode()}}))
                await asyncio.sleep(0.02)
            for offset in range(0, len(pcm), frame_bytes):
                frame = pcm[offset:offset+frame_bytes].ljust(frame_bytes, b"\0")
                await ws.send(json.dumps({"type": "audio", "stream_id": "synthetic-stream",
                    "data": {"audio_b64": base64.b64encode(frame).decode()}}))
                await asyncio.sleep(0.02)
            for _ in range(100):
                await ws.send(json.dumps({"type": "audio", "stream_id": "synthetic-stream",
                    "data": {"audio_b64": base64.b64encode(bytes(frame_bytes)).decode()}}))
                await asyncio.sleep(0.02)
            await asyncio.sleep(12)
            await ws.close()
            await receiver
        await asyncio.sleep(1)
        async with sessions() as db:
            rows = (await db.scalars(select(Transcript).where(Transcript.call_id == UUID(call_id))
                                     .order_by(Transcript.sequence_number))).all()
        print("incoming_frames:", teler_voice.active_call.inbound_frames,
              "outgoing_packets:", packets, "outgoing_pcm_bytes:", len(outgoing),
              "outgoing_rms:", audioop.rms(outgoing, 2) if outgoing else 0, flush=True)
        print("transcript:", [(row.speaker, row.content) for row in rows], flush=True)
        assert teler_voice.active_call.inbound_frames > 100
        assert packets > 0 and audioop.rms(outgoing, 2) > 100
        assert any(row.speaker == "caller" and "website" in row.content.lower() for row in rows)
        assert any(row.speaker == "agent" for row in rows)
        print("RESULT: PASS", flush=True)
    finally:
        teler_voice.active_call = None
        if server:
            server.should_exit = True
        if gateway_task:
            with suppress(Exception):
                await asyncio.wait_for(gateway_task, 5)
        for _, process, _ in reversed(children):
            process.terminate()
        for name, process, log in reversed(children):
            with suppress(subprocess.TimeoutExpired):
                process.wait(timeout=5)
            if process.poll() is None:
                process.kill()
            log.close()
        await engine.dispose()
        for name, _, _ in children:
            print(name + "_log:", scratch / f"{name}.log", flush=True)


if __name__ == "__main__":
    asyncio.run(run())
