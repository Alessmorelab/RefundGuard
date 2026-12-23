import asyncio
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import update

from refund_guard.api.main import create_app
from refund_guard.api.workbench import resume_once
from refund_guard.domain.labs import decide_approval
from refund_guard.graph.workflow import current_task
from refund_guard.persistence.models import Order, Ticket
from scripts.seed import seed

BASE = "/api/v1"
REQUEST = dict(
    order_id="ORD-0001", key="request-001", amount_cents=8000, reason="尺码不合适", intact=True
)
ACCEPT = {"decision": "APPROVED", "version": 1}
AUTH = {"Authorization": "Bearer reviewer-test"}


@pytest.fixture
async def client(db, sessions, cache, monkeypatch):
    monkeypatch.setenv("RG_APPROVER_TOKEN", "reviewer-test")
    monkeypatch.delenv("RG_LLM_BASE_URL", raising=False)
    monkeypatch.setenv("RG_PROVIDER", "rules")
    async with sessions.begin() as session:
        await seed(session)
    host = uuid4().hex
    transport = httpx.ASGITransport(app=create_app(db, cache), client=(host, 1))
    try:
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test" + BASE + "/"
        ) as http:
            yield http
    finally:
        await cache.delete(f"rg:writes:{host}", f"rg:orders:{host}")


async def test_workbench_end_to_end(client):
    assert (await client.get("http://test/")).status_code == 200
    data = (await client.get("orders", params={"q": "ord-0001", "category": "general"})).json()
    assert data["total"] == 1 and data["items"][0]["tracking"] == "MOCK-0001"
    resp = await asyncio.gather(*(client.post("tickets", json=REQUEST) for _ in range(5)))
    assert all(r.status_code == 200 for r in resp)
    ticket = resp[0].json()
    assert {r.json()["id"] for r in resp} == {ticket["id"]}
    assert ticket["evidence"]["policies"][0]["version"] == 2
    assert (await client.post("tickets", json=REQUEST | {"reason": "其他"})).status_code == 409
    path = f"tickets/{ticket['id']}/decision"
    assert (await client.post(path, json=ACCEPT)).status_code == 403
    assert (
        await client.post(path, json=ACCEPT, headers={"Authorization": "Bearer demo"})
    ).status_code == 403
    assert (await client.post(path, json=ACCEPT | {"version": 2}, headers=AUTH)).status_code == 409
    decisions = await asyncio.gather(
        *(client.post(path, json=ACCEPT, headers=AUTH) for _ in range(5))
    )
    assert all(r.json()["status"] == "REFUNDED" for r in decisions)
    assert len({r.json()["ledger"] for r in decisions}) == 1
    assert (await client.get("orders/ORD-0001")).json()["refunded_amount_cents"] == 8000
    assert (await client.get("overview")).json()["refunded"] == 8000
    assert [r["event"] for r in (await client.get("audit")).json()] == [
        "REFUNDED",
        "APPROVED",
        "SUBMITTED",
    ]
    assert (await client.post("tickets", json=REQUEST)).json()["status"] == "REFUNDED"


async def test_validation_and_rejection(client):
    for bad in (0, True, 0.1, "80"):
        assert (
            await client.post("tickets", json=REQUEST | {"amount_cents": bad})
        ).status_code == 422
    assert (
        await client.post("tickets", json=REQUEST, headers={"Origin": "http://elsewhere"})
    ).status_code == 403
    assert (await client.post("tickets", json=REQUEST | {"amount_cents": 10001})).status_code == 409
    responses = await asyncio.gather(
        *(client.post("tickets", json=REQUEST | {"key": uuid4().hex}) for _ in range(3))
    )
    assert sorted(r.status_code for r in responses) == [200, 409, 409]
    ticket = (await client.get("tickets")).json()[0]
    path = f"tickets/{ticket['id']}/decision"
    assert (await client.post(path, json=ACCEPT | {"decision": "REJECTED"}, headers=AUTH)).json()[
        "status"
    ] == "REJECTED"
    assert (await client.post(path, json=ACCEPT, headers=AUTH)).status_code == 409
    assert (await client.get("overview")).json()["refunded"] == 0
    assert (await client.post("tickets", json=REQUEST)).status_code == 200


async def test_policy_search_and_risk(client):
    rows = (await client.get("policies")).json()
    assert len(rows) == 5 and all(p["code"] != "POL-006" for p in rows)
    result = (await client.post("ask", json={"question": "生鲜变质需要哪些凭证？"})).json()
    assert result["mode"] == "local"
    assert [p["code"] for p in result["sources"]] == ["POL-003", "POL-002"]
    assert not (await client.post("ask", json={"question": "天气怎么样"})).json()["sources"]
    for number, hint in [(10, "超过"), (11, "生鲜"), (21, "已激活"), (31, "定制"), (7, "物流异常")]:
        body = REQUEST | {"key": uuid4().hex, "order_id": f"ORD-{number:04d}", "activated": True}
        assert hint in (await client.post("tickets", json=body)).json()["risk"]


async def test_recovery_isolates_failures(client, sessions):
    for number in [1, 11]:
        data = REQUEST | {"key": uuid4().hex, "order_id": f"ORD-{number:04d}"}
        ticket = (await client.post("tickets", json=data)).json()
        async with sessions() as session:
            task = await current_task(session, await session.get(Ticket, ticket["id"]))
        await decide_approval(
            sessions,
            task_id=task.id,
            request_version=1,
            decision="APPROVED",
            actor="test",
            role="APPROVER",
        )
    async with sessions.begin() as session:
        await session.execute(
            update(Order).where(Order.id == "ORD-0001").values(refunded_amount_cents=3000)
        )
    await resume_once(sessions)
    await resume_once(sessions)
    assert (await client.get("overview")).json()["statuses"] == {"REFUNDED": 1, "APPROVED": 1}
    assert (await client.get("overview")).json()["refunded"] == 8000


@pytest.mark.parametrize("offline", [True, False])
async def test_model_optional(monkeypatch, offline):
    from refund_guard.retrieval.policy import answer

    monkeypatch.setenv("RG_PROVIDER", "compatible")
    monkeypatch.setenv("RG_LLM_BASE_URL", "https://model.invalid/v1")
    monkeypatch.setenv("RG_LLM_MODEL", "test")

    async def fake(self, url, **kwargs):
        assert url == "https://model.invalid/v1/chat/completions"
        messages = kwargs["json"]["messages"]
        assert "POL-001 v2" in messages[0]["content"]
        assert messages[1]["content"] == "几天内可以退？"
        if offline:
            raise httpx.ReadTimeout("offline")
        return httpx.Response(
            200,
            request=httpx.Request("POST", url),
            json={"choices": [{"message": {"content": "7 天内 [POL-001 v2]"}}]},
        )

    monkeypatch.setattr(httpx.AsyncClient, "post", fake)
    response = await answer(
        "几天内可以退？", [dict(code="POL-001", version=2, title="普通商品", content="7 天内")]
    )
    assert response["mode"] == ("fallback" if offline else "model")
    assert "POL-001 v2" in response["answer"]


async def test_order_filters_follow_ticket_lifecycle(client):
    params = {"q": "mock-0001"}

    async def orders(refund):
        return (await client.get("orders", params={**params, "refund": refund})).json()

    result = await orders("available")
    assert result["total"] == 1
    order = result["items"][0]
    assert order["active_ticket"] is None and order["shipped"] and order["carrier"]
    ticket = (await client.post("tickets", json=REQUEST)).json()
    assert (await orders("available"))["total"] == 0
    assert (await orders("processing"))["items"][0]["active_ticket"] == ticket["id"]
    path = "tickets/" + ticket["id"]
    assert (await client.get(path)).json() == ticket
    assert (await client.get("tickets?order_id=ORD-0001")).json() == [ticket]
    assert (await client.get("tickets?order_id=ORD-0002")).json() == []
    assert (await client.get("tickets/missing")).status_code == 404
    assert (await client.post(path + "/decision", json=ACCEPT, headers=AUTH)).is_success
    assert (await orders("processing"))["items"] == []
    assert (await orders("partial"))["items"][0]["active_ticket"] is None
    assert (await orders("available"))["total"] == 1
    assert (await orders("exhausted"))["total"] == 0
    params["q"] = "ORD-0004"
    assert (await orders("exhausted"))["total"] == 1


async def test_rejection_note_is_final_and_visible_to_agent(client, sessions):
    from refund_guard.agent.dialogue import receipt, status

    t = (await client.post("tickets", json=REQUEST)).json()
    path = "tickets/" + t["id"]
    reason = "请补充签收照片"
    data = dict(decision="REJECTED", version=1, rejection_reason=reason)
    invalid = await client.post(
        path + "/decision", json=data | {"rejection_reason": "x" * 301}, headers=AUTH
    )
    assert invalid.status_code == 422
    for note in (reason, "重放时尝试篡改原因"):
        result = await client.post(
            path + "/decision", json=data | {"rejection_reason": note}, headers=AUTH
        )
        assert result.json()["rejection_reason"] == reason
    assert (await client.get(path)).json()["rejection_reason"] == reason
    assert reason in receipt(await status(sessions, t["id"]))
    assert len((await client.get("audit")).json()) == 2
    assert (await client.get("overview")).json()["refunded"] == 0
