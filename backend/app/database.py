import os
from datetime import datetime, timezone

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine


def now():
    return datetime.now(timezone.utc)


def database_url():
    return os.getenv("DATABASE_URL", "")


def open_database():
    url = database_url()
    if not url:
        return None, None
    engine = create_async_engine(url, pool_pre_ping=True)
    return engine, async_sessionmaker(engine, expire_on_commit=False)
