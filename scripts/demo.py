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
import webbrowser
from dataclasses import dataclass
from pathlib import Path
from secrets import token_urlsafe
from urllib.error import URLError
from urllib.parse import quote
from urllib.request import ProxyHandler, build_opener
from uuid import UUID, uuid4

try:
    import asyncpg
    from alembic.script import ScriptDirectory
except ImportError as exc:
    raise SystemExit("Run this launcher with .venv/bin/python and the existing CallPilot dependencies.") from exc

EMAIL = "interviewer@example.test"
ROOT = Path(__file__).resolve().parents[1]
DEMO = ROOT / ".callpilot" / "interview-demo"
API, WEB, N8N, LIVEKIT, OLLAMA = 18080, 13000, 15678, 17880, 11435
HTTP = build_opener(ProxyHandler({}))
DASHBOARD_URL = f"http://localhost:{WEB}/dashboard/demo"
N8N_URL = f"http://127.0.0.1:{N8N}"
DOCS_URL = f"http://127.0.0.1:{API}/docs"
MODEL = "llama3.2:3b"
STARTUP_TIMEOUT = 90


async def postgres(role, port, database):
    try:
        return await asyncpg.connect(user=role, host="127.0.0.1", port=port, database=database, timeout=4)
    except (OSError, TimeoutError, asyncpg.PostgresError) as exc:
        raise RuntimeError(
            f"PostgreSQL could not open {database} as {role} on 127.0.0.1:{port}. "
            "Check the existing local server and role in the README. No data was reset."
        ) from exc


async def create_database(role, port, name):
    connection = await postgres(role, port, "postgres")
    try:
        await connection.execute(f'CREATE DATABASE "{name}"')  # name is generated UUID hex
    finally:
        await connection.close()


async def check_database(role, port, database):
    connection = await postgres(role, port, database)
    try:
        revision = await connection.fetchval("SELECT version_num FROM alembic_version")
    except asyncpg.UndefinedTableError:
        revision = None
    finally:
        await connection.close()
    head = ScriptDirectory(str(ROOT / "backend/migrations")).get_current_head()
    if revision != head:
        raise RuntimeError(
            f"Demo database {database} has schema {revision or 'uninitialized'} and needs {head}. "
            "Back it up before applying the pending migrations. The launcher left it untouched."
        )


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
        "OLLAMA_NO_CLOUD": "1", "OLLAMA_MODEL": MODEL, "OLLAMA_MODELS": str(ROOT / "voice-agent/models/ollama"),
        "HF_HUB_OFFLINE": "1", "HF_HOME": str(ROOT / "voice-agent/models/huggingface"),
    }


@dataclass
class Service:
    name: str
    process: subprocess.Popen
    log: Path
    log_offset: int


def spawn(name, command, env, log, *, cwd=ROOT) -> Service:
    with log.open("ab") as stream:
        stream.seek(0, os.SEEK_END)
        offset = stream.tell()
        process = subprocess.Popen(command, cwd=cwd, env=env, stdout=stream, stderr=subprocess.STDOUT,
                                   start_new_session=True)
    return Service(name, process, log, offset)


def stop_services(services):
    # Include descendants even if a launcher such as pnpm has already exited.
    for service in reversed(services):
        try:
            os.killpg(service.process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    deadline = time.monotonic() + 8
    for service in reversed(services):
        try:
            service.process.wait(timeout=max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            pass
    for service in reversed(services):
        try:
            os.killpg(service.process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        service.process.wait()


def run_logged(command, env, log, *, cwd=ROOT):
    service = spawn("demo setup", command, env, log, cwd=cwd)
    try:
        code = service.process.wait(timeout=STARTUP_TIMEOUT)
        if code:
            raise RuntimeError(f"Demo setup command {command[0]} exited ({code}). See {log}.")
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"Demo setup timed out running {command[0]}. See {log}.") from exc
    finally:
        stop_services([service])


def ensure_alive(services):
    for service in services:
        if (code := service.process.poll()) is not None:
            raise RuntimeError(f"{service.name} exited ({code}). See {service.log}.")


def wait_ready(service, services, description, probe):
    deadline = time.monotonic() + STARTUP_TIMEOUT
    while time.monotonic() < deadline:
        ensure_alive(services)
        if probe():
            ensure_alive(services)
            print(f"Ready   {service.name}", flush=True)
            return
        time.sleep(0.3)
    raise RuntimeError(f"{service.name} did not become ready ({description}). See {service.log}.")


def http_ready(url, validate=None):
    try:
        with HTTP.open(url, timeout=2) as response:
            return response.status == 200 and (validate is None or validate(json.load(response)))
    except (OSError, URLError, ValueError):
        return False


def logged(service, marker):
    with service.log.open("rb") as stream:
        stream.seek(service.log_offset)
        return marker in stream.read()


def require_model():
    if not http_ready(f"http://127.0.0.1:{OLLAMA}/api/tags",
                      lambda body: any(item.get("name") == MODEL for item in body.get("models", []))):
        raise RuntimeError(f"Ollama is ready but {MODEL} is missing from the local demo models. See the README.")


def check_ports(ports, kind=socket.SOCK_STREAM):
    for port in ports:
        with socket.socket(type=kind) as test:
            if kind == socket.SOCK_STREAM:
                test.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                test.bind(("127.0.0.1", port))
                if kind == socket.SOCK_STREAM:
                    test.listen()
            except OSError as exc:
                protocol = "TCP" if kind == socket.SOCK_STREAM else "UDP"
                raise RuntimeError(
                    f"Demo {protocol} port {port} is in use. Stop the conflicting process or use the running demo."
                ) from exc


def check_voice_assets():
    models = ROOT / "voice-agent/models"
    if not all((models / filename).is_file()
               for filename in ("en_US-lessac-medium.onnx", "en_US-lessac-medium.onnx.json")):
        raise RuntimeError("The local Piper voice en_US-lessac-medium is missing. Use --guided-only or check the README.")
    whisper = models / "huggingface/hub/models--Systran--faster-whisper-base.en/snapshots"
    if not any(path.is_file() for path in whisper.glob("*/model.bin")):
        raise RuntimeError("The local Whisper base.en model is missing. Use --guided-only or check the README.")


def open_dashboard():
    try:
        if webbrowser.open(DASHBOARD_URL):
            return
    except (OSError, webbrowser.Error):
        pass
    print("Could not open the browser. Open the interview demo URL above.", file=sys.stderr, flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reset", action="store_true", help="Create a fresh generation and preserve earlier ones.")
    parser.add_argument("--guided-only", action="store_true", help="Skip the LiveKit server and voice agent.")
    parser.add_argument("--open", action="store_true", help="Open the interview dashboard after readiness checks pass.")
    parser.add_argument("--n8n-bin", metavar="PATH", help="Use an existing n8n executable.")
    args = parser.parse_args()
    os.umask(0o077)
    os.chdir(ROOT)
    local_bin = DEMO / "bin"
    if local_bin.is_dir():
        os.environ["PATH"] = str(local_bin) + os.pathsep + os.environ.get("PATH", os.defpath)
    n8n = shutil.which(args.n8n_bin or os.getenv("CALLPILOT_N8N_BIN", "n8n"))
    for binary in ("pnpm", "ollama", *(() if args.guided_only else ("livekit-server",))):
        if not shutil.which(binary):
            raise RuntimeError(f"Missing {binary}. See the local demo prerequisites.")
    if not n8n:
        raise RuntimeError("n8n was not found. Pass --n8n-bin PATH to an existing installation or set CALLPILOT_N8N_BIN.")
    try:
        pg_port = int(os.getenv("CALLPILOT_DEMO_PG_PORT", "55432"))
    except ValueError as exc:
        raise ValueError("CALLPILOT_DEMO_PG_PORT must be a PostgreSQL port number.") from exc
    if not 1 <= pg_port <= 65535:
        raise ValueError("CALLPILOT_DEMO_PG_PORT must be between 1 and 65535.")
    if not args.guided_only:
        check_voice_assets()
    DEMO.mkdir(parents=True, exist_ok=True)
    with (DEMO / "lock").open("a") as lock:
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
    if current["id"] != UUID(current["id"]).hex or current["database"] != f"cp_demo_{current['id']}_test":
        raise RuntimeError("Invalid demo database marker.")
    folder = DEMO / current["id"]
    env = setup_environment(folder, current, n8n, pg_port)
    if args.guided_only:
        env.update(CALLPILOT_MOCK_VOICE_DISABLED="1", NEXT_PUBLIC_CALLPILOT_DEMO_VOICE_DISABLED="1")
    check_ports([API, WEB, N8N, OLLAMA, 15679] + ([] if args.guided_only else [LIVEKIT, 17881]))
    if not args.guided_only:
        check_ports([17882], socket.SOCK_DGRAM)
    if not fresh:
        asyncio.run(check_database(current["role"], pg_port, current["database"]))
        if not (folder / "n8n/.n8n/database.sqlite").is_file():
            raise RuntimeError(f"The saved n8n database is missing under {folder / 'n8n'}. Restore that folder before starting.")
    folder.mkdir(exist_ok=True)
    # n8n may write package metadata in its working directory.
    n8n_folder = folder / "n8n"
    n8n_folder.mkdir(exist_ok=True)
    run_logged([n8n, "--version"], env, folder / "setup.log", cwd=n8n_folder)
    if fresh:
        asyncio.run(create_database(current["role"], pg_port, current["database"]))
        run_logged([sys.executable, "-m", "alembic", "-c", "backend/alembic.ini", "upgrade", "head"], env, folder / "setup.log")
        definitions = folder / "workflows"
        definitions.mkdir()
        run_logged([sys.executable, "-m", "scripts.demo_seed"], {**env, "DEMO_FOLDER": str(definitions),
                   "DEMO_EMAIL": EMAIL, "DEMO_PASSWORD": current["password"]}, folder / "setup.log")
        launcher = ["sh", str(ROOT / "automation/start-node.sh")]
        run_logged([*launcher, "import:workflow", "--separate", f"--input={definitions}"], env, folder / "setup.log", cwd=n8n_folder)
        for spec in sorted(definitions.glob("*.json")):
            run_logged([*launcher, "publish:workflow", f"--id={spec.stem}"], env, folder / "setup.log", cwd=n8n_folder)
        marker = pointer.with_suffix(".new")
        marker.write_text(json.dumps(current))
        marker.replace(pointer)

    print(f"Ready   PostgreSQL on 127.0.0.1:{pg_port} ({current['database']})", flush=True)
    children = []

    def start(name, command, url=None, *, validate=None, marker=None, also=None, cwd=ROOT):
        print(f"Starting {name}…", flush=True)
        log_name = name.lower().replace(" ", "-")
        service = spawn(name, command, env, folder / f"{log_name}.log", cwd=cwd)
        children.append(service)
        if url:
            wait_ready(service, children, url, lambda: http_ready(url, validate) and (not also or http_ready(also)))
        else:
            wait_ready(service, children, "startup log", lambda: logged(service, marker))
        return service

    try:
        start("Backend", [sys.executable, "-m", "uvicorn", "backend.app.main:app", "--host", "127.0.0.1",
                                    "--port", str(API)], f"http://127.0.0.1:{API}/health",
                        validate=lambda body: body.get("testEnvironment") and body.get("livekitConfigured"), also=DOCS_URL)
        start("n8n", ["sh", str(ROOT / "automation/start-node.sh")], N8N_URL + "/healthz",
              validate=lambda body: body.get("status") == "ok", also=N8N_URL, cwd=n8n_folder)
        start("Ollama", ["ollama", "serve"], f"http://127.0.0.1:{OLLAMA}/api/tags",
              validate=lambda body: isinstance(body.get("models"), list))
        require_model()
        if not args.guided_only:
            config = folder / "livekit.yaml"
            config.write_text(f"port: {LIVEKIT}\nrtc:\n  tcp_port: 17881\n  udp_port: 17882\n")
            start("LiveKit", ["livekit-server", "--dev", "--bind", "127.0.0.1", "--node-ip", "127.0.0.1",
                              "--config", str(config)], f"http://127.0.0.1:{LIVEKIT}/")
            start("Voice agent", [sys.executable, "voice-agent/agent.py", "start"], marker=b'"message": "registered worker"')
        start("Background worker", [sys.executable, "-m", "backend.app.worker"], marker=b"Background worker ready")
        start("Frontend", ["pnpm", "--dir", "frontend", "dev", "--port", str(WEB)], DASHBOARD_URL)
        print(f"\nInterview demo: {DASHBOARD_URL}\nn8n editor:     {N8N_URL}\nAPI docs:       {DOCS_URL}"
              f"\nSynthetic login: {EMAIL}\nPassword: {current['password']}\nLogs: {folder}"
              "\nPress Ctrl+C to stop the demo services. PostgreSQL stays running.", flush=True)
        if args.open:
            open_dashboard()
        while True:
            ensure_alive(children)
            time.sleep(1)
    finally:
        if children:
            print("Stopping demo services…", flush=True)
            stop_services(children)


if __name__ == "__main__":
    signal.signal(signal.SIGINT, signal.default_int_handler)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        main()
    except KeyboardInterrupt:
        pass
    except (OSError, ValueError, KeyError, RuntimeError, asyncpg.PostgresError) as exc:
        raise SystemExit(str(exc)) from exc
