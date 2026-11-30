"""
A reply reused when the model would be asked exactly the same thing again.

Admission desks, clinics and shops get the same opening messages all day: "hi", "BCA fees?", "admission open hai?". A
new customer with no history sends one of these, and the model is shown byte for byte what it was shown for the last
new customer who wrote the same - same business details, same customer half, same conversation, same date. That
answer is kept and given again at no cost.

Why this cannot hand one customer's answer to another, or an old answer after a change:
  - the key is a hash of the whole input the reply model would read: the business block, the customer half (their
    records, bookings, dues, name - whatever is shown), the conversation and today's date. A customer whose half differs
    in one character gets a different key. Only an input that is the same in every byte can find a saved reply;
  - the business's id is in the key and checked again on read, so another business can never read it;
  - any change to the business's details, knowledge, fees or open slots changes the block, so older replies are
    never found again - they simply stop matching. The date is in the key, so nothing lives past the day;
  - only a plain reply is kept: never a booking, order, cancellation, carousel, hand-over or anything that acts, never
    a second try for the script, never a reply in the wrong script;
  - everything after the reply still runs on a reused one - the number check, the send gate, the change confirmations,
    the approval queue.

On any failure (no table yet, the database busy) the model is asked as usual. REPLY_CACHE_ENABLED=false turns it off.
"""

import hashlib
import random
import uuid
from types import SimpleNamespace
from datetime import datetime, timedelta, timezone

from shared.config.settings import settings
from shared.utils.logging import get_logger

logger = get_logger(__name__)

# Saved replies are only ever found on the day they were made (the date is in the key); older rows are cleared now and then.
KEEP = timedelta(days=2)
CLEAR_CHANCE = 0.01


def key(agent_context, kind: str) -> str | None:
    """The hash of everything the reply model would read, or None when this turn must not be reused."""
    if not settings.reply_cache_enabled:
        return None
    business_id = getattr(agent_context, "business_id", None)
    # A second try (wrong script) or a pick already made for this message means this is not a fresh first answer.
    if business_id is None or agent_context.language_retry or agent_context.picked is not None:
        return None
    if not agent_context.recent:
        return None
    from shared.ai import context as ctx

    parts = [
        kind, str(business_id), ctx.now_line(),
        agent_context.render_business(), agent_context.render_live(), agent_context.render_conversation(),
    ]
    return hashlib.sha256("\x00".join(parts).encode()).hexdigest()


async def find(cache_key: str | None, business_id: uuid.UUID | None) -> tuple[str, float] | None:
    """The saved reply and the confidence it was written with, if this exact input was answered today."""
    if not cache_key or business_id is None:
        return None
    try:
        from sqlalchemy import select, update

        from shared.db.models import ReplyCacheEntry
        from shared.db.session import AsyncSessionLocal

        async with AsyncSessionLocal() as db:
            row = (await db.execute(
                select(ReplyCacheEntry).where(ReplyCacheEntry.key == cache_key, ReplyCacheEntry.business_id == business_id)
            )).scalars().first()
            if row is None:
                return None
            await db.execute(update(ReplyCacheEntry).where(ReplyCacheEntry.key == cache_key).values(hits=ReplyCacheEntry.hits + 1))
            await db.commit()
            from shared.ai import client

            # An ai_usage line like any call's, so scripts/ai_usage_report.py counts the replies that cost nothing.
            client._log_usage("reply_saved", "saved", SimpleNamespace(input_tokens=0, output_tokens=0), 0)
            return row.reply, float(row.confidence)
    except Exception as exc:  # noqa: BLE001 - a failed lookup asks the model, never loses the reply
        logger.warning("saved reply lookup failed (%s)", type(exc).__name__)
        return None


async def keep(cache_key: str | None, business_id: uuid.UUID | None, reply: str | None, expected_script: str | None,
               confidence: float = 1.0) -> None:
    """Saves a plain reply for the same input later today. The caller only passes replies that act on nothing."""
    if not cache_key or business_id is None or not (reply or "").strip():
        return
    from shared.ai import reply_language

    if reply_language.mismatched(reply, expected_script):
        return
    try:
        from sqlalchemy import delete
        from sqlalchemy.dialects.postgresql import insert

        from shared.db.models import ReplyCacheEntry
        from shared.db.session import AsyncSessionLocal

        async with AsyncSessionLocal() as db:
            await db.execute(
                insert(ReplyCacheEntry)
                .values(key=cache_key, business_id=business_id, reply=reply.strip(), confidence=confidence)
                .on_conflict_do_nothing(index_elements=["key"])
            )
            if random.random() < CLEAR_CHANCE:
                await db.execute(delete(ReplyCacheEntry).where(ReplyCacheEntry.created_at < datetime.now(timezone.utc) - KEEP))
            await db.commit()
    except Exception as exc:  # noqa: BLE001 - not saving only costs the next identical message a model call
        logger.warning("saved reply not stored (%s)", type(exc).__name__)
