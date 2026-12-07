import httpx2 as httpx
from livekit.agents import APIConnectOptions
from livekit.plugins import openai

from config import OLLAMA_MODEL, OLLAMA_URL

LLM_CONNECT_OPTIONS = APIConnectOptions(max_retry=1, timeout=35)


def verify_ollama():
    try:
        response = httpx.post(f"{OLLAMA_URL}/api/show", json={"model": OLLAMA_MODEL}, timeout=10)
        response.raise_for_status()
    except httpx.HTTPError as exc:
        raise RuntimeError(f"Ollama model unavailable. Start Ollama and run: ollama pull {OLLAMA_MODEL}") from exc


def create_llm():
    return openai.LLM(
        model=OLLAMA_MODEL,
        base_url=f"{OLLAMA_URL}/v1",
        api_key="ollama",
        temperature=0.3,
        max_completion_tokens=128,
        timeout=httpx.Timeout(35, connect=5),
    )
