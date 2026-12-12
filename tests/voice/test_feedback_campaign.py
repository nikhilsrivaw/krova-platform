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


def test_a_feedback_call_opens_with_why_and_question_one_in_its_language():
    from shared.channels.voice.outbound import feedback_opening

    hinglish = feedback_opening("ABC Coaching", "Class kaisi lag rahi hai? 1 se 5 mein kitna denge?")
    assert hinglish.startswith("Namaste, ABC Coaching ki taraf se feedback ke liye call kiya hai.")
    assert hinglish.endswith("1 se 5 mein kitna denge?")
    assert "minute" not in hinglish
    assert feedback_opening("ABC", "How would you rate us from 1 to 5?").startswith("Hello, this is ABC")
    assert feedback_opening("ABC", "क्लास कैसी लग रही है?").startswith("नमस्ते")


def test_a_feedback_call_is_given_no_business_facts_and_told_not_to_answer():
    from shared.ai import context

    items = [{"kind": "faq", "title": "Fees", "body": "BCA fee is 40,000"}]
    feedback = context.ScriptedContext(
        business_name="ABC", purpose="survey", questions=["Q1"], knowledge=items, feedback_only=True,
    ).render()
    assert "40,000" not in feedback and "ONLY to collect their feedback" in feedback
    other = context.ScriptedContext(business_name="ABC", purpose="survey", questions=["Q1"]).render()
    assert "ONLY to collect" not in other


def test_a_short_answer_is_an_answer_and_escalate_is_only_for_refusal():
    from shared.ai import agent, context

    text = context.FEEDBACK_ONLY
    assert "'nice'" in text and "NEXT question" in text and "Never use ESCALATE because of an answer" in text
    assert "confused about why you're calling or refuses" not in agent.SCRIPTED_SYSTEM_STREAM


def test_an_early_end_says_goodbye_in_the_call_language_not_confusion():
    from types import SimpleNamespace

    from shared.channels.voice.pipeline import CallPipeline

    close = CallPipeline._scripted_close_line
    assert close(SimpleNamespace(opening_line="Namaste, X ki taraf se feedback ke liye call kiya hai.")).startswith("Koi baat nahi")
    assert close(SimpleNamespace(opening_line="नमस्ते, X की तरफ़ से")).startswith("कोई बात नहीं")
    assert close(SimpleNamespace(opening_line="Hello, this is X")) == "No problem - thank you for your time."


def test_a_reply_without_the_action_word_is_spoken_not_hung_up():
    from shared.ai.agent import _scripted_action

    assert _scripted_action("Great to hear that.", "What could be better?") == (
        "REPLY", "Great to hear that.\nWhat could be better?",
    )
    assert _scripted_action("REPLY: Thanks! Next one.", "") == ("REPLY", "Thanks! Next one.")
    assert _scripted_action("REPLY", "\nThanks.") == ("REPLY", "\nThanks.")
    assert _scripted_action("ESCALATE", "\nrefused") == ("ESCALATE", "\nrefused")
    assert _scripted_action("NOACTION", "")[0] == "NOACTION"


def test_the_business_own_opening_replaces_the_default():
    from shared.channels.voice.outbound import feedback_opening

    line = feedback_opening("agency", "Classes kaisi lagi?", "Namaste, main Gurukul se Nikhil bol raha hoon.")
    assert line == "Namaste, main Gurukul se Nikhil bol raha hoon. Classes kaisi lagi?"
    assert "agency" not in line
    assert feedback_opening("agency", "How were the classes?") == (
        "Hello, this is agency, calling for your feedback. How were the classes?"
    )


def test_done_marks_the_closing_thank_you():
    from shared.ai import agent
    from shared.ai.agent import _scripted_action

    assert _scripted_action("DONE", "\nThank you, goodbye!") == ("DONE", "\nThank you, goodbye!")
    assert "If DONE:" in agent.SCRIPTED_SYSTEM_STREAM


def test_the_call_ends_two_seconds_after_the_thank_you_unless_they_speak():
    import asyncio
    import time
    from types import SimpleNamespace

    from shared.channels.voice import pipeline as p

    ended = []

    async def run(speak: bool):
        ended.clear()
        fake = SimpleNamespace(
            _close_gen=0, _last_activity=time.monotonic(), provider_call_id="x", _end_task=None,
            _audible=lambda: False, end_stream=lambda: _end(),
        )

        async def _end():
            ended.append(True)

        async def no_wait():
            return None

        fake._wait_for_line_playback = no_wait
        p._SCRIPTED_END_QUIET, old = 0.3, p._SCRIPTED_END_QUIET
        try:
            p.CallPipeline._end_after_quiet(fake)
            if speak:
                fake._close_gen += 1
            await asyncio.sleep(0.8)
        finally:
            p._SCRIPTED_END_QUIET = old

    asyncio.run(run(False))
    assert ended == [True]
    asyncio.run(run(True))
    assert ended == []
