"""Isolation guard shared by the end-to-end harnesses and the benchmark.

Every harness calls ``require_isolated()`` before it does anything. It refuses to run unless:

* the API and frontend URLs are loopback addresses,
* this process points at a test database (name ending ``_test``) with an explicit RECORDING_DIR, secret file
  and key file that ``storage_guard`` accepts, and
* the running backend reports ``testEnvironment: true`` on ``/health``.

``python scripts/e2e_guard.py init-env DIR`` writes ``DIR/env`` (mode 0600) with freshly generated synthetic
keys and storage paths inside DIR. Source it before starting the services and the harness. Key values are
never printed.
"""
import os
import secrets
import sys
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

LOOPBACK = {"127.0.0.1", "localhost", "::1", "[::1]"}


class NotIsolated(SystemExit):
    pass


def _local(url: str) -> bool:
    return (urlsplit(url).hostname or "") in LOOPBACK


def local_problems(*urls: str) -> list[str]:
    """Problems with this process's own settings (no network)."""
    from backend.app.storage_guard import environment_problems, is_test_environment

    problems = [f"{url} is not a loopback address." for url in urls if not _local(url)]
    if not os.getenv("DATABASE_URL"):
        problems.append("DATABASE_URL is not set.")
    elif not is_test_environment():
        problems.append("DATABASE_URL does not name a test database (its name must end with _test).")
    problems += environment_problems()
    return problems


def require_isolated(api_url: str, *other_urls: str):
    import httpx

    problems = local_problems(api_url, *other_urls)
    if not problems:
        try:
            health = httpx.get(api_url.rstrip("/") + "/health", timeout=5).json()
        except (httpx.HTTPError, ValueError) as error:
            problems.append(f"Backend health check failed: {type(error).__name__}.")
        else:
            if health.get("testEnvironment") is not True:
                problems.append("The running backend is not using a test database (/health testEnvironment).")
    if problems:
        raise NotIsolated("Refusing to run outside the isolated test environment:\n  - " + "\n  - ".join(problems))


def init_env(directory: Path) -> Path:
    directory = directory.resolve()
    if _overlaps_repo_data(directory):
        raise SystemExit("Choose a directory outside the project's .callpilot data folder.")
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "recordings").mkdir(mode=0o700, exist_ok=True)
    user = os.getenv("USER") or "postgres"
    values = {
        "DATABASE_URL": os.getenv("CALLPILOT_TEST_DATABASE_URL")
        or f"postgresql+asyncpg://{user}@127.0.0.1:55432/callpilot_test",
        "CALLPILOT_ENV": "test",
        "RECORDING_DIR": str(directory / "recordings"),
        "CALLPILOT_SECRET_FILE": str(directory / "integration-secrets.json"),
        "CALLPILOT_SECRETS_KEY_FILE": str(directory / "secrets.key"),
        "CALLPILOT_MAIL_DIR": str(directory / "mail"),
        "CALLPILOT_TEST_EMAIL": f"runner-{secrets.token_hex(6)}@example.test",
        "CALLPILOT_TEST_PASSWORD": secrets.token_urlsafe(24),
        "CALLPILOT_SERVICE_KEY": secrets.token_urlsafe(32),
        "CALLPILOT_MAX_CONCURRENT_CALLS": "1",
        "HF_HOME": str(ROOT / "voice-agent" / "models" / "huggingface"),
    }
    path = directory / "env"
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w") as handle:
        handle.writelines(f'export {key}="{value}"\n' for key, value in values.items())
    return path


def sign_in_synthetic(client):
    credentials = {"email": os.environ["CALLPILOT_TEST_EMAIL"], "password": os.environ["CALLPILOT_TEST_PASSWORD"]}
    response = client.post("/api/auth/login", json=credentials)
    if response.status_code == 401:
        response = client.post("/api/auth/signup", json={
            **credentials, "name": "Synthetic runner", "organization_name": "Synthetic E2E workspace",
        })
    response.raise_for_status()


def _overlaps_repo_data(directory: Path) -> bool:
    data = (ROOT / ".callpilot").resolve()
    return directory == data or data in directory.parents or directory in data.parents


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "init-env":
        print(f"wrote {init_env(Path(sys.argv[2]))} (synthetic keys; values not shown)")
    elif len(sys.argv) == 2 and sys.argv[1] == "check":
        require_isolated(os.getenv("CALLPILOT_API_URL", "http://127.0.0.1:8000"))
        print("isolated test environment: ok")
    else:
        raise SystemExit("Usage: python scripts/e2e_guard.py {init-env DIR | check}")
