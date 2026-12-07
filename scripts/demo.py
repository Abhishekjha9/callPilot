"""Start or refresh a local interview workspace without dropping databases or files."""
import argparse
import asyncio
import fcntl
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from secrets import token_urlsafe
from urllib.error import URLError
from urllib.parse import quote
from urllib.request import ProxyHandler, build_opener
from uuid import UUID, uuid4

import asyncpg

EMAIL = "interviewer@example.test"
ROOT = Path(__file__).resolve().parents[1]
DEMO = ROOT / ".callpilot" / "interview-demo"
API, WEB, N8N, LIVEKIT, OLLAMA = 18080, 13000, 15678, 17880, 11435
HTTP = build_opener(ProxyHandler({}))


async def create_database(role, port, name):
    connection = await asyncpg.connect(user=role, host="127.0.0.1", port=port, database="postgres")
    try:
        await connection.execute(f'CREATE DATABASE "{name}"')  # name is generated UUID hex
    finally:
        await connection.close()


def setup_environment(folder, state, n8n, pg_port):
    role = state["role"]
    return {
        **{key: os.environ[key] for key in ("PATH", "HOME", "USER", "TMPDIR", "LANG") if key in os.environ},
        "PYTHONPATH": str(ROOT), "CALLPILOT_DEMO_ISOLATED": "1", "CALLPILOT_ENV": "test",
        "DATABASE_URL": f"postgresql+asyncpg://{quote(role, safe='')}@127.0.0.1:{pg_port}/{state['database']}",
        "CALLPILOT_MOCK_TELEPHONY": "1", "CALLPILOT_MOCK_INR_PER_MINUTE": os.getenv("CALLPILOT_MOCK_INR_PER_MINUTE", "0.38"),
        "CALLPILOT_SERVICE_KEY": state["service_key"], "CALLPILOT_API_URL": f"http://127.0.0.1:{API}",
        "RECORDING_DIR": str(folder / "recordings"), "CALLPILOT_MAIL_DIR": str(folder / "mail"),
        "CALLPILOT_SECRET_FILE": str(folder / "integrations.json"), "CALLPILOT_SECRETS_KEY_FILE": str(folder / "secrets.key"),
        "RECORDING_RETENTION_ENABLED": "0", "FRONTEND_ORIGIN": f"http://localhost:{WEB}",
        "NEXT_PUBLIC_API_URL": f"http://localhost:{API}", "NEXT_PUBLIC_CALLPILOT_DEMO": "1",
        "NEXT_TELEMETRY_DISABLED": "1", "CALLPILOT_MAX_CONCURRENT_CALLS": "1",
        "LIVEKIT_URL": f"ws://127.0.0.1:{LIVEKIT}", "LIVEKIT_API_KEY": "devkey", "LIVEKIT_API_SECRET": "secret",
        "CALLPILOT_N8N_BIN": n8n, "CALLPILOT_N8N_PORT": str(N8N), "N8N_RUNNERS_BROKER_PORT": "15679",
        "N8N_USER_FOLDER": str(folder / "n8n"), "CALLPILOT_N8N_ORIGIN": f"http://127.0.0.1:{N8N}",
        "CALLPILOT_N8N_RECEIVER_ORIGIN": f"http://127.0.0.1:{API}",
        "OLLAMA_HOST": f"127.0.0.1:{OLLAMA}", "OLLAMA_BASE_URL": f"http://127.0.0.1:{OLLAMA}",
        "OLLAMA_NO_CLOUD": "1", "OLLAMA_MODELS": str(ROOT / "voice-agent/models/ollama"),
        "HF_HUB_OFFLINE": "1", "HF_HOME": str(ROOT / "voice-agent/models/huggingface"),
    }


def run_logged(command, env, log):
    with log.open("ab") as stream:
        result = subprocess.run(command, cwd=ROOT, env=env, stdout=stream, stderr=subprocess.STDOUT)
    if result.returncode:
        raise RuntimeError(f"{command[0]} failed. See {log}.")


def wait_ready(url, process, log):
    for _ in range(120):
        if process.poll() is not None:
            break
        try:
            with HTTP.open(url, timeout=1):
                return
        except (OSError, URLError):
            time.sleep(0.5)
    raise RuntimeError(f"Service did not become ready at {url}. See {log}.")


def check_ports(ports):
    for port in ports:
        with socket.socket() as test:
            try:
                test.bind(("127.0.0.1", port))
            except OSError as exc:
                raise RuntimeError(f"Demo port {port} is already in use.") from exc


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reset", action="store_true", help="Create a fresh generation and preserve earlier ones.")
    parser.add_argument("--guided-only", action="store_true", help="Skip the LiveKit server and voice agent.")
    args = parser.parse_args()
    os.umask(0o077)
    os.chdir(ROOT)
    n8n = shutil.which(os.getenv("CALLPILOT_N8N_BIN", "n8n"))
    for binary in ("pnpm", "ollama", *(() if args.guided_only else ("livekit-server",))):
        if not shutil.which(binary):
            raise RuntimeError(f"Missing {binary}. See the local demo prerequisites.")
    if not n8n:
        raise RuntimeError("Set CALLPILOT_N8N_BIN to an installed n8n executable.")
    pg_port = int(os.getenv("CALLPILOT_DEMO_PG_PORT", "55432"))
    DEMO.mkdir(parents=True, exist_ok=True)
    with (DEMO / "lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("The interview demo is already running or shutting down.") from exc
        launch(args, n8n, pg_port)


def launch(args, n8n, pg_port):
    pointer = DEMO / "current.json"
    current = json.loads(pointer.read_text()) if pointer.exists() and not args.reset else None
    fresh = args.reset or current is None
    if fresh:
        generation = uuid4().hex
        current = {"id": generation, "database": f"cp_demo_{generation}_test", "role": os.getenv("USER") or "postgres",
                   "service_key": token_urlsafe(32), "password": token_urlsafe(18)}
    folder = DEMO / current["id"]
    folder.mkdir(exist_ok=True)
    if current["database"] != f"cp_demo_{UUID(current['id']).hex}_test":
        raise RuntimeError("Invalid demo database marker.")
    env = setup_environment(folder, current, n8n, pg_port)
    if args.guided_only:
        env.update(CALLPILOT_MOCK_VOICE_DISABLED="1", NEXT_PUBLIC_CALLPILOT_DEMO_VOICE_DISABLED="1")
    check_ports([API, WEB, N8N, OLLAMA, 15679] + ([] if args.guided_only else [LIVEKIT, 17881]))
    if fresh:
        asyncio.run(create_database(current["role"], pg_port, current["database"]))
        run_logged([sys.executable, "-m", "alembic", "-c", "backend/alembic.ini", "upgrade", "head"], env, folder / "setup.log")
        definitions = folder / "workflows"
        definitions.mkdir()
        run_logged([sys.executable, "-m", "scripts.demo_seed"], {**env, "DEMO_FOLDER": str(definitions),
                   "DEMO_EMAIL": EMAIL, "DEMO_PASSWORD": current["password"]}, folder / "setup.log")
        launcher = ["sh", "automation/start-node.sh"]
        run_logged([*launcher, "import:workflow", "--separate", f"--input={definitions}"], env, folder / "setup.log")
        for spec in sorted(definitions.glob("*.json")):
            run_logged([*launcher, "publish:workflow", f"--id={spec.stem}"], env, folder / "setup.log")
        marker = pointer.with_suffix(".new")
        marker.write_text(json.dumps(current))
        marker.replace(pointer)

    children = []

    def start(name, command, health=None):
        log = folder / f"{name}.log"
        with log.open("ab") as stream:
            process = subprocess.Popen(command, env=env, cwd=ROOT, stdout=stream, stderr=subprocess.STDOUT,
                                       start_new_session=True)
        children.append((name, process, log))
        if health:
            wait_ready(health, process, log)

    try:
        start("backend", [sys.executable, "-m", "uvicorn", "backend.app.main:app", "--host", "127.0.0.1",
                          "--port", str(API)], f"http://127.0.0.1:{API}/health")
        start("n8n", ["sh", "automation/start-node.sh"], f"http://127.0.0.1:{N8N}/healthz")
        start("ollama", ["ollama", "serve"], f"http://127.0.0.1:{OLLAMA}/api/tags")
        if not args.guided_only:
            config = folder / "livekit.yaml"
            config.write_text(f"port: {LIVEKIT}\nrtc:\n  tcp_port: 17881\n  udp_port: 17882\n")
            start("livekit", ["livekit-server", "--dev", "--bind", "127.0.0.1", "--node-ip", "127.0.0.1",
                              "--config", str(config)], f"http://127.0.0.1:{LIVEKIT}/")
            start("agent", [sys.executable, "voice-agent/agent.py", "start"])
        start("worker", [sys.executable, "-m", "backend.app.worker"])
        start("frontend", ["pnpm", "--dir", "frontend", "dev", "--port", str(WEB)], f"http://localhost:{WEB}/login")
        print(f"Interview demo: http://localhost:{WEB}/dashboard/demo\nSynthetic login: {EMAIL}\nPassword: {current['password']}", flush=True)
        while True:
            for name, process, log in children:
                if process.poll() is not None:
                    raise RuntimeError(f"{name} stopped. See {log}.")
            time.sleep(1)
    finally:
        for _, process, _ in reversed(children):
            if process.poll() is None:
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
        for _, process, _ in children:
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        main()
    except KeyboardInterrupt:
        pass
    except (OSError, ValueError, RuntimeError, asyncpg.PostgresError) as exc:
        raise SystemExit(str(exc)) from exc
