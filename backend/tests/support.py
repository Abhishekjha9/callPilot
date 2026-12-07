"""Shared helpers that isolate PostgreSQL integration tests.

Integration tests run against a dedicated database named by CALLPILOT_TEST_DATABASE_URL. Before each test the
schema is migrated to head and every application table is emptied, so rows left by earlier runs (queued jobs,
open calls, leads) can never influence the next test. The reset refuses to touch any database that is not
clearly a test database, and never the database configured in DATABASE_URL for the application.
"""
import asyncio
import os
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
