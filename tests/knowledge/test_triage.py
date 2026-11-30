"""Messages that need no reply (shared/ai/triage.py), and lines typed one after another getting one reply."""

import inspect
import os

import pytest

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")
os.environ.setdefault("JWT_SECRET", "test-secret")

from services.workers import respond  # noqa: E402
from shared.ai import triage  # noqa: E402
from shared.channels import ingest  # noqa: E402


@pytest.mark.parametrize("text", [
    "thanks", "Thanks!", "thank you so much", "Thank you sir 🙏", "ok thanks", "dhanyavad", "Shukriya",
    "धन्यवाद", "बहुत धन्यवाद", "👍", "🙏🏻", "👍👍", " ❤️ ", "thank u.", "Thanks Ma'am",
])
def test_a_plain_thanks_needs_no_reply(text):
    assert triage.needs_no_reply(text)


@pytest.mark.parametrize("text", [
    # can answer a question ("shall I book it?"), so always replied to
    "ok", "okay", "haan", "yes", "ji", "hmm", "theek hai",
    # more than thanks
    "thanks, what is the BCA fee", "thanks?", "?", "thanks but fees kitni hai", "no thanks",
    "hi", "hello", "", "   ", "😡", "👎",
])
def test_anything_else_is_answered(text):
    assert not triage.needs_no_reply(text)


def test_a_thanks_with_a_picture_is_answered():
    """It may be a payment screenshot."""
    assert not triage.needs_no_reply("thanks", {"type": "image", "id": "x"})


def test_the_worker_stops_before_any_ai_call_for_a_thanks():
    src = inspect.getsource(respond.draft_for_message)
    assert src.index("triage.needs_no_reply(message.content") < src.index("agent_module.draft_reply(")


def test_a_thanks_after_a_question_does_not_make_the_question_stale():
    src = inspect.getsource(respond.draft_for_message)
    stale = src[src.index("newer = await db.execute("):src.index("superseded before drafting")]
    assert "triage.needs_no_reply(content, media)" in stale


def test_replies_wait_for_more_lines():
    src = inspect.getsource(ingest.ingest)
    assert "DRAFT_QUEUE" in src and "run_after=datetime.now(timezone.utc) + REPLY_GATHER" in src
    assert 0 < ingest.REPLY_GATHER.total_seconds() <= 10
