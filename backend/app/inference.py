"""Deployment-wide voice and summary provider configuration."""
import os
from dataclasses import dataclass, field
from urllib.parse import urlsplit


def setting(name, default):
    return os.getenv(name, "").strip() or default


def endpoint(name, default):
    value = setting(name, default).rstrip("/")
    parts = urlsplit(value)
    local = parts.hostname in {"localhost", "127.0.0.1", "::1"}
    if (not parts.hostname or not (parts.scheme == "https" or (local and parts.scheme == "http"))
            or parts.username is not None or parts.query or parts.fragment):
        raise ValueError(f"{name} must be an HTTPS endpoint or an HTTP loopback endpoint.")
    return value


@dataclass(frozen=True)
class Inference:
    mode: str
    deepgram_key: str = field(default="", repr=False)
    groq_key: str = field(default="", repr=False)
    stt_url: str = ""
    tts_url: str = ""
    groq_url: str = ""
    stt_model: str = ""
    stt_language: str = ""
    tts_model: str = ""
    groq_model: str = ""

    @classmethod
    def from_env(cls):
        mode = setting("CALLPILOT_INFERENCE_MODE", "auto").lower()
        if mode not in {"cloud", "local", "auto"}:
            raise ValueError("CALLPILOT_INFERENCE_MODE must be cloud, local, or auto.")
        deepgram = os.getenv("DEEPGRAM_API_KEY", "").strip()
        groq = os.getenv("GROQ_API_KEY", "").strip()
        if mode == "auto":
            mode = "cloud" if deepgram or groq else "local"
        if mode == "local":
            return cls(mode)
        return cls(
            mode, deepgram, groq,
            endpoint("DEEPGRAM_STT_URL", "https://api.in.deepgram.com/v1/listen"),
            endpoint("DEEPGRAM_TTS_URL", "https://api.in.deepgram.com/v1/speak"),
            endpoint("GROQ_BASE_URL", "https://api.groq.com/openai/v1"),
            setting("DEEPGRAM_STT_MODEL", "nova-3"),
            setting("DEEPGRAM_STT_LANGUAGE", "en-US"),
            setting("DEEPGRAM_TTS_MODEL", "aura-2-andromeda-en"),
            setting("GROQ_MODEL", "openai/gpt-oss-20b"),
        )

    def missing_keys(self):
        return [name for name, value in (("DEEPGRAM_API_KEY", self.deepgram_key), ("GROQ_API_KEY", self.groq_key))
                if not value]

    def require_cloud_keys(self):
        if missing := self.missing_keys():
            raise ValueError("Cloud inference requires " + " and ".join(missing) + ".")

    def groq_reasoning(self):
        if self.groq_model in {"openai/gpt-oss-20b", "openai/gpt-oss-120b"}:
            return {"reasoning_effort": "low", "include_reasoning": False}
        return {}
