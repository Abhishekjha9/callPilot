"""Run real local inference through each LiveKit model adapter."""
import argparse
import asyncio
import tempfile
import time
import wave
from pathlib import Path

from livekit import rtc
from livekit.agents import llm
from livekit.plugins import silero

from providers.ollama import LLM_CONNECT_OPTIONS, create_llm, verify_ollama
from providers.piper import PiperTTS
from providers.whisper import WhisperSTT

TEST_TEXT = "Hello Alex. I need a website for my business."


async def verify(audio_path: Path | None, skip_ollama: bool):
    with tempfile.TemporaryDirectory(prefix="callpilot-") as directory:
        vad = silero.VAD.load()
        assert vad is not None
        piper = PiperTTS()
        started = time.monotonic()
        pcm = b"".join([bytes(chunk.frame.data) async for chunk in piper.synthesize(TEST_TEXT)])
        assert pcm, "Piper produced no audio"
        print(f"Piper: {len(pcm) / (piper.sample_rate * 2):.2f}s audio in {time.monotonic() - started:.2f}s")
        generated = Path(directory) / "speech.wav"
        with wave.open(str(generated), "wb") as output:
            output.setparams((1, 2, piper.sample_rate, 0, "NONE", "not compressed"))
            output.writeframes(pcm)

        whisper = WhisperSTT()
        started = time.monotonic()
        with wave.open(str(audio_path or generated), "rb") as source:
            if source.getsampwidth() != 2:
                raise ValueError("Use a PCM16 WAV file.")
            frame_count = source.getnframes()
            frame = rtc.AudioFrame(source.readframes(frame_count), source.getframerate(), source.getnchannels(), frame_count)
        event = await whisper.recognize(frame)
        text = event.alternatives[0].text
        assert text, "Whisper produced an empty transcript"
        if audio_path is None:
            assert "website" in text.lower(), f"Unexpected transcription: {text}"
        print(f"Whisper ({time.monotonic() - started:.2f}s): {text}")

    if not skip_ollama:
        await asyncio.to_thread(verify_ollama)
        ctx = llm.ChatContext()
        ctx.add_message(role="system", content="You are Alex. Respond in one short English sentence.")
        ctx.add_message(role="user", content=text)
        model = create_llm()
        started = time.monotonic()
        async with model, model.chat(chat_ctx=ctx, conn_options=LLM_CONNECT_OPTIONS) as stream:
            answer = "".join([
                chunk.delta.content async for chunk in stream
                if chunk.delta and chunk.delta.content
            ])
        assert answer.strip(), "Ollama produced an empty response"
        print(f"Ollama ({time.monotonic() - started:.2f}s): {answer}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--audio", type=Path, help="Optional mono or stereo PCM16 WAV containing English speech.")
    parser.add_argument("--skip-ollama", action="store_true")
    args = parser.parse_args()
    asyncio.run(verify(args.audio, args.skip_ollama))
