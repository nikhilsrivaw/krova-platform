"""Message-only campaign calls (shared/channels/voice/announce.py): say the business's message, then hang up."""

import asyncio
import os
import uuid
from types import SimpleNamespace

import pytest

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")
os.environ.setdefault("JWT_SECRET", "test-secret")

from shared.channels.voice import announce, outbound  # noqa: E402
from shared.channels.voice.pipeline import CallPipeline  # noqa: E402
from shared.db.models import CallCampaign, CallCampaignRecipient  # noqa: E402
from shared.identity.normalise import normalise_phone  # noqa: E402

MESSAGE = "Namaste, aapka bachcha {name} aaj coaching nahi aaya."


@pytest.mark.parametrize("raw, number, name", [
    ("Rahul, 98765 43210", "98765 43210", "Rahul"),
    ("9876543210 Priya Sharma", "9876543210", "Priya Sharma"),
    ("+91 98765-43210", "+91 98765-43210", ""),
    ("  9876543210  ", "9876543210", ""),
])
def test_a_pasted_line_splits_into_number_and_name(raw, number, name):
    assert announce.split_entry(raw) == (number, name)


def test_names_are_kept_by_normalised_number():
    numbers, names = announce.split_numbers(["Rahul, 98765 43210", "9876500000"])
    assert numbers == ["98765 43210", "9876500000"]
    assert names == {normalise_phone("9876543210"): "Rahul"}


def test_the_line_names_the_child_and_can_repeat():
    extra = {"message": MESSAGE, "names": {normalise_phone("9876543210"): "Rahul"}}
    assert announce.line_for(extra, "+919876543210") == "Namaste, aapka bachcha Rahul aaj coaching nahi aaya."
    twice = announce.line_for({**extra, "repeat": True}, "+919876543210")
    assert twice.count("Rahul") == 2


def test_no_name_on_the_line_leaves_the_gap_closed():
    assert announce.line_for({"message": MESSAGE}, "+919876500000") == "Namaste, aapka bachcha aaj coaching nahi aaya."


def test_an_ordinary_campaign_is_not_message_only():
    assert announce.line_for({}, "+919876543210") is None and announce.line_for(None, None) is None


def test_the_outbound_context_carries_the_message_and_skips_the_ai_opener(monkeypatch):
    campaign = SimpleNamespace(id=uuid.uuid4(), business_id=uuid.uuid4(), purpose="service", connection_id=None,
                               call_script_id=None, objective="Message only", extra={"message": MESSAGE, "names": {}})
    recipient = SimpleNamespace(call_campaign_id=campaign.id, customer_id=uuid.uuid4())

    class Db:
        async def get(self, model, _id):
            return {CallCampaignRecipient: recipient, CallCampaign: campaign}[model]

    async def route(*_a, **_k):
        return SimpleNamespace(business_name="Coaching")

    async def phone(*_a):
        return "+919876500000"

    async def no_opener(*_a, **_k):
        raise AssertionError("the AI opener was drafted")

    monkeypatch.setattr(outbound, "resolve_by_business", route)
    monkeypatch.setattr(outbound, "_customer_phone", phone)
    monkeypatch.setattr(outbound.outbound_opener, "draft", no_opener)
    context = asyncio.run(outbound.build_context(uuid.uuid4(), Db()))
    assert context.announce and context.opening_line == "Namaste, aapka bachcha aaj coaching nahi aaya."


def _pipeline(line):
    spoken, ended = [], []

    async def speak(chunks):
        async for text in chunks:
            spoken.append(text)
            yield b"x" * 800

    async def nothing(*a, **k):
        return None

    async def end():
        ended.append(True)

    route = SimpleNamespace(business_id="b", staff_phone_number="919999900000", connection_id="c", greeting="hi",
                            keypad_menu=None, language="hi-IN", extra={})
    pipe = CallPipeline(route=route, caller_phone="+91 90000 00000", provider_call_id="call-1", send_audio=nothing,
                        send_clear=nothing, speak=speak, db=None, end_stream=end, opening_line=line, mode="announce")
    return pipe, spoken, ended


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    async def no_store(self, *, direction, text):
        return None

    async def played(self):
        return None

    monkeypatch.setattr(CallPipeline, "_store_turn", no_store)
    monkeypatch.setattr(CallPipeline, "_wait_for_line_playback", played)


def test_the_call_says_the_message_then_hangs_up():
    pipe, spoken, ended = _pipeline("Aapka bachcha Rahul aaj coaching nahi aaya.")
    asyncio.run(pipe.start())
    assert spoken == ["Aapka bachcha Rahul aaj coaching nahi aaya."] and ended == [True]


def test_what_the_parent_says_is_never_answered():
    pipe, spoken, _ = _pipeline("Aapka bachcha aaj nahi aaya.")

    async def go():
        await pipe.start()
        await pipe.on_transcript("kya hua, kyun nahi aaya?", is_final=True)

    asyncio.run(go())
    assert spoken == ["Aapka bachcha aaj nahi aaya."]
    assert not [t for t in pipe.turns if t.role == "caller"]  # not even taken down as something to answer
