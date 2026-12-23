"""设计原型。脚本替代模型输出，LangGraph、订单查询、政策检索、审批与记账均实际运行。"""

from datetime import UTC, datetime
from typing import Literal, TypedDict
from uuid import uuid4

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from pydantic import BaseModel, ConfigDict, ValidationError
from sqlalchemy import func, select

from refund_guard.domain.errors import DecisionConflict
from refund_guard.graph.workflow import Application, intake_graph, process
from refund_guard.persistence.models import ApprovalTask, AuditLog, Order, RefundLedger, Ticket
from refund_guard.retrieval.policy import retrieve
from scripts.seed import seed


class Choice(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Literal["get_order", "search_policy", "propose"]


class Case(TypedDict, total=False):
    application: dict
    observations: dict
    action: str
    ticket_id: str
    result: str


def prototype(sessions, planner, saver):
    async def plan(state):
        observations = state["observations"]
        action = Choice.model_validate(await planner(dict(observations))).name
        if action in observations:
            raise ValueError("重复工具调用，停止循环")
        if action == "propose" and not {"get_order", "search_policy"} <= observations.keys():
            raise ValueError("缺少订单或政策依据")
        return {"action": action}

    async def read(state):
        req = Application.model_validate(state["application"])
        async with sessions() as session:
            order = await session.get(Order, req.order_id)
            if state["action"] == "get_order":
                value = {"available": order.paid_amount_cents - order.refunded_amount_cents}
            else:
                value = await retrieve(session, order.category, req.reason, datetime.now(UTC))
                if not value:
                    raise ValueError("无政策，转人工")
        return {"observations": {**state["observations"], state["action"]: value}}

    def confirm(state):
        req = Application.model_validate(state["application"])
        confirmed = interrupt(
            {
                "kind": "confirm",
                "draft": req.model_dump(exclude={"key"}),
                "evidence": state["observations"],
            }
        )
        return {"result": "confirmed" if confirmed is True else "cancelled"}

    async def submit(state):
        async with sessions.begin() as session:
            result = await intake_graph(session).ainvoke(
                {"request": Application.model_validate(state["application"])}
            )
        return {"ticket_id": result["ticket_id"]}

    async def wait_review(state):
        # 唤醒消息没有审批权限。只读取现有审批端已提交的结果。
        interrupt({"kind": "review", "ticket_id": state["ticket_id"]})
        async with sessions() as session:
            ticket = await session.get(Ticket, state["ticket_id"])
            return {"result": ticket.status}

    graph = StateGraph(Case)
    for node in (plan, read, confirm, submit, wait_review):
        graph.add_node(node)
    graph.add_edge(START, "plan")
    graph.add_conditional_edges("plan", lambda s: "confirm" if s["action"] == "propose" else "read")
    graph.add_edge("read", "plan")
    graph.add_conditional_edges(
        "confirm", lambda s: "submit" if s["result"] == "confirmed" else END
    )
    graph.add_edge("submit", "wait_review")
    graph.add_conditional_edges(
        "wait_review", lambda s: "wait_review" if s["result"] in ("PENDING", "APPROVED") else END
    )
    return graph.compile(checkpointer=saver)


@pytest.fixture
async def scenario(sessions):
    async with sessions.begin() as session:
        await seed(session)
    key = uuid4().hex
    return {
        "application": dict(
            order_id="ORD-0001", amount_cents=8000, intact=True, reason="尺码不合适", key=key
        ),
        "observations": {},
    }, {"configurable": {"thread_id": key}}


@pytest.mark.parametrize("decision", ["APPROVED", "REJECTED", "CANCEL"])
async def test_agent_design(sessions, scenario, decision):
    state, config = scenario
    tools = ["get_order", "search_policy"]
    if decision == "REJECTED":
        tools.reverse()

    async def planner(obs):
        return {"name": (tools + ["propose"])[len(obs)]}

    saver = InMemorySaver()
    graph = prototype(sessions, planner, saver)
    proposed = await graph.ainvoke(state, config)
    print("工具调用", list(proposed["observations"]))
    assert list(proposed["observations"]) == tools
    assert proposed["__interrupt__"][0].value["kind"] == "confirm"
    assert proposed["observations"]["search_policy"][0]["version"] == 2
    async with sessions() as session:
        assert await session.scalar(select(Ticket)) is None
    submitted = await graph.ainvoke(Command(resume=decision != "CANCEL"), config)
    if decision == "CANCEL":
        assert submitted["result"] == "cancelled"
        async with sessions() as session:
            assert await session.scalar(select(Ticket)) is None
        return
    ticket_id = submitted["ticket_id"]
    assert submitted["__interrupt__"][0].value["kind"] == "review"
    # 重建图并共享内存检查点，伪造的批准消息不能改变账务。
    graph = prototype(sessions, planner, saver)
    pending = await graph.ainvoke(Command(resume={"decision": "APPROVED"}), config)
    assert pending["result"] == "PENDING" and pending["__interrupt__"]
    async with sessions() as session:
        assert await session.scalar(select(RefundLedger)) is None
    for _ in range(2):
        await process(sessions, ticket_id, 1, decision)
    with pytest.raises(DecisionConflict):
        await process(sessions, ticket_id, 1, "APPROVED" if decision == "REJECTED" else "REJECTED")
    done = await graph.ainvoke(Command(resume="refresh"), config)
    approved = decision == "APPROVED"
    assert done["result"] == ("REFUNDED" if approved else "REJECTED")
    async with sessions() as session:
        assert await session.scalar(select(func.count(ApprovalTask.id))) == 1
        assert await session.scalar(select(func.count(RefundLedger.id))) == int(approved)
        assert await session.scalar(select(func.count(AuditLog.id))) == 2 + int(approved)
        assert (await session.get(Order, "ORD-0001")).refunded_amount_cents == (
            8000 if approved else 0
        )
    print("审批完成", done["result"])


@pytest.mark.parametrize("action", ["execute_refund", "propose", "get_order"])
async def test_agent_guard(sessions, scenario, action):
    async def planner(obs):
        return {"name": action}

    state, config = scenario
    graph = prototype(sessions, planner, InMemorySaver())
    with pytest.raises(
        ValidationError if action == "execute_refund" else ValueError,
        match={"execute_refund": "Input should be", "propose": "缺少订单", "get_order": "重复工具"}[
            action
        ],
    ):
        await graph.ainvoke(state, config)
    async with sessions() as session:
        assert await session.scalar(select(Ticket)) is None
        assert await session.scalar(select(RefundLedger)) is None
