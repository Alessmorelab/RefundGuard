"""模式 A 验收。每例用独立库，直接提交前置状态，不调用上一关来布置数据。"""

import asyncio
from collections import Counter
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker

from refund_guard.domain import labs
from refund_guard.domain.errors import (
    DecisionConflict,
    Forbidden,
    IdempotencyConflict,
    InsufficientBalance,
    InvalidAmount,
    LabError,
    NotApproved,
    StaleRequest,
)
from refund_guard.persistence.models import ApprovalTask, AuditLog, Order, RefundLedger, Ticket


async def arrange(
    sessions, *, states=("APPROVED",), refunded=0, version=2, approval_version=2, dormant=()
):
    """直接构造已提交的订单、工单和审批快照。每个工单申请 80 元。"""
    async with sessions.begin() as session:
        session.add(
            Order(
                id="order",
                user_id="user",
                paid_amount_cents=10000,
                refunded_amount_cents=refunded,
                version=4,
                status="DELIVERED",
                category="general",
                delivered_at=datetime.now(UTC),
            )
        )
        await session.flush()
        for i, state in enumerate(states, 1):
            ticket_id = f"T{i}"
            session.add(
                Ticket(
                    id=ticket_id,
                    order_id="order",
                    amount_cents=8000,
                    request_version=version,
                    status=state,
                    idempotency_key=f"key-{ticket_id}",
                    pending_resume=state == "APPROVED" and ticket_id not in dormant,
                )
            )
            await session.flush()
            decided = state != "PENDING"
            session.add(
                ApprovalTask(
                    id=f"A{i}",
                    ticket_id=ticket_id,
                    thread_id=f"thread-{i}",
                    status=state,
                    request_version=approval_version,
                    risk_reason="高额退款",
                    evidence_snapshot={"policy": "POL-001", "amount_cents": 8000},
                    decision_by="prior" if decided else None,
                    decision_role="APPROVER" if decided else None,
                    decided_at=datetime.now(UTC) if decided else None,
                )
            )
            if decided:
                session.add(AuditLog(ticket_id=ticket_id, event=state, actor="prior"))


def decide(sessions, *, decision="APPROVED", role="APPROVER", version=2, actor="alice"):
    return labs.decide_approval(
        sessions, task_id="A1", request_version=version, decision=decision, role=role, actor=actor
    )


def refund(sessions, *, ticket="T1", amount=8000, key=None):
    return labs.execute_refund(
        sessions, ticket_id=ticket, amount_cents=amount, idempotency_key=key or f"key-{ticket}"
    )


async def race(db, operation, inputs):
    """同时持有不同后端连接，屏障释放后才允许各自开事务。等所有连接归还再传播错误。"""
    gate = asyncio.Barrier(len(inputs))
    pids = set()

    async def click(params):
        async with db.connect() as connection:
            pids.add(await connection.scalar(text("SELECT pg_backend_pid()")))
            await connection.rollback()
            factory = async_sessionmaker(connection, expire_on_commit=False)
            await gate.wait()
            try:
                return await operation(factory, **params)
            except LabError as refusal:
                return refusal

    async with asyncio.timeout(20):
        results = await asyncio.gather(
            *(click(params) for params in inputs), return_exceptions=True
        )
    assert len(pids) == len(inputs)
    for result in results:
        if isinstance(result, BaseException) and not isinstance(result, LabError):
            raise result
    return results


async def block_audit(sessions):
    async with sessions.begin() as session:
        await session.execute(
            text("ALTER TABLE audit_logs ADD CONSTRAINT simulated_fault CHECK (false) NOT VALID")
        )


async def assert_decision(sessions, expected, actor=None):
    async with sessions() as session:
        task = await session.get(ApprovalTask, "A1")
        ticket = await session.get(Ticket, "T1")
        assert task.status == ticket.status == expected
        assert task.decision_by == actor
        assert task.decision_role == ("APPROVER" if actor else None)
        assert (task.decided_at is not None) == (actor is not None)
        assert ticket.pending_resume is (expected == "APPROVED")
        audits = (
            await session.execute(select(AuditLog.ticket_id, AuditLog.event, AuditLog.actor))
        ).all()
        assert audits == ([("T1", expected, actor)] if actor else [])
        assert await session.scalar(select(RefundLedger)) is None
        order = await session.get(Order, "order")
        assert (order.version, order.refunded_amount_cents) == (4, 0)
        return task


async def assert_refunds(
    sessions, *, winner=None, key=None, states=("APPROVED",), refunded=0, dormant=()
):
    """在新事务中核对余额、订单版本、完整流水、每张工单和全部审计。"""
    async with sessions() as session:
        order = await session.get(Order, "order")
        assert order.paid_amount_cents == 10000
        assert order.refunded_amount_cents == refunded + (8000 if winner else 0)
        assert order.version == (5 if winner else 4)
        rows = (await session.scalars(select(RefundLedger))).all()
        assert len(rows) == (1 if winner else 0)
        if winner:
            row = rows[0]
            assert (row.ticket_id, row.order_id, row.amount_cents) == (winner, "order", 8000)
            assert row.idempotency_key == (key or f"key-{winner}")
            assert row.request_fingerprint.strip()
        expected = []
        for i, state in enumerate(states, 1):
            ticket_id = f"T{i}"
            ticket = await session.get(Ticket, ticket_id)
            task = await session.get(ApprovalTask, f"A{i}")
            assert task.status == state
            assert ticket.status == ("REFUNDED" if winner == ticket_id else state)
            assert ticket.pending_resume is (
                state == "APPROVED" and ticket_id != winner and ticket_id not in dormant
            )
            if state != "PENDING":
                expected.append((ticket_id, state))
        if winner:
            expected.append((winner, "REFUNDED"))
        audits = (await session.execute(select(AuditLog.ticket_id, AuditLog.event))).all()
        assert Counter(audits) == Counter(expected)
        return rows[0] if winner else None


@pytest.mark.parametrize(
    "role,requested,current,error",
    [
        ("CUSTOMER", 2, 2, Forbidden),
        ("APPROVER", 1, 2, StaleRequest),
        ("APPROVER", 2, 3, StaleRequest),
    ],
)
async def test_lab1_guard(sessions, role, requested, current, error):
    await arrange(sessions, states=("PENDING",), version=current)
    with pytest.raises(error):
        await decide(sessions, role=role, version=requested)
    await assert_decision(sessions, "PENDING")


@pytest.mark.parametrize("decision", ["APPROVED", "REJECTED"])
async def test_lab1_first_and_replay(sessions, decision):
    await arrange(sessions, states=("PENDING",))
    first = await decide(sessions, decision=decision)
    replay = await decide(sessions, decision=decision, actor="bob")
    stored = await assert_decision(sessions, decision, "alice")
    assert first.id == replay.id == stored.id == "A1"
    assert first.status == replay.status == decision
    assert first.decision_by == replay.decision_by == "alice"
    assert first.decided_at == replay.decided_at == stored.decided_at


async def test_lab1_conflict(sessions):
    await arrange(sessions)
    with pytest.raises(DecisionConflict):
        await decide(sessions, decision="REJECTED")
    await assert_decision(sessions, "APPROVED", "prior")


async def test_lab1_concurrent_decisions(db, sessions):
    await arrange(sessions, states=("PENDING",))
    results = await race(db, decide, [{"actor": "alice"}, {"actor": "bob", "decision": "REJECTED"}])
    assert sum(isinstance(result, DecisionConflict) for result in results) == 1
    (winner,) = [result for result in results if isinstance(result, ApprovalTask)]
    assert winner.status in ("APPROVED", "REJECTED")
    await assert_decision(
        sessions, winner.status, "alice" if winner.status == "APPROVED" else "bob"
    )


async def test_lab1_ten_clicks(db, sessions):
    await arrange(sessions, states=("PENDING",))
    results = await race(db, decide, [{} for _ in range(10)])
    stored = await assert_decision(sessions, "APPROVED", "alice")
    assert all(
        isinstance(task, ApprovalTask)
        and task.id == stored.id
        and task.decided_at == stored.decided_at
        for task in results
    )


async def test_lab1_atomic_audit(sessions):
    await arrange(sessions, states=("PENDING",))
    await block_audit(sessions)
    with pytest.raises(IntegrityError, match="simulated_fault"):
        await decide(sessions)
    await assert_decision(sessions, "PENDING")


@pytest.mark.parametrize(
    "state,approval_version", [("PENDING", 2), ("REJECTED", 2), ("APPROVED", 1)]
)
async def test_lab2_approval_required(sessions, state, approval_version):
    await arrange(sessions, states=(state,), approval_version=approval_version)
    with pytest.raises(NotApproved):
        await refund(sessions)
    await assert_refunds(sessions, states=(state,))


@pytest.mark.parametrize("amount", [0, -1, 7999, 8000.0])
async def test_lab2_amount(sessions, amount):
    await arrange(sessions)
    with pytest.raises(InvalidAmount):
        await refund(sessions, amount=amount)
    await assert_refunds(sessions)


async def test_lab2_boundary(sessions):
    await arrange(sessions, refunded=2000)
    result = await refund(sessions)
    row = await assert_refunds(sessions, winner="T1", refunded=2000)
    assert result.id == row.id


async def test_lab2_short_one_cent(sessions):
    await arrange(sessions, refunded=2001)
    with pytest.raises(InsufficientBalance):
        await refund(sessions)
    await assert_refunds(sessions, refunded=2001)


async def test_lab2_idempotency(sessions):
    states = ("APPROVED", "APPROVED")
    await arrange(sessions, states=states)
    first = await refund(sessions)
    replay = await refund(sessions)
    assert first.id == replay.id
    with pytest.raises(IdempotencyConflict):
        await refund(sessions, amount=7999)
    with pytest.raises(IdempotencyConflict):
        await refund(sessions, ticket="T2", key="key-T1")
    with pytest.raises(IdempotencyConflict):
        await refund(sessions, key="different")
    row = await assert_refunds(sessions, winner="T1", states=states)
    assert row.id == first.id
    assert row.request_fingerprint == first.request_fingerprint == replay.request_fingerprint


async def test_lab2_two_tickets_one_order(db, sessions):
    states = ("APPROVED", "APPROVED")
    await arrange(sessions, states=states)
    results = await race(db, refund, [{"ticket": "T1"}, {"ticket": "T2"}])
    assert sum(isinstance(r, InsufficientBalance) for r in results) == 1
    (winner,) = [r for r in results if isinstance(r, RefundLedger)]
    assert winner.ticket_id in ("T1", "T2")
    row = await assert_refunds(sessions, winner=winner.ticket_id, states=states)
    assert winner.id == row.id


async def test_lab2_ten_clicks(db, sessions):
    await arrange(sessions)
    results = await race(db, refund, [{} for _ in range(10)])
    row = await assert_refunds(sessions, winner="T1")
    assert all(isinstance(r, RefundLedger) and r.id == row.id for r in results)


async def test_lab2_atomic_audit(sessions):
    await arrange(sessions)
    await block_audit(sessions)
    with pytest.raises(IntegrityError, match="simulated_fault"):
        await refund(sessions)
    await assert_refunds(sessions)


async def test_lab3_scan_and_repeat(sessions, monkeypatch):
    """独立验收扫描与重试。替身仅模拟消费标记，真实账务另在联调用例核对。"""
    states = ("APPROVED", "APPROVED", "PENDING", "REJECTED", "APPROVED")
    await arrange(sessions, states=states, dormant=("T2",))
    seen = []

    async def consume(factory, *, ticket_id, amount_cents, idempotency_key):
        seen.append((ticket_id, amount_cents, idempotency_key))
        async with factory.begin() as session:
            ticket = await session.get(Ticket, ticket_id)
            assert ticket.pending_resume
            ticket.pending_resume = False

    monkeypatch.setattr(labs, "execute_refund", consume)
    assert await labs.recover_pending_resumes(sessions) == 2
    assert await labs.recover_pending_resumes(sessions) == 0
    assert sorted(seen) == [("T1", 8000, "key-T1"), ("T5", 8000, "key-T5")]


async def test_lab3_after_crash(sessions):
    # 审批已提交，会话已关闭。恢复入口只拿到会话工厂，不共享任何内存中的业务对象。
    states = ("APPROVED", "APPROVED", "PENDING", "REJECTED")
    await arrange(sessions, states=states, dormant=("T2",))
    assert await labs.recover_pending_resumes(sessions) == 1
    first = await assert_refunds(sessions, winner="T1", states=states, dormant=("T2",))
    for _ in range(3):
        assert await labs.recover_pending_resumes(sessions) == 0
    last = await assert_refunds(sessions, winner="T1", states=states, dormant=("T2",))
    assert (first.id, first.created_at) == (last.id, last.created_at)


@pytest.mark.parametrize("version", [1, 2])
async def test_lab3_nothing_to_resume(sessions, monkeypatch, version):
    states = ("APPROVED", "REJECTED", "PENDING")
    dormant = ("T1",) if version == 2 else ()
    await arrange(sessions, states=states, dormant=dormant, approval_version=version)
    executor = AsyncMock()
    monkeypatch.setattr(labs, "execute_refund", executor)
    assert await labs.recover_pending_resumes(sessions) == 0
    executor.assert_not_awaited()
    await assert_refunds(sessions, states=states, dormant=dormant)


async def test_lab3_retryable_failure(sessions, monkeypatch):
    await arrange(sessions)
    executor = AsyncMock(side_effect=OSError("模拟临时故障"))
    monkeypatch.setattr(labs, "execute_refund", executor)
    with pytest.raises(OSError, match="模拟临时故障"):
        await labs.recover_pending_resumes(sessions)
    executor.assert_awaited_once_with(
        sessions, ticket_id="T1", amount_cents=8000, idempotency_key="key-T1"
    )
    await assert_refunds(sessions)


async def test_lab2_used_key_precedes_amount_validation(sessions):
    await arrange(sessions)
    await refund(sessions)
    for amount in (0, -1, 8000.0, True, "8000"):
        with pytest.raises(IdempotencyConflict):
            await refund(sessions, amount=amount)
    await assert_refunds(sessions, winner="T1")


async def test_lab2_shared_key_race(db, sessions):
    states = ("APPROVED", "APPROVED")
    await arrange(sessions, states=states)
    results = await race(db, refund, [{"ticket": t, "key": "shared"} for t in ("T1", "T2")])
    assert sum(isinstance(r, IdempotencyConflict) for r in results) == 1
    (winner,) = [r for r in results if isinstance(r, RefundLedger)]
    assert winner.idempotency_key == "shared"
    assert (await refund(sessions, ticket=winner.ticket_id, key="shared")).id == winner.id
    await assert_refunds(sessions, states=states, winner=winner.ticket_id, key="shared")


async def test_lab2_same_ticket_different_keys(db, sessions):
    await arrange(sessions)
    results = await race(db, refund, [{"key": "first"}, {"key": "second"}])
    assert sum(isinstance(r, IdempotencyConflict) for r in results) == 1
    (winner,) = [r for r in results if isinstance(r, RefundLedger)]
    await assert_refunds(sessions, winner="T1", key=winner.idempotency_key)


async def test_phase1_demo(sessions):
    """在独立数据库中跑通审批、重启恢复、请求重放和审计。"""
    await arrange(sessions, states=("PENDING",))
    print("\n订单实付 100.00 元，工单 T1 申请退款 80.00 元")
    task = await decide(sessions)
    assert task.status == "APPROVED"
    print(f"{task.decision_by} 已批准，审批事务已提交")

    assert await labs.recover_pending_resumes(sessions) == 1
    first = await assert_refunds(sessions, winner="T1")
    print(f"重启后恢复 1 笔，流水号 {first.id}，剩余可退 20.00 元")

    replay = await decide(sessions, actor="bob")
    assert replay.decision_by == "alice"
    assert (await refund(sessions)).id == first.id
    assert await labs.recover_pending_resumes(sessions) == 0
    await assert_refunds(sessions, winner="T1")
    print("重复审批、退款和扫描后仍只有一笔流水，两条审计记录")
