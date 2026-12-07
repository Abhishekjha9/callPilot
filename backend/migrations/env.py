import asyncio

from alembic import context
from sqlalchemy.ext.asyncio import create_async_engine

from backend.app import config
from backend.app.database import database_url
from backend.app.models import Base


def migrate(connection):
    context.configure(connection=connection, target_metadata=Base.metadata)
    with context.begin_transaction():
        context.run_migrations()


async def online():
    engine = create_async_engine(database_url())
    try:
        async with engine.connect() as connection:
            await connection.run_sync(migrate)
    finally:
        await engine.dispose()


if not database_url():
    raise RuntimeError("Set DATABASE_URL before running migrations.")
if context.is_offline_mode():
    context.configure(url=database_url(), target_metadata=Base.metadata, literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()
else:
    asyncio.run(online())
