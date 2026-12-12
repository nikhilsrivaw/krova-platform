"""A feedback call campaign: the business's own questions in order, {name} per number, answers read back with a rating."""

import asyncio
import os
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")
os.environ.setdefault("JWT_SECRET", "test-secret")

import pytest  # noqa: E402
from fastapi import HTTPException  # noqa: E402

from services.api.routers import call_campaigns as cc  # noqa: E402
from shared.channels.voice import announce  # noqa: E402
from shared.db.models import CallCampaign, CallScript  # noqa: E402


def test_questions_keep_their_order_and_drop_blanks():
    assert cc._clean_questions(["  Kaisa lag raha hai?  ", "", "Teacher kaise hain?"]) == [
        "Kaisa lag raha hai?", "Teacher kaise hain?",
    ]


def test_too_many_or_too_long_questions_are_refused():
    with pytest.raises(HTTPException):
        cc._clean_questions([f"q{i}" for i in range(cc.MAX_QUESTIONS + 1)])
    with pytest.raises(HTTPException):
        cc._clean_questions(["x" * (cc.MAX_QUESTION_CHARS + 1)])


def test_name_in_a_question_is_the_name_typed_beside_that_number():
    extra = {announce.NAMES_KEY: {"919876543210": "Rahul"}}
    assert announce.fill_name("{name} ki class kaisi chal rahi hai?", extra, "+91 98765 43210") == (
        "Rahul ki class kaisi chal rahi hai?"
    )
    assert announce.fill_name("Aapke bachche {name} ki class kaisi hai?", extra, "9123456789") == (
        "Aapke bachche ki class kaisi hai?"
    )


class _Db:
    def __init__(self, objects, rows):
        self.objects, self.rows = objects, rows

    async def get(self, model, key):
        return self.objects.get((model, key))

    async def execute(self, query):
        rows = self.rows

        class _R:
            def all(self_inner):
                return rows

        return _R()


def test_results_read_the_first_answer_as_a_rating_and_keep_question_order():
    business = uuid.uuid4()
    script = SimpleNamespace(id=uuid.uuid4(), business_id=business, questions=["Kitna denge 1 se 5?", "Kya behtar ho?"])
    campaign = SimpleNamespace(
        id=uuid.uuid4(), business_id=business, call_script_id=script.id, name="Parents feedback", sent_count=3,
    )

    def response(answers):
        return SimpleNamespace(
            customer_id=uuid.uuid4(), answers=answers, summary=None, created_at=datetime.now(timezone.utc),
        )

    rows = [
        (response({"Kya behtar ho?": "timing", "Kitna denge 1 se 5?": "char"}), "Sunita"),
        (response({"Kitna denge 1 se 5?": "2, bahut shor hai"}), "Ramesh"),
        (response({}), "Picked up, said nothing"),
    ]
    db = _Db({(CallCampaign, campaign.id): campaign, (CallScript, script.id): script}, rows)
    user = SimpleNamespace(business=business)
    out = asyncio.run(cc.feedback_results(campaign.id, user, db))
    assert out.answered == 2 and out.called == 3
    assert out.rows[0].rating == 4 and out.rows[1].rating == 2
    assert [a["question"] for a in out.rows[0].answers] == ["Kitna denge 1 se 5?", "Kya behtar ho?"]
    assert out.average == 3.0 and out.spread["4"] == 1 and out.spread["2"] == 1


def test_another_business_cannot_read_the_answers():
    campaign = SimpleNamespace(id=uuid.uuid4(), business_id=uuid.uuid4(), call_script_id=uuid.uuid4())
    db = _Db({(CallCampaign, campaign.id): campaign}, [])
    with pytest.raises(HTTPException) as e:
        asyncio.run(cc.feedback_results(campaign.id, SimpleNamespace(business=uuid.uuid4()), db))
    assert e.value.status_code == 404
