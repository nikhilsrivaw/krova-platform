"""
The meaning of a piece of text as a list of numbers, so a customer's question can be matched to a business's items by
meaning for a tiny fraction of what asking a model costs.

Used by shared/ai/knowledge_pick.py: before the pick model reads a business's list, the list is cut to the items
closest in meaning to what the customer wrote. The pick then reads ~30 lines instead of the whole list, so its cost no
longer grows with a long prospectus. A question costs one embedding of a few words (fractions of a paisa).

On only where AI_LIVE_ROUTES names a model for `knowledge_embed`, for example
    {"knowledge_embed": "bedrock:cohere.embed-multilingual-v3"}
With no route, on any failure, or past the time limit, `shortlist` returns None and the pick reads the whole list as
it did before - this can make a pick cheaper, never lose one.

One business can never reach another's knowledge through this:
  - the items searched are only ever the ones the caller passes in - this business's own, already loaded;
  - a stored vector (knowledge_vectors) is keyed by a hash of model + text and holds no text and no business. It is
    found only by hashing text the caller already holds, and the same text gives the same vector whoever wrote it.

Vectors are worked out once per text, in the background, the first time a list is searched: a business's items are
not embedded while a customer waits. Until most of a list has vectors, the pick reads it whole.
"""

import array
import asyncio
import hashlib
import json
import math
from collections import OrderedDict
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Sequence

import httpx

from shared.ai import providers, router
from shared.config.settings import settings
from shared.utils.logging import get_logger

logger = get_logger(__name__)

TASK = "knowledge_embed"
RUNTIME_URL = "https://bedrock-runtime.ap-south-1.amazonaws.com/model/{model}/invoke"

# Below this many items the pick reads the whole list anyway: a short list costs little and loses nothing.
SHORTLIST_ABOVE = 40
SHORTLIST_SIZE = 30
# A list where fewer than this share of items have vectors yet is read whole while the rest are worked out.
READY_SHARE = 0.9
TEXT_CHARS = 1500
# Vectors kept in memory across messages. 1024 numbers x 4 bytes = 4 KB each, so ~20 MB at most.
MEMORY_LIMIT = 5000


@dataclass(frozen=True, slots=True)
class EmbedModel:
    batch: int  # texts per request
    # USD per million input tokens. Cohere: AWS list price, Mumbai rate not confirmed (2026-11). Titan V2: $0.024 Mumbai
    # per price aggregators, not confirmed on the AWS page. Either is under a paisa for a whole prospectus.
    usd_per_m: float


MODELS: dict[str, EmbedModel] = {
    "cohere.embed-multilingual-v3": EmbedModel(batch=96, usd_per_m=0.10),
    "amazon.titan-embed-text-v2:0": EmbedModel(batch=1, usd_per_m=0.024),
}


class EmbedRefused(Exception):
    """No usable embedding route: unknown model, provider not approved, or no key."""


def _model_for(ref: str) -> tuple[str, EmbedModel]:
    provider, model = providers.parse_ref(ref)
    if provider != "bedrock":
        raise EmbedRefused(f"embeddings only run on bedrock, not {provider!r}")
    if provider not in providers.approved():
        raise EmbedRefused("bedrock is not in AI_APPROVED_PROVIDERS")
    if not settings.bedrock_api_key:
        raise EmbedRefused("BEDROCK_API_KEY is not set")
    spec = MODELS.get(model)
    if spec is None:
        raise EmbedRefused(f"embedding model {model!r} is not configured")
    return model, spec


def _body(model: str, texts: Sequence[str], query: bool) -> dict:
    if model.startswith("cohere."):
        return {"texts": list(texts), "input_type": "search_query" if query else "search_document", "truncate": "END"}
    return {"inputText": texts[0], "dimensions": 1024, "normalize": True}


def _vectors(model: str, data: dict) -> list[list[float]]:
    if model.startswith("cohere."):
        found = data.get("embeddings")
        if isinstance(found, dict):  # asked with embedding_types, the floats sit under "float"
            found = found.get("float")
        return list(found or [])
    return [data["embedding"]]


def _unit(vector: Sequence[float]) -> array.array:
    """Scaled to length 1, so the closeness of two vectors is just their dot product."""
    size = math.sqrt(sum(x * x for x in vector)) or 1.0
    return array.array("f", (x / size for x in vector))


# Requests in flight at once. Titan takes one text per request: one after another, a 200-item list took 31 s on the
# server (2026-11-30), and a question's two texts waited on each other.
AT_ONCE = 8


async def _request(model: str, spec: EmbedModel, texts: Sequence[str], query: bool, timeout: float) -> list[array.array]:
    gate = asyncio.Semaphore(AT_ONCE)
    parts = [[t[:TEXT_CHARS] for t in texts[start:start + spec.batch]] for start in range(0, len(texts), spec.batch)]

    async def one(http: httpx.AsyncClient, part: list[str]) -> tuple[list[array.array], int]:
        async with gate:
            response = await http.post(
                RUNTIME_URL.format(model=model),
                json=_body(model, part, query),
                headers={"Authorization": f"Bearer {settings.bedrock_api_key}", "Accept": "application/json"},
            )
        response.raise_for_status()
        vectors = _vectors(model, response.json())
        if len(vectors) != len(part):
            raise ValueError(f"asked for {len(part)} vectors, got {len(vectors)}")
        return [_unit(v) for v in vectors], int(response.headers.get("x-amzn-bedrock-input-token-count") or 0)

    async with httpx.AsyncClient(timeout=timeout) as http:
        answers = await asyncio.gather(*(one(http, part) for part in parts))
    found = [v for vectors, _ in answers for v in vectors]
    tokens = sum(n for _, n in answers)
    # The client is imported here: it pulls in the Anthropic SDK, which this module otherwise never needs.
    from shared.ai import client

    rupees = tokens * spec.usd_per_m * providers._INR_PER_USD / 1_000_000
    client._log_usage(TASK, f"bedrock:{model}", SimpleNamespace(input_tokens=tokens, output_tokens=0), round(rupees * 100))
    return found


async def embed(texts: Sequence[str], *, query: bool = False, timeout: float = 30.0) -> list[array.array]:
    """Unit vectors for `texts`, in order. Raises EmbedRefused with no route; any other failure raises too."""
    ref = router.live_for(TASK)
    if ref is None:
        raise EmbedRefused("no AI_LIVE_ROUTES entry for knowledge_embed")
    model, spec = _model_for(ref)
    return await _request(model, spec, texts, query, timeout)


# ---- stored vectors ---------------------------------------------------------------------------------------------------

_memory: "OrderedDict[str, array.array]" = OrderedDict()
_filling: set[str] = set()
_jobs: set[asyncio.Task] = set()


def key(model_ref: str, text: str) -> str:
    return hashlib.sha256(f"{model_ref}\n{text[:TEXT_CHARS]}".encode()).hexdigest()


def _remember(k: str, vector: array.array) -> None:
    _memory[k] = vector
    _memory.move_to_end(k)
    while len(_memory) > MEMORY_LIMIT:
        _memory.popitem(last=False)


def _to_bytes(vector: array.array) -> bytes:
    return vector.tobytes()


def _from_bytes(raw: bytes) -> array.array:
    vector = array.array("f")
    vector.frombytes(raw)
    return vector


async def _stored(keys: list[str]) -> dict[str, array.array]:
    """The vectors already worked out for these keys: memory first, then the database."""
    found = {k: _memory[k] for k in keys if k in _memory}
    wanted = [k for k in keys if k not in found]
    if wanted:
        from sqlalchemy import select

        from shared.db.models import KnowledgeVector
        from shared.db.session import AsyncSessionLocal

        async with AsyncSessionLocal() as db:
            rows = (await db.execute(select(KnowledgeVector.key, KnowledgeVector.vector).where(KnowledgeVector.key.in_(wanted)))).all()
        for k, raw in rows:
            found[k] = _from_bytes(raw)
            _remember(k, found[k])
    return found


async def _fill(model_ref: str, texts: dict[str, str]) -> None:
    """Works out and stores vectors for texts that have none. Runs in the background; never raises."""
    try:
        from sqlalchemy.dialects.postgresql import insert

        from shared.db.models import KnowledgeVector
        from shared.db.session import AsyncSessionLocal

        keys = list(texts)
        vectors = await embed([texts[k] for k in keys])
        async with AsyncSessionLocal() as db:
            await db.execute(
                insert(KnowledgeVector)
                .values([{"key": k, "vector": _to_bytes(v)} for k, v in zip(keys, vectors)])
                .on_conflict_do_nothing(index_elements=["key"])
            )
            await db.commit()
        for k, v in zip(keys, vectors):
            _remember(k, v)
        logger.info("knowledge vectors stored: %s", len(keys))
    except Exception as exc:  # noqa: BLE001 - the next search tries again; until then the pick reads the whole list
        logger.warning("knowledge vectors not stored (%s)", type(exc).__name__)
    finally:
        _filling.difference_update(texts)


def _start_fill(model_ref: str, texts: dict[str, str]) -> None:
    todo = {k: t for k, t in texts.items() if k not in _filling}
    if not todo:
        return
    _filling.update(todo)
    job = asyncio.create_task(_fill(model_ref, todo))
    _jobs.add(job)
    job.add_done_callback(_jobs.discard)


def _closeness(a: array.array, b: array.array) -> float:
    return sum(x * y for x, y in zip(a, b))


async def shortlist(texts: Sequence[str], asked: Sequence[str], *, size: int = SHORTLIST_SIZE,
                    timeout: float = 1.5) -> list[int] | None:
    """
    Positions in `texts` of the items closest in meaning to any of `asked`, best first, at most `size`.

    None when it cannot say - no route, too few items with vectors yet, a failure or the time limit - and the caller
    then reads the whole list. Items with no vector yet are always kept (they are new; the search cannot judge them).
    Every position returned is a position in `texts`: nothing outside what the caller passed can come back.
    """
    ref = router.live_for(TASK)
    if ref is None or not texts or not any(a.strip() for a in asked):
        return None
    try:
        _model_for(ref)
        keys = [key(ref, t) for t in texts]
        stored = await asyncio.wait_for(_stored(list(dict.fromkeys(keys))), timeout)
        missing = {k: t for k, t in zip(keys, texts) if k not in stored}
        if missing:
            _start_fill(ref, missing)
        unscored = [i for i, k in enumerate(keys) if k not in stored]
        if len(texts) - len(unscored) < READY_SHARE * len(texts) or len(unscored) >= size:
            return None
        questions = await embed([a for a in asked if a.strip()], query=True, timeout=timeout)
    except Exception as exc:  # noqa: BLE001 - a failed search costs a full-list pick, never the reply
        logger.warning("knowledge shortlist skipped (%s)", type(exc).__name__)
        return None
    scores = {i: max(_closeness(stored[k], q) for q in questions) for i, k in enumerate(keys) if k in stored}
    best = sorted(scores, key=lambda i: scores[i], reverse=True)[: size - len(unscored)]
    return unscored + best
