import asyncio
import hashlib
import json
import os
import secrets
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from refund_guard.agent.planner import provider
from refund_guard.agent.runtime import event
from refund_guard.graph.workflow import RefundInput
from refund_guard.persistence.models import AgentEvent, AgentPreference, AgentThread, AgentTurn

router = APIRouter(prefix="/api/v1/agent")
COOKIE = "rg_session"


def owner(request, response=None):
    token = request.cookies.get(COOKIE)
    if not token:
        if response is None:
            raise HTTPException(401, "请刷新客服工作台")
        token = secrets.token_urlsafe(32)
        response.set_cookie(COOKIE, token, httponly=True, samesite="strict", max_age=30 * 86400)
    return hashlib.sha256((token + "|" + os.getenv("RG_AGENT_USER_ID", "")).encode()).hexdigest()


async def owned(s, request, tid, lock=False):
    row = await s.get(AgentThread, tid, with_for_update=lock)
    if not row or row.owner != owner(request):
        raise HTTPException(404, "会话不存在")
    return row


def brief(t):
    return dict(
        id=t.id,
        phase=t.phase,
        revision=t.revision,
        title=t.context.get("title", "新对话"),
        ticket=t.ticket_id,
        updated=t.updated_at,
    )


@router.get("/threads")
async def listing(request: Request, response: Response):
    uid = owner(request, response)
    async with request.app.state.sessions() as s:
        rows = await s.scalars(
            select(AgentThread)
            .where(AgentThread.owner == uid)
            .order_by(AgentThread.updated_at.desc())
        )
        pref = await s.get(AgentPreference, uid)
        return {
            "threads": [brief(t) for t in rows],
            "provider": provider(),
            "style": pref.style if pref else "简洁",
            "semantic": os.getenv("RG_SEMANTIC") == "1",
        }


class Preference(BaseModel):
    style: Literal["简洁", "详细"]


@router.post("/preferences")
async def preferences(body: Preference, request: Request):
    async with request.app.state.sessions.begin() as s:
        await s.execute(
            insert(AgentPreference)
            .values(owner=owner(request), style=body.style)
            .on_conflict_do_update(index_elements=["owner"], set_={"style": body.style})
        )
    return body


@router.post("/threads")
async def create(request: Request, response: Response):
    async with request.app.state.sessions.begin() as s:
        t = AgentThread(id=uuid4().hex, owner=owner(request, response))
        s.add(t)
        await s.flush()
        return brief(t)


async def events_after(s, tid, after):
    rows = await s.scalars(
        select(AgentEvent)
        .where(AgentEvent.thread_id == tid, AgentEvent.seq > after)
        .order_by(AgentEvent.seq)
    )
    return [dict(seq=r.seq, run_id=r.run_id, kind=r.kind, data=r.data) for r in rows]


@router.get("/threads/{tid}")
async def detail(tid: str, request: Request):
    async with request.app.state.sessions() as s:
        t = await owned(s, request, tid)
        return {
            **brief(t),
            **{k: t.context.get(k) for k in ("draft", "digest", "interrupt_id")},
            "events": await events_after(s, tid, 0),
        }


class Operation(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    client_message_id: str = Field(pattern=r"^[a-zA-Z0-9_-]{8,100}$")
    expected_revision: int = Field(strict=True, ge=0)


class Message(Operation):
    text: str = Field(min_length=1, max_length=500)


class DraftMessage(Operation):
    draft: RefundInput

    @property
    def text(self):
        yuan, cents = divmod(self.draft.amount_cents, 100)
        return f"{self.draft.order_id} 申请退款 {yuan}.{cents:02d} 元，{self.draft.reason}"


class Confirmation(Operation):
    digest: str = Field(pattern="^[a-f0-9]{64}$")
    interrupt_id: str
    choice: Literal["submit", "cancel"]


async def queue(request, tid, body, kind):
    payload = {"kind": kind, **body.model_dump()}
    if isinstance(body, DraftMessage):
        payload["text"] = body.text
    async with request.app.state.sessions.begin() as s:
        t = await owned(s, request, tid, True)
        old = await s.scalar(
            select(AgentTurn).where(
                AgentTurn.thread_id == tid, AgentTurn.message_id == body.client_message_id
            )
        )
        if old:
            if old.payload != payload:
                raise HTTPException(409, "同一消息编号不能更改内容")
            return {"run_id": old.id}
        if t.phase not in ("chat", "confirm") or body.expected_revision != t.revision:
            raise HTTPException(409, "会话状态已变更，请刷新后重试")
        turn = AgentTurn(
            id=uuid4().hex,
            thread_id=tid,
            message_id=body.client_message_id,
            payload=payload,
            status="queued",
        )
        if kind == "confirm":
            if (
                t.phase != "confirm"
                or body.digest != t.context["digest"]
                or body.interrupt_id != t.context["interrupt_id"]
            ):
                raise HTTPException(409, "草稿已失效")
        else:
            t.graph_id = turn.id
        t.revision += 1
        t.phase = "running"
        s.add(turn)
        await s.flush()
        s.add(
            event(
                turn,
                "user.message",
                {
                    "text": body.text
                    if kind == "message"
                    else ("确认提交" if body.choice == "submit" else "取消申请")
                },
            )
        )
    request.app.state.runner.kick(tid)
    return {"run_id": turn.id}


@router.post("/threads/{tid}/messages", status_code=202)
async def message(tid: str, request: Request, body: Message | DraftMessage):
    return await queue(request, tid, body, "message")


@router.post("/threads/{tid}/confirm", status_code=202)
async def confirm(tid: str, request: Request, body: Confirmation):
    return await queue(request, tid, body, "confirm")


@router.get("/threads/{tid}/events")
async def stream(tid: str, request: Request, after: int = Query(0, ge=0), once: bool = False):
    async with request.app.state.sessions() as s:
        await owned(s, request, tid)
    try:
        cursor = max(after, int(request.headers.get("last-event-id", 0)))
    except ValueError as exc:
        raise HTTPException(400, "事件序号无效") from exc

    async def feed():
        nonlocal cursor
        ticks = 0
        while True:
            async with request.app.state.sessions() as s:
                events = await events_after(s, tid, cursor)
            for e in events:
                cursor = e["seq"]
                yield f"id: {cursor}\ndata: {json.dumps(e, ensure_ascii=False)}\n\n"
            if once:
                return
            ticks += 1
            if ticks % 30 == 0:
                yield ": keepalive\n\n"
            await asyncio.sleep(0.2 if events else 0.5)

    return StreamingResponse(
        feed(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
