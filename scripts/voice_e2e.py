"""Live end-to-end voice check: a synthetic caller talks to the running agent through LiveKit.

It uses no browser and no microphone. The caller's speech is synthesized locally with Piper (the amy voice, so it
differs from the agent's), published as a LiveKit audio track, and transcribed by the agent's own faster-whisper
speech-to-text. The agent's reply arrives as LiveKit audio; this script transcribes it with faster-whisper to
check what was actually spoken. Every name and detail is synthetic. It only talks to local services.

It refuses to run outside the isolated test environment (see scripts/e2e_guard.py).
Run it while livekit-server, Ollama, the backend, the worker and the agent are running:
    HF_HOME=voice-agent/models/huggingface .venv/bin/python scripts/voice_e2e.py --agent-id <uuid> --script booking
"""
import argparse
import asyncio
import json
import os
import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

import httpx
import numpy as np
from dotenv import load_dotenv
from livekit import rtc

sys.path.insert(0, str(Path(__file__).resolve().parent))
from e2e_guard import require_isolated  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / ".env")
API = os.getenv("CALLPILOT_API_URL", "http://127.0.0.1:8000")
RATE = 48000
FRAME = RATE // 100  # 10 ms


def piper_voice(name="en_US-amy-low"):
    from piper import PiperVoice
    return PiperVoice.load(ROOT / "voice-agent" / "models" / f"{name}.onnx")


def whisper_model():
    from faster_whisper import WhisperModel
    return WhisperModel("base.en", device="cpu", compute_type="int8")


def synthesize(voice, text: str) -> np.ndarray:
    pcm = b"".join(chunk.audio_int16_bytes for chunk in voice.synthesize(text))
    audio = np.frombuffer(pcm, dtype=np.int16).astype(np.float32)
    source_rate = voice.config.sample_rate
    positions = np.arange(0, len(audio) * RATE / source_rate) * source_rate / RATE
    return np.interp(positions, np.arange(len(audio)), audio).astype(np.int16)


@dataclass
class Utterance:
    started: float
    ended: float
    text: str = ""


@dataclass
class Caller:
    room: rtc.Room
    source: rtc.AudioSource
    voice: object
    stt: object
    log: list = field(default_factory=list)
    heard: list[Utterance] = field(default_factory=list)
    queue: asyncio.Queue = field(default_factory=asyncio.Queue)
    speaking_since: float | None = None
    last_voice: float = 0.0
    segment: list = field(default_factory=list)
    agent_audio_started: asyncio.Event = field(default_factory=asyncio.Event)

    async def pump(self):
        """Keep the microphone track alive: queued speech, otherwise silence, in real time."""
        silence = np.zeros(FRAME, dtype=np.int16)
        while True:
            samples = self.queue.get_nowait() if not self.queue.empty() else None
            chunks = [samples[i:i + FRAME] for i in range(0, len(samples), FRAME)] if samples is not None else [silence]
            for chunk in chunks:
                if len(chunk) < FRAME:
                    chunk = np.pad(chunk, (0, FRAME - len(chunk)))
                await self.source.capture_frame(rtc.AudioFrame(chunk.tobytes(), RATE, 1, FRAME))

    async def listen(self, track):
        stream = rtc.AudioStream(track, sample_rate=16000, num_channels=1)
        async for event in stream:
            data = np.frombuffer(event.frame.data, dtype=np.int16)
            now = time.monotonic()
            loud = np.sqrt(np.mean(data.astype(np.float32) ** 2)) > 300
            if loud:
                if self.speaking_since is None:
                    self.speaking_since = now
                    self.agent_audio_started.set()
                self.last_voice = now
            if self.speaking_since is not None:
                self.segment.append(data)
                if now - self.last_voice > 1.0:  # a second of silence ends an agent utterance
                    audio = np.concatenate(self.segment).astype(np.float32) / 32768
                    utterance = Utterance(self.speaking_since, self.last_voice)
                    self.segment, self.speaking_since = [], None
                    self.agent_audio_started.clear()
                    segments, _ = await asyncio.to_thread(self.stt.transcribe, audio, language="en", beam_size=1)
                    utterance.text = " ".join(s.text.strip() for s in segments).strip()
                    self.heard.append(utterance)
                    self.note("agent", utterance.text)

    def note(self, who, text):
        self.log.append({"t": round(time.monotonic(), 2), "who": who, "text": text})
        print(f"[{who:6}] {text}", flush=True)

    async def say(self, text):
        self.note("caller", text)
        await self.queue.put(await asyncio.to_thread(synthesize, self.voice, text))

    async def wait_reply(self, timeout=45.0) -> str:
        """Wait for the agent's next complete utterance (or utterances, until it has been quiet for a while)."""
        count = len(self.heard)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            await asyncio.sleep(0.2)
            if len(self.heard) > count and self.speaking_since is None and time.monotonic() - self.last_voice > 2.5:
                return " ".join(u.text for u in self.heard[count:])
        raise TimeoutError("The agent did not reply in time.")

    async def barge_in(self, text, after=1.2, timeout=45.0):
        """Speak over the agent: once its audio starts, wait `after` seconds, then talk."""
        await asyncio.wait_for(self.agent_audio_started.wait(), timeout)
        await asyncio.sleep(after)
        await self.say(text)


async def open_call(client: httpx.Client, agent_id: str, voice, stt):
    token = client.post("/api/livekit/token", json={"agent_id": agent_id})
    token.raise_for_status()
    data = token.json()
    room = rtc.Room()
    source = rtc.AudioSource(RATE, 1)
    caller = Caller(room, source, voice, stt)
    tasks = []

    @room.on("track_subscribed")
    def subscribed(track, publication, participant):
        if track.kind == rtc.TrackKind.KIND_AUDIO:
            tasks.append(asyncio.create_task(caller.listen(track)))

    await room.connect(data["serverUrl"], data["participantToken"])
    track = rtc.LocalAudioTrack.create_audio_track("microphone", source)
    await room.local_participant.publish_track(track, rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE))
    tasks.append(asyncio.create_task(caller.pump()))
    return data["callId"], caller, tasks


SCRIPTS = {
    "booking": [("say", "Hi. Do you have any openings tomorrow?"),
                ("say", "My name is Jordan Lee. Tomorrow at ten thirty AM, please."),
                ("say", "Yes, please book it.")],
    "decline": [("say", "Hello, my name is Riley Park. Can I book tomorrow at two PM?"),
                ("say", "Hmm, maybe."),
                ("say", "No.")],
    "interrupt": [("say_nowait", "Hi, I'm Sam Rivera. Please book tomorrow at four PM."),
                  ("barge", "Yes."),
                  ("say", "Yes, please book it.")],
    "decline2": [("say", "Hello, I'm Avery Quinn. Can I book tomorrow at eleven AM?"),
                 ("say", "No, thank you.")],
    "race": [("say", "Hi, my name is Taylor Brooks. Can I book tomorrow at one PM?"),
             ("say", "Yes, please book it.")],
    "duplicate": [("say", "Hi, I'm Casey Morgan. Can I book tomorrow at ten thirty AM?"),
                  ("say", "No, thank you.")],
}


async def run(args):
    require_isolated(API, os.getenv("LIVEKIT_URL", "ws://127.0.0.1:7880"))
    client = httpx.Client(base_url=API, timeout=15)
    client.post("/api/dashboard/login", json={"key": os.environ["DASHBOARD_KEY"]}).raise_for_status()
    voice, stt = await asyncio.to_thread(piper_voice, args.caller_voice), await asyncio.to_thread(whisper_model)
    results = {}
    for name in args.script:
        print(f"\n=== {name} ===", flush=True)
        call_id, caller, tasks = await open_call(client, args.agent_id, voice, stt)
        try:
            greeting = await caller.wait_reply(60)
            replies = [greeting]
            for kind, text in SCRIPTS[name]:
                if kind == "say":
                    await caller.say(text)
                    replies.append(await caller.wait_reply())
                elif kind == "say_nowait":
                    await caller.say(text)
                else:
                    await caller.barge_in(text)
                    replies.append(await caller.wait_reply())
        finally:
            await asyncio.sleep(1)
            await caller.room.disconnect()
            for task in tasks:
                task.cancel()
        results[name] = {"call_id": call_id, "replies": replies, "log": caller.log}
    out = Path(args.out)
    out.write_text(json.dumps(results, indent=2))
    print(f"\nwrote {out}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--agent-id", required=True)
    parser.add_argument("--script", nargs="+", default=list(SCRIPTS), choices=list(SCRIPTS))
    parser.add_argument("--out", default="voice-e2e-results.json")
    parser.add_argument("--caller-voice", default="en_US-amy-low", choices=["en_US-amy-low", "en_US-lessac-medium"])
    sys.exit(asyncio.run(run(parser.parse_args())))
