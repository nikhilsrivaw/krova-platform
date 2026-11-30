"""The website chat can answer on its own model (reply_web) without changing the one calls use (reply_voice)."""

import asyncio
import os

import pytest

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")
os.environ.setdefault("JWT_SECRET", "test-secret")

from shared.ai import agent, knowledge_pick, reply_cache, router  # noqa: E402
from tests.knowledge.test_reply_cache import _ctx  # noqa: E402

CALL_MODEL = "bedrock:mistral.mistral-large-3-675b-instruct"
WEB_MODEL = "bedrock:minimax.minimax-m2.5"


@pytest.fixture
def used(monkeypatch):
    seen = []

    async def buffered(route, agent_context, task="reply_voice"):
        seen.append((route, task))
        return agent._Buffered("NO_ACTION", 0)

    async def no_pick(c, **kw):
        return 0

    monkeypatch.setattr(agent, "_buffered_voice", buffered)
    monkeypatch.setattr(knowledge_pick, "pick", no_pick)
    monkeypatch.setattr(knowledge_pick, "missing_fact", lambda c: None)
    monkeypatch.setattr(reply_cache.settings, "reply_cache_enabled", False)
    return seen


def _run(c):
    async def go():
        return [e async for e in agent._stream_reply(c)]
    return asyncio.run(go())


def _routes(monkeypatch, **routes):
    monkeypatch.setattr(router, "live_for", lambda task: routes.get(task))


def test_the_website_chat_uses_its_own_model(used, monkeypatch):
    _routes(monkeypatch, reply_voice=CALL_MODEL, reply_web=WEB_MODEL)
    _run(_ctx(channel="web"))
    assert used == [(WEB_MODEL, "reply_web")]


def test_a_call_keeps_the_call_model(used, monkeypatch):
    _routes(monkeypatch, reply_voice=CALL_MODEL, reply_web=WEB_MODEL)
    _run(_ctx(channel="voice"))
    assert used == [(CALL_MODEL, "reply_voice")]


def test_with_no_web_route_the_website_answers_as_before(used, monkeypatch):
    _routes(monkeypatch, reply_voice=CALL_MODEL)
    _run(_ctx(channel="web"))
    assert used == [(CALL_MODEL, "reply_voice")]
