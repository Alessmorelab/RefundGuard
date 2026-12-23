"""仅供本机演示的售后工作台。"""

import asyncio
import logging
from contextlib import asynccontextmanager, suppress
from pathlib import Path

from asyncpg import PostgresError
from dotenv import load_dotenv
from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine
from starlette.middleware.trustedhost import TrustedHostMiddleware

from refund_guard.agent.runtime import Runner
from refund_guard.api import agent, settings, workbench
from refund_guard.domain.errors import Forbidden, LabError, NotFound
from refund_guard.persistence.clients import engine_for, redis_client, sessions_for
from refund_guard.persistence.models import Order
from refund_guard.persistence.rate_limit import take_token

router = APIRouter(prefix="/api/v1")
log = logging.getLogger(__name__)
FILE_ERRORS = (
    FileNotFoundError,
    FileExistsError,
    PermissionError,
    IsADirectoryError,
    NotADirectoryError,
)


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
        worker = asyncio.create_task(workbench.resume_worker(app.state.sessions))
        graph_worker = asyncio.create_task(app.state.runner.worker())
        try:
            yield
        finally:
            graph_worker.cancel()
            with suppress(asyncio.CancelledError):
                await graph_worker
            await app.state.runner.close()
            worker.cancel()
            with suppress(asyncio.CancelledError):
                await worker
            if cache is None:
                await redis.aclose()
            if engine is None:
                await db.dispose()

    app = FastAPI(title="RefundGuard 模拟售后", lifespan=lifespan)
    app.state.sessions = sessions_for(db)
    app.state.redis = redis
    app.include_router(router)
    app.include_router(workbench.router)
    app.state.runner = Runner(db, app.state.sessions)
    app.include_router(agent.router)
    app.include_router(settings.router)
    app.add_middleware(
        TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1", "test", "testserver"]
    )
    static = Path(__file__).parent / "static"
    app.mount("/static", StaticFiles(directory=static), name="static")

    @app.get("/", include_in_schema=False)
    async def index():
        return FileResponse(static / "index.html")

    @app.middleware("http")
    async def protect(request: Request, call_next):
        if request.method == "POST":
            origin = request.headers.get("origin")
            if origin and origin != str(request.base_url).rstrip("/"):
                return JSONResponse({"detail": "不允许跨站操作"}, 403)
            if request.headers.get("content-type", "").split(";")[0] != "application/json":
                return JSONResponse({"detail": "请求必须使用 JSON"}, 415)
            host = request.client.host if request.client else "unknown"
            try:
                if not await take_token(redis, f"rg:writes:{host}", capacity=30, per_second=3):
                    return JSONResponse({"detail": "操作过于频繁"}, 429)
            except (OSError, RedisError):
                return JSONResponse({"detail": "限流服务暂不可用"}, 503)
        return await call_next(request)

    @app.exception_handler(LabError)
    async def refusal(request, exc):
        return JSONResponse({"detail": str(exc)}, 403 if isinstance(exc, Forbidden) else 409)

    # 只处理领域层抛出的 NotFound。KeyError 等程序错误应返回 500。
    @app.exception_handler(NotFound)
    async def missing(request, exc):
        return JSONResponse({"detail": str(exc)}, 404)

    # 建立连接失败时 asyncpg 直接抛出 OSError 或自身异常，SQLAlchemy 不会包装。
    @app.exception_handler(SQLAlchemyError)
    @app.exception_handler(PostgresError)
    @app.exception_handler(RedisError)
    @app.exception_handler(OSError)
    async def unavailable(request, exc):
        if isinstance(exc, FILE_ERRORS):
            raise exc
        log.error("依赖不可用 %s %s", request.url.path, type(exc).__name__, exc_info=exc)
        return JSONResponse({"detail": "数据库或缓存暂不可用，请稍后刷新确认状态"}, 503)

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


load_dotenv(Path.cwd() / ".env")
app = create_app()
