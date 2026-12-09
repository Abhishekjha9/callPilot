"""Streaming speech and LLM providers for the existing LiveKit AgentSession."""
from dataclasses import replace

import httpx2 as httpx
from livekit.agents import APIConnectOptions, SessionConnectOptions
from livekit.plugins import deepgram, openai

CONNECT_OPTIONS = SessionConnectOptions(
    stt_conn_options=APIConnectOptions(max_retry=1, retry_interval=0.5, timeout=5),
    llm_conn_options=APIConnectOptions(max_retry=1, retry_interval=0.5, timeout=10),
    tts_conn_options=APIConnectOptions(max_retry=1, retry_interval=0.5, timeout=5),
    max_unrecoverable_errors=1,
)
PHONE_CONNECT_OPTIONS = replace(
    CONNECT_OPTIONS,
    llm_conn_options=APIConnectOptions(max_retry=0, retry_interval=0.5, timeout=10),
    max_unrecoverable_errors=3,
)
PHONE_GROQ_MODEL = "openai/gpt-oss-120b"  # The 20b model can emit tool calls even when none are supplied.


def create_models(config, *, phone_test=False, voice=None):
    config.require_cloud_keys()
    llm_options = dict(
        model=PHONE_GROQ_MODEL if phone_test else config.groq_model,
        base_url=config.groq_url, api_key=config.groq_key,
        max_completion_tokens=384, max_retries=0, timeout=httpx.Timeout(10, connect=4),
        _strict_tool_schema=False, extra_body=config.groq_reasoning(),
    )
    if phone_test:
        # Telephone business actions use the deterministic Scheduler. Its Groq
        # request has no function definitions, so omit tool-related fields.
        llm_options["temperature"] = 0.1
    else:
        llm_options["parallel_tool_calls"] = False
    llm = openai.LLM(**llm_options)
    stt = deepgram.STT(model=config.stt_model, language=config.stt_language,
                       api_key=config.deepgram_key, base_url=config.stt_url)
    tts = deepgram.TTS(model=voice if voice and voice.startswith("aura-2-") else config.tts_model,
                       api_key=config.deepgram_key, base_url=config.tts_url)
    return stt, llm, tts
