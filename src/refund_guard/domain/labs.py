"""模式 A 练习入口。调用方提供会话工厂，每个操作自行负责事务边界。"""

from datetime import UTC, datetime
from typing import Literal

from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from refund_guard.domain.errors import (
    DecisionConflict,
    Forbidden,
    IdempotencyConflict,
    InsufficientBalance,
    InvalidAmount,
    NotApproved,
    NotFound,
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
    rejection_reason: str = "",
) -> ApprovalTask:
    """第一关。仅 APPROVER 可决策，否则抛 Forbidden；入参、任务与工单版本必须一致，否则抛 StaleRequest。

    仅 PENDING 能首次转移。相同决定重放返回原审批，保留首位审批人和时间；
    相反决定抛 DecisionConflict。首次转移在同一事务内记录审批人、角色、时间，
    同步工单状态，仅批准置 pending_resume，追加一条以决定命名的审计，actor 为审批人。
    提交后返回可读的审批记录，任一步失败回滚。
    """
    if role != "APPROVER":
        raise Forbidden("只有 APPROVER 可以执行审批决策")
    if decision not in ("APPROVED", "REJECTED"):
        raise ValueError("审批决定必须是 APPROVED 或 REJECTED")
    async with sessions.begin() as session:
        task = await session.get(ApprovalTask, task_id, with_for_update=True)
        if task is None:
            raise NotFound(f"审批任务 {task_id} 不存在")
        ticket = await session.get(Ticket, task.ticket_id, with_for_update=True)
        if not (request_version == task.request_version == ticket.request_version):
            raise StaleRequest("审批请求、任务与工单版本不一致")

        if task.status == decision:
            return task
        if task.status != "PENDING" or ticket.status != "PENDING":
            raise DecisionConflict(f"任务 {task_id} 或关联工单已结束审批")

        task.status = ticket.status = decision
        task.decided_at = datetime.now(UTC)
        task.decision_by = actor
        task.decision_role = role
        ticket.pending_resume = decision == "APPROVED"
        details = (
            {"task_id": task.id, "reason": rejection_reason.strip()}
            if decision == "REJECTED" and rejection_reason.strip()
            else {}
        )
        session.add(AuditLog(ticket_id=ticket.id, event=decision, actor=actor, details=details))
        return task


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
    async with sessions.begin() as session:
        # 流水尚未创建时也要串行化同键请求。哈希只用于加锁，判重仍比较完整键。
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": idempotency_key},
        )
        ticket = await session.get(Ticket, ticket_id, with_for_update=True)
        existing = await session.scalar(
            select(RefundLedger).where(
                (RefundLedger.idempotency_key == idempotency_key)
                | (RefundLedger.ticket_id == ticket_id)
            )
        )
        if existing is not None:
            if (
                existing.idempotency_key == idempotency_key
                and existing.ticket_id == ticket_id
                and type(amount_cents) is int
                and existing.amount_cents == amount_cents
            ):
                return existing
            raise IdempotencyConflict("幂等键或工单已用于另一笔退款")

        if type(amount_cents) is not int or amount_cents <= 0:
            raise InvalidAmount("退款金额必须为正整数分")
        if ticket is None:
            raise NotFound(f"工单 {ticket_id} 不存在")

        approved = await session.scalar(
            select(ApprovalTask.id).where(
                ApprovalTask.ticket_id == ticket.id,
                ApprovalTask.request_version == ticket.request_version,
                ApprovalTask.status == "APPROVED",
            )
        )
        if ticket.status != "APPROVED" or approved is None:
            raise NotApproved(f"工单 {ticket_id} 当前版本未获批准")
        if amount_cents != ticket.amount_cents:
            raise InvalidAmount("退款金额与申请金额不一致")

        # 不同工单可以共享订单。等待前一笔提交后读取最新版本，避免将竞争误报为余额不足。
        order = await session.get(Order, ticket.order_id, with_for_update=True)
        updated = await session.scalar(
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
        if updated is None:
            raise InsufficientBalance(f"订单 {order.id} 可退余额不足")

        ledger = RefundLedger(
            idempotency_key=idempotency_key,
            ticket_id=ticket.id,
            order_id=order.id,
            amount_cents=amount_cents,
            request_fingerprint=f"{ticket_id}:{amount_cents}",
        )
        ticket.status = "REFUNDED"
        ticket.pending_resume = False
        session.add(ledger)
        session.add(AuditLog(ticket_id=ticket.id, event="REFUNDED", actor="system"))
        return ledger


async def pending_refunds(sessions: Sessions):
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

    return rows


async def recover_pending_resumes(sessions: Sessions) -> int:
    """第三关。模拟批准已提交但进程在恢复前崩溃，从持久化状态重启。

    仅处理 APPROVED 且 pending_resume 为真的工单，确认当前版本已批准。
    复用 execute_refund，以工单 idempotency_key 作为稳定退款键，金额取自工单。
    成功由退款事务清标记，临时故障原样传播且保留重试标记。返回本轮恢复的工单数。
    重复扫描不得新增退款和审计，无工作时返回 0。
    """
    rows = await pending_refunds(sessions)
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
