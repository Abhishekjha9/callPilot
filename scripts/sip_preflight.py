"""Run only the native loopback SIP infrastructure. Never create trunks or participants."""
import asyncio
import os
import shutil
import signal
import socket
import time
from secrets import token_urlsafe

from aiohttp import ClientTimeout
from livekit import api

from backend.app.config import Settings
from backend.app.sip_outbound import sip_options
from scripts.demo import ROOT, ensure_alive, spawn, stop_services

LOCAL_URL = "ws://127.0.0.1:7880"
RUNTIME = ROOT / ".callpilot/sip-local"


def redis_ping():
    with socket.create_connection(("127.0.0.1", 6379), 1) as conn:
        conn.settimeout(1)
        conn.sendall(b"*1\r\n$4\r\nPING\r\n")
        if not conn.recv(64).startswith(b"+PONG"):
            raise OSError("Redis did not return PONG.")


async def livekit_probe(env):
    timeout = ClientTimeout(total=2)
    async with api.LiveKitAPI(LOCAL_URL, env["LIVEKIT_API_KEY"], env["LIVEKIT_API_SECRET"], timeout=timeout) as client:
        await client.sip.list_sip_outbound_trunk(api.ListSIPOutboundTrunkRequest())


def start_stack():
    os.umask(0o077)
    RUNTIME.mkdir(mode=0o700, parents=True, exist_ok=True)
    env = dict(os.environ)
    env.pop("CALLPILOT_SIP_BRIDGE_CONFIG", None)
    env.update(CALLPILOT_SIP_ENABLED="0", CALLPILOT_SIP_NETWORK_VERIFIED="0")
    try:
        config = Settings.from_env()
    except ValueError:
        config = None
    if config and config.url == LOCAL_URL and len(config.secret) >= 32:
        env.update(LIVEKIT_URL=LOCAL_URL, LIVEKIT_API_KEY=config.key, LIVEKIT_API_SECRET=config.secret)
    else:
        env.update(LIVEKIT_URL=LOCAL_URL, LIVEKIT_API_KEY="callpilot-local", LIVEKIT_API_SECRET=token_urlsafe(32))
        print("Using temporary LiveKit credentials for loopback preflight. Project .env is unchanged.", flush=True)

    private_bridge = RUNTIME / "bin/livekit-sip"
    bridge = env.get("CALLPILOT_SIP_BIN") or (str(private_bridge) if private_bridge.is_file() else "livekit-sip")
    for binary in ("redis-server", "livekit-server", bridge):
        if not shutil.which(binary):
            raise RuntimeError(f"Missing local executable: {binary}")
    env["CALLPILOT_SIP_BIN"] = bridge

    for port, kind in [(6379, socket.SOCK_STREAM), (7880, socket.SOCK_STREAM), (5060, socket.SOCK_STREAM),
                       (5060, socket.SOCK_DGRAM), (7882, socket.SOCK_DGRAM)]:
        with socket.socket(socket.AF_INET, kind) as listener:
            try:
                if kind == socket.SOCK_STREAM:
                    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                listener.bind(("127.0.0.1", port))
                if kind == socket.SOCK_STREAM:
                    listener.listen()
            except OSError as exc:
                raise RuntimeError(f"Port {port} is already in use. Existing services were left alone.") from exc

    services = []
    try:
        for name, probe in (("redis", redis_ping), ("livekit", lambda: asyncio.run(livekit_probe(env))),
                            ("bridge", sip_options)):
            log = RUNTIME / f"{name}.log"
            service = spawn(name, ["sh", "scripts/sip-local.sh", name], env, log)
            services.append(service)
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                ensure_alive(services)
                try:
                    probe()
                except (OSError, TimeoutError, api.TwirpError):
                    time.sleep(0.25)
                else:
                    print(f"Ready: {name}", flush=True)
                    break
            else:
                raise RuntimeError(f"{name} did not pass its local readiness check. See {log}.")
        print("Redis PING, authenticated LiveKit SIP control, and loopback UDP SIP OPTIONS passed.", flush=True)
        print("Provider signaling and RTP remain unverified. Ctrl+C stops only this stack.", flush=True)
        while True:
            ensure_alive(services)
            time.sleep(1)
    finally:
        stop_services(services)


if __name__ == "__main__":
    signal.signal(signal.SIGINT, signal.default_int_handler)
    signal.signal(signal.SIGTERM, lambda *_: exit(0))
    try:
        start_stack()
    except KeyboardInterrupt:
        pass
    except (OSError, RuntimeError) as exc:
        raise SystemExit(str(exc)) from exc
