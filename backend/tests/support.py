"""Shared helpers that isolate PostgreSQL integration tests.

Integration tests run against a dedicated database named by CALLPILOT_TEST_DATABASE_URL. Before each test the
schema is migrated to head and every application table is emptied, so rows left by earlier runs (queued jobs,
open calls, leads) can never influence the next test. The reset refuses to touch any database that is not
clearly a test database, and never the database configured in DATABASE_URL for the application.
"""
import asyncio
import os
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

from alembic import command
from alembic.config import Config
from dotenv import dotenv_values
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from backend.app.models import ALEX_ID

ROOT = Path(__file__).resolve().parents[2]
ALEMBIC_INI = str(Path(__file__).resolve().parents[1] / "alembic.ini")
KEEP = {"alembic_version"}
PRODUCTION_DATA = (ROOT / ".callpilot").resolve()
# One private scratch area per test process: tests never fall back to production recording or secret paths.
SCRATCH = Path(tempfile.mkdtemp(prefix="callpilot-tests-"))


def isolate_storage():
    """Point recordings and secrets at test-only paths unless a test chose its own, and refuse production paths."""
    os.environ.setdefault("CALLPILOT_MAX_CONCURRENT_CALLS", "100")  # tests open many calls; admission has its own test
    os.environ.setdefault("RECORDING_DIR", str(SCRATCH / "recordings"))
    os.environ.setdefault("CALLPILOT_SECRET_FILE", str(SCRATCH / "integration-secrets.json"))
    os.environ.setdefault("CALLPILOT_SECRETS_KEY_FILE", str(SCRATCH / "keys" / "secrets.key"))
    for name in ("RECORDING_DIR", "CALLPILOT_SECRET_FILE"):
        path = Path(os.environ[name]).resolve()
        if path == PRODUCTION_DATA or PRODUCTION_DATA in path.parents:
            raise RuntimeError(f"Refusing to run tests with {name} inside the production data directory.")


def _identity(url):
    parts = urlsplit(url.replace("+asyncpg", ""))
    return (parts.hostname or "localhost", parts.port or 5432, parts.path.lstrip("/"))


def test_database_url():
    url = os.getenv("CALLPILOT_TEST_DATABASE_URL", "")
    if not url:
        raise RuntimeError("Set CALLPILOT_TEST_DATABASE_URL to a dedicated test database.")
    name = _identity(url)[2]
    if not name.endswith("_test"):
        raise RuntimeError("The integration test database name must end with _test.")
    configured = [value for value in (
        dotenv_values(ROOT / ".env").get("DATABASE_URL"),
        dotenv_values(ROOT / "backend" / ".env").get("DATABASE_URL"),
    ) if value]
    if any(_identity(value) == _identity(url) for value in configured):
        raise RuntimeError("Refusing to reset the application database.")
    return url


async def _truncate(url):
    engine = create_async_engine(url)
    try:
        async with engine.begin() as db:
            tables = [row[0] for row in await db.execute(text(
                "SELECT tablename FROM pg_tables WHERE schemaname = current_schema()"
            )) if row[0] not in KEEP and row[0] != "agents"]
            if tables:
                await db.execute(text("TRUNCATE " + ", ".join(f'"{name}"' for name in tables) + " CASCADE"))
            await db.execute(text("DELETE FROM agents WHERE id <> :alex"), {"alex": ALEX_ID})
    finally:
        await engine.dispose()


def reset_test_database():
    """Migrate the dedicated test database to head and empty every application table except the seeded agent."""
    url = test_database_url()
    isolate_storage()
    previous = os.environ.get("DATABASE_URL")
    os.environ["DATABASE_URL"] = url
    try:
        command.upgrade(Config(ALEMBIC_INI), "head")
    finally:
        if previous is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = previous
    asyncio.run(_truncate(url))
    return url
