"""模式 A 练习入口。调用方提供会话工厂，每个操作自行负责事务边界。"""

from typing import Literal

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from refund_guard.persistence.models import ApprovalTask, RefundLedger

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
    # TODO(lab-1)
    raise NotImplementedError("lab-1: decide_approval")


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
    # TODO(lab-2)
    raise NotImplementedError("lab-2: execute_refund")


async def recover_pending_resumes(sessions: Sessions) -> int:
    """第三关。模拟批准已提交但进程在恢复前崩溃，从持久化状态重启。

    仅处理 APPROVED 且 pending_resume 为真的工单，确认当前版本已批准。
    复用 execute_refund，以工单 idempotency_key 作为稳定退款键，金额取自工单。
    成功由退款事务清标记，临时故障原样传播且保留重试标记。返回本轮恢复的工单数。
    重复扫描不得新增退款和审计，无工作时返回 0。
    """
    # TODO(lab-3)
    raise NotImplementedError("lab-3: recover_pending_resumes")
