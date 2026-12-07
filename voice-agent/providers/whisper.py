import asyncio
from threading import Lock

import numpy as np
from faster_whisper import WhisperModel
from livekit import rtc
from livekit.agents import stt

from config import WHISPER_COMPUTE_TYPE, WHISPER_DEVICE, WHISPER_MODEL

SAMPLE_RATE = 16000


class WhisperSTT(stt.STT):
    def __init__(self):
        super().__init__(capabilities=stt.STTCapabilities(streaming=False, interim_results=False))
        self.engine = WhisperModel(WHISPER_MODEL, device=WHISPER_DEVICE, compute_type=WHISPER_COMPUTE_TYPE)
        self.lock = Lock()

    def transcribe(self, buffer):
        frames = [buffer] if isinstance(buffer, rtc.AudioFrame) else buffer
        if not frames:
            return ""
        rate, channels = frames[0].sample_rate, frames[0].num_channels
        if rate != SAMPLE_RATE:
            resampler = rtc.AudioResampler(rate, SAMPLE_RATE, num_channels=channels)
            frames = [output for frame in frames for output in resampler.push(frame)] + resampler.flush()
        if not frames:
            return ""
        samples = np.concatenate([np.frombuffer(frame.data, dtype=np.int16) for frame in frames])
        audio = samples.reshape(-1, channels).mean(axis=1, dtype=np.float32) / 32768.0
        with self.lock:
            segments, _ = self.engine.transcribe(audio, language="en", beam_size=1, condition_on_previous_text=False)
            return " ".join(segment.text.strip() for segment in segments).strip()

    async def _recognize_impl(self, buffer, *, language=None, conn_options):
        text = await asyncio.to_thread(self.transcribe, buffer)
        return stt.SpeechEvent(
            type=stt.SpeechEventType.FINAL_TRANSCRIPT,
            alternatives=[stt.SpeechData(language="en", text=text)],
        )
