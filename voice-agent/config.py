import os
import sys
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parent))
if os.getenv("CALLPILOT_DEMO_ISOLATED") != "1":
    load_dotenv(ROOT / ".env")
    load_dotenv(ROOT.parent / ".env")

OLLAMA_URL = os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434").rstrip("/")
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "llama3.2:3b")
WHISPER_MODEL = os.getenv("WHISPER_MODEL", "base.en")
WHISPER_DEVICE = os.getenv("WHISPER_DEVICE", "cpu")
WHISPER_COMPUTE_TYPE = os.getenv("WHISPER_COMPUTE_TYPE", "int8")
PIPER_MODEL = ROOT / "models" / f'{os.getenv("PIPER_VOICE", "en_US-lessac-medium")}.onnx'


def validate_livekit():
    url = urlsplit(os.getenv("LIVEKIT_URL", ""))
    local = url.scheme == "ws" and url.hostname in {"localhost", "127.0.0.1", "::1"}
    if (url.scheme != "wss" and not local) or not url.hostname or url.hostname.startswith("your_project") or not all(
        os.getenv(key, "").strip() for key in ("LIVEKIT_API_KEY", "LIVEKIT_API_SECRET")
    ):
        raise SystemExit("Set LIVEKIT_URL (wss://), LIVEKIT_API_KEY and LIVEKIT_API_SECRET in voice-agent/.env.")
