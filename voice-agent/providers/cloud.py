"""Streaming speech and LLM providers for the existing LiveKit AgentSession."""
import httpx2 as httpx
from livekit.agents import APIConnectOptions, SessionConnectOptions
from livekit.plugins import deepgram, openai

CONNECT_OPTIONS = SessionConnectOptions(
    stt_conn_options=APIConnectOptions(max_retry=1, retry_interval=0.5, timeout=5),
    llm_conn_options=APIConnectOptions(max_retry=1, retry_interval=0.5, timeout=10),
    tts_conn_options=APIConnectOptions(max_retry=1, retry_interval=0.5, timeout=5),
    max_unrecoverable_errors=1,
)


def create_models(config):
    config.require_cloud_keys()
    # Keep tool execution in the existing application. GPT-OSS 20B uses serial tool calls.
    llm = openai.LLM(
        model=config.groq_model, base_url=config.groq_url, api_key=config.groq_key,
        max_completion_tokens=384, max_retries=0, timeout=httpx.Timeout(10, connect=4),
        parallel_tool_calls=False, _strict_tool_schema=False, extra_body=config.groq_reasoning(),
    )
    stt = deepgram.STT(model=config.stt_model, language=config.stt_language,
                       api_key=config.deepgram_key, base_url=config.stt_url)
    tts = deepgram.TTS(model=config.tts_model, api_key=config.deepgram_key, base_url=config.tts_url)
    return stt, llm, tts
