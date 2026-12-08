"""Verify the existing Cloud trunk without creating rooms, trunks, or calls."""
import asyncio

from fastapi import HTTPException

from backend.app.config import Settings
from backend.app.sip_outbound import is_cloud, provider_configuration, verify_cloud


async def main():
    try:
        settings = Settings.from_env()
        if not is_cloud(settings):
            raise SystemExit("Set LIVEKIT_URL to your wss:// project URL on livekit.cloud.")
        cfg = provider_configuration(settings)
        await verify_cloud(settings, cfg)
    except HTTPException as exc:
        raise SystemExit(exc.detail) from None
    except ValueError:
        raise SystemExit("Check LIVEKIT_URL, LIVEKIT_API_KEY and LIVEKIT_API_SECRET.") from None
    print("PASS: LiveKit Cloud authenticated, existing Vobiz outbound trunk found, destination_country=IN, caller ID listed.")
    print("Confirm India-only SIP and WebRTC project pinning separately. No call was placed.")


if __name__ == "__main__":
    asyncio.run(main())
