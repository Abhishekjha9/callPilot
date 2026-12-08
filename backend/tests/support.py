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

from backend.app.models import ALEX_ID, DEFAULT_ORG_ID

ROOT = Path(__file__).resolve().parents[2]
ALEMBIC_INI = str(Path(__file__).resolve().parents[1] / "alembic.ini")
KEEP = {"alembic_version"}
PRODUCTION_DATA = (ROOT / ".callpilot").resolve()
# One private scratch area per test process: tests never fall back to production recording or secret paths.
SCRATCH = Path(tempfile.mkdtemp(prefix="callpilot-tests-"))
# The developer .env may cap this machine at one line; tests open many calls and patch the cap where they test it.
os.environ["CALLPILOT_MAX_CONCURRENT_CALLS"] = "100"


def isolate_storage():
    """Point recordings and secrets at test-only paths unless a test chose its own, and refuse production paths."""
    os.environ.setdefault("CALLPILOT_MAX_CONCURRENT_CALLS", "100")  # tests open many calls; admission has its own test
    os.environ.setdefault("RECORDING_DIR", str(SCRATCH / "recordings"))
    os.environ.setdefault("CALLPILOT_SECRET_FILE", str(SCRATCH / "integration-secrets.json"))
    os.environ.setdefault("CALLPILOT_SECRETS_KEY_FILE", str(SCRATCH / "keys" / "secrets.key"))
    os.environ.setdefault("CALLPILOT_MAIL_DIR", str(SCRATCH / "mail"))
    os.environ.setdefault("CALLPILOT_SCRYPT_N", "1024")  # fast hashing in tests only; production uses 2**15
    os.environ.setdefault("CALLPILOT_AUTH_RATE_SCALE", "1000")  # rate-limit tests set this back to 1
    for name in ("RECORDING_DIR", "CALLPILOT_SECRET_FILE", "CALLPILOT_MAIL_DIR"):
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
            )) if row[0] not in KEEP and row[0] not in ("agents", "organizations")]
            if tables:
                await db.execute(text("TRUNCATE " + ", ".join(f'"{name}"' for name in tables) + " CASCADE"))
            await db.execute(text("DELETE FROM agents WHERE id <> :alex"), {"alex": ALEX_ID})
            await db.execute(text("DELETE FROM organizations WHERE id <> :default"), {"default": DEFAULT_ORG_ID})
            await db.execute(text("UPDATE organizations SET max_concurrent_calls = NULL WHERE id = :default"),
                             {"default": DEFAULT_ORG_ID})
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


TEST_PASSWORD = "synthetic-test-password-1"


def create_user(email, *, role="owner", organization_id=DEFAULT_ORG_ID, password=TEST_PASSWORD, name="Test user"):
    """Create a user (and membership) directly in the test database. Returns the user id."""
    from uuid import uuid4
    from backend.app.auth import hash_password

    isolate_storage()
    user_id = uuid4()

    async def run():
        engine = create_async_engine(test_database_url())
        try:
            async with engine.begin() as db:
                existing = await db.scalar(text("SELECT id FROM users WHERE lower(email) = lower(:email)"), {"email": email})
                uid = existing or user_id
                if existing is None:
                    await db.execute(text("INSERT INTO users (id, email, name, password_hash) VALUES (:id, :email, :name, :hash)"),
                                     {"id": uid, "email": email.lower(), "name": name, "hash": hash_password(password)})
                if organization_id is not None:
                    await db.execute(text("INSERT INTO memberships (organization_id, user_id, role) VALUES (:org, :id, :role) "
                                          "ON CONFLICT (organization_id, user_id) DO UPDATE SET role = excluded.role"),
                                     {"org": organization_id, "id": uid, "role": role})
                return uid
        finally:
            await engine.dispose()
    return asyncio.run(run())


def sign_in(client, email="owner@example.test", *, role="owner", organization_id=DEFAULT_ORG_ID):
    """Create the account if needed and sign the test client in. Returns the login response."""
    create_user(email, role=role, organization_id=organization_id)
    response = client.post("/api/auth/login", json={"email": email, "password": TEST_PASSWORD})
    response.raise_for_status()
    return response
