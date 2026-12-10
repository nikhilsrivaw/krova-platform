"""A route ending in "~flex" asks Bedrock for its cheaper flex tier, and falls back to the normal tier when refused."""

import asyncio
import os

import pytest

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")
os.environ.setdefault("JWT_SECRET", "test-secret")

from shared.ai import providers  # noqa: E402
from shared.config.settings import settings  # noqa: E402


class _Response:
    def __init__(self, status, data=None):
        self.status_code, self._data = status, data or {}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        return self._data


OK = {"choices": [{"message": {"content": "hi"}, "finish_reason": "stop"}],
      "usage": {"prompt_tokens": 1000, "completion_tokens": 100}}


@pytest.fixture
def sent(monkeypatch):
    state = {"bodies": [], "answers": []}

    class _Client:
        def __init__(self, **_):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

        async def post(self, url, json, headers):
            state["bodies"].append(dict(json))
            return state["answers"].pop(0)

    monkeypatch.setattr(providers.httpx, "AsyncClient", _Client)
    monkeypatch.setattr(settings, "bedrock_api_key", "k")
    monkeypatch.setattr(settings, "ai_approved_providers", "bedrock")
    return state


def _call(ref):
    return asyncio.run(providers.call(ref, {"messages": [{"role": "user", "content": "x"}], "max_tokens": 10}))


def test_a_flex_route_asks_for_flex_with_the_real_model_name(sent):
    sent["answers"] = [_Response(200, OK)]
    _call("bedrock:openai.gpt-oss-120b~flex")
    assert sent["bodies"][0]["service_tier"] == "flex" and sent["bodies"][0]["model"] == "openai.gpt-oss-120b"


def test_a_plain_route_never_asks_for_flex(sent):
    sent["answers"] = [_Response(200, OK)]
    _call("bedrock:openai.gpt-oss-120b")
    assert "service_tier" not in sent["bodies"][0]


def test_flex_refused_is_sent_again_on_the_normal_tier(sent):
    sent["answers"] = [_Response(400, {}), _Response(200, OK)]
    answer = _call("bedrock:openai.gpt-oss-120b~flex")
    assert answer.text == "hi" and len(sent["bodies"]) == 2 and "service_tier" not in sent["bodies"][1]


def test_a_bad_key_is_not_retried(sent):
    sent["answers"] = [_Response(403, {})]
    with pytest.raises(RuntimeError):
        _call("bedrock:openai.gpt-oss-120b~flex")
    assert len(sent["bodies"]) == 1


def test_a_model_without_flex_is_sent_normally(sent):
    sent["answers"] = [_Response(200, OK)]
    _call("bedrock:mistral.mistral-large-3-675b-instruct~flex")
    assert "service_tier" not in sent["bodies"][0] and sent["bodies"][0]["model"] == "mistral.mistral-large-3-675b-instruct"


def test_flex_is_logged_at_the_normal_price_until_the_bill_says_otherwise(sent):
    sent["answers"] = [_Response(200, OK), _Response(200, OK)]
    assert _call("bedrock:openai.gpt-oss-120b~flex").cost_paise == _call("bedrock:openai.gpt-oss-120b").cost_paise


def test_a_route_can_set_low_thinking(sent):
    sent["answers"] = [_Response(200, OK)]
    _call("bedrock:openai.gpt-oss-120b@low~flex")
    body = sent["bodies"][0]
    assert body["reasoning_effort"] == "low" and body["service_tier"] == "flex" and body["model"] == "openai.gpt-oss-120b"


def test_the_callers_own_effort_wins_over_the_route(sent):
    sent["answers"] = [_Response(200, OK)]
    asyncio.run(providers.call("bedrock:openai.gpt-oss-120b@medium",
                               {"messages": [{"role": "user", "content": "x"}], "max_tokens": 10, "reasoning_effort": "low"}))
    assert sent["bodies"][0]["reasoning_effort"] == "low"


def test_effort_is_not_sent_to_a_model_that_does_not_take_it(sent):
    sent["answers"] = [_Response(200, OK)]
    _call("bedrock:mistral.mistral-large-3-675b-instruct@low")
    assert "reasoning_effort" not in sent["bodies"][0]
