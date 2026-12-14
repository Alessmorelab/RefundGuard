"""仅供本机演示的只读接口。"""

import asyncio
from contextlib import asynccontextmanager

from fastapi import APIRouter, FastAPI, HTTPException, Request
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine

from refund_guard.persistence.clients import engine_for, redis_client, sessions_for
from refund_guard.persistence.models import Order
from refund_guard.persistence.rate_limit import take_token

router = APIRouter(prefix="/api/v1")


@router.get("/orders/{order_id}")
async def order_summary(order_id: str, request: Request):
    host = request.client.host if request.client else "unknown"
    if not await take_token(
        request.app.state.redis, f"rg:orders:{host}", capacity=10, per_second=2
    ):
        raise HTTPException(429, "请求过于频繁")
    async with request.app.state.sessions() as session:
        order = await session.get(Order, order_id)
        if order is None:
            raise HTTPException(404, "找不到模拟订单")
        return {
            "order_id": order.id,
            "status": order.status,
            "paid_amount_cents": order.paid_amount_cents,
            "refunded_amount_cents": order.refunded_amount_cents,
        }


def create_app(engine: AsyncEngine | None = None, cache: Redis | None = None) -> FastAPI:
    db = engine if engine is not None else engine_for()
    redis = cache if cache is not None else redis_client()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        try:
            yield
        finally:
            if cache is None:
                await redis.aclose()
            if engine is None:
                await db.dispose()

    app = FastAPI(title="RefundGuard 模拟售后", lifespan=lifespan)
    app.state.sessions = sessions_for(db)
    app.state.redis = redis
    app.include_router(router)

    @app.get("/health")
    async def health():
        try:
            async with asyncio.timeout(3):
                async with db.connect() as conn:
                    await conn.execute(text("SELECT 1 FROM orders LIMIT 1"))
                if not await redis.ping():
                    raise HTTPException(503, "Redis 不可用")
        except (SQLAlchemyError, RedisError, OSError) as exc:
            raise HTTPException(503, "依赖不可用") from exc
        return {"status": "ok", "postgres": "ok", "redis": "ok"}

    return app


app = create_app()
