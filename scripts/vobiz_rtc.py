"""Start a dedicated loopback-only LiveKit node for Vobiz's Voice API gateway."""
import json
import os
import shutil
import signal
import subprocess
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from backend.app.vobiz_voice import gateway_settings


def main():
    rtc, _ = gateway_settings()
    binary = shutil.which("livekit-server")
    if not binary:
        raise SystemExit("Install a compatible official livekit-server or put it on PATH.")
    port = urlsplit(rtc.url).port
    if port != 17901:
        raise SystemExit("The private RTC launcher expects TCP 17901 and UDP 17902.")
    with TemporaryDirectory(prefix="callpilot-vobiz-rtc-") as directory:
        path = os.path.join(directory, "livekit.json")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump({"port": port, "keys": {rtc.key: rtc.secret},
                "rtc": {"node_ip": "127.0.0.1", "use_external_ip": False, "tcp_port": 0,
                        "udp_port": 17902, "enable_loopback_candidate": True,
                        "ips": {"includes": ["127.0.0.1/32"]}}}, handle)
        try:
            signal.signal(signal.SIGTERM, lambda *_: exit(143))
            return subprocess.call([binary, "--bind", "127.0.0.1", "--config", path])
        except KeyboardInterrupt:
            return 130


if __name__ == "__main__":
    raise SystemExit(main())
