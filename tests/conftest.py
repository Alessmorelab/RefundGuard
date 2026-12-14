"""每个用例使用独立的临时 PostgreSQL 库。允许真实提交和跨连接可见。"""

from uuid import uuid4

import pytest
from alembic.config import Config
from sqlalchemy import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from alembic import command
from refund_guard.persistence.clients import database_url, redis_client, sessions_for


def migrate(connection):
    config = Config("alembic.ini")
    config.attributes["connection"] = connection
    command.upgrade(config, "head")


@pytest.fixture
async def db():
    name = f"rg_test_{uuid4().hex}"
    url = make_url(database_url())
    admin = create_async_engine(url, isolation_level="AUTOCOMMIT")
    engine = create_async_engine(url.set(database=name), pool_size=10)
    try:
        async with admin.connect() as conn:
            await conn.exec_driver_sql(f'CREATE DATABASE "{name}"')
            try:
                async with engine.begin() as target:
                    await target.run_sync(migrate)
                yield engine
            finally:
                await engine.dispose()
                await conn.exec_driver_sql(f'DROP DATABASE "{name}"')
    finally:
        await admin.dispose()


@pytest.fixture
def sessions(db):
    return sessions_for(db)


@pytest.fixture
async def cache():
    async with redis_client() as redis:
        yield redis
