"""持久回合队列、图检查点和审批对账。一个回合对应一次用户操作。"""

import asyncio
import logging
import time
from contextlib import asynccontextmanager
from uuid import uuid4

from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.types import Command
from sqlalchemy import select

from refund_guard.agent.dialogue import build, fingerprint, finished, receipt, status
from refund_guard.domain.errors import LabError, StaleRequest
from refund_guard.persistence.models import (
    AgentEvent,
    AgentPreference,
    AgentThread,
    AgentTurn,
    Ticket,
)

log = logging.getLogger(__name__)
MAX_ATTEMPTS = 5


def event(turn, kind, data):
    return AgentEvent(thread_id=turn.thread_id, run_id=turn.id, kind=kind, data=data)


class Runner:
    def __init__(self, db, sessions):
        self.sessions = sessions
        self.dsn = db.url.set(drivername="postgresql").render_as_string(hide_password=False)
        self.ready = False
        self.setup_lock = asyncio.Lock()
        self.jobs = set()

    @asynccontextmanager
    async def saver(self, thread):
        async with AsyncPostgresSaver.from_conn_string(self.dsn) as store:
            conn = store.conn
            await conn.execute("SET search_path TO rg_graph")
            async with self.setup_lock:
                if not self.ready:
                    await conn.execute("SELECT pg_advisory_lock(712431)")
                    try:
                        await store.setup()
                        self.ready = True
                    finally:
                        await conn.execute("SELECT pg_advisory_unlock(712431)")
            cur = await conn.execute(
                "SELECT pg_try_advisory_lock(hashtextextended(%s, 42)) AS acquired", (thread,)
            )
            # 连接关闭即释放会话锁。模型推理时没有打开业务事务。
            yield store if (await cur.fetchone())["acquired"] else None

    def kick(self, tid):
        task = asyncio.create_task(self.run(tid))
        self.jobs.add(task)
        task.add_done_callback(self.jobs.discard)

    async def close(self):
        tasks = list(self.jobs)
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def sweep(self):
        async with self.sessions.begin() as s:
            ids = set(
                await s.scalars(select(AgentTurn.thread_id).where(AgentTurn.status == "queued"))
            )
            waiting = await s.scalars(
                select(AgentThread)
                .join(Ticket, Ticket.id == AgentThread.ticket_id)
                .where(
                    AgentThread.phase == "review",
                    (
                        Ticket.status.in_(["REJECTED", "REFUNDED"])
                        | (
                            (Ticket.status == "APPROVED")
                            & AgentThread.context["ticket_status"].astext.is_distinct_from(
                                "APPROVED"
                            )
                        )
                    ),
                )
                .with_for_update(of=AgentThread, skip_locked=True)
            )
            for thread in waiting:
                thread.phase = "running"
                thread.revision += 1
                s.add(
                    AgentTurn(
                        id=uuid4().hex,
                        thread_id=thread.id,
                        message_id="system-" + uuid4().hex,
                        payload={"kind": "refresh"},
                        status="queued",
                    )
                )
                ids.add(thread.id)
        for tid in ids:
            self.kick(tid)

    async def worker(self):
        while True:
            try:
                await self.sweep()
            except Exception:
                log.exception("会话对账失败")
            await asyncio.sleep(4)

    async def run(self, tid):
        try:
            async with self.saver(tid) as saver:
                if saver is None:
                    return
                async with self.sessions() as s:
                    thread = await s.get(AgentThread, tid)
                    turn = await s.scalar(
                        select(AgentTurn).where(
                            AgentTurn.thread_id == tid, AgentTurn.status == "queued"
                        )
                    )
                    if not turn:
                        return
                    pref = await s.get(AgentPreference, thread.owner)
                started = time.monotonic()
                try:
                    await self.perform(saver, thread, turn, pref.style if pref else "简洁")
                except Exception:
                    await self.retry_or_give_up(turn, started)
        except Exception:
            log.exception("会话执行异常，保留队列以便恢复")

    async def perform(self, saver, thread, turn, style):
        started = time.monotonic()

        streamed = False

        async def emit(kind, data):
            nonlocal streamed
            if kind == "answer.delta":
                streamed = True
            async with self.sessions.begin() as s:
                s.add(event(turn, kind, data))

        graph = build(self.sessions, saver, emit)
        config = {"configurable": {"thread_id": thread.graph_id}, "recursion_limit": 20}
        payload = turn.payload
        ctx = dict(thread.context)
        kind = payload["kind"]
        try:
            checkpoint = await graph.aget_state(config)
            if kind == "message":
                # 队列重放可能发生在图已完成、但结果尚未回写的窗口。
                if not checkpoint.values:
                    await graph.ainvoke(
                        dict(
                            thread=thread.id,
                            key=turn.id,
                            question=payload["text"],
                            form=payload.get("draft"),
                            slots=ctx.get("slots", {}),
                            prior_topic=ctx.get("slots", {}).get("topic", ""),
                            style=style,
                        ),
                        config,
                    )
                elif checkpoint.next and not checkpoint.interrupts:
                    await graph.ainvoke(None, config)
            elif checkpoint.interrupts:
                waiting = checkpoint.interrupts[0]
                if kind == "confirm" and waiting.value["kind"] == "confirm":
                    if (
                        waiting.id != payload["interrupt_id"]
                        or waiting.value["digest"] != payload["digest"]
                    ):
                        raise StaleRequest("确认信息已失效")
                    await graph.ainvoke(Command(resume={waiting.id: payload["choice"]}), config)
                elif kind == "refresh" and waiting.value["kind"] == "review":
                    await graph.ainvoke(Command(resume={waiting.id: "refresh"}), config)
            elif checkpoint.next:
                await graph.ainvoke(None, config)
            checkpoint = await graph.aget_state(config)
            state = checkpoint.values
            ctx = {"slots": state["slots"], "title": ctx.get("title", state["question"][:36])}
            if "ticket_status" in state:
                ctx["ticket_status"] = state["ticket_status"]
            if checkpoint.interrupts and checkpoint.interrupts[0].value["kind"] == "confirm":
                draft = state["draft"]
                ctx.update(
                    draft=draft, digest=fingerprint(draft), interrupt_id=checkpoint.interrupts[0].id
                )
                phase = "confirm"
                reply = (
                    "已核对订单、物流和现行政策。请核对下方申请，可继续修改，确认后交由审批员处理。"
                )
            else:
                phase = state["phase"]
                reply = state["reply"]
            outcome = "completed"
        except (LabError, ValueError) as exc:
            phase = "chat"
            reply = (
                str(exc)
                if isinstance(exc, LabError) or type(exc) is ValueError
                else "请检查申请字段，金额以元为单位。"
            )
            outcome = "failed"
            ctx = {k: v for k, v in ctx.items() if k in ("title", "slots")}
        except Exception as exc:
            log.warning("回合 %s 失败 %s", turn.id, type(exc).__name__)
            if kind != "message":
                raise
            phase = "chat"
            reply = "模型或工具暂时不可用，请稍后重试或转人工处理。"
            outcome = "failed"
            ctx = {k: v for k, v in ctx.items() if k in ("title", "slots")}
        for start in range(0, 0 if streamed else len(reply), 24):
            await emit("answer.delta", {"text": reply[start : start + 24], "offset": start})
        await self.settle(turn, ctx, phase, reply, outcome, started)

    async def settle(self, turn, ctx, phase, reply, outcome, started):
        async with self.sessions.begin() as s:
            current = await s.get(AgentThread, turn.thread_id, with_for_update=True)
            current.context = ctx
            current.phase = phase
            saved = await s.get(AgentTurn, turn.id)
            saved.status = outcome
            if phase == "confirm":
                s.add(event(turn, "draft.ready", {"digest": ctx["digest"]}))
            if current.ticket_id:
                s.add(event(turn, "ticket.updated", {"ticket": current.ticket_id, "phase": phase}))
            s.add(
                event(
                    turn,
                    "run." + outcome,
                    {
                        "phase": phase,
                        "reply": reply,
                        "ms": round((time.monotonic() - started) * 1000),
                    },
                )
            )

    async def retry_or_give_up(self, turn, started):
        """持续失败的回合达到上限后结束，结论只取自已提交的工单。

        数据库不可用时计数也无法写入，因此短暂断库不消耗次数。
        """
        async with self.sessions.begin() as s:
            saved = await s.get(AgentTurn, turn.id, with_for_update=True)
            saved.attempts += 1
            attempts = saved.attempts
            thread = await s.get(AgentThread, turn.thread_id)
        if attempts < MAX_ATTEMPTS:
            log.warning("回合 %s 第 %s 次执行失败，稍后重试", turn.id, attempts, exc_info=True)
            return
        log.exception("回合 %s 连续失败 %s 次，停止重试", turn.id, attempts)
        ctx = {k: v for k, v in thread.context.items() if k in ("title", "slots")}
        phase, outcome = "chat", "failed"
        if not thread.ticket_id:
            # 建单与会话关联在同一事务提交，没有关联就没有工单。
            reply = "处理多次失败，工单未创建。填写的内容已保留，回复“继续申请”可重新生成草稿。"
        else:
            try:
                record = await status(self.sessions, thread.ticket_id)
            except LabError:
                phase = "done"
                reply = f"暂时无法同步工单 {thread.ticket_id}，请在退款审批页核对结果。"
            else:
                # 记下已同步的状态，避免对账任务为同一状态反复唤醒。
                ctx["ticket_status"] = record["status"]
                phase = "done" if finished(record) else "review"
                reply, outcome = receipt(record), "completed"
        await self.settle(turn, ctx, phase, reply, outcome, started)
