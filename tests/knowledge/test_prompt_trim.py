"""
Text replies get only the SYSTEM paragraphs for features the business uses (agent.text_rules), and the website chat
gets its own chat-box rules (agent.web_rules) instead of the phone call's SYSTEM_STREAM. Calls are unchanged.
"""

import asyncio
import os
from types import SimpleNamespace

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")
os.environ.setdefault("JWT_SECRET", "test-secret")

import pytest  # noqa: E402

from shared.ai import agent, client, providers  # noqa: E402
from shared.config.settings import settings  # noqa: E402


@pytest.fixture(autouse=True)
def _trim_on(monkeypatch):
    monkeypatch.setattr(settings, "reply_prompt_trim", True)
    monkeypatch.setattr(settings, "reply_web_prompt", True)


def _business(**over):
    base = dict(availability=None, upcoming_bookings=None, properties=None, open_shifts=None, orders=None,
                capabilities=[], instagram_carousels=[], whatsapp_carousels=[], products=[], actions=[])
    return SimpleNamespace(**{**base, **over})


BOOKING = "If the business details list real current availability"
SHIFTS = "If the business details list which shifts are open"
CATALOG = "If the business details mention a connected product catalog"
CAROUSEL = "If the business details list Available Instagram carousels"


def test_a_college_is_not_sent_feature_rules_it_cannot_use():
    rules = agent.text_rules(_business())
    for start in (BOOKING, SHIFTS, CATALOG, CAROUSEL):
        assert start in agent.SYSTEM and start not in rules
    assert len(rules) < len(agent.SYSTEM)


def test_the_core_rules_always_stay():
    rules = agent.text_rules(_business())
    for kept in ("Four rules you must never break", "2. Never invent a fact", "Never say a link, receipt, document",
                 "Match the customer's language", "choose \\\nno_action".replace("\\\n", "")):
        assert kept in rules


def test_a_feature_in_use_keeps_its_rule():
    assert BOOKING in agent.text_rules(_business(availability="Mon 10:00"))
    assert SHIFTS in agent.text_rules(_business(open_shifts="Morning"))
    assert CATALOG in agent.text_rules(_business(capabilities=["order_sync"]))
    assert CAROUSEL in agent.text_rules(_business(instagram_carousels=[{"name": "x"}]))


def test_the_switch_off_sends_the_prompts_as_before(monkeypatch):
    monkeypatch.setattr(settings, "reply_prompt_trim", False)
    monkeypatch.setattr(settings, "reply_web_prompt", False)
    assert agent.text_rules(_business()) == agent.SYSTEM and agent.web_rules(_business()) == agent.SYSTEM_STREAM


def test_the_two_switches_are_separate(monkeypatch):
    monkeypatch.setattr(settings, "reply_web_prompt", False)
    assert agent.text_rules(_business()) != agent.SYSTEM and agent.web_rules(_business()) == agent.SYSTEM_STREAM


def test_a_context_missing_an_attribute_keeps_everything():
    assert agent.text_rules(SimpleNamespace()) == agent.SYSTEM


def test_the_website_gets_chat_rules_not_the_phone_call():
    web = agent.web_rules(_business())
    assert "live phone call" not in web and "Never read out a web link" not in web
    assert "The first line is exactly one word: REPLY, ESCALATE, NOACTION, or PERSON." in web
    assert "Never say a link, receipt, document" in web
    assert len(web) < len(agent.SYSTEM_STREAM) * 0.6


def test_website_booking_and_change_lines_only_when_used():
    plain = agent.web_rules(_business())
    assert "BOOK_SLOT=" not in plain and "CANCEL_BOOKING=" not in plain
    clinic = agent.web_rules(_business(availability="Mon 10:00", actions=["cancel_booking"]))
    assert "BOOK_SLOT=" in clinic and "CANCEL_BOOKING=" in clinic


def _system_sent(task, monkeypatch):
    sent = {}

    async def call(route, request, **_):
        sent["system"] = request["system"]
        return providers.ProviderAnswer(tool_input=None, text="NOACTION", cost_paise=1,
                                        usage=SimpleNamespace(input_tokens=1, output_tokens=1, cache_read_input_tokens=0))

    monkeypatch.setattr(providers, "call", call)
    monkeypatch.setattr(client, "_log_usage", lambda *a, **k: None)
    monkeypatch.setattr(agent, "_voice_prompt", lambda c: "x")
    c = _business(recent=[])
    c.render_business = c.render_live = c.render_lookup = lambda: ""
    asyncio.run(agent._buffered_voice("bedrock:openai.gpt-oss-120b", c, task))
    return sent["system"]


def test_a_call_still_gets_the_phone_rules(monkeypatch):
    assert _system_sent("reply_voice", monkeypatch) == agent.SYSTEM_STREAM


def test_the_website_reply_gets_the_web_rules(monkeypatch):
    assert _system_sent("reply_web", monkeypatch) == agent.web_rules(_business())
