"""A cheap pick model with a stronger second opinion only when it says the answer is not on file (knowledge_pick_check),
and the thinking effort sent to models that take one (shared/ai/providers.py)."""

import asyncio
import os
from types import SimpleNamespace

import pytest

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")
os.environ.setdefault("JWT_SECRET", "test-secret")

from shared.ai import knowledge_pick as kp, providers, router  # noqa: E402
from shared.verticals import knowledge_lookup as kl  # noqa: E402
from tests.knowledge.test_knowledge_pick import _Ctx  # noqa: E402

CHEAP = "bedrock:openai.gpt-oss-120b"
STRONG = "bedrock:mistral.mistral-large-3-675b-instruct"


def _ctx(said="hostel hai kya?"):
    knowledge = [
        {"title": "Courses", "content": "", "topic": kl.CATALOGUE_TOPIC, "card": None,
         "rows": [{"name": "Bachelor of Computer Applications (BCA)", "price": "Rs 1", "details": ""}]},
        {"title": "Rooms to stay", "content": "Yes, for girls and boys.", "topic": None, "card": kl.BANK, "rows": []},
    ]
    return _Ctx(knowledge, [{"channel": "whatsapp", "direction": "inbound", "text": said}])


@pytest.fixture
def setup(monkeypatch):
    state = SimpleNamespace(answers={}, asked=[], check=STRONG, delay=0.0)

    async def call(route, request, **_):
        state.asked.append((route, request))
        await asyncio.sleep(state.delay)
        return SimpleNamespace(text=state.answers[route], usage=SimpleNamespace(), cost_paise=5 if route == CHEAP else 15)

    monkeypatch.setattr(providers, "call", call)
    monkeypatch.setattr(router, "live_for", lambda task: {kp.TASK: CHEAP, kp.CHECK_TASK: state.check}.get(task))
    monkeypatch.setattr(kp.client, "_log_usage", lambda *a, **k: None)
    return state


def test_a_found_item_is_not_asked_again(setup):
    setup.answers = {CHEAP: "LANGUAGE: Hindi\n2: Rooms to stay?"}
    c = _ctx()
    assert asyncio.run(kp.pick(c, timeout=kp.CHAT_TIMEOUT_S)) == 5
    assert [r for r, _ in setup.asked] == [CHEAP]
    assert c.picked["answers"]


def test_missing_is_asked_again_and_the_second_answer_is_used(setup):
    setup.answers = {CHEAP: "LANGUAGE: Hindi\nMISSING: hostel", STRONG: "LANGUAGE: Hindi\n2: Rooms to stay?"}
    c = _ctx()
    assert asyncio.run(kp.pick(c, timeout=kp.CHAT_TIMEOUT_S)) == 20
    assert [r for r, _ in setup.asked] == [CHEAP, STRONG]
    assert c.picked["answers"] and c.picked["missing"] is None


def test_both_saying_missing_stays_missing(setup):
    setup.answers = {CHEAP: "MISSING: swimming pool", STRONG: "MISSING: pool"}
    c = _ctx("pool hai?")
    asyncio.run(kp.pick(c, timeout=kp.CHAT_TIMEOUT_S))
    assert c.picked["missing"] == "pool"


def test_an_unreadable_first_answer_is_asked_again(setup):
    setup.answers = {CHEAP: "hmm", STRONG: "LANGUAGE: Hindi\nNONE"}
    c = _ctx("hello ji")
    asyncio.run(kp.pick(c, timeout=kp.CHAT_TIMEOUT_S))
    assert len(setup.asked) == 2 and c.picked is not None


def test_an_unreadable_second_answer_keeps_the_first(setup):
    setup.answers = {CHEAP: "MISSING: hostel", STRONG: "hmm"}
    c = _ctx()
    asyncio.run(kp.pick(c, timeout=kp.CHAT_TIMEOUT_S))
    assert c.picked["missing"] == "hostel"


def test_no_check_route_means_one_model(setup):
    setup.check = None
    setup.answers = {CHEAP: "MISSING: hostel"}
    asyncio.run(kp.pick(_ctx(), timeout=kp.CHAT_TIMEOUT_S))
    assert len(setup.asked) == 1


def test_no_second_opinion_without_time_for_it(setup):
    setup.answers = {CHEAP: "MISSING: hostel", STRONG: "2: Rooms to stay?"}
    setup.delay = 0.5
    c = _ctx()
    asyncio.run(kp.pick(c, timeout=1.2))  # a call: 0.5 s used, 0.7 s left is under MIN_CHECK_S
    assert len(setup.asked) == 1 and c.picked["missing"] == "hostel"


def test_the_pick_asks_for_low_effort(setup):
    setup.answers = {CHEAP: "NONE"}
    asyncio.run(kp.pick(_ctx("hello ji"), timeout=kp.CHAT_TIMEOUT_S))
    assert setup.asked[0][1]["reasoning_effort"] == "low"


# ---- providers -----------------------------------------------------------------------------------------------------

def _body(model, request):
    return providers._translate(request, model, providers.PROVIDERS["bedrock"])


def test_effort_reaches_only_models_that_take_it():
    request = {"messages": [{"role": "user", "content": "x"}], "max_tokens": 10, "reasoning_effort": "low"}
    assert _body("openai.gpt-oss-120b", request)["reasoning_effort"] == "low"
    assert "reasoning_effort" not in _body("mistral.mistral-large-3-675b-instruct", request)
    assert "reasoning_effort" not in _body("openai.gpt-oss-120b", {"messages": [], "max_tokens": 10})


def test_gpt_oss_thinking_is_taken_out_of_the_answer():
    assert providers.strip_thinking("<reasoning>maybe 7</reasoning>LANGUAGE: Hindi\n3: BCA") == "LANGUAGE: Hindi\n3: BCA"
    assert providers.strip_thinking("<think>x</think>ok") == "ok"
    assert providers.strip_thinking("<reasoning>cut off") == ""


# ---- what gpt-oss writes, scored 2026-11-30 --------------------------------------------------------------------------

def _menu():
    c = _ctx()
    return kp._menu(*kp.ctx.lookup_items(c))


def test_all_with_one_or_two_items_reads_those_items():
    found = kp._read("LANGUAGE: Hindi\nALL: 1: Bachelor of Computer Applications (BCA)", _menu())
    assert not found["everything"] and found["rows"][0]["name"].startswith("Bachelor of Computer")


def test_all_alone_is_still_everything():
    assert kp._read("LANGUAGE: Hindi\nALL", _menu())["everything"]


def test_none_where_words_match_gets_a_second_opinion(setup):
    setup.answers = {CHEAP: "LANGUAGE: Hindi\nNONE", STRONG: "LANGUAGE: Hindi\n1: Bachelor of Computer Applications (BCA)"}
    c = _ctx("BCA ke baare me batao")
    asyncio.run(kp.pick(c, timeout=kp.CHAT_TIMEOUT_S))
    assert len(setup.asked) == 2 and c.picked["rows"]


def test_none_for_a_greeting_is_asked_once(setup):
    setup.answers = {CHEAP: "LANGUAGE: Hindi\nNONE"}
    asyncio.run(kp.pick(_ctx("namaste ji"), timeout=kp.CHAT_TIMEOUT_S))
    assert len(setup.asked) == 1


def test_none_to_a_question_gets_a_second_opinion(setup):
    setup.answers = {CHEAP: "LANGUAGE: Hindi\nNONE", STRONG: "LANGUAGE: Hindi\nMISSING: online classes"}
    c = _ctx("kya online classes hoti hai")
    asyncio.run(kp.pick(c, timeout=kp.CHAT_TIMEOUT_S))
    assert len(setup.asked) == 2 and c.picked["missing"] == "online classes"


@pytest.mark.parametrize("said", ["कब से शुरू है", "where is it?", "kaun kaun se documents lagenge"])
def test_question_words_are_seen(said):
    assert kp._ASKS.search(said)


@pytest.mark.parametrize("said", ["namaste ji", "ok thank you", "admission form ka link bhejo", "kyunki"])
def test_plain_messages_are_not_questions(said):
    assert not kp._ASKS.search(said)


# ---- a phone call keeps its own pick model ---------------------------------------------------------------------------

def test_a_call_uses_the_voice_pick_route(setup, monkeypatch):
    monkeypatch.setattr(router, "live_for", lambda task: {kp.TASK: CHEAP, kp.VOICE_TASK: STRONG}.get(task))
    setup.answers = {STRONG: "LANGUAGE: Hindi\nNONE"}
    asyncio.run(kp.pick(_ctx("hello ji"), task=kp.VOICE_TASK))
    assert [r for r, _ in setup.asked] == [STRONG]


def test_a_call_with_no_voice_route_uses_the_chat_pick(setup, monkeypatch):
    monkeypatch.setattr(router, "live_for", lambda task: {kp.TASK: CHEAP}.get(task))
    setup.answers = {CHEAP: "LANGUAGE: Hindi\nNONE"}
    asyncio.run(kp.pick(_ctx("hello ji"), task=kp.VOICE_TASK))
    assert [r for r, _ in setup.asked] == [CHEAP]
