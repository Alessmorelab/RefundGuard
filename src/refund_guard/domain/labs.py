"""模式 A 练习入口。调用方提供会话工厂，每个操作自行负责事务边界。"""

from datetime import UTC, datetime
from typing import Literal

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from refund_guard.domain.errors import (
    DecisionConflict,
    Forbidden,
    IdempotencyConflict,
    InsufficientBalance,
    InvalidAmount,
    NotApproved,
    StaleRequest,
)
from refund_guard.persistence.models import ApprovalTask, AuditLog, Order, RefundLedger, Ticket

type Sessions = async_sessionmaker[AsyncSession]


async def decide_approval(
    sessions: Sessions,
    *,
    task_id: str,
    request_version: int,
    decision: Literal["APPROVED", "REJECTED"],
    actor: str,
    role: str,
) -> ApprovalTask:
    """第一关。仅 APPROVER 可决策，否则抛 Forbidden；入参、任务与工单版本必须一致，否则抛 StaleRequest。

    仅 PENDING 能首次转移。相同决定重放返回原审批，保留首位审批人和时间；
    相反决定抛 DecisionConflict。首次转移在同一事务内记录审批人、角色、时间，
    同步工单状态，仅批准置 pending_resume，追加一条以决定命名的审计，actor 为审批人。
    提交后返回可读的审批记录，任一步失败回滚。
    """
    if role != "APPROVER":
        raise Forbidden("只有 APPROVER 可以执行审批决策")
    async with sessions.begin() as session:
        task = await session.get(ApprovalTask, task_id)
        ticket = await session.get(Ticket, task.ticket_id)

        if not (request_version == task.request_version == ticket.request_version):
            raise StaleRequest("只有三方版本一致时才可以执行审批决策")

        stmt = (
            update(ApprovalTask)
            .where(
                ApprovalTask.id == task.id,
                ApprovalTask.status == "PENDING",
                ApprovalTask.request_version == request_version,
            )
            .values(
                status=decision,
                decided_at=datetime.now(UTC),
                decision_by=actor,
                decision_role=role,
            )
            .returning(ApprovalTask.id)
        )
        won_id = await session.scalar(stmt)

        if won_id is not None:
            ticket.status = decision
            ticket.pending_resume = decision == "APPROVED"

            session.add(
                AuditLog(
                    ticket_id=ticket.id,
                    event=decision,
                    actor=actor,
                )
            )

            latest = await session.get(
                ApprovalTask,
                task_id,
                populate_existing=True,
            )
            return latest

            # 没抢到：说明有人先提交了决策（或状态已不在 PENDING）
        latest = await session.get(
            ApprovalTask,
            task_id,
            populate_existing=True,
        )
        # 相同决定重放 → 幂等返回，不改工单、不写审计
        if latest.status == decision:
            return latest

        # 别人已做了不同的决定 → 冲突
        raise DecisionConflict(f"任务 {task_id} 已被决策为 {latest.status}，与本次 {decision} 冲突")


async def execute_refund(
    sessions: Sessions,
    *,
    ticket_id: str,
    amount_cents: int,
    idempotency_key: str,
) -> RefundLedger:
    """第二关。只做模拟记账。金额必须为正整数分且等于申请额，否则抛 InvalidAmount。

    同键同工单同金额返回原流水，即使已退款；同键异参优先抛 IdempotencyConflict，
    同工单换键重复退款也抛此异常。持久化包含工单和金额的稳定请求指纹。
    新退款需工单与当前版本审批均为 APPROVED，否则抛 NotApproved。
    在一个事务中按订单 version 与余额条件更新累计已退，version 加一，余额不足抛
    InsufficientBalance。写流水、工单置 REFUNDED、清 pending_resume，追加一条
    REFUNDED 审计。提交后返回可读的流水，任何失败均回滚。并发重放遵循相同契约。
    """
    if type(amount_cents) is not int or amount_cents <= 0:
        raise InvalidAmount(f"非法退款金额: {amount_cents!r}")
    fingerprint = f"{ticket_id}:{amount_cents}"
    async with sessions.begin() as session:
        ledger_by_key = await session.scalar(
            select(RefundLedger)
            .where(RefundLedger.idempotency_key == idempotency_key)
            .execution_options(populate_existing=True)
        )
        if ledger_by_key is not None:
            if ledger_by_key.request_fingerprint == fingerprint:
                return ledger_by_key
            raise IdempotencyConflict(
                f"幂等键 {idempotency_key} 已绑定指纹 "
                f"{ledger_by_key.request_fingerprint!r}，本次指纹 {fingerprint!r}"
            )

            # 2b. 按 ticket_id 查：说明同工单换键重退 → 直接冲突
        ledger_by_ticket = await session.scalar(
            select(RefundLedger)
            .where(RefundLedger.ticket_id == ticket_id)
            .execution_options(populate_existing=True)
        )
        if ledger_by_ticket is not None:
            raise IdempotencyConflict(
                f"工单 {ticket_id} 已存在退款流水 "
                f"(key={ledger_by_ticket.idempotency_key!r})，禁止换键重退"
            )

        # ========== Step 3：业务状态校验 ==========
        ticket = await session.get(Ticket, ticket_id)
        if ticket is None:
            raise LookupError(f"Ticket {ticket_id} 不存在")

        task = await session.scalar(
            select(ApprovalTask).where(
                ApprovalTask.ticket_id == ticket.id,
                ApprovalTask.request_version == ticket.request_version,
            )
        )
        if ticket.status != "APPROVED" or task is None or task.status != "APPROVED":
            raise NotApproved(
                f"工单 {ticket_id} 未处于可退款状态 "
                f"(ticket.status={ticket.status!r}, "
                f"task.status={getattr(task, 'status', None)!r})"
            )

        # 金额比对放在幂等检查之后——避免旧键改金额重试被错判成 InvalidAmount
        if amount_cents != ticket.amount_cents:
            raise InvalidAmount(f"退款金额 {amount_cents} 与工单金额 {ticket.amount_cents} 不一致")

        # ========== Step 4 & 5：乐观锁抢占 + 落账 ==========
        # 重试循环：解决"余额还够、只是 version 被小额退款改过"的活锁场景
        for _attempt in range(3):
            order = await session.get(Order, ticket.order_id, populate_existing=True)
            if order is None:
                raise LookupError(f"Order {ticket.order_id} 不存在")

            stmt = (
                update(Order)
                .where(
                    Order.id == order.id,
                    Order.version == order.version,
                    Order.paid_amount_cents - Order.refunded_amount_cents >= amount_cents,
                )
                .values(
                    refunded_amount_cents=Order.refunded_amount_cents + amount_cents,
                    version=Order.version + 1,
                )
                .returning(Order.version)
            )
            new_version = (await session.execute(stmt)).scalar_one_or_none()

            if new_version is not None:
                # ---------- 抢到了：同事务落流水 + 改票 + 审计 ----------
                ledger = RefundLedger(
                    idempotency_key=idempotency_key,
                    ticket_id=ticket.id,
                    order_id=order.id,
                    amount_cents=amount_cents,
                    request_fingerprint=fingerprint,
                )
                session.add(ledger)

                ticket.status = "REFUNDED"
                ticket.pending_resume = False

                session.add(
                    AuditLog(
                        ticket_id=ticket.id,
                        event="REFUNDED",
                        actor="system",
                    )
                )
                # 显式 flush：若 audit_logs 抛 IntegrityError，异常会冒泡，
                # sessions.begin() 自动整笔回滚（不 catch，别乱吃）
                await session.flush()
                return ledger

            # ---------- 没抢到（0 行受影响）：立刻分叉 ----------
            # 4a. 先查账本（同键 or 同工单）——赢家可能是 10 连点的另一个请求
            ledger_by_key = await session.scalar(
                select(RefundLedger)
                .where(RefundLedger.idempotency_key == idempotency_key)
                .execution_options(populate_existing=True)
            )
            if ledger_by_key is not None:
                if ledger_by_key.request_fingerprint == fingerprint:
                    return ledger_by_key
                raise IdempotencyConflict(
                    f"幂等键 {idempotency_key} 已绑定指纹 "
                    f"{ledger_by_key.request_fingerprint!r}，本次指纹 {fingerprint!r}"
                )

            ledger_by_ticket = await session.scalar(
                select(RefundLedger)
                .where(RefundLedger.ticket_id == ticket_id)
                .execution_options(populate_existing=True)
            )
            if ledger_by_ticket is not None:
                raise IdempotencyConflict(
                    f"工单 {ticket_id} 已存在退款流水 (key={ledger_by_ticket.idempotency_key!r})"
                )

            # 4b. 账本里没有自己：重查 order，判断是"余额被抢光"还是"version 变了"
            order = await session.get(Order, ticket.order_id, populate_existing=True)
            if order.paid_amount_cents - order.refunded_amount_cents < amount_cents:
                raise InsufficientBalance(
                    f"订单 {order.id} 余额不足："
                    f"paid={order.paid_amount_cents}, "
                    f"refunded={order.refunded_amount_cents}, "
                    f"本次需 {amount_cents}"
                )
            # 余额还够 → 只是 version 变了 → 下一轮重试带新 version 再抢

        raise InsufficientBalance("乐观锁重试耗尽，仍无法完成退款（并发冲突过高）")


async def recover_pending_resumes(sessions: Sessions) -> int:
    """第三关。模拟批准已提交但进程在恢复前崩溃，从持久化状态重启。

    仅处理 APPROVED 且 pending_resume 为真的工单，确认当前版本已批准。
    复用 execute_refund，以工单 idempotency_key 作为稳定退款键，金额取自工单。
    成功由退款事务清标记，临时故障原样传播且保留重试标记。返回本轮恢复的工单数。
    重复扫描不得新增退款和审计，无工作时返回 0。
    """
    async with sessions() as session:
        rows = (
            await session.execute(
                select(Ticket.id, Ticket.amount_cents, Ticket.idempotency_key)
                .join(
                    ApprovalTask,
                    (ApprovalTask.ticket_id == Ticket.id)
                    & (ApprovalTask.request_version == Ticket.request_version),
                )
                .where(
                    Ticket.status == "APPROVED",
                    Ticket.pending_resume.is_(True),
                    ApprovalTask.status == "APPROVED",
                )
                .order_by(Ticket.id)
            )
        ).all()

    recovered = 0
    for ticket_id, amount_cents, idempotency_key in rows:
        await execute_refund(
            sessions,
            ticket_id=ticket_id,
            amount_cents=amount_cents,
            idempotency_key=idempotency_key,
        )
        recovered += 1
    return recovered
