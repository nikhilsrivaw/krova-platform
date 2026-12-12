"""
WhatsApp feedback campaigns: the business's own questions, asked one at a time in the chat.

A WhatsApp campaign can carry feedback questions (Feedback campaigns page). Its approved template is question 1 - the
only message Meta lets a business start a chat with. Each person it reaches gets a SurveySession. Their next reply is
the answer to the question at `step`; KROVA then sends the next question as a plain chat message (the reply has opened
the 24-hour window) until every one is answered, and thanks them. Nothing here goes through the AI: the questions are
the business's own words and the answers are kept exactly as typed.

Answers land in a CallScriptResponse as they come, so a call campaign and a WhatsApp campaign with the same kind of
questions read the same on the Feedback campaigns page. A session nobody answers within REPLY_WINDOW is left alone;
"stop" ends it. A reply while a session is open is treated as the answer - the session is short, and it is the
question the person was just asked.
"""

import re
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.channels.voice.announce import NAME_TOKENS
from shared.db.models import Business, CallScript, CallScriptResponse, Customer, SurveySession
from shared.utils.logging import get_logger

logger = get_logger(__name__)

SCRIPT_KEY = "feedback_script_id"  # on Campaign.extra
REPLY_WINDOW = timedelta(days=3)
MAX_ANSWER_CHARS = 1000
_STOP = re.compile(r"^\s*(stop|band\s*karo|बंद\s*करो|unsubscribe|nahi\s*chahiye)\s*[.!]*\s*$", re.I)
THANKS = "Thank you! 🙏 Aapka feedback mil gaya."
STOPPED = "Theek hai, aage koi sawaal nahi bhejenge. 🙏"


def ask_line(question: str, name: str | None) -> str:
    """A question as sent - {name} filled with the name typed beside their number, or left out."""
    for token in NAME_TOKENS:
        question = question.replace(token, name or "")
    return " ".join(question.split()).replace(" ,", ",").replace(" ?", "?").replace(" .", ".")


async def start(
    db: AsyncSession, *, business_id: uuid.UUID, script_id: uuid.UUID, customer_id: uuid.UUID,
    campaign_id: uuid.UUID | None, name: str | None,
) -> None:
    """The template (question 1) just went out to this person: wait for their answer. An older open one is closed."""
    for old in (
        await db.execute(
            select(SurveySession).where(SurveySession.customer_id == customer_id, SurveySession.status == "asked")
        )
    ).scalars().all():
        old.status = "replaced"
    db.add(SurveySession(
        business_id=business_id, call_script_id=script_id, customer_id=customer_id, campaign_id=campaign_id,
        step=0, status="asked", name=(name or None) and name[:120],
    ))


async def open_session(db: AsyncSession, customer_id: uuid.UUID, now: datetime) -> SurveySession | None:
    return (
        await db.execute(
            select(SurveySession)
            .where(
                SurveySession.customer_id == customer_id,
                SurveySession.status == "asked",
                SurveySession.updated_at >= now - REPLY_WINDOW,
            )
            .order_by(SurveySession.updated_at.desc())
            .limit(1)
        )
    ).scalars().first()


async def handle_reply(
    db: AsyncSession, *, business: Business, customer: Customer, text: str | None, now: datetime | None = None,
) -> str | None:
    """
    The customer's reply, if they are in the middle of a feedback campaign: kept as the answer, and the text to send
    back (the next question, or thanks). None when they are not - the message then goes the normal way.
    """
    now = now or datetime.now(timezone.utc)
    answer = " ".join(str(text or "").split())[:MAX_ANSWER_CHARS]
    if not answer:
        return None  # a sticker or a photo is not an answer; leave it to the normal path
    session = await open_session(db, customer.id, now)
    if session is None or session.business_id != business.id:
        return None
    script = await db.get(CallScript, session.call_script_id)
    questions = list(script.questions or []) if script is not None else []
    if not questions or session.step >= len(questions):
        session.status = "done"
        return None
    if _STOP.match(answer):
        session.status = "stopped"
        return STOPPED

    response = await db.get(CallScriptResponse, session.response_id) if session.response_id else None
    if response is None:
        response = CallScriptResponse(
            business_id=business.id, call_script_id=session.call_script_id, customer_id=customer.id,
            call_id=None, answers={}, summary=None, created_at=now,
        )
        db.add(response)
        await db.flush()
        session.response_id = response.id
    # Keyed by the question as written (never the {name}-filled one), so every person's answers line up.
    response.answers = {**(response.answers or {}), questions[session.step]: answer}
    session.step += 1
    session.updated_at = now
    if session.step >= len(questions):
        session.status = "done"
        return THANKS
    return await _next_question(db, session, questions[session.step])


async def _next_question(db: AsyncSession, session: SurveySession, question: str) -> str:
    """The question as sent: {name} and any {Header} of an uploaded list filled for this person."""
    from shared.channels.voice.announce import NAMES_KEY, fill_tokens
    from shared.db.models import Campaign, CustomerIdentity, IdentityKind

    campaign = await db.get(Campaign, session.campaign_id) if session.campaign_id else None
    extra = dict((campaign.extra or {}) if campaign is not None else {})
    if not extra.get("values"):
        return ask_line(question, session.name)
    phone = (
        await db.execute(
            select(CustomerIdentity.value).where(
                CustomerIdentity.customer_id == session.customer_id, CustomerIdentity.kind == IdentityKind.phone,
            ).limit(1)
        )
    ).scalar_one_or_none()
    if phone and session.name:
        extra[NAMES_KEY] = {**(extra.get(NAMES_KEY) or {}), phone: session.name}
    return fill_tokens(question, extra, phone)
