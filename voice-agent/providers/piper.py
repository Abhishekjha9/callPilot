import asyncio
from threading import Lock
from uuid import uuid4

from livekit.agents import tts
from livekit.agents.types import DEFAULT_API_CONNECT_OPTIONS
from piper_tts import PiperVoice

from config import PIPER_MODEL


class PiperTTS(tts.TTS):
    def __init__(self, model=PIPER_MODEL):
        if not model.is_file() or not model.with_suffix(".onnx.json").is_file():
            raise RuntimeError(f"Download the Piper voice and JSON configuration to {model.parent}.")
        self.voice = PiperVoice.load(model)
        self.lock = Lock()
        super().__init__(
            capabilities=tts.TTSCapabilities(streaming=False),
            sample_rate=self.voice.config.sample_rate,
            num_channels=1,
        )

    def synthesize_pcm(self, text):
        with self.lock:
            return b"".join(chunk.audio_int16_bytes for chunk in self.voice.synthesize(text))

    def synthesize(self, text, *, conn_options=DEFAULT_API_CONNECT_OPTIONS):
        return PiperStream(tts=self, input_text=text, conn_options=conn_options)


class PiperStream(tts.ChunkedStream):
    async def _run(self, output_emitter):
        output_emitter.initialize(
            request_id=uuid4().hex,
            sample_rate=self._tts.sample_rate,
            num_channels=1,
            mime_type="audio/pcm",
            frame_size_ms=20,
        )
        pcm = await asyncio.to_thread(self._tts.synthesize_pcm, self._input_text)
        output_emitter.push(pcm)
