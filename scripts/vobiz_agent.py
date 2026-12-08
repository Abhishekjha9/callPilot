"""Run the normal CallPilot agent against dedicated private Voice API RTC."""
import os
import sys
from pathlib import Path

from backend.app.vobiz_voice import gateway_settings


def main():
    rtc, _ = gateway_settings()
    os.environ.update(LIVEKIT_URL=rtc.url, LIVEKIT_API_KEY=rtc.key,
                      LIVEKIT_API_SECRET=rtc.secret, CALLPILOT_INFERENCE_MODE="cloud")
    agent = Path(__file__).resolve().parents[1] / "voice-agent" / "agent.py"
    os.execv(sys.executable, [sys.executable, str(agent), "start"])


if __name__ == "__main__":
    main()
