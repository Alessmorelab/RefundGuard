"""本地字符特征向量和 PostgreSQL 全文混合检索。"""

import hashlib
import math
import re
from datetime import datetime

import httpx
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from refund_guard.agent.planner import config, model_options, provider
from refund_guard.persistence.models import PolicyChunk as Policy


def features(value: str) -> list[float]:
    clean = "".join(re.findall(r"\w", value.lower()))
    vector = [0.0] * 384
    for size in (1, 2, 3):
        for i in range(len(clean) - size + 1):
            gram = clean[i : i + size].encode()
            index = int.from_bytes(hashlib.blake2s(gram, digest_size=4).digest()) % 384
            vector[index] += size
    length = math.hypot(*vector) or 1
    return [v / length for v in vector]


async def retrieve(session: AsyncSession, category: str | None, question: str, at: datetime):
    vector = features(question)
    distance = Policy.embedding.cosine_distance(vector)
    rank = func.ts_rank(Policy.tokens_tsv, func.plainto_tsquery("simple", question))
    stmt = select(Policy).where(
        Policy.is_active,
        Policy.effective_from <= at,
        or_(Policy.effective_to.is_(None), Policy.effective_to > at),
    )
    if category:
        stmt = stmt.where(Policy.category == category)
    if question.strip() and any(vector):
        stmt = stmt.order_by((rank + 1 - func.coalesce(distance, 1)).desc())
    rows = await session.scalars(stmt.order_by(Policy.policy_code, Policy.version.desc()))
    return [
        dict(
            code=p.policy_code,
            version=p.version,
            title=p.title,
            category=p.category,
            content=p.content,
            effective_from=p.effective_from.isoformat(),
        )
        for p in rows
    ]


def relevant(question: str, policies: list[dict]):
    """过滤无关问题，命中一个品类时同时保留其限制和例外。"""
    terms = {
        "general": ("普通", "包装", "七天", "7天"),
        "fresh": ("生鲜", "变质", "照片", "水果"),
        "digital": ("数字", "激活", "扣款"),
        "custom": ("定制", "错发", "破损"),
    }
    clean = re.sub(r"\s+", "", question)
    categories = {name for name, words in terms.items() if any(w in clean for w in words)}
    if categories:
        return [p for p in policies if p["category"] in categories]
    if any(
        w in clean for w in ("退款", "退货", "能退", "可退", "政策", "签收", "无理由", "可以退")
    ):
        return policies
    matches = {
        p["category"]
        for p in policies
        if p["code"].lower() in clean.lower()
        or any(clean[i : i + 2] in p["title"] + p["content"] for i in range(len(clean) - 1))
    }
    return [p for p in policies if p["category"] in matches]


async def answer(question: str, policies: list[dict]):
    if not policies:
        return {"answer": "未检索到适用的现行政策，请转人工确认。", "mode": "local"}
    evidence = "\n".join(
        f"[{p['code']} v{p['version']}] {p['title']}：{p['content']}" for p in policies
    )
    name = provider()
    if name in ("rules", "mlx"):
        return {"answer": evidence, "mode": "local"}
    endpoint, model, key = config(name)
    if endpoint and model:
        headers = {}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        try:
            async with httpx.AsyncClient(timeout=12) as client:
                result = await client.post(
                    endpoint.rstrip("/") + "/chat/completions",
                    headers=headers,
                    json={
                        "model": model,
                        "temperature": 0,
                        **model_options(name),
                        "messages": [
                            {
                                "role": "system",
                                "content": "只根据以下政策用中文回答，引用政策编号和版本。资料不足时明确说明。不作退款承诺。\n"
                                + evidence,
                            },
                            {"role": "user", "content": question},
                        ],
                    },
                )
                result.raise_for_status()
                content = result.json()["choices"][0]["message"]["content"]
                if isinstance(content, str) and content.strip():
                    return {"answer": content, "mode": "model"}
        except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError):
            pass
    return {"answer": evidence, "mode": "fallback" if endpoint and model else "local"}
