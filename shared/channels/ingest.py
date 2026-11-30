"""
Turning a channel event into a stored conversation.

Every channel funnels through here. A WhatsApp webhook, an Instagram DM, a
fetched email and a finished call turn all arrive as the same three questions:
which business, which human, what was said. Answer those and the rest of the
platform - extraction, the timeline, the ledger - works without knowing where
the message came from.

Deliberately not channel-aware beyond its arguments. The day voice writes its
transcript turns through this function is the day commitment extraction starts
covering phone calls with no extra code.
"""

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from shared.billing import usage
from shared.config.settings import settings
from shared.integrations import webhooks
from shared.db import queue
from shared.db.models import (
    Business,
    Channel,
    ChannelConnection,
    Customer,
    Direction,
    IdentityKind,
    Message,
    UsageEventType,
)
from shared.identity import resolver
from shared.identity.normalise import InvalidIdentifier
from shared.utils.logging import get_logger

logger = get_logger(__name__)

ANALYSE_QUEUE = "analyse_message"
# Extraction waits this long before it runs, so a customer's burst of short
# messages ("hi" / "price?" / "for 2" / "tomorrow 5pm") is analysed once, by
# the last message's job, instead of once per line - see
# services/workers/analyse.py::_superseded. Replies run on their own queue
# and wait only REPLY_GATHER: lines typed one after another are answered once,
# by the last line's job (services/workers/respond.py skips the older ones),
# instead of one AI reply per line.
ANALYSIS_DELAY = timedelta(seconds=60)
REPLY_GATHER = timedelta(seconds=settings.reply_gather_seconds)
DRAFT_QUEUE = "draft_reply"


@dataclass(slots=True)
class Ingested:
    message: Message | None
    customer: Customer | None
    created: bool          # False when this was a duplicate delivery
    reason: str | None = None


async def find_connection(
    channel: Channel | str, external_account_id: str, db: AsyncSession
) -> ChannelConnection | None:
    """
    Which business owns the account this arrived on.

    For WhatsApp that is the phone_number_id from the webhook's metadata -
    the number that received the message, which is how one webhook endpoint
    serves every tenant.
    """
    channel_value = channel.value if isinstance(channel, Channel) else str(channel)
    result = await db.execute(
        select(ChannelConnection).where(
            ChannelConnection.channel == channel_value,
            ChannelConnection.external_account_id == external_account_id,
        )
    )
    return result.scalar_one_or_none()


async def ingest(
    *,
    business_id: uuid.UUID,
    channel: Channel,
    direction: Direction,
    identity_kind: IdentityKind,
    identity_value: str,
    external_id: str | None,
    text: str | None,
    occurred_at: datetime,
    db: AsyncSession,
    connection_id: uuid.UUID | None = None,
    subject: str | None = None,
    display_name: str | None = None,
    media: dict[str, Any] | None = None,
    raw: dict[str, Any] | None = None,
    enqueue_analysis: bool = True,
    referral: dict[str, Any] | None = None,
    sent_by_user_id: uuid.UUID | None = None,
    already_counted: bool = False,
) -> Ingested:
    """
    Store one message, attributing it to a customer.

    Idempotent on (business_id, external_id): Meta retries deliveries, and a
    duplicate row here means answering the same customer twice.

    `referral` is Click-to-WhatsApp ad metadata, present only on the first
    message after someone taps an ad - captured onto the customer once and
    never overwritten, since Meta never repeats it on later messages.

    `sent_by_user_id` is who actually sent this, when a person did - pass it
    from any endpoint a human explicitly triggered (a manual reply, an
    approved draft). Leave it unset for anything automated: a campaign send,
    an unreviewed AI reply, a backfilled or inbound message.
    """
    if external_id:
        existing = await db.execute(
            select(Message).where(
                Message.business_id == business_id, Message.external_id == external_id
            )
        )
        found = existing.scalar_one_or_none()
        if found is not None:
            logger.debug("duplicate delivery of %s ignored", external_id)
            return Ingested(message=found, customer=None, created=False, reason="duplicate")

    try:
        resolution = await resolver.resolve(
            business_id, identity_kind, identity_value, db, display_name=display_name
        )
    except InvalidIdentifier as exc:
        # No usable identifier means no customer to attribute this to. Better
        # to drop it loudly than to invent an anonymous customer that quietly
        # accumulates other people's messages.
        logger.warning("cannot attribute message %s: %s", external_id, exc)
        return Ingested(message=None, customer=None, created=False, reason=str(exc))

    customer = resolution.customer

    if referral and referral.get("ctwa_clid") and customer.ctwa_clid is None:
        customer.ctwa_clid = referral.get("ctwa_clid")
        customer.ctwa_source_id = referral.get("source_id")
        customer.ctwa_headline = referral.get("headline")
        customer.ctwa_captured_at = datetime.now(timezone.utc)
        logger.info(
            "ctwa attribution captured customer=%s source_id=%s",
            customer.id, customer.ctwa_source_id,
        )

    message = Message(
        business_id=business_id,
        customer_id=customer.id,
        connection_id=connection_id,
        channel=channel,
        direction=direction,
        external_id=external_id,
        content=text,
        subject=subject,
        media=media or {},
        occurred_at=occurred_at,
        raw_payload=raw or {},
        created_at=datetime.now(timezone.utc),
        sent_by_user_id=sent_by_user_id,
    )
    db.add(message)

    try:
        await db.flush()
    except IntegrityError:
        # The same delivery arriving twice concurrently. The unique index is
        # the real guard; the check above is only an optimisation.
        await db.rollback()
        again = await db.execute(
            select(Message).where(
                Message.business_id == business_id, Message.external_id == external_id
            )
        )
        duplicate = again.scalar_one_or_none()
        if duplicate is None:
            raise
        return Ingested(message=duplicate, customer=None, created=False, reason="duplicate")

    if customer.last_contact_at is None or occurred_at > customer.last_contact_at:
        customer.last_contact_at = occurred_at

    # Routing, inside a savepoint so a routing problem can never lose the message: the business's own team rules
    # first (shared/team/rules.py - "complaints to the Complaints team"), then, for a chat no rule took and nobody
    # owns, business-wide round-robin unless the business assigns by hand. AI first: when the AI answers on its own,
    # the chat only joins its team here, and a person is brought in when needed (rules.hand_to_person).
    if direction == Direction.inbound:
        try:
            from shared.team import routing, rules as team_rules

            channel_name = channel.value if hasattr(channel, "value") else str(channel)
            business = await db.get(Business, business_id)
            assign_now = not team_rules.ai_first(getattr(business, "autonomy", None), channel_name)
            async with db.begin_nested():
                taken = await team_rules.route(
                    db, business_id=business_id, customer=customer, text=text,
                    channel=channel_name, connection_id=connection_id, assign_people=assign_now,
                )
                if assign_now and not taken and customer.assigned_to_user_id is None:
                    await routing.route_new_chat(db, business_id=business_id, customer_id=customer.id)
            await db.refresh(customer)
        except Exception:
            logger.exception("routing failed business=%s customer=%s", business_id, customer.id)

    # Inbound only, matching "webhook volume" the way AiSensy/Interakt/
    # Gupshup meter it - an inbound message is what actually arrives as a
    # webhook and costs Krova a processing cycle; an outbound send is
    # already counted wherever it was generated (an AI reply, a campaign
    # send), so counting it again here would double it.
    # `already_counted`: a website visitor's message was counted when it arrived, before they gave a phone or
    # email (shared/channels/web/reply.py) - saving it now must not count it twice.
    if direction == Direction.inbound:
        if not already_counted:
            usage.record(
                business_id=business_id,
                event_type=UsageEventType.message_processed,
                channel=channel.value if isinstance(channel, Channel) else str(channel),
                quantity=1,
                unit="message",
                source_type="message",
                source_id=message.id,
                occurred_at=occurred_at,
                db=db,
            )
        # Every channel funnels through here, so this one call is what
        # makes "message.received" work for WhatsApp, Instagram and email
        # alike - not something each channel's own handler needs its own
        # copy of. Outbound sends never reach this branch, deliberately.
        await webhooks.dispatch_event(
            db,
            business_id=business_id,
            event_type="message.received",
            payload={
                "customer_id": str(customer.id),
                "channel": channel.value if isinstance(channel, Channel) else str(channel),
                "text": text,
                "occurred_at": occurred_at.isoformat(),
            },
        )
        # Same call site drives the general trigger-to-action bridge - a
        # business can wire "a message arrives" to an automation (add a
        # tag, send a flow, ...) the same way it can subscribe an outbound
        # webhook to it. A private customer's messages never reach this
        # branch (see the enqueue_analysis guard below's own comment).
        #
        # An Instagram comment funnels through this exact same ingest()
        # call (see services/api/routers/webhooks.py's _process_instagram)
        # with media={"kind": "comment", ...} - it needs its own trigger
        # type, not message.received, so a business can wire "someone
        # comments on my post" to a different rule (a public reply) than
        # "someone DMs me" without one keyword rule accidentally firing on
        # the other. comment_id rides in context so an action that replies
        # to the comment specifically (not the commenter's inbox) has it.
        from shared.care import post_call_actions

        media_kind = (media or {}).get("kind")
        if media_kind == "comment":
            trigger_type = "comment.received"
        elif media_kind == "story_mention":
            # Same reasoning as comment.received above: a story mention
            # has no text to run a keyword rule against (see
            # instagram/webhook.py's InboundStoryMention), so it gets its
            # own trigger rather than firing message.received with a
            # permanently-empty text a condition could never match.
            trigger_type = "story_mention.received"
        elif media_kind == "story_reply":
            # Unlike story_mention, this one has real text (see
            # instagram/webhook.py's InboundStoryReply) - still its own
            # trigger, not message.received, so a business can wire
            # "someone replied to my story" separately from "someone DMed
            # me cold" even though both carry a text a keyword can match.
            trigger_type = "story_reply.received"
        else:
            trigger_type = "message.received"
        context: dict[str, Any] = {"text": text}
        if media_kind == "comment":
            context["comment_id"] = media.get("comment_id")
        elif media_kind == "story_reply":
            context["story_id"] = media.get("story_id")

        await post_call_actions.apply_rules(
            db, business_id=business_id, trigger_type=trigger_type, customer_id=customer.id,
            channel=channel.value if isinstance(channel, Channel) else str(channel),
            context=context,
        )

    if enqueue_analysis and not customer.is_private:
        # A customer the owner marked private is stored but never analysed and
        # never answered. That is what makes "this thread is personal" a real
        # guarantee rather than a promise, and it is why reading a mixed
        # Instagram inbox is defensible at all.
        await queue.enqueue(
            ANALYSE_QUEUE, {"message_id": str(message.id)}, db,
            run_after=datetime.now(timezone.utc) + ANALYSIS_DELAY,
        )
        # Inbound messages also get a reply drafted. Separate queue, because
        # extraction can take its time and a reply cannot - a customer waiting
        # behind a nightly job has already gone elsewhere.
        if direction == Direction.inbound:
            await queue.enqueue(
                DRAFT_QUEUE, {"message_id": str(message.id)}, db,
                run_after=datetime.now(timezone.utc) + REPLY_GATHER,
            )

    return Ingested(message=message, customer=customer, created=True)
