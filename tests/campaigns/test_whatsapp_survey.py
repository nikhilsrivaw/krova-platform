"""WhatsApp feedback: each reply answers the question it was asked, then the next question (or thanks) goes back."""

import asyncio
import os
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")
os.environ.setdefault("JWT_SECRET", "test-secret")

from shared.care import surveys  # noqa: E402
from shared.db.models import CallScript, CallScriptResponse  # noqa: E402

NOW = datetime(2026, 12, 13, 10, 0, tzinfo=timezone.utc)
QUESTIONS = ["Class kaisi lagi, 1 se 5?", "{name} ke teacher kaise hain?", "Aur kuch?"]


class _Db:
    def __init__(self, session, script):
        self.session, self.script, self.added = session, script, []
        self.responses = {}

    async def get(self, model, key):
        if model is CallScript:
            return self.script
        if model is CallScriptResponse:
            return self.responses.get(key)
        return None

    def add(self, row):
        self.added.append(row)
        if isinstance(row, CallScriptResponse):
            row.id = uuid.uuid4()
            self.responses[row.id] = row

    async def flush(self):
        pass


def _setup(monkeypatch, step=0, status="asked"):
    business = SimpleNamespace(id=uuid.uuid4())
    customer = SimpleNamespace(id=uuid.uuid4())
    script = SimpleNamespace(id=uuid.uuid4(), questions=QUESTIONS)
    session = SimpleNamespace(
        business_id=business.id, call_script_id=script.id, customer_id=customer.id, response_id=None, campaign_id=None,
        step=step, status=status, name="Rahul", updated_at=NOW,
    )
    db = _Db(session, script)

    async def _open(_db, customer_id, now):
        return session if session.status == "asked" else None

    monkeypatch.setattr(surveys, "open_session", _open)
    return db, business, customer, session


def _reply(db, business, customer, text):
    return asyncio.run(surveys.handle_reply(db, business=business, customer=customer, text=text, now=NOW))


def test_each_answer_is_kept_and_the_next_question_sent(monkeypatch):
    db, business, customer, session = _setup(monkeypatch)
    assert _reply(db, business, customer, "4") == "Rahul ke teacher kaise hain?"
    assert _reply(db, business, customer, "achhe hain") == "Aur kuch?"
    assert _reply(db, business, customer, "timing badal do") == surveys.THANKS
    assert session.status == "done"
    response = db.responses[session.response_id]
    assert response.answers == {QUESTIONS[0]: "4", QUESTIONS[1]: "achhe hain", QUESTIONS[2]: "timing badal do"}
    assert response.call_id is None
    # finished: the next message goes the normal way
    assert _reply(db, business, customer, "hello") is None


def test_stop_ends_it(monkeypatch):
    db, business, customer, session = _setup(monkeypatch)
    assert _reply(db, business, customer, "band karo") == surveys.STOPPED
    assert session.status == "stopped" and not db.responses


def test_a_photo_or_empty_message_is_not_an_answer(monkeypatch):
    db, business, customer, session = _setup(monkeypatch)
    assert _reply(db, business, customer, "  ") is None
    assert session.step == 0


def test_not_in_a_survey_goes_the_normal_way(monkeypatch):
    db, business, customer, session = _setup(monkeypatch, status="done")
    assert _reply(db, business, customer, "4") is None


def test_another_business_session_is_not_used(monkeypatch):
    db, business, customer, session = _setup(monkeypatch)
    other = SimpleNamespace(id=uuid.uuid4())
    assert _reply(db, other, customer, "4") is None


def test_name_left_out_when_none():
    assert surveys.ask_line("{name} ke teacher kaise hain?", None) == "ke teacher kaise hain?"
