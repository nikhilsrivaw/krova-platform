"""A reply reused only for a byte-identical model input the same day (shared/ai/reply_cache.py)."""

import asyncio
import inspect
import os
import uuid
from types import SimpleNamespace

import pytest

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")
os.environ.setdefault("JWT_SECRET", "test-secret")

from shared.ai import agent, context as ctx, reply_cache  # noqa: E402

BIZ = uuid.uuid4()


def _ctx(said="BCA fees?", channel="whatsapp", live="New customer.", business="College. BCA Rs 30,000.", biz=BIZ):
    return SimpleNamespace(
        business_id=biz, language_retry=False, picked=None, context_message_ids=[],
        recent=[{"channel": channel, "direction": "inbound", "text": said}],
        render_business=lambda: business, render_live=lambda: live,
        render_conversation=lambda: f"Customer: {said}",
        expected_script=lambda: None,
    )


@pytest.fixture
def store(monkeypatch):
    """The saved replies, in memory: {key: (business_id, reply, confidence)}."""
    rows: dict = {}

    async def find(key, business_id):
        row = rows.get(key)
        return (row[1], row[2]) if row and row[0] == business_id else None

    async def keep(key, business_id, reply, expected_script, confidence=1.0):
        if key and business_id and reply:
            rows.setdefault(key, (business_id, reply, confidence))

    monkeypatch.setattr(reply_cache, "find", find)
    monkeypatch.setattr(reply_cache, "keep", keep)
    monkeypatch.setattr(reply_cache.settings, "reply_cache_enabled", True)
    return rows


def _draft(**kw):
    base = dict(action="reply", message="BCA is Rs 30,000 a year.", reasoning="", gap=None, confidence=0.9,
                cost_paise=30, context_message_ids=[])
    base.update(kw)
    return agent.Draft(**base)


# ---- the key ----------------------------------------------------------------------------------------------------------

def test_the_same_input_gives_the_same_key(store):
    assert reply_cache.key(_ctx(), "draft") == reply_cache.key(_ctx(), "draft")


@pytest.mark.parametrize("change", [
    {"said": "BCA fee?"},                          # one character of the conversation
    {"live": "Customer: Rahul. Fee due Rs 500."},  # anything about this customer
    {"business": "College. BCA Rs 32,000."},       # the business changed its fees
    {"biz": uuid.uuid4()},                         # another business, same words
])
def test_any_difference_gives_another_key(store, change):
    assert reply_cache.key(_ctx(**change), "draft") != reply_cache.key(_ctx(), "draft")


def test_the_date_is_part_of_the_key(store, monkeypatch):
    today = reply_cache.key(_ctx(), "draft")
    monkeypatch.setattr(ctx, "now_line", lambda: "Tuesday, 01 December 2099")
    assert reply_cache.key(_ctx(), "draft") != today


def test_the_draft_and_the_chat_answers_are_kept_apart(store):
    assert reply_cache.key(_ctx(), "draft") != reply_cache.key(_ctx(), "stream")


@pytest.mark.parametrize("field,value", [("language_retry", True), ("picked", {"rows": []}), ("business_id", None),
                                         ("recent", [])])
def test_turns_that_must_not_be_reused_have_no_key(store, field, value):
    c = _ctx()
    setattr(c, field, value)
    assert reply_cache.key(c, "draft") is None


def test_switched_off_there_is_no_key(store, monkeypatch):
    monkeypatch.setattr(reply_cache.settings, "reply_cache_enabled", False)
    assert reply_cache.key(_ctx(), "draft") is None


def test_a_saved_reply_is_read_only_with_its_own_business():
    src = inspect.getsource(reply_cache.find)
    assert "ReplyCacheEntry.key == cache_key, ReplyCacheEntry.business_id == business_id" in src


# ---- text channels (draft_reply) -------------------------------------------------------------------------------------

def test_the_same_first_message_is_answered_once(store, monkeypatch):
    calls = []

    async def model(c, **kw):
        calls.append(c)
        return _draft()

    monkeypatch.setattr(agent, "_draft_reply", model)
    first = asyncio.run(agent.draft_reply(_ctx()))
    second = asyncio.run(agent.draft_reply(_ctx()))
    assert len(calls) == 1
    assert second.message == first.message and second.cost_paise == 0 and second.confidence == 0.9
    assert second.reasoning == agent.SAVED_REPLY_REASON


def test_another_customers_records_get_their_own_reply(store, monkeypatch):
    calls = []

    async def model(c, **kw):
        calls.append(c)
        return _draft()

    monkeypatch.setattr(agent, "_draft_reply", model)
    asyncio.run(agent.draft_reply(_ctx()))
    asyncio.run(agent.draft_reply(_ctx(live="Customer: Priya. Fee due Rs 500.")))
    assert len(calls) == 2


@pytest.mark.parametrize("kw", [
    {"action": "escalate", "message": None, "gap": "hostel"},
    {"book_slot": "Mon 10:00"}, {"book_token": "morning"}, {"share_catalog": True}, {"cancel_token": True},
    {"order_items": [("Book", 1)]}, {"cancel_order": "latest"}, {"reschedule_to": "Tue 5pm"},
])
def test_a_reply_that_acts_or_hands_over_is_never_saved(store, monkeypatch, kw):
    async def model(c, **_):
        return _draft(**kw)

    monkeypatch.setattr(agent, "_draft_reply", model)
    asyncio.run(agent.draft_reply(_ctx()))
    assert store == {}


def test_a_live_call_is_never_served_a_saved_reply(store, monkeypatch):
    calls = []

    async def model(c, **kw):
        calls.append(c)
        return _draft()

    monkeypatch.setattr(agent, "_draft_reply", model)
    asyncio.run(agent.draft_reply(_ctx(), fast=True))
    asyncio.run(agent.draft_reply(_ctx(), fast=True))
    assert len(calls) == 2 and store == {}


# ---- website chat (stream_reply) --------------------------------------------------------------------------------------

def _stream(events):
    async def fake(c):
        for e in events:
            yield e
    return fake


def _collect(c):
    async def run():
        return [e async for e in agent.stream_reply(c)]
    return asyncio.run(run())


def test_the_website_chat_reuses_a_plain_reply(store, monkeypatch):
    monkeypatch.setattr(agent, "_stream_reply", _stream([
        agent.ReplyStart(action="reply"), agent.ReplyChunk("BCA is Rs 30,000."), agent.ReplyChunk("Apply online."),
        agent.ReplyDone(gap=None, cost_paise=30),
    ]))
    _collect(_ctx(channel="web"))
    monkeypatch.setattr(agent, "_stream_reply", _stream([]))  # the model is not asked again
    again = _collect(_ctx(channel="web"))
    assert [type(e).__name__ for e in again] == ["ReplyStart", "ReplyChunk", "ReplyDone"]
    assert again[1].text == "BCA is Rs 30,000. Apply online." and again[2].cost_paise == 0


@pytest.mark.parametrize("start,done", [
    (agent.ReplyStart(action="escalate"), agent.ReplyDone(gap="hostel", cost_paise=30)),
    (agent.ReplyStart(action="reply", book_slot="Mon 10:00"), agent.ReplyDone(gap=None, cost_paise=30)),
    (agent.ReplyStart(action="reply", wants_person=True), agent.ReplyDone(gap=None, cost_paise=30)),
    (agent.ReplyStart(action="reply", order_lines=[("Book", 1)]), agent.ReplyDone(gap=None, cost_paise=30)),
])
def test_a_chat_reply_that_acts_is_never_saved(store, monkeypatch, start, done):
    monkeypatch.setattr(agent, "_stream_reply", _stream([start, agent.ReplyChunk("ok"), done]))
    _collect(_ctx(channel="web"))
    assert store == {}


def test_a_call_never_looks_for_a_saved_reply(store, monkeypatch):
    looked = []

    async def find(key, business_id):
        looked.append(key)
        return None

    monkeypatch.setattr(reply_cache, "find", find)
    monkeypatch.setattr(agent, "_stream_reply", _stream([
        agent.ReplyStart(action="reply"), agent.ReplyChunk("Hello"), agent.ReplyDone(gap=None, cost_paise=5),
    ]))
    _collect(_ctx(channel="voice"))
    assert looked == [None] and store == {}
