import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
if os.getenv("CALLPILOT_DEMO_ISOLATED") != "1":
    load_dotenv(ROOT / ".env")
    load_dotenv(ROOT.parent / ".env")


@dataclass(frozen=True)
class Settings:
    url: str
    key: str
    secret: str

    @classmethod
    def from_env(cls):
        url = os.getenv("LIVEKIT_URL", "")
        key = os.getenv("LIVEKIT_API_KEY", "")
        secret = os.getenv("LIVEKIT_API_SECRET", "")
        endpoint = urlsplit(url)
        local = endpoint.scheme == "ws" and endpoint.hostname in {"localhost", "127.0.0.1", "::1"}
        if (endpoint.scheme != "wss" and not local) or not endpoint.hostname or endpoint.hostname.startswith("your_project") or not key.strip() or not secret.strip():
            raise ValueError("Set LIVEKIT_URL (wss://), LIVEKIT_API_KEY and LIVEKIT_API_SECRET.")
        return cls(url, key, secret)
