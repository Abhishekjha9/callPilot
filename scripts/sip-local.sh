#!/bin/sh
# Native local preflight services. No dialing or public listener configuration.
set -eu
cd "$(dirname "$0")/.."
case "${1:-}" in
  up) exec .venv/bin/python -m scripts.sip_preflight ;;
  redis)
    command -v redis-server >/dev/null || { echo "redis-server is missing." >&2; exit 1; }
    exec redis-server --bind 127.0.0.1 --protected-mode yes --port 6379 --save "" --appendonly no ;;
  livekit|bridge)
    binary=livekit-server
    if [ "$1" = bridge ]; then binary=${CALLPILOT_SIP_BIN:-.callpilot/sip-local/bin/livekit-sip}; if [ ! -x "$binary" ] && [ -z "${CALLPILOT_SIP_BIN:-}" ]; then binary=livekit-sip; fi; fi
    command -v "$binary" >/dev/null || { echo "$binary is missing." >&2; exit 1; }
    if [ "$1" = bridge ] && [ -n "${CALLPILOT_SIP_BRIDGE_CONFIG:-}" ]; then
      exec "$binary" --config "$CALLPILOT_SIP_BRIDGE_CONFIG"
    fi
    config=$(.venv/bin/python - "$1" <<'PY'
import json
import os
import sys
from pathlib import Path
from tempfile import mkstemp

from backend.app.config import Settings

settings = Settings.from_env()
if settings.url != "ws://127.0.0.1:7880" or len(settings.secret) < 32:
    sys.exit("Set LIVEKIT_URL=ws://127.0.0.1:7880 and a private 32-character or longer LiveKit secret.")
redis = {"address": "127.0.0.1:6379"}
if sys.argv[1] == "livekit":
    config = {"port": 7880, "redis": redis, "keys": {settings.key: settings.secret},
              "rtc": {"node_ip": "127.0.0.1", "use_external_ip": False, "tcp_port": 0, "udp_port": 7882,
                      "enable_loopback_candidate": True, "ips": {"includes": ["127.0.0.1/32"]}}}
else:
    config = {"redis": redis, "api_key": settings.key, "api_secret": settings.secret,
              "ws_url": settings.url, "listen_ip": "127.0.0.1", "sip_port": 5060,
              "health_port": 0, "rtp_port": "10000-10100", "max_active_calls": 1,
              "use_external_ip": False, "logging": {"level": "warn"}}
folder = Path(".callpilot/sip-local").resolve()
folder.mkdir(mode=0o700, parents=True, exist_ok=True)
fd, path = mkstemp(dir=folder, suffix=".yaml", prefix=sys.argv[1] + "-")
with os.fdopen(fd, "w") as handle:
    json.dump(config, handle)
print(path)
PY
)
    trap 'rm -f "$config"' EXIT
    trap 'exit 143' TERM
    trap 'exit 130' INT
    if [ "$1" = livekit ]; then
      "$binary" --bind 127.0.0.1 --config "$config"
    else
      "$binary" --config "$config"
    fi ;;
  *) echo "Usage: sh scripts/sip-local.sh {up|redis|livekit|bridge}" >&2; exit 2 ;;
esac
