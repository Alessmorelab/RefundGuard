"""跨请求的暂停点是已提交的工单、审批和 pending_resume，进程内不保存会话。"""

from datetime import UTC, datetime, timedelta
from typing import Literal, TypedDict
from uuid import uuid4

from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from refund_guard.domain.errors import (
    DecisionConflict,
    IdempotencyConflict,
    InsufficientBalance,
    NotFound,
)
from refund_guard.domain.labs import Sessions, decide_approval, execute_refund
from refund_guard.persistence.models import ApprovalTask, AuditLog, Order, Shipment, Ticket
from refund_guard.retrieval.policy import retrieve


class RefundInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    order_id: str = Field(pattern=r"^[\w-]{1,64}$")
    amount_cents: int = Field(strict=True, gt=0, le=2**63 - 1)
    reason: str = Field(min_length=1, max_length=500)
    intact: bool = False
    photo: bool = False
    activated: bool = False
    issue: Literal["其他", "无理由", "变质", "重复扣款", "错发", "破损"] = "其他"


class Application(RefundInput):
    key: str = Field(pattern=r"^[a-zA-Z0-9_-]{8,100}$")


class State(TypedDict, total=False):
    request: Application
    order: Order
    shipment: str
    policies: list[dict]
    risks: list[str]
    ticket_id: str
    now: datetime


def evaluate(state: State):
    req, o = state["request"], state["order"]
    risks = []
    if not state["policies"]:
        risks.append("未找到现行政策")
    if req.amount_cents >= 5000:
        risks.append("金额达到 50 元复核线")
    if state["shipment"] != "DELIVERED":
        risks.append("物流异常" if state["shipment"] == "EXCEPTION" else "尚未确认签收")
    if o.category == "general":
        if o.delivered_at and state["now"] - o.delivered_at > timedelta(days=7):
            risks.append("签收已超过 7 天")
        if not req.intact:
            risks.append("包装完整性未确认")
    elif o.category == "fresh":
        risks.append(
            "核验变质及签收照片"
            if req.issue == "变质" and req.photo
            else "生鲜缺少变质或签收照片依据"
        )
    elif o.category == "digital" and req.activated and req.issue != "重复扣款":
        risks.append("已激活且未申报重复扣款")
    elif o.category == "custom" and req.issue not in ("错发", "破损"):
        risks.append("定制品未申报错发或破损")
    return {"risks": risks}


def intake_graph(session: AsyncSession):
    async def inspect(state: State):
        req = state["request"]
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 1))"), {"key": req.key}
        )
        existing = await session.scalar(select(Ticket).where(Ticket.idempotency_key == req.key))
        if existing:
            task = await current_task(session, existing)
            if task.evidence_snapshot.get("request") != req.model_dump(exclude={"key"}):
                raise IdempotencyConflict("申请键已绑定其他内容")
            return {"ticket_id": existing.id}
        order = await session.get(Order, req.order_id, with_for_update=True)
        if not order:
            raise NotFound("订单不存在")
        if (
            order.status == "CANCELLED"
            or req.amount_cents > order.paid_amount_cents - order.refunded_amount_cents
        ):
            raise InsufficientBalance("订单已取消或可退金额不足")
        if await session.scalar(
            select(Ticket.id).where(
                Ticket.order_id == order.id, Ticket.status.in_(["PENDING", "APPROVED"])
            )
        ):
            raise DecisionConflict("该订单还有未处理的申请，请先处理原工单")
        shipment = await session.scalar(
            select(Shipment.status)
            .where(Shipment.order_id == order.id)
            .order_by(Shipment.id.desc())
        )
        return {"order": order, "shipment": shipment or "UNKNOWN", "now": datetime.now(UTC)}

    async def search(state: State):
        req = state["request"]
        return {
            "policies": await retrieve(
                session, state["order"].category, req.issue + " " + req.reason, state["now"]
            )
        }

    async def submit(state: State):
        req, o = state["request"], state["order"]
        uid = uuid4().hex
        ticket = Ticket(
            id="RG-" + uid[:16],
            order_id=o.id,
            amount_cents=req.amount_cents,
            idempotency_key=req.key,
        )
        session.add(ticket)
        await session.flush()
        snapshot = dict(
            request=req.model_dump(exclude={"key"}),
            policies=state["policies"],
            risks=state["risks"],
            shipment=state["shipment"],
            category=o.category,
            delivered_at=o.delivered_at.isoformat() if o.delivered_at else None,
            available=o.paid_amount_cents - o.refunded_amount_cents,
            created_at=state["now"].isoformat(),
        )
        session.add(
            ApprovalTask(
                id="A-" + uid,
                thread_id=uid,
                ticket_id=ticket.id,
                risk_reason="，".join(state["risks"]) or "常规复核",
                request_version=ticket.request_version,
                evidence_snapshot=snapshot,
            )
        )
        session.add(
            AuditLog(
                ticket_id=ticket.id,
                event="SUBMITTED",
                actor="agent",
                details={"amount_cents": req.amount_cents},
            )
        )
        return {"ticket_id": ticket.id}

    graph = StateGraph(State)
    for node in (inspect, search, evaluate, submit):
        graph.add_node(node)
    graph.add_edge(START, "inspect")
    graph.add_conditional_edges(
        "inspect", lambda state: END if state.get("ticket_id") else "search"
    )
    graph.add_edge("search", "evaluate")
    graph.add_edge("evaluate", "submit")
    graph.add_edge("submit", END)
    # 事务子图持有 ORM 对象，禁止继承外层对话检查点。恢复时按申请键整体重试。
    return graph.compile(checkpointer=False)


async def current_task(session, ticket):
    task = await session.scalar(
        select(ApprovalTask).where(
            ApprovalTask.ticket_id == ticket.id,
            ApprovalTask.request_version == ticket.request_version,
        )
    )
    if task is None:
        raise NotFound("当前版本审批不存在")
    return task


async def process(
    sessions: Sessions,
    ticket_id: str,
    version: int,
    decision: Literal["APPROVED", "REJECTED"],
    rejection_reason: str = "",
):
    async with sessions() as session:
        ticket = await session.get(Ticket, ticket_id)
        if not ticket:
            raise NotFound("工单不存在")
        task = await current_task(session, ticket)
    await decide_approval(
        sessions,
        task_id=task.id,
        request_version=version,
        decision=decision,
        actor="reviewer",
        role="APPROVER",
        rejection_reason=rejection_reason,
    )
    if decision == "APPROVED":
        await execute_refund(
            sessions,
            ticket_id=ticket.id,
            amount_cents=ticket.amount_cents,
            idempotency_key=ticket.idempotency_key,
        )
