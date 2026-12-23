import asyncio
import logging
import os
import secrets
from datetime import UTC, datetime
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select

from refund_guard.domain.labs import execute_refund, pending_refunds
from refund_guard.graph.workflow import Application, intake_graph, process
from refund_guard.persistence.models import (
    ApprovalTask,
    AuditLog,
    Order,
    RefundLedger,
    Shipment,
    Ticket,
    rejection_note,
)
from refund_guard.retrieval.policy import answer, retrieve
from refund_guard.retrieval.semantic import search

router = APIRouter(prefix="/api/v1")
log = logging.getLogger(__name__)


def reviewer(request: Request):
    token = os.getenv("RG_APPROVER_TOKEN")
    auth = request.headers.get("authorization", "")
    if token:
        valid = secrets.compare_digest(auth.encode(), f"Bearer {token}".encode())
    else:
        valid = (
            auth == "Bearer demo" and request.client and request.client.host in ("127.0.0.1", "::1")
        )
    if not valid:
        raise HTTPException(403, "需要有效的审批口令")


@router.get("/overview")
async def overview(request: Request):
    async with request.app.state.sessions() as session:
        statuses = dict(
            (
                await session.execute(select(Ticket.status, func.count()).group_by(Ticket.status))
            ).all()
        )
        return dict(
            orders=await session.scalar(select(func.count(Order.id))),
            available=await session.scalar(
                select(func.sum(Order.paid_amount_cents - Order.refunded_amount_cents))
            )
            or 0,
            refunded=await session.scalar(select(func.sum(RefundLedger.amount_cents))) or 0,
            statuses=statuses,
            protected=bool(os.getenv("RG_APPROVER_TOKEN")),
        )


@router.get("/orders")
async def orders(
    request: Request,
    q: str = Query("", max_length=64),
    category: str = "",
    status: str = "",
    refund: Literal["", "available", "processing", "partial", "exhausted"] = "",
    page: int = Query(1, ge=1, le=100000),
):
    active = (
        select(Ticket.id)
        .where(Ticket.order_id == Order.id, Ticket.status.in_(("PENDING", "APPROVED")))
        .order_by(Ticket.id)
        .limit(1)
        .correlate(Order)
        .scalar_subquery()
    )
    stmt = select(
        Order, Shipment.status, Shipment.tracking_no, Shipment.carrier, Shipment.shipped_at, active
    ).outerjoin(
        Shipment,
        Shipment.id
        == select(Shipment.id)
        .where(Shipment.order_id == Order.id)
        .order_by(Shipment.id.desc())
        .limit(1)
        .correlate(Order)
        .scalar_subquery(),
    )
    if q:
        stmt = stmt.where(
            or_(
                Order.id.icontains(q, autoescape=True),
                Order.user_id.icontains(q, autoescape=True),
                Shipment.tracking_no.icontains(q, autoescape=True),
            )
        )
    if refund == "processing":
        stmt = stmt.where(active.is_not(None))
    elif refund == "available":
        stmt = stmt.where(
            active.is_(None),
            Order.status != "CANCELLED",
            Order.paid_amount_cents > Order.refunded_amount_cents,
        )
    elif refund == "partial":
        stmt = stmt.where(
            Order.refunded_amount_cents > 0, Order.refunded_amount_cents < Order.paid_amount_cents
        )
    elif refund == "exhausted":
        stmt = stmt.where(
            Order.refunded_amount_cents == Order.paid_amount_cents, Order.paid_amount_cents > 0
        )
    if category:
        stmt = stmt.where(Order.category == category)
    if status:
        stmt = stmt.where(Shipment.status == status)
    async with request.app.state.sessions() as session:
        total = await session.scalar(select(func.count()).select_from(stmt.subquery()))
        rows = await session.execute(stmt.order_by(Order.id).offset((page - 1) * 10).limit(10))
        return dict(
            total=total,
            items=[
                dict(
                    id=o.id,
                    user=o.user_id,
                    category=o.category,
                    paid=o.paid_amount_cents,
                    refunded=o.refunded_amount_cents,
                    shipment=ship,
                    tracking=tracking,
                    carrier=carrier,
                    shipped=shipped,
                    active_ticket=active_id,
                    delivered=o.delivered_at,
                    status=o.status,
                )
                for o, ship, tracking, carrier, shipped, active_id in rows
            ],
        )


async def ticket_view(session, ticket_id=None, order_id=None):
    stmt = (
        select(Ticket, ApprovalTask, RefundLedger, rejection_note())
        .join(
            ApprovalTask,
            (ApprovalTask.ticket_id == Ticket.id)
            & (ApprovalTask.request_version == Ticket.request_version),
        )
        .outerjoin(RefundLedger, RefundLedger.ticket_id == Ticket.id)
    )
    if order_id:
        stmt = stmt.where(Ticket.order_id == order_id)
    if ticket_id:
        stmt = stmt.where(Ticket.id == ticket_id)
    rows = await session.execute(stmt)
    items = [
        dict(
            id=t.id,
            order=t.order_id,
            status=t.status,
            version=t.request_version,
            amount=t.amount_cents,
            evidence=a.evidence_snapshot,
            risk=a.risk_reason,
            rejection_reason=note,
            actor=a.decision_by,
            decided_at=a.decided_at,
            ledger=ledger.id if ledger else None,
            refunded_at=ledger.created_at if ledger else None,
        )
        for t, a, ledger, note in rows
    ]
    if ticket_id:
        if not items:
            raise HTTPException(404, "工单不存在")
        return items[0]
    return sorted(items, key=lambda i: i["evidence"].get("created_at", ""), reverse=True)


@router.get("/tickets")
async def tickets(request: Request, order_id: str = ""):
    async with request.app.state.sessions() as session:
        return await ticket_view(session, order_id=order_id)


@router.get("/tickets/{ticket_id}")
async def single_ticket(request: Request, ticket_id: str):
    async with request.app.state.sessions() as session:
        return await ticket_view(session, ticket_id)


@router.post("/tickets")
async def apply(request: Request, body: Application):
    async with request.app.state.sessions.begin() as session:
        state = await intake_graph(session).ainvoke({"request": body})
        return await ticket_view(session, state["ticket_id"])


class Decision(BaseModel):
    decision: Literal["APPROVED", "REJECTED"]
    version: int = Field(strict=True, gt=0)
    rejection_reason: str = Field(default="", max_length=300)


@router.post("/tickets/{ticket_id}/decision")
async def decide(request: Request, ticket_id: str, body: Decision):
    reviewer(request)
    await process(
        request.app.state.sessions, ticket_id, body.version, body.decision, body.rejection_reason
    )
    async with request.app.state.sessions() as session:
        return await ticket_view(session, ticket_id)


@router.get("/audit")
async def audit(request: Request, ticket_id: str = ""):
    stmt = select(AuditLog, Ticket).join(Ticket, Ticket.id == AuditLog.ticket_id)
    if ticket_id:
        stmt = stmt.where(AuditLog.ticket_id == ticket_id)
    async with request.app.state.sessions() as session:
        return [
            dict(
                id=a.id,
                ticket=a.ticket_id,
                order=t.order_id,
                actor=a.actor,
                event=a.event,
                amount=t.amount_cents,
                time=a.created_at,
            )
            for a, t in await session.execute(stmt.order_by(AuditLog.id.desc()).limit(500))
        ]


@router.get("/policies")
async def policies(request: Request, category: str = ""):
    async with request.app.state.sessions() as session:
        return await retrieve(session, category, "", datetime.now(UTC))


class Question(BaseModel):
    question: str = Field(min_length=1, max_length=300, pattern=r"\S")
    category: str = Field("", max_length=32)


@router.post("/ask")
async def ask(request: Request, body: Question):
    policies, mode = await search(request.app.state.sessions, body.question, body.category)
    return {**await answer(body.question, policies), "sources": policies, "retrieval": mode}


async def resume_once(sessions):
    for ticket_id, amount, key in await pending_refunds(sessions):
        try:
            await execute_refund(
                sessions, ticket_id=ticket_id, amount_cents=amount, idempotency_key=key
            )
        except Exception:
            log.exception("恢复工单 %s 失败", ticket_id)


async def resume_worker(sessions):
    """独立重试每张待记账工单，单笔故障不会阻塞后续恢复。"""
    while True:
        try:
            await resume_once(sessions)
        except Exception:
            log.exception("扫描待退款工单失败")
        await asyncio.sleep(30)
