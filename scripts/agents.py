"""Start the cloud worker and, in Teler sandbox mode, its separate private RTC worker."""
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from dotenv import load_dotenv

from backend.app.vobiz_voice import gateway_settings

ROOT = Path(__file__).resolve().parents[1]


def private_required() -> bool:
    return os.getenv("CALLPILOT_TELER_ENABLED") == "1"


def main():
    load_dotenv(ROOT / ".env")
    cloud_url = os.getenv("LIVEKIT_URL", "").strip()
    if not private_required():
        os.execv(sys.executable, [sys.executable, str(ROOT / "voice-agent" / "agent.py"), "start"])
    private_rtc, _ = gateway_settings()
    if not cloud_url or cloud_url == private_rtc.url:
        raise SystemExit("Cloud and Teler workers require different LiveKit URLs.")

    # The private launcher replaces only its own child environment. The cloud
    # child keeps LIVEKIT_URL from .env, and both use the same backend API.
    children = []
    stopping = False

    def stop(*_):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        children.append(subprocess.Popen([sys.executable, str(ROOT / "voice-agent" / "agent.py"), "start"]))
        children.append(subprocess.Popen([sys.executable, "-m", "scripts.vobiz_agent"], cwd=ROOT))
        while not stopping:
            if any(child.poll() is not None for child in children):
                return 1  # Never leave only one of the two workers running.
            time.sleep(0.5)
        return 0
    finally:
        for child in children:
            if child.poll() is None:
                child.terminate()
        for child in children:
            try:
                child.wait(timeout=8)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()


if __name__ == "__main__":
    raise SystemExit(main())
