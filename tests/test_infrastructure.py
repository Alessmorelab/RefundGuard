import asyncio
from uuid import uuid4

import pytest
from alembic.config import Config
from httpx import ASGITransport, AsyncClient
from redis.asyncio import Redis
from redis.exceptions import ConnectionError
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

from alembic import command
from refund_guard.api.main import create_app
from refund_guard.persistence.models import Base, Order, PolicyChunk, Shipment
from refund_guard.persistence.rate_limit import take_token
from scripts.seed import seed


async def test_round_trip_migration(db):
    def cycle(conn):
        config = Config("alembic.ini")
        config.attributes["connection"] = conn
        command.downgrade(config, "base")
        assert conn.scalar(text("SELECT to_regclass('orders')")) is None
        command.upgrade(config, "head")
        assert conn.scalar(text("SELECT count(*) FROM orders")) == 0

    async with db.begin() as connection:
        await connection.run_sync(cycle)


async def test_migration(db):
    async with db.connect() as conn:
        tables = await conn.scalars(
            text("SELECT tablename FROM pg_tables WHERE schemaname='public'")
        )
        assert set(tables) == set(Base.metadata.tables) | {"alembic_version"}
        assert await conn.scalar(text("SELECT version_num FROM alembic_version")) == "0003"
        assert await conn.scalar(text("SELECT extversion FROM pg_extension WHERE extname='vector'"))
        assert await conn.scalar(text("SELECT '[1,2]'::vector <-> '[4,6]'::vector")) == 5
        assert "USING gin (tokens_tsv)" in await conn.scalar(
            text("SELECT indexdef FROM pg_indexes WHERE indexname='ix_policy_tokens'")
        )
        for table, column in [
            ("refund_ledger", "ticket_id"),
            ("refund_ledger", "idempotency_key"),
            ("after_sales_tickets", "idempotency_key"),
        ]:
            unique = await conn.scalars(
                text(
                    "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE contype='u' AND conrelid=to_regclass(:table)"
                ),
                {"table": table},
            )
            assert f"UNIQUE ({column})" in unique.all()


@pytest.mark.parametrize("paid, refunded", [(-1, 0), (10, -1), (10, 11)])
async def test_order_check(sessions, paid, refunded):
    with pytest.raises(IntegrityError) as caught:
        async with sessions.begin() as session:
            session.add(
                Order(
                    id="x",
                    user_id="u",
                    category="fresh",
                    status="PAID",
                    paid_amount_cents=paid,
                    refunded_amount_cents=refunded,
                )
            )
    assert caught.value.orig.sqlstate == "23514"


async def test_seed_twice(sessions):
    async with sessions.begin() as session:
        await seed(session)
        demo = await session.get(Order, "ORD-0001")
        assert (demo.paid_amount_cents, demo.refunded_amount_cents) == (10000, 0)
        demo.refunded_amount_cents = 1
        delivered = demo.delivered_at
    async with sessions.begin() as session:
        await seed(session)
    async with sessions() as session:
        for table, total in [(Order, 400), (Shipment, 400), (PolicyChunk, 7)]:
            assert await session.scalar(select(func.count()).select_from(table)) == total
        assert await session.scalar(select(func.count(func.distinct(Shipment.order_id)))) == 400
        demo = await session.get(Order, "ORD-0001")
        assert (demo.refunded_amount_cents, demo.delivered_at) == (1, delivered)
        assert (
            await session.scalar(
                text("SELECT count(*) FROM policy_chunks WHERE effective_to < now()")
            )
            >= 1
        )
        assert (
            await session.scalar(
                text(
                    "SELECT count(*) FROM policy_chunks WHERE tokens_tsv @@ plainto_tsquery('simple','生鲜')"
                )
            )
            == 2
        )


async def test_health_and_routes(db, cache, sessions, monkeypatch):
    client_id = uuid4().hex
    app = create_app(db, cache)
    transport = ASGITransport(app=app, client=(client_id, 123))
    async with sessions.begin() as session:
        await seed(session)
    try:
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get("/health")
            assert response.status_code == 200
            assert response.json() == {"status": "ok", "postgres": "ok", "redis": "ok"}
            assert (await client.get("/api/v1/orders/missing")).status_code == 404
            assert (await client.get("/api/v1/orders/ORD-0001")).json()[
                "paid_amount_cents"
            ] == 10000

            key = f"rg:orders:{client_id}"
            await cache.hset(key, "balance", 0)
            await cache.hincrby(key, "at", 5000)
            assert (await client.get("/api/v1/orders/ORD-0001")).status_code == 429

            async def offline():
                raise ConnectionError("模拟断开")

            monkeypatch.setattr(cache, "ping", offline)
            assert (await client.get("/health")).status_code == 503
    finally:
        await cache.delete(f"rg:orders:{client_id}")


async def test_atomic_bucket_and_refill(cache):
    key = f"rg:test:{uuid4().hex}"
    try:
        results = await asyncio.gather(
            *(take_token(cache, key, capacity=5, per_second=0.1) for _ in range(40))
        )
        assert sum(results) == 5
        assert 0 < await cache.pttl(key) <= 50000
        # 只调整这个临时桶的时间，不修改 Redis 时钟，也不需要 sleep。
        await cache.hincrby(key, "at", -11000)
        assert await take_token(cache, key, capacity=5, per_second=0.1)
        assert not await take_token(cache, key, capacity=5, per_second=0.1)
    finally:
        await cache.delete(key)


async def test_offline_dependencies_return_503():
    # 端口 9 没有服务，两项依赖都会拒绝连接。
    engine = create_async_engine("postgresql+asyncpg://test@127.0.0.1:9/test")
    app = create_app(engine, Redis(host="127.0.0.1", port=9))

    @app.get("/bug")
    async def bug():
        return {}["程序错误"]

    transport = ASGITransport(app=app, raise_app_exceptions=False)
    try:
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            for path in ("overview", "orders", "orders/ORD-0001"):
                response = await client.get("/api/v1/" + path)
                assert response.status_code == 503, path
                assert "暂不可用" in response.json()["detail"]
            assert (await client.get("/bug")).status_code == 500
    finally:
        await engine.dispose()
