"""独立语义索引。模型推理期间不占用业务事务。"""

import asyncio
import hashlib
import logging
import os
import threading
from datetime import UTC, datetime
from functools import lru_cache

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from refund_guard.persistence.models import PolicyChunk, PolicyVector
from refund_guard.retrieval.policy import relevant, retrieve

ENCODER = "BAAI/bge-small-zh-v1.5"
RERANKER = "BAAI/bge-reranker-v2-m3"
MODELS = {
    ENCODER: "7999e1d3359715c523056ef9478215996d62a620",
    RERANKER: "953dc6f6f85a1b2dbfca4c34a2796e7dde08d41e",
}
_lock = threading.Lock()


@lru_cache(maxsize=2)
def load(name):
    import torch
    from transformers import AutoModel, AutoModelForSequenceClassification, AutoTokenizer

    torch.set_num_threads(3)
    cls = AutoModel if name == ENCODER else AutoModelForSequenceClassification
    tokenizer = AutoTokenizer.from_pretrained(name, revision=MODELS[name], local_files_only=True)
    model = cls.from_pretrained(
        name, revision=MODELS[name], local_files_only=True, use_safetensors=True
    ).eval()
    return tokenizer, model


def infer(name, rows):
    import torch

    with _lock, torch.inference_mode():
        tokenizer, model = load(name)
        inputs = tokenizer(rows, padding=True, truncation=True, max_length=256, return_tensors="pt")
        output = model(**inputs)
        if name == ENCODER:
            return torch.nn.functional.normalize(output.last_hidden_state[:, 0], dim=1).tolist()
        return output.logits.flatten().tolist()


async def index(sessions):
    async with sessions() as s:
        rows = (
            await s.execute(select(PolicyChunk.id, PolicyChunk.title, PolicyChunk.content))
        ).all()
        existing = dict(
            (
                await s.execute(
                    select(PolicyVector.chunk_id, PolicyVector.digest).where(
                        PolicyVector.model == ENCODER
                    )
                )
            ).all()
        )
    missing = []
    for pk, title, body in rows:
        doc = title + " " + body
        digest = hashlib.sha256(doc.encode()).hexdigest()
        if existing.get(pk) != digest:
            missing.append((pk, digest, doc))
    for start in range(0, len(missing), 32):
        batch = missing[start : start + 32]
        embeddings = await asyncio.to_thread(infer, ENCODER, [d for _, _, d in batch])
        async with sessions.begin() as s:
            for (pk, digest, _), vector in zip(batch, embeddings, strict=True):
                values = dict(digest=digest, embedding=vector)
                await s.execute(
                    insert(PolicyVector)
                    .values(chunk_id=pk, model=ENCODER, **values)
                    .on_conflict_do_update(index_elements=["chunk_id", "model"], set_=values)
                )
    return len(missing)


async def search(sessions, question, category="", *, semantic=None):
    at = datetime.now(UTC)
    async with sessions() as s:
        candidates = await retrieve(s, category, question, at)
    baseline = candidates if category else relevant(question, candidates)
    enabled = os.getenv("RG_SEMANTIC") == "1" if semantic is None else semantic
    if not enabled or not candidates:
        return baseline, "lexical"
    try:
        await index(sessions)
        query = (
            await asyncio.to_thread(
                infer, ENCODER, ["为这个句子生成表示以用于检索相关文章：" + question]
            )
        )[0]
        distance = PolicyVector.embedding.cosine_distance(query)
        async with sessions() as s:
            rows = (
                await s.execute(
                    select(PolicyChunk.policy_code, PolicyChunk.version, distance)
                    .join(PolicyVector, PolicyVector.chunk_id == PolicyChunk.id)
                    .where(PolicyVector.model == ENCODER)
                    .order_by(distance)
                )
            ).all()
        keys = {(p["code"], p["version"]) for p in candidates}
        semantic_hits = [(c, v) for c, v, _ in rows if (c, v) in keys]

        def rrf(pair):
            i, p = pair
            key = (p["code"], p["version"])
            return 1 / (61 + i) + (
                1 / (61 + semantic_hits.index(key)) if key in semantic_hits else 0
            )

        top = [p for _, p in sorted(enumerate(candidates), key=rrf, reverse=True)[:12]]
        scores = await asyncio.to_thread(
            infer, RERANKER, [(question, p["title"] + " " + p["content"]) for p in top]
        )
        ranked = sorted(zip(scores, top, strict=True), key=lambda pair: pair[0], reverse=True)
        allowed = {p["category"] for p in baseline}
        if not allowed and ranked[0][0] >= 0:
            allowed.add(ranked[0][1]["category"])
        result = [p for _, p in ranked if p["category"] in allowed]
        return result, "bge+rrf+rerank"
    except (OSError, RuntimeError, ImportError, ValueError):
        logging.getLogger(__name__).exception("语义检索不可用，回退到本地字符检索")
        return baseline, "fallback"
