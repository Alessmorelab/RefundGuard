"""只补齐缺失的模拟数据，重复运行保留练习中产生的变更。"""

import asyncio
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from refund_guard.persistence.clients import engine_for, sessions_for
from refund_guard.persistence.models import Order, PolicyChunk, Shipment
from refund_guard.retrieval.policy import features

# 实付、已退、物流状态、签收距今小时。覆盖七天前后和极小余额。
CASES = (
    (10_000, 0, "DELIVERED", 24),
    (1, 0, "DELIVERED", 167),
    (10_000, 9_999, "DELIVERED", 168),
    (10_000, 10_000, "DELIVERED", 169),
    (99_999, 0, "IN_TRANSIT", None),
    (0, 0, "CANCELLED", None),
    (8_000, 0, "EXCEPTION", None),
    (5_000, 0, "PENDING", None),
    (100_000, 20_000, "DELIVERED", 720),
    (10_000, 0, "DELIVERED", 169),
)
CATEGORIES = ("general", "fresh", "digital", "custom")
ORDER_STATUS = {
    "PENDING": "PAID",
    "IN_TRANSIT": "SHIPPED",
    "EXCEPTION": "SHIPPED",
    "CANCELLED": "CANCELLED",
    "DELIVERED": "DELIVERED",
}


def examples(now: datetime):
    for i in range(400):
        paid, refunded, state, hours = CASES[i % len(CASES)]
        delivered = now - timedelta(hours=hours) if hours is not None else None
        sent = state not in {"PENDING", "CANCELLED"}
        number = f"{i + 1:04d}"
        order = dict(
            id=f"ORD-{number}",
            user_id=f"USR-{i % 73:03d}",
            category=CATEGORIES[(i // len(CASES)) % len(CATEGORIES)],
            paid_amount_cents=paid,
            refunded_amount_cents=refunded,
            delivered_at=delivered,
            status=ORDER_STATUS[state],
        )
        shipment = dict(
            id=f"SHP-{number}",
            order_id=order["id"],
            status=state,
            carrier="模拟快递",
            tracking_no=f"MOCK-{number}" if sent else None,
            shipped_at=(delivered or now) - timedelta(days=2) if sent else None,
            delivered_at=delivered,
        )
        yield order, shipment


def policies():
    old = datetime(2020, 1, 1, tzinfo=UTC)
    current = datetime(2024, 1, 1, tzinfo=UTC)
    rows = [
        ("POL-001", 1, "general", old, current, True, "旧版 退款", "签收后 3 天内可退。"),
        (
            "POL-001",
            2,
            "general",
            current,
            None,
            True,
            "普通商品 退款",
            "签收 7 天内且包装完整，可申请退款。",
        ),
        ("POL-002", 1, "fresh", current, None, True, "生鲜 限制", "生鲜 不支持 无理由退款。"),
        (
            "POL-003",
            1,
            "fresh",
            current,
            None,
            True,
            "生鲜 例外",
            "生鲜 变质 且有签收照片时，可申请人工审核。",
        ),
        (
            "POL-004",
            1,
            "digital",
            current,
            None,
            True,
            "数字商品 限制",
            "激活后 不可退款，重复扣款除外。",
        ),
        (
            "POL-005",
            1,
            "custom",
            current,
            None,
            True,
            "定制 例外",
            "定制商品仅在 错发 或 破损 时可退。",
        ),
        ("POL-006", 1, "general", current, None, False, "已停用 退款", "签收 30 天内无条件退款。"),
    ]
    return [
        dict(
            policy_code=code,
            version=version,
            category=category,
            effective_from=start,
            effective_to=end,
            is_active=active,
            title=title,
            content=content,
        )
        for code, version, category, start, end, active, title, content in rows
    ]


async def seed(session: AsyncSession) -> None:
    orders, shipments = zip(*examples(datetime.now(UTC)), strict=True)
    for table, rows, key in (
        (Order, orders, ["id"]),
        (Shipment, shipments, ["id"]),
        (PolicyChunk, policies(), ["policy_code", "version"]),
    ):
        stmt = insert(table).values(list(rows)).on_conflict_do_nothing(index_elements=key)
        await session.execute(stmt)
    for policy in await session.scalars(select(PolicyChunk).where(PolicyChunk.embedding.is_(None))):
        policy.embedding = features(policy.title + " " + policy.content)


async def main():
    engine = engine_for()
    try:
        async with sessions_for(engine).begin() as session:
            await seed(session)
        print("已检查并补齐 400 个模拟订单、400 条物流和 7 条政策。")
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
