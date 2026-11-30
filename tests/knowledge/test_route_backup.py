"""A "<task>_backup" route is tried before Claude when the live model fails (shared/ai/client.py complete)."""

import asyncio
import os
from types import SimpleNamespace

import pytest

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")
os.environ.setdefault("JWT_SECRET", "test-secret")

from shared.ai import client, providers, router  # noqa: E402

LIVE = "bedrock:openai.gpt-oss-120b"
BACKUP = "bedrock:minimax.minimax-m2.5"
TOOL = {"name": "respond", "description": "", "input_schema": {"type": "object", "properties": {}}}


@pytest.fixture
def setup(monkeypatch):
    state = SimpleNamespace(asked=[], answers={}, routes={"reply_text": LIVE, "reply_text_backup": BACKUP}, claude=0)

    async def call(ref, request, **_):
        state.asked.append(ref)
        tool_input = state.answers.get(ref)
        return providers.ProviderAnswer(tool_input=tool_input, text="", cost_paise=1,
                                        usage=SimpleNamespace(input_tokens=1, output_tokens=1, cache_read_input_tokens=0))

    def no_claude():
        state.claude += 1
        raise RuntimeError("claude")

    monkeypatch.setattr(providers, "call", call)
    monkeypatch.setattr(router, "live_for", lambda task: state.routes.get(task))
    monkeypatch.setattr(client, "_get_client", no_claude)
    monkeypatch.setattr(client, "_log_usage", lambda *a, **k: None)
    return state


def _complete():
    return asyncio.run(client.complete(system="s", messages=[{"role": "user", "content": "x"}], tool=TOOL, task="reply_text"))


def test_the_live_model_answers_alone(setup):
    setup.answers = {LIVE: {"action": "reply"}}
    assert _complete().model == LIVE and setup.asked == [LIVE]


def test_no_tool_call_goes_to_the_backup_not_claude(setup):
    setup.answers = {BACKUP: {"action": "reply"}}
    assert _complete().model == BACKUP and setup.asked == [LIVE, BACKUP] and setup.claude == 0


def test_both_failing_still_reaches_claude(setup):
    with pytest.raises(RuntimeError):
        _complete()
    assert setup.asked == [LIVE, BACKUP] and setup.claude == 1


def test_no_backup_route_means_claude_next(setup):
    setup.routes.pop("reply_text_backup")
    with pytest.raises(RuntimeError):
        _complete()
    assert setup.asked == [LIVE]
