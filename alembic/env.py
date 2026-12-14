"""命令行使用异步连接，测试可传入临时库的同步连接。"""

import asyncio

from sqlalchemy import Connection

from alembic import context
from refund_guard.persistence.clients import database_url, engine_for
from refund_guard.persistence.models import Base


def migrate(connection: Connection | None = None):
    context.configure(
        connection=connection,
        url=database_url() if connection is None else None,
        target_metadata=Base.metadata,
        literal_binds=connection is None,
    )
    with context.begin_transaction():
        context.run_migrations()


async def online():
    engine = engine_for()
    try:
        async with engine.connect() as connection:
            await connection.run_sync(migrate)
    finally:
        await engine.dispose()


if context.is_offline_mode():
    migrate()
elif "connection" in context.config.attributes:
    migrate(context.config.attributes["connection"])
else:
    asyncio.run(online())
