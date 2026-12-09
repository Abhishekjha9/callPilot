import asyncio
import json
import os
import sys
from pathlib import Path
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch

from aiohttp import WSMsgType, web
from livekit import rtc
from livekit.agents import llm, stt
from livekit.agents.utils import http_context

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import agent
from backend.app.inference import Inference
from providers.cloud import CONNECT_OPTIONS, create_models


class InferenceModeTests(TestCase):
    def test_telephone_uses_compatible_groq_model(self):
        config = Inference("cloud", deepgram_key="synthetic", groq_key="synthetic",
                           stt_url="https://api.in.deepgram.com/v1/listen",
                           tts_url="https://api.in.deepgram.com/v1/speak",
                           groq_url="https://api.groq.com/openai/v1", stt_model="nova-3",
                           stt_language="en-US", tts_model="aura-2-andromeda-en", groq_model="openai/gpt-oss-20b")
        with patch("providers.cloud.openai.LLM") as model, patch.dict(os.environ, {}, clear=True):
            create_models(config, phone_test=True)
            self.assertEqual(model.call_args.kwargs["model"], "openai/gpt-oss-120b")
            create_models(config, phone_test=False)
            self.assertEqual(model.call_args.kwargs["model"], "openai/gpt-oss-20b")

    def test_agent_voice_is_used_only_by_cloud_tts(self):
        config = Inference("cloud", deepgram_key="synthetic", groq_key="synthetic",
                           stt_url="https://api.in.deepgram.com/v1/listen",
                           tts_url="https://api.in.deepgram.com/v1/speak",
                           groq_url="https://api.groq.com/openai/v1", stt_model="nova-3",
                           stt_language="en-US", tts_model="aura-2-andromeda-en", groq_model="openai/gpt-oss-20b")
        with patch("providers.cloud.deepgram.TTS") as tts:
            for voice in ("aura-2-apollo-en", "aura-2-thalia-en"):
                create_models(config, voice=voice)
                self.assertEqual(tts.call_args.kwargs["model"], voice)
            create_models(config, voice="en_US-lessac-medium")
            self.assertEqual(tts.call_args.kwargs["model"], config.tts_model)

    def test_auto_and_explicit_modes(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(Inference.from_env().mode, "local")
            with patch.dict(os.environ, {"GROQ_API_KEY": "synthetic"}):
                config = Inference.from_env()
                self.assertEqual(config.mode, "cloud")
                with self.assertRaisesRegex(ValueError, "DEEPGRAM_API_KEY"):
                    config.require_cloud_keys()
                with patch.dict(os.environ, {"CALLPILOT_INFERENCE_MODE": "local"}):
                    self.assertEqual(Inference.from_env().mode, "local")

    def test_cloud_startup_does_not_load_local_models(self):
        with patch.dict(os.environ, {"CALLPILOT_INFERENCE_MODE": "cloud",
                                     "DEEPGRAM_API_KEY": "synthetic", "GROQ_API_KEY": "synthetic"}, clear=True):
            with patch("agent.local_speech_models") as local, patch("agent.silero.VAD.load") as vad:
                agent.validate_inference(Inference.from_env())
                process = type("Process", (), {"userdata": {}})()
                agent.prewarm(process)
                local.assert_not_called()
                self.assertEqual(process.userdata, {"vad": vad.return_value})
                self.assertEqual(Inference.from_env().stt_url, "https://api.in.deepgram.com/v1/listen")


class CloudStreamingTests(IsolatedAsyncioTestCase):
    async def test_streaming_speech_and_groq_tool_call(self):
        observed = {}
        requests = []

        async def listen(request):
            observed["stt_model"] = request.query["model"]
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            async for msg in ws:
                if msg.type == WSMsgType.BINARY:
                    await ws.send_json({"type": "Results", "metadata": {"request_id": "mock"},
                        "is_final": True, "speech_final": True, "start": 0, "duration": 0.1,
                        "channel": {"alternatives": [{"transcript": "Any openings?", "confidence": 0.99, "words": []}]}})
                elif msg.type == WSMsgType.TEXT and msg.json()["type"] == "CloseStream":
                    break
            return ws

        async def speak(request):
            observed["tts_model"] = request.query["model"]
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            async for msg in ws:
                if msg.type == WSMsgType.TEXT and msg.json()["type"] == "Flush":
                    await ws.send_bytes(b"\0" * 4800)
                    await ws.send_json({"type": "Flushed"})
            return ws

        async def completions(request):
            requests.append(await request.json())
            if len(requests) == 1:
                return web.json_response({"error": {"message": "Synthetic rate limit", "type": "rate_limit_error"}},
                                         status=429)
            payload = {"id": "mock", "object": "chat.completion.chunk", "created": 1, "model": "openai/gpt-oss-20b",
                       "choices": [{"index": 0, "finish_reason": "tool_calls", "delta": {
                           "role": "assistant", "tool_calls": [{"index": 0, "id": "call_1", "type": "function",
                               "function": {"name": "check_openings", "arguments": "{}"}}]}}]}
            return web.Response(text="data: " + json.dumps(payload) + "\n\ndata: [DONE]\n\n",
                                content_type="text/event-stream")

        @llm.function_tool
        async def check_openings() -> str:
            """Check whether the business has any openings."""
            return "There is an opening tomorrow."

        app = web.Application()
        app.router.add_get("/v1/listen", listen)
        app.router.add_get("/v1/speak", speak)
        app.router.add_post("/openai/v1/chat/completions", completions)
        runner = web.AppRunner(app)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        base = f"http://127.0.0.1:{runner.addresses[0][1]}"
        with patch.dict(os.environ, {"CALLPILOT_INFERENCE_MODE": "cloud", "DEEPGRAM_API_KEY": "synthetic",
                                     "GROQ_API_KEY": "synthetic", "DEEPGRAM_STT_URL": base + "/v1/listen",
                                     "DEEPGRAM_TTS_URL": base + "/v1/speak", "GROQ_BASE_URL": base + "/openai/v1"},
                        clear=True):
            config = Inference.from_env()
        async with http_context.open(), asyncio.timeout(10):
            recognizer, model, speech = create_models(config)
            try:
                async with recognizer.stream(conn_options=CONNECT_OPTIONS.stt_conn_options) as stream:
                    stream.push_frame(rtc.AudioFrame.create(16000, 1, 1600))
                    stream.end_input()
                    recognized = next(event.alternatives[0].text for event in [e async for e in stream]
                                      if event.type == stt.SpeechEventType.FINAL_TRANSCRIPT)
                ctx = llm.ChatContext.empty()
                ctx.add_message(role="user", content=recognized)
                async with model.chat(chat_ctx=ctx, tools=[check_openings],
                                      conn_options=CONNECT_OPTIONS.llm_conn_options) as stream:
                    calls = [call for chunk in [c async for c in stream] if chunk.delta
                             for call in chunk.delta.tool_calls]
                self.assertEqual([(call.name, call.arguments) for call in calls], [("check_openings", "{}")])
                async with speech.stream(conn_options=CONNECT_OPTIONS.tts_conn_options) as stream:
                    stream.push_text("There is an opening tomorrow.")
                    stream.end_input()
                    self.assertGreater(sum([event.frame.samples_per_channel async for event in stream]), 0)
            finally:
                await asyncio.gather(recognizer.aclose(), model.aclose(), speech.aclose())

        self.assertEqual(observed["stt_model"], "nova-3")
        self.assertEqual(observed["tts_model"], "aura-2-andromeda-en")
        self.assertEqual(len(requests), 2)
        self.assertFalse(requests[1]["parallel_tool_calls"])
        self.assertEqual(requests[1]["reasoning_effort"], "low")
        self.assertEqual(requests[1]["tools"][0]["function"]["name"], "check_openings")
