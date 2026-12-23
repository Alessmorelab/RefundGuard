"""对话图只持有可序列化的证据。在申请事务之外等待用户及审批员。"""

import hashlib
import json
import logging
import os
import re
import time
from datetime import UTC, datetime
from decimal import Decimal
from typing import TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt
from sqlalchemy import select

from refund_guard.agent.expert import policy_expert
from refund_guard.agent.planner import ModelUnavailable, choose
from refund_guard.domain.errors import Forbidden, StaleRequest
from refund_guard.graph.workflow import Application, evaluate, intake_graph
from refund_guard.persistence.models import (
    AgentThread,
    ApprovalTask,
    Order,
    RefundLedger,
    Shipment,
    Ticket,
    rejection_note,
)
from refund_guard.retrieval.semantic import search

log = logging.getLogger(__name__)


class Dialogue(TypedDict, total=False):
    thread: str
    key: str
    question: str
    form: dict | None
    slots: dict
    agent: str
    observations: dict
    action: str
    draft: dict
    reply: str
    phase: str
    ticket_status: str
    ticket: str
    style: str
    prior_topic: str


# 元后的尾数可能是“8块5”，也可能属于后面的量词，例如“80元3天前签收”。
_MONEY = re.compile(
    r"(?<![\d.])([+-]?\d+(?:\.\d+)?)\s*(?:"
    r"(?P<yuan>元|块)(?P<qian>钱)?(?:\s*(?P<jiao>\d)\s*[角毛])?"
    r"(?:\s*(?P<fen>\d{1,2})\s*分(?![钟之])"
    r"|(?P<tail>\d{1,2})(?!\d|\.\d|\s*(?:[元块角毛分天日号件个月年周次点折倍码]|小时|星期)))?"
    r"|(?P<dime>[角毛])|(?P<cent>分)(?![钟之]))"
)
# “块”也是量词。后面接名词时不当作金额，留给用户补充。
_AFTER_KUAI = re.compile(
    r"$|[^\u4e00-\u9fff\d]|[吧呢啊呀吗就行可以是给不没未已退]|包装|原因|因为|尺码|质量"
)
_NOT_MONEY = re.compile(r"\d+(?:\.\d+)?\s*分钟|[打评得满]\s*[了个]?\s*\d+(?:\.\d+)?\s*分(?!钱)")
_UNCERTAIN = re.compile(r"(?:是否|是不是|有没有|不确定|不知道|不清楚)[^，。,；;！!？?]*")
_NEGATED = r"(?:不是|并非|没有|不太|不算|不够|没|未|不)"
_CATEGORY = "生鲜|水果|普通|数字|定制|变质|激活|错发|破损"
_POLICY = re.compile(
    r"政策|规定|条件|凭证|期限|需要(?:什么|哪些)"
    rf"|(?:{_CATEGORY}|签收|多久)[^，。]*(?:能|可)[^，。]{{0,4}}退"
)
_PROGRESS = re.compile("进度|工单|审批|审核|批准|到账|流水")
_NEW_REQUEST = re.compile(r"我要退|帮我退|想退|再退|重新申请|新申请|查物流|退\s*[￥¥]?\d")


def money(text):
    """返回文本中每个明确金额的分值。非整数分或负数由调用方拒绝。"""
    values = []
    for match in _MONEY.finditer(text):
        amount = Decimal(match[1])
        if match["cent"]:
            values.append(amount)
            continue
        if match["dime"]:
            values.append(amount * 10)
            continue
        jiao, fen, tail = match["jiao"], match["fen"], match["tail"]
        if (
            match["yuan"] == "块"
            and not (match["qian"] or jiao or fen or tail)
            and not _AFTER_KUAI.match(text[match.end() :])
        ):
            continue
        extra = int(jiao or 0) * 10 + int(fen or 0)
        if tail:
            extra += int(tail) * (10 if len(tail) == 1 and not jiao else 1)
        if amount.as_tuple().exponent < (0 if jiao or fen or tail else -2):
            raise ValueError("请填写精确到分的正数金额")
        values.append(amount * 100 + extra)
    return values


def parse(text, previous):
    fields = previous.copy()
    orders = set(re.findall(r"ORD-\d+", text.upper()))
    if len(orders) > 1:
        raise ValueError("一次只能处理一笔订单")
    if orders:
        order = orders.pop()
        if order != fields.get("order_id"):
            fields = {"order_id": order}
    if ticket := re.search(r"RG-[a-fA-F0-9]{16}", text, re.I):
        return {"ticket": "RG-" + ticket[0][3:].lower()}
    if fields.get("ticket"):
        if _PROGRESS.search(text) or not _NEW_REQUEST.search(text):
            return fields
        fields = {}
    clean = re.sub(r"ORD-\d+", "", text, flags=re.I)
    if re.search(r"\d(?:[eE][+-]?\d|,\d{3}|\.\d*\.)|(?:美元|美金|欧元|港币|万[元块])", clean):
        raise ValueError("请用阿拉伯数字指定一个人民币金额，例如 80.50 元")
    clean = _NOT_MONEY.sub("_", clean)
    amounts = money(clean) or [
        Decimal(s) * 100
        for s in re.findall(
            r"(?:退(?:款)?|改成|改为|^)[￥¥\s]*([+-]?\d+(?:\.\d+)?)(?=\s*$|[，。 ,])", clean
        )
    ]
    if amounts:
        if len(amounts) > 1:
            raise ValueError("请只指定一个退款金额")
        cents = amounts[0]
        if cents <= 0 or cents != cents.to_integral_value() or cents > 2**63 - 1:
            raise ValueError("请填写精确到分的正数金额")
        fields["amount_cents"] = int(cents)
    facts = _UNCERTAIN.sub("", clean)
    for key, yes, no in [
        ("intact", "包装完整|未拆|没拆|完好", f"{_NEGATED}完整|已拆|包装破损"),
        ("photo", "已核验照片|已核对照片|已核对签收照片", "未核验|没有照片|无照片"),
        ("activated", "已经激活|已激活", f"{_NEGATED}激活"),
    ]:
        if re.search(rf"{_NEGATED}(?:{yes})|{no}", facts):
            fields[key] = False
        elif re.search(yes, facts):
            fields[key] = True
    for issue in ("变质", "重复扣款", "错发", "破损", "无理由"):
        if re.search(rf"(?<!没有)(?<!不是)(?<![没未无]){issue}", text):
            fields["issue"] = issue
            break
    if re.search(
        "不合适|尺码|质量|不想要|买错|变质|重复扣款|错发|破损|无理由|坏了|原因|因为|不喜欢|损坏|过期|发错|少件|漏发",
        clean,
    ):
        fields["reason"] = text[:500]
    if re.search("申请|想退|我要退|帮我退|退款|退货|退一点", clean) or amounts:
        fields["apply"] = True
    return fields


def route(question, fields, form=None):
    """能由规则确定的负责人。返回 None 时才需要模型判断。"""
    if form:
        return "order_agent"
    context = any(fields.get(k) for k in ("ticket", "order_id", "amount_cents"))
    explicit = re.search(r"ORD-\d+|RG-[a-f0-9]{16}|\d\s*[元块]", question, re.I)
    # 会话记住了订单或工单时，仍可以中途咨询政策。
    if context and not explicit and _POLICY.search(question):
        return "policy_agent"
    if fields.get("ticket"):
        return "progress_agent"
    if (
        fields.get("order_id")
        or fields.get("amount_cents")
        or re.search("我要退|帮我退|查物流", question)
        or (
            fields.get("apply")
            and not re.search("能|是否|什么|可以|条件|政策|吗|多久|如何|怎么|需要|规定", question)
        )
    ):
        return "order_agent"
    if re.search("政策|条件|凭证|能否|可以退|能退|需要|规定|多久|可退吗", question):
        return "policy_agent"
    return None


def fingerprint(draft):
    return hashlib.sha256(
        json.dumps(draft, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def authorize(order):
    scope = os.getenv("RG_AGENT_USER_ID")
    if not order or (scope and scope != order.user_id):
        raise Forbidden("找不到有权访问的订单")


async def read_order(sessions, oid):
    async with sessions() as s:
        order = await s.get(Order, oid)
        authorize(order)
        return order


async def status(sessions, ticket_id):
    async with sessions() as s:
        ticket = await s.get(Ticket, ticket_id)
        if not ticket:
            raise Forbidden("找不到有权访问的工单")
        authorize(await s.get(Order, ticket.order_id))
        note = None
        if ticket.status == "REJECTED":
            note = await s.scalar(
                select(rejection_note())
                .select_from(Ticket)
                .join(ApprovalTask, ApprovalTask.ticket_id == Ticket.id)
                .where(
                    Ticket.id == ticket_id, ApprovalTask.request_version == Ticket.request_version
                )
            )
        ledger = await s.scalar(select(RefundLedger).where(RefundLedger.ticket_id == ticket_id))
        return dict(
            ticket=ticket_id,
            rejection_reason=note,
            status=ticket.status,
            amount=ticket.amount_cents,
            ledger=ledger.id if ledger else None,
        )


def finished(record):
    return record["status"] == "REJECTED" or bool(
        record["status"] == "REFUNDED" and record["ledger"]
    )


def receipt(record):
    state = record["status"]
    if state == "REJECTED" and record.get("rejection_reason"):
        return f"申请未通过，未发生退款。审批说明：{record['rejection_reason']}"
    if state == "REFUNDED" and record["ledger"]:
        return f"已模拟退款 ¥{record['amount'] / 100:.2f}，流水 #{record['ledger']}。"
    return {
        "REJECTED": "审批员已拒绝该申请，未记账。",
        "APPROVED": "已批准，正在等待记账。",
        "PENDING": "工单已提交，正在等待人工审批。",
    }.get(state, "请人工核对账务。")


def missing(fields, category):
    needs = {"amount_cents": "退款金额（元）", "reason": "退款原因（例如“原因是尺码不合适”）"}
    extra = {
        "general": ("intact", "包装是否完整"),
        "fresh": ("photo", "是否已核验照片（回复已核验照片或未核验）"),
        "digital": ("activated", "是否已激活"),
    }
    if category in extra:
        key, prompt = extra[category]
        needs[key] = prompt
    return [value for key, value in needs.items() if key not in fields]


def evidence(order, shipment, policies, risks, req):
    return dict(
        order_id=order.id,
        version=order.version,
        category=order.category,
        available=order.paid_amount_cents - order.refunded_amount_cents,
        delivered=order.delivered_at.isoformat() if order.delivered_at else None,
        shipment=shipment,
        risks=risks,
        policies=sorted(policies, key=lambda p: (p["code"], p["version"])),
        application=req.model_dump(exclude={"key"}),
    )


async def create_ticket(sessions, state):
    draft = state["draft"]
    req = Application(**draft["application"], key=state["key"])
    async with sessions.begin() as s:
        result = await intake_graph(s).ainvoke({"request": req})
        if "order" in result:
            authorize(result["order"])
            actual = evidence(
                result["order"], result["shipment"], result["policies"], result["risks"], req
            )
            if actual != draft:
                raise StaleRequest("订单、风险或政策已变化，请重新生成草稿")
        thread = await s.get(AgentThread, state["thread"], with_for_update=True)
        thread.ticket_id = result["ticket_id"]
        return thread.ticket_id


def build(sessions, saver, emit):
    offline = False

    async def pick(role, question, obs, choices):
        """模型不可用时按规则选择，并在执行记录中注明。同一回合不再重试模型。"""
        nonlocal offline
        if len(choices) == 1:
            return choices[0]
        if not offline:
            try:
                return await choose(role, question, obs, choices, emit)
            except ModelUnavailable as exc:
                offline = True
                log.warning("%s改用规则选择，%s", role, exc)
        await emit(
            "model.choice",
            dict(role=role, provider="rules", action=choices[0], tokens=None, ms=0, fallback=True),
        )
        return choices[0]

    async def supervisor(state):
        # 选单表单中已经核验过的字段不从展示文案二次提取。
        fields = (
            {**state["form"], "apply": True}
            if state.get("form")
            else parse(state["question"], state["slots"])
        )
        role = route(state["question"], fields, state.get("form"))
        if role is None:
            role = await pick(
                "调度员",
                state["question"],
                {"已知字段": list(fields)},
                ["policy_agent", "order_agent"],
            )
        if role == "policy_agent":
            # 咨询不改动办理中的申请，之后可以继续。
            fields = {**state["slots"], "topic": state["question"][:120]}
        if (
            fields.get("order_id")
            and not state["slots"].get("order_id")
            and state["slots"].get("apply")
        ):
            fields = {**state["slots"], **fields}
        await emit("agent.route", {"agent": role})
        return {"slots": fields, "agent": role, "observations": {}}

    def progress_agent(state):
        return {"action": "answer" if state["observations"] else "get_ticket"}

    def policy_agent(state):
        return {"action": "answer" if state["observations"] else "search_policy"}

    async def order_agent(state):
        fields, obs = state["slots"], state["observations"]
        if not fields.get("order_id"):
            return {"action": "ask_user"}
        needed = ["get_order", "get_shipment"]
        if fields.get("apply"):
            needed.append("search_policy")
        choices = [k for k in needed if k not in obs]
        if not choices:
            if not fields.get("apply"):
                choices = ["answer"]
            elif missing(fields, obs["get_order"]["category"]):
                choices = ["ask_user"]
            elif "assess_risk" not in obs:
                choices = ["assess_risk"]
            else:
                choices = ["propose"]
        action = await pick("工具规划员", state["question"], obs, choices)
        return {"action": action}

    async def execute(state):
        action = state["action"]
        fields = state["slots"]
        obs = state["observations"].copy()
        if len(obs) >= 4 or action in obs:
            raise ValueError("超过工具调用上限")
        await emit("tool.started", {"name": action})
        start = time.monotonic()
        metadata = {}
        updates = {}
        oid = fields.get("order_id")
        if action == "get_ticket":
            value = await status(sessions, fields["ticket"])
        elif action == "search_policy":
            category = ""
            if oid and (
                state["agent"] == "order_agent" or not re.search(_CATEGORY, state["question"])
            ):
                category = (await read_order(sessions, oid)).category
            query = state["question"]
            if (
                not category
                and state.get("prior_topic")
                and re.search("那|还要|也|多久|需要什么|怎么办", query)
                and not re.search("生鲜|普通|数字|定制", query)
            ):
                query = state["prior_topic"] + " " + query
            value, metadata["retrieval"] = await search(sessions, query, category)
        elif action == "get_shipment":
            await read_order(sessions, oid)
            async with sessions() as s:
                value = (
                    await s.scalar(
                        select(Shipment.status)
                        .where(Shipment.order_id == oid)
                        .order_by(Shipment.id.desc())
                    )
                    or "UNKNOWN"
                )
        elif action == "get_order":
            order = await read_order(sessions, oid)
            value = {
                "order_id": oid,
                "category": order.category,
                "available": order.paid_amount_cents - order.refunded_amount_cents,
                "status": order.status,
            }
        elif action == "assess_risk":
            order = await read_order(sessions, oid)
            req = Application(
                **{k: v for k, v in fields.items() if k in Application.model_fields},
                key=state["key"],
            )
            if (
                order.status == "CANCELLED"
                or req.amount_cents > order.paid_amount_cents - order.refunded_amount_cents
            ):
                raise ValueError("订单已取消或申请金额超过可退余额")
            if not obs["search_policy"]:
                raise ValueError("缺少适用的政策依据，请转人工")
            value = evaluate(
                dict(
                    request=req,
                    order=order,
                    shipment=obs["get_shipment"],
                    policies=obs["search_policy"],
                    now=datetime.now(UTC),
                )
            )["risks"]
            updates["draft"] = evidence(
                order, obs["get_shipment"], obs["search_policy"], value, req
            )
        else:
            raise ValueError("不支持的工具")
        obs[action] = value
        await emit(
            "tool.finished",
            {
                "name": action,
                "result": value,
                "ms": round((time.monotonic() - start) * 1000),
                **metadata,
            },
        )
        return {"observations": obs, **updates}

    async def finish(state):
        obs = state["observations"]
        fields = state["slots"]
        if state["action"] == "ask_user":
            needs = (
                missing(fields, obs["get_order"]["category"])
                if "get_order" in obs
                else ["订单号（例如 ORD-0001）"]
            )
            reply = "请补充" + "、".join(needs) + "。"
        elif "get_ticket" in obs:
            reply = receipt(obs["get_ticket"])
        elif "get_order" in obs:
            delivery = {
                "DELIVERED": "已签收",
                "EXCEPTION": "物流异常",
                "PENDING": "待发货",
                "IN_TRANSIT": "运输中",
                "CANCELLED": "已取消",
            }.get(obs["get_shipment"], "未知")
            reply = f"{fields['order_id']} {delivery}，可退 ¥{obs['get_order']['available'] / 100:.2f}。"
        else:
            reply = await policy_expert(
                state["question"], obs["search_policy"], state["style"], emit
            )
            if fields.get("order_id") and fields.get("apply"):
                reply += f"\n{fields['order_id']} 的申请内容已保留，回复“继续申请”可重新生成草稿。"
        if state["style"] == "详细" and obs.get("get_order"):
            reply += (
                f"\n当前可退余额依据订单实付减去历史已退金额计算。订单号 {fields['order_id']}。"
            )
        return {"phase": "chat", "reply": reply}

    def confirm(state):
        decision = interrupt({"kind": "confirm", "digest": fingerprint(state["draft"])})
        return {
            "phase": "submit" if decision == "submit" else "cancelled",
            "reply": "已取消草稿，未提交工单。",
        }

    async def submit(state):
        return {"ticket": await create_ticket(sessions, state), "phase": "review"}

    async def review(state):
        record = await status(sessions, state["ticket"])
        return {
            "phase": "done" if finished(record) else "review",
            "reply": receipt(record),
            "ticket_status": record["status"],
        }

    def wait_review(state):
        interrupt({"kind": "review", "ticket": state["ticket"]})
        return {"phase": "checking"}

    graph = StateGraph(Dialogue)
    for node in (supervisor, execute, finish, confirm, submit, review, wait_review):
        graph.add_node(node)
    specialists = (order_agent, policy_agent, progress_agent)

    def next_step(state):
        return {"ask_user": "finish", "answer": "finish", "propose": "confirm"}.get(
            state["action"], "execute"
        )

    for node in specialists:
        graph.add_node(node)
        graph.add_conditional_edges(node.__name__, next_step)
    graph.add_edge(START, "supervisor")
    for parent in ("supervisor", "execute"):
        graph.add_conditional_edges(
            parent, lambda s: s["agent"], {node.__name__: node.__name__ for node in specialists}
        )
    graph.add_edge("finish", END)
    graph.add_conditional_edges("confirm", lambda s: "submit" if s["phase"] == "submit" else END)
    graph.add_edge("submit", "review")
    graph.add_conditional_edges(
        "review", lambda s: "wait_review" if s["phase"] == "review" else END
    )
    graph.add_edge("wait_review", "review")
    return graph.compile(checkpointer=saver)
