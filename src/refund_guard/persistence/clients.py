import os

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine


def database_url() -> str:
    port = os.getenv("RG_PG_PORT", "55432")
    return os.getenv(
        "RG_DATABASE_URL",
        f"postgresql+asyncpg://refund_guard:local_lab@127.0.0.1:{port}/refund_guard",
    )


def engine_for(url: str | None = None) -> AsyncEngine:
    return create_async_engine(url or database_url(), pool_pre_ping=True, pool_size=10)


def sessions_for(engine: AsyncEngine):
    return async_sessionmaker(engine, expire_on_commit=False)


def redis_client() -> Redis:
    port = os.getenv("RG_REDIS_PORT", "56379")
    return Redis.from_url(
        os.getenv("RG_REDIS_URL", f"redis://127.0.0.1:{port}/0"),
        decode_responses=True,
        socket_connect_timeout=2,
        socket_timeout=2,
    )
