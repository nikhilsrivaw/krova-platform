"""
Drafting a reply to an inbound message.

Runs after ingest, on its own queue. Deliberately separate from analysis:
extraction can take its time, but a reply is time-sensitive, and a customer
waiting behind a nightly job is a customer who has gone elsewhere.

What happens to the draft depends on the business's autonomy setting, and
that setting is the whole human-in-the-loop promise:

  observe   nothing is drafted at all
  draft     drafted and queued for a person to approve
  act       drafted and sent, with the draft kept as the record

Default is `draft`. Anything else has to be chosen deliberately by the owner,
because sending on someone's behalf is not a default anyone should inherit.
"""

import dataclasses
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared import verticals
from shared.ai import actions as ai_actions
from shared.ai import agent as agent_module
from shared.ai import auto_send_gate, cache_policy, triage
from shared.ai import context as agent_context
from shared.ai.client import AIError
from shared.auth.encryption import decrypt
from shared.billing import usage
from shared.channels.send_draft import DraftSendError, send_draft
from shared.channels.whatsapp.client import SERVICE_WINDOW, WhatsAppClient, WhatsAppError
from shared.db.models import (
    Appointment,
    Business,
    Channel,
    ChannelConnection,
    ConnectionStatus,
    Customer,
    CustomerIdentity,
    Direction,
    Doctor,
    DraftAction,
    DraftStatus,
    IdentityKind,
    IntakeChannel,
    Job,
    Message,
    MessageDraft,
    QueueEntry,
    UsageEventType,
)
from shared.care import cod_confirmation
from shared.db import queue
from shared.db.worker_runner import run_worker_process
from shared.scheduling import booking as scheduling_booking
from shared.scheduling import notify
from shared.scheduling import queue_booking
from shared.payments import links as payment_links
from shared.utils.logging import get_logger

logger = get_logger(__name__)

QUEUE = "draft_reply"

ESCALATION_HOLDING_LINE = (
    "Achha, is baare mein team aapko jaldi detail mein batayegi. "
    "Tab tak aap bata sakte hain ki aapko kya chahiye?"
)
ESCALATION_HOLDING_LINE_INSTAGRAM = (
    "Achha, is baare mein team aapko jaldi detail mein batayegi. "
    "Aap apna WhatsApp ya phone number bhi bata dijiye, taaki team aapse wahan contact kar sake."
)


async def _try_book(
    proposal: agent_module.Draft,
    *,
    business: Business,
    customer: Customer,
    message: Message,
    db: AsyncSession,
) -> Appointment | None:
    """
    Turn a model's booking decision into a real Appointment.

    Thin wrapper over shared/scheduling/booking.py's try_book_from_agent -
    the actual matching/booking logic is shared with a live call's booking
    path now (pipeline.py), not duplicated here. This wrapper exists only
    to unpack a Draft and supply this path's own intake_channel/
    source_message_ids.
    """
    return await scheduling_booking.try_book_from_agent(
        db,
        book_slot=proposal.book_slot,
        book_doctor=proposal.book_doctor,
        book_property=proposal.book_property,
        business=business,
        customer=customer,
        intake_channel=IntakeChannel.whatsapp,
        source_message_ids=[message.id],
    )


def _proposed_change(proposal: agent_module.Draft) -> ai_actions.Proposal | None:
    """The one change the model asked for, if any - the first that applies."""
    if proposal.reschedule_from and proposal.reschedule_to:
        return ai_actions.Proposal("reschedule_booking", booking_at=proposal.reschedule_from, new_at=proposal.reschedule_to)
    if proposal.cancel_appointment_at:
        return ai_actions.Proposal("cancel_booking", booking_at=proposal.cancel_appointment_at)
    if proposal.cancel_token:
        return ai_actions.Proposal("cancel_token")
    if proposal.cancel_order:
        number = None if proposal.cancel_order.lower() == "latest" else proposal.cancel_order
        return ai_actions.Proposal("cancel_order", order_number=number)
    if proposal.order_items:
        return ai_actions.Proposal("take_order", lines=list(proposal.order_items), payment=proposal.order_payment)
    return None


async def _last_confirmation(db: AsyncSession, customer_id: uuid.UUID) -> dict | None:
    """The change KROVA last asked this customer to confirm, if that question was the last reply sent and still open."""
    last = (await db.execute(
        select(MessageDraft).where(MessageDraft.customer_id == customer_id, MessageDraft.status == DraftStatus.sent)
        .order_by(MessageDraft.reviewed_at.desc().nullslast(), MessageDraft.created_at.desc()).limit(1)
    )).scalars().first()
    saved = (last.extra or {}).get("pending_action") if last is not None else None
    return saved if ai_actions.still_open(saved) else None


async def _changes(
    proposal: agent_module.Draft, *, message: Message, business: Business, customer: Customer, channel: str,
    db: AsyncSession,
) -> tuple[agent_module.Draft, dict | None]:
    """
    Confirm-then-do for every change. Returns the reply to send and, when it is a confirmation question, the change
    to keep with it. A "yes" to an open question does the saved change and answers with what happened.
    """
    from shared.team import language as lang

    no_change = dict(
        cancel_appointment_at=None, reschedule_from=None, reschedule_to=None, cancel_token=False, order_items=[],
        cancel_order=None,
    )
    saved = await _last_confirmation(db, customer.id)
    if saved and ai_actions.affirmed(message.content):
        done = await ai_actions.carry_out(db, business=business, customer=customer, saved=saved, channel=channel)
        if not done.ok and done.problem:
            await agent_module.notify_escalation(
                business.id, reason=f"{saved.get('summary')}: {done.problem}", customer_id=customer.id,
                channel=channel, db=db,
            )
        return dataclasses.replace(
            proposal, action="reply", message=done.say, gap=None, book_slot=None, book_token=None, **no_change,
        ), None

    change = _proposed_change(proposal) if proposal.action == "reply" else None
    if change is None:
        return proposal, None
    if not ai_actions.allowed(business, change.kind, channel):
        return dataclasses.replace(
            proposal, action="escalate", message=None, **no_change,
            gap=f"Customer asked to {ai_actions.ACTIONS[change.kind][0].lower()} - not switched on for the AI here",
        ), None
    plan = await ai_actions.plan(db, business=business, customer=customer, proposal=change)
    if not plan.ok:
        logger.info("ai change %s not possible: %s", change.kind, plan.problem)
        return dataclasses.replace(proposal, action="escalate", message=None, gap=plan.problem, **no_change), None
    question = ai_actions.confirmation(plan, lang.detect(message.content))
    return dataclasses.replace(proposal, message=question, book_slot=None, book_token=None, **no_change), (
        ai_actions.pending(plan)
    )


async def _try_book_token(
    proposal: agent_module.Draft,
    *,
    business: Business,
    customer: Customer,
    message: Message,
    db: AsyncSession,
) -> QueueEntry | None:
    """
    Turn a model's token-booking decision into a real QueueEntry. Same thin-
    wrapper shape as _try_book above, over shared/scheduling/
    queue_booking.py's try_book_token_from_agent - shared with the voice
    pipeline's booking path, not duplicated here.
    """
    return await queue_booking.try_book_token_from_agent(
        db,
        book_token=proposal.book_token,
        business=business,
        customer=customer,
        intake_channel=IntakeChannel.whatsapp,
        source_message_ids=[message.id],
    )


async def _try_share_catalog(*, business: Business, customer: Customer, db: AsyncSession) -> None:
    """
    Best-effort, never blocks or fails the reply that already sent - the
    same "log and move on" contract every other proactive side-channel in
    this codebase already follows (e.g. shared/scheduling/queue_booking.py's
    own notify.send_queue_checkin call). Sends whichever catalog is
    attached to this WABA in Meta Commerce Manager - a real, external
    setup step for the business, not something KROVA stores or passes
    (see WhatsAppClient.send_catalog_message's own docstring) - so this
    fails closed, quietly, for a business that hasn't set one up yet,
    exactly like a WhatsApp template that hasn't been approved does.
    """
    connection = (
        await db.execute(
            select(ChannelConnection).where(
                ChannelConnection.business_id == business.id,
                ChannelConnection.channel == Channel.whatsapp,
                ChannelConnection.status == ConnectionStatus.active,
            )
        )
    ).scalars().first()
    if connection is None or not connection.access_token:
        return

    phone = (
        await db.execute(
            select(CustomerIdentity.value).where(
                CustomerIdentity.customer_id == customer.id,
                CustomerIdentity.kind == IdentityKind.phone,
            ).limit(1)
        )
    ).scalar_one_or_none()
    if phone is None:
        return

    client = WhatsAppClient(decrypt(connection.access_token), connection.external_account_id)
    try:
        await client.send_catalog_message(phone, f"Here's what's available at {business.name}:")
    except WhatsAppError as exc:
        logger.warning("catalog share failed business=%s: %s", business.id, exc)


async def _answer_emergency(db: AsyncSession, *, message, business, customer, phrase: str) -> None:
    """Send the emergency line now and alert the team - see shared/care/emergency.py."""
    from shared.care import emergency
    from shared.team import rules as team_rules

    channel = message.channel.value if hasattr(message.channel, "value") else str(message.channel)
    reason = emergency.reason(phrase)
    logger.warning("emergency message business=%s customer=%s channel=%s", business.id, customer.id, channel)
    if channel in ("whatsapp", "instagram"):
        line = MessageDraft(
            business_id=message.business_id, customer_id=message.customer_id, in_reply_to_id=message.id,
            channel=channel, action=DraftAction.reply, status=DraftStatus.pending,
            body=emergency.reply(business, message.content),
            reasoning="Emergency - told where to get help at once, before any draft.", gap=None, confidence=1.0,
            used_context=[], expires_at=message.occurred_at + SERVICE_WINDOW, cost_paise=0,
        )
        db.add(line)
        await db.flush()
        try:
            await send_draft(line, message.business_id, db, reviewed_by_user_id=None)
        except DraftSendError as exc:
            logger.error("emergency line not sent draft=%s: %s", line.id, exc)
    await agent_module.notify_escalation(
        message.business_id, reason=reason, customer_id=message.customer_id, channel=channel, db=db,
        request_summary=(message.content or "")[:500] or None,
    )
    try:
        async with db.begin_nested():
            await team_rules.hand_to_person(db, business_id=message.business_id, customer_id=message.customer_id,
                                            reason=reason)
    except Exception:
        logger.exception("emergency hand to person failed business=%s", business.id)


async def draft_for_message(message_id: uuid.UUID, db: AsyncSession) -> MessageDraft | None:
    """
    Read the conversation this message belongs to and propose a reply.

    Returns None when nothing should be drafted - which is common and correct.
    """
    message = await db.get(Message, message_id)
    if message is None:
        return None

    # Only inbound messages get a reply. Drafting a response to our own
    # outbound message would have the agent talking to itself.
    if message.direction != Direction.inbound:
        return None

    # A phone call already got its reply, spoken live by the voice pipeline
    # the instant the caller finished talking - it cannot pause mid-call for
    # a human to approve a draft. Queuing one here would leave a stale
    # "pending" card in the approvals screen for a conversation that is
    # already over. The website widget (channel=web) already got its reply
    # synchronously too, in the same HTTP request that ingested this
    # message - see shared/channels/web/reply.py - for the identical reason.
    channel = message.channel.value if hasattr(message.channel, "value") else message.channel
    if channel in ("voice", "web"):
        return None

    # A COD confirm/decline button tap is answered deterministically, not
    # by the agent - see shared/care/cod_confirmation.py's own docstring.
    # Independent of Business.autonomy, same reasoning proactive template
    # sends already use elsewhere: this is not an LLM-drafted reply, it's
    # a fixed local record of what the customer actually tapped.
    cod_payload = cod_confirmation.button_payload(message)
    if cod_payload is not None:
        await cod_confirmation.handle(message, cod_payload, db)
        return None

    customer = await db.get(Customer, message.customer_id)
    if customer is None or customer.is_private:
        # A private customer is never read by the agent and never answered.
        return None

    business = await db.get(Business, message.business_id)
    if business is None or not business.is_active:
        return None

    # A tap on a feedback button, or the comment typed after it, is answered here without the AI - it is the
    # customer answering a question KROVA asked (shared/care/feedback.py), whatever the autonomy setting.
    if (message.channel.value if hasattr(message.channel, "value") else message.channel) == "whatsapp":
        from shared.care import feedback
        from shared.scheduling.qr_token import _reply as send_whatsapp_text

        thanks = await feedback.handle_reply(
            db, business=business, customer=customer, text=message.content, media=message.media,
        )
        if thanks:
            await send_whatsapp_text(db, business, customer, thanks)
            return None

        # Mid-way through a feedback campaign's questions (shared/care/surveys.py): the reply is the answer, and the
        # next question (or thanks) goes back - the business's own words, no AI.
        from shared.care import surveys

        next_line = await surveys.handle_reply(db, business=business, customer=customer, text=message.content)
        if next_line:
            await send_whatsapp_text(db, business, customer, next_line)
            return None

    # The reception QR's own message gets its token here, without the AI - see shared/scheduling/qr_token.py. Like the
    # COD button above, it is the patient's explicit request answered from a fixed rule, not a drafted reply, so it does
    # not wait on the autonomy setting; a paused plan still stops it.
    from shared.billing.guards import plan_blocked
    from shared.scheduling import qr_token

    if not await plan_blocked(db, message.business_id) and await qr_token.handle(message, business, customer, db):
        return None

    # An emergency ("seene mein dard", "सांस नहीं आ रही") is told where to get help at once - before the AI, whatever
    # the autonomy setting or plan, because it cannot wait for a person to approve a draft. shared/care/emergency.py.
    from shared.care import emergency

    phrase = emergency.detect(business, message.content)
    if phrase:
        await _answer_emergency(db, message=message, business=business, customer=customer, phrase=phrase)
        return None

    # A plain "thanks" or 👍 ends a chat: nothing to answer, so no AI call is made for it (shared/ai/triage.py).
    if triage.needs_no_reply(message.content, message.media):
        logger.info("ai_usage task=reply_skipped model=none in=0 out=0 cache_read=0 cache_write=0 cost_paise=0")
        return None

    # "Team se baat karni hai" / "call me back": it goes to Talk to team for whoever is free - not an escalation, and
    # filed whatever the autonomy setting, because the customer asked. The reply below is a fixed acknowledgement.
    from shared.team import requests as team_requests

    asked_for_person = team_requests.asks_for_person(message.content) and not await plan_blocked(db, message.business_id)
    if asked_for_person:
        async with db.begin_nested():
            await team_requests.open_request(
                db, business_id=business.id, customer=customer,
                channel=message.channel.value if hasattr(message.channel, "value") else str(message.channel),
                what=message.content or "",
            )

    # Solo's monthly messages and grace are used up: the AI stops replying until the 1st or an upgrade. The message
    # stays in the inbox for the team, and goes to a person (shared/billing/message_meter.py). A request for a
    # person still gets its acknowledgement below.
    if not asked_for_person:
        from shared.billing import message_meter

        if await message_meter.ai_replies_stopped(db, business):
            try:
                from shared.team.rules import hand_to_person as give_to_person

                async with db.begin_nested():
                    await give_to_person(db, business_id=business.id, customer_id=customer.id,
                                         reason="Plan's messages used up - reply yourself")
            except Exception:
                logger.exception("hand to person failed business=%s", business.id)
            return None

    autonomy = (business.autonomy or "observe").lower()
    if autonomy == "observe":
        # Watching only. The business has not asked for drafts yet.
        return None

    # A plan that is paused for non-payment drafts and sends nothing; the messages
    # are still stored and visible. (Businesses without a subscription are never paused.)
    from shared.billing.guards import plan_blocked

    if await plan_blocked(db, message.business_id):
        return None

    # If a newer inbound message exists, this one is stale - the customer has
    # moved on, and answering the older message would be answering the wrong
    # question. Lines sent one after another ("BCA" / "fees" / "kitni hai")
    # are answered once, by the last one's job: replies wait a few seconds
    # (shared/channels/ingest.py REPLY_GATHER) so the later lines are in by
    # then. A "thanks" after a question gets no reply of its own, so it does
    # not make the question stale.
    newer = await db.execute(
        select(Message.content, Message.media)
        .where(
            Message.customer_id == message.customer_id,
            Message.direction == Direction.inbound,
            Message.occurred_at > message.occurred_at,
        )
        .limit(20)
    )
    if any(not triage.needs_no_reply(content, media) for content, media in newer.all()):
        logger.debug("message %s superseded before drafting", message_id)
        return None

    # Supersede anything still pending for this customer, for the same reason.
    pending = await db.execute(
        select(MessageDraft).where(
            MessageDraft.customer_id == message.customer_id,
            MessageDraft.status == DraftStatus.pending,
        )
    )
    for stale in pending.scalars().all():
        stale.status = DraftStatus.superseded

    context = await agent_context.build(message.business_id, message.customer_id, db)
    agent_context.allow_actions(context, business, channel)

    if asked_for_person:
        from shared.team import language as lang

        proposal = agent_module.Draft(
            action="reply", message=team_requests.acknowledgement(lang.detect(message.content)),
            reasoning="Customer asked to talk to the team - filed on Talk to team.", gap=None, confidence=1.0,
            cost_paise=0, context_message_ids=context.context_message_ids,
        )
    else:
        try:
            proposal = await agent_module.draft_reply(
                context, cache=await cache_policy.business_recently_active(message.business_id, db)
            )
        except AIError:
            # Let the queue retry with backoff rather than losing the reply.
            raise

    # A model that answers a question its business details cannot answer is
    # overruled here, whatever the model chose. See auto_send_gate.must_escalate.
    hit = auto_send_gate.must_escalate(message.content or "", verticals.capabilities_for(business))
    if hit and proposal.action == "reply":
        proposal = dataclasses.replace(
            proposal, action="escalate", message=None, gap=f"needs a person: {hit}"
        )

    # A change the customer asked for (cancel, move, order...) is confirmed by KROVA itself and done only on the
    # next "yes" - the saved change, not whatever the model says then. See shared/ai/actions.py.
    proposal, pending_action = await _changes(
        proposal, message=message, business=business, customer=customer, channel=channel, db=db,
    )

    # Metered here, before the no_action early-return below: a no_action
    # decision is still one real Claude call that cost real tokens, even
    # though nothing gets shown to the business - the usage happened
    # regardless of what the agent decided to do with it.
    usage.record(
        business_id=message.business_id,
        event_type=UsageEventType.ai_reply_generated,
        channel=channel,
        quantity=1,
        unit="call",
        krova_cost_paise=proposal.cost_paise,
        source_type="message",
        source_id=message.id,
        db=db,
    )

    if proposal.action == "no_action":
        logger.debug("agent chose no_action for message %s", message_id)
        return None

    if (proposal.book_slot or proposal.book_token) and not ai_actions.allowed(
        business, "book" if proposal.book_slot else "book_token", channel,
    ):
        proposal = dataclasses.replace(
            proposal, action="escalate", message=None, book_slot=None, book_token=None,
            gap="Customer wants to book - the AI may not book on this channel (Settings)",
        )

    if proposal.book_slot:
        appointment = await _try_book(proposal, business=business, customer=customer, message=message, db=db)
        if appointment is None:
            # The drafted message may already promise a time that did not
            # actually get reserved - sending it would be exactly the kind
            # of invented fact the whole agent is built to avoid. Escalating
            # rather than silently stripping book_slot and sending the
            # original text anyway: a person should pick the next slot with
            # the customer, not have this fail invisibly.
            logger.info("book_slot %s did not book, escalating instead", proposal.book_slot)
            proposal.action = "escalate"
            proposal.message = None
            proposal.gap = f"Could not book {proposal.book_slot} - offer the customer the next open slot"
        else:
            doctor = await db.get(Doctor, appointment.doctor_id)
            if doctor is not None:
                await notify.send_confirmation(
                    db, business=business, customer=customer,
                    doctor=doctor, starts_at=appointment.starts_at,
                )
            if channel == "whatsapp":
                # The fee link straight after the confirmation, when the business switched it on.
                await payment_links.auto_link_after_booking(
                    db, business=business, kind="appointments", ref_id=appointment.id,
                )

    if proposal.book_token:
        queue_entry = await _try_book_token(proposal, business=business, customer=customer, message=message, db=db)
        if queue_entry is None:
            # Same reasoning as the book_slot branch above: a drafted
            # message may already promise a token that was not actually
            # issued (no shift open, or an unrecognised shift name) -
            # escalate rather than send an invented queue position.
            logger.info("book_token %s did not book, escalating instead", proposal.book_token)
            proposal.action = "escalate"
            proposal.message = None
            proposal.gap = f"Could not add customer to the {proposal.book_token} queue - no shift open, or check the shift name"
        # No separate confirmation send here - queue_booking.issue_token
        # already fires notify.send_queue_checkin itself on success, unlike
        # scheduling's book() which leaves the confirmation to the caller.
        elif channel == "whatsapp":
            # The fee link straight after the token, when the business switched it on.
            await payment_links.auto_link_after_booking(
                db, business=business, kind="tokens", ref_id=queue_entry.id,
            )

    draft = MessageDraft(
        business_id=message.business_id,
        customer_id=message.customer_id,
        in_reply_to_id=message.id,
        channel=channel,
        action=(
            DraftAction.reply if proposal.action == "reply" else DraftAction.escalate
        ),
        status=DraftStatus.pending,
        body=proposal.message,
        reasoning=proposal.reasoning,
        gap=proposal.gap,
        confidence=proposal.confidence,
        used_context=proposal.context_message_ids,
        # A free-form reply only delivers inside the window, so a draft that
        # outlives it is worse than none - it would be approved and then fail.
        expires_at=message.occurred_at + SERVICE_WINDOW,
        cost_paise=proposal.cost_paise,
        # The carousel the AI chose to go with this reply. Kept on the draft so it
        # goes out whenever the reply does - sent by send_draft itself, whether
        # that is act/conditional mode right now or a person approving it later.
        extra=(
            {
                "share_carousel": proposal.share_carousel,
                # What fills the carousel's {{variables}}, if it has any - the
                # name or number the AI read out of this conversation.
                "share_carousel_values": proposal.share_carousel_values,
            }
            if proposal.action == "reply" and proposal.share_carousel
            and channel in ("whatsapp", "instagram")
            else {}
        ) | ({"pending_action": pending_action} if pending_action else {}),
    )
    db.add(draft)
    await db.flush()

    # A chat somebody owns pings that person about its draft, not the whole team.
    if proposal.action == "reply" and autonomy in ("draft", "conditional"):
        try:
            from shared.team import conflict as team_conflict

            owner_of_chat = await db.get(Customer, message.customer_id)
            if owner_of_chat is not None and owner_of_chat.assigned_to_user_id:
                await team_conflict.notify(
                    db, business_id=message.business_id, user_id=owner_of_chat.assigned_to_user_id,
                    title="Reply waiting for you", body=(proposal.message or "")[:140], url="/app/approvals",
                    kind="draft",
                )
        except Exception:
            logger.exception("draft ping failed business=%s", message.business_id)

    if proposal.action == "escalate" and autonomy == "act" and channel in ("whatsapp", "instagram"):
        from shared.ai import hand_over_lines

        said_in = context.customer_language()
        # The Hinglish and English chats keep their lines below, which also ask what the customer needs.
        local = None if said_in in ("hinglish", "english") else (
            hand_over_lines.needs_contact(said_in) if channel == "instagram" else hand_over_lines.told(said_in)
        )
        holding = MessageDraft(
            business_id=message.business_id,
            customer_id=message.customer_id,
            in_reply_to_id=message.id,
            channel=channel,
            action=DraftAction.reply,
            status=DraftStatus.pending,
            body=local or (
                ESCALATION_HOLDING_LINE_INSTAGRAM if channel == "instagram" else ESCALATION_HOLDING_LINE
            ),
            reasoning="Holding line while a person follows up on an escalated message.",
            gap=None,
            confidence=1.0,
            used_context=[],
            expires_at=message.occurred_at + SERVICE_WINDOW,
            cost_paise=0,
        )
        db.add(holding)
        await db.flush()
        try:
            await send_draft(holding, message.business_id, db, reviewed_by_user_id=None)
        except DraftSendError as exc:
            logger.warning("holding line not sent for draft=%s: %s", holding.id, exc)

    if proposal.action == "escalate":
        await agent_module.notify_escalation(
            message.business_id, reason=proposal.gap or "needs review",
            customer_id=message.customer_id, channel=channel, db=db,
            request_summary=(message.content or "")[:500] or None,
        )
        if proposal.gap:
            await agent_module.record_gap(message.business_id, proposal.gap, db)

    # `act` sends without a person - the whole point of the setting - but
    # only for a genuine reply. escalate exists precisely because the agent
    # is unsure what to say; act mode does not override that judgment, it
    # only skips the human step for replies the agent was confident enough
    # to propose in the first place. WhatsApp and Instagram now both have a
    # send_draft.py path (shared/channels/send_draft.py); any other channel
    # is left pending for a person either way.
    if autonomy == "act" and proposal.action == "reply" and channel in ("whatsapp", "instagram"):
        try:
            await send_draft(draft, message.business_id, db, reviewed_by_user_id=None)
        except DraftSendError as exc:
            # Left pending rather than failed - a person can still approve
            # it manually, which is strictly better than losing the reply
            # because act mode's extra send attempt didn't work this time.
            logger.warning(
                "act-mode auto-send failed for draft=%s, left pending: %s",
                draft.id, exc,
            )
        else:
            if proposal.share_catalog:
                await _try_share_catalog(business=business, customer=customer, db=db)

    # `conditional` - the middle ground between draft and act. Nothing
    # sends unless the business's own auto_send_rules are on AND an
    # independently-computed check clears it (shared/ai/auto_send_gate.py) -
    # never just Draft.confidence, which is the same model grading its own
    # reply. Any block just leaves the draft pending, exactly like `draft`
    # mode - conditional autonomy only ever makes the safe cases faster,
    # it never makes an unsafe one riskier than draft mode already is.
    elif (
        autonomy == "conditional"
        and proposal.action == "reply"
        and channel in ("whatsapp", "instagram")
        and business is not None
    ):
        try:
            # The template's short literal phrases, not its
            # escalate_immediately sentences - see auto_send_gate.py's
            # docstring for why matching the sentences never fired.
            escalate_keywords = verticals.get(business.vertical).get("escalate_keywords", [])
        except verticals.UnknownVertical:
            # Same fail-closed instinct as everywhere else here - can't
            # confirm the safety floor, so don't auto-send.
            escalate_keywords = None
        gate = None if escalate_keywords is None else auto_send_gate.check(
            reply_body=proposal.message or "",
            inbound_text=message.content or "",
            confidence=proposal.confidence,
            auto_send_rules=(business.settings or {}).get("auto_send_rules", {}),
            escalate_keywords=escalate_keywords,
        )
        if gate is not None and gate.allowed:
            try:
                await send_draft(draft, message.business_id, db, reviewed_by_user_id=None)
            except DraftSendError as exc:
                logger.warning(
                    "conditional-mode auto-send failed for draft=%s, left pending: %s",
                    draft.id, exc,
                )
            else:
                if proposal.share_catalog:
                    await _try_share_catalog(business=business, customer=customer, db=db)
        else:
            logger.info(
                "conditional autonomy held draft=%s pending: %s",
                draft.id, gate.reason if gate is not None else "unknown vertical",
            )

    # AI first, a person when needed (shared/team/rules.py): the AI escalated, or its reply is still waiting for
    # someone's OK - hand the chat to a person now if nobody has it (its team's way, else round-robin).
    if proposal.action == "escalate" or draft.status == DraftStatus.pending:
        try:
            from shared.team import rules as team_rules

            async with db.begin_nested():
                await team_rules.hand_to_person(
                    db, business_id=message.business_id, customer_id=message.customer_id,
                    reason=(proposal.gap or "needs a person") if proposal.action == "escalate"
                    else "AI reply waiting for your OK",
                )
        except Exception:
            logger.exception("hand to person failed business=%s customer=%s", message.business_id, message.customer_id)

    # How long the customer waited, in two halves: the channel delivering the message to us (sent -> stored), and us
    # (stored -> drafted: the reply gather, the queue, the pick and the reply model).
    now = datetime.now(timezone.utc)
    delivered = (message.created_at - message.occurred_at).total_seconds() if message.created_at and message.occurred_at else -1
    ours = (now - message.created_at).total_seconds() if message.created_at else -1
    logger.info(
        "drafted %s for business=%s customer=%s confidence=%.2f autonomy=%s status=%s delivered_in=%.1fs drafted_in=%.1fs",
        proposal.action,
        message.business_id,
        message.customer_id,
        proposal.confidence,
        autonomy,
        draft.status.value,
        delivered,
        ours,
    )
    return draft


async def expire_stale_drafts(db: AsyncSession) -> int:
    """
    Retire drafts whose window has closed.

    Approving one after expiry would send a message Meta refuses, so they are
    taken off the queue rather than left to fail in front of a person.
    """
    now = datetime.now(timezone.utc)
    result = await db.execute(
        select(MessageDraft).where(
            MessageDraft.status == DraftStatus.pending,
            MessageDraft.expires_at < now,
        )
    )
    stale = result.scalars().all()
    for draft in stale:
        draft.status = DraftStatus.expired
    return len(stale)


async def _run_job(job: Job, db: AsyncSession) -> None:
    raw_id = (job.payload or {}).get("message_id")
    if not raw_id:
        await queue.fail(job, "job payload has no message_id", db)
        return
    try:
        await draft_for_message(uuid.UUID(raw_id), db)
        await queue.complete(job, db)
    except Exception as exc:  # noqa: BLE001 - the queue decides what to do next
        await queue.fail(job, f"{type(exc).__name__}: {exc}", db)


if __name__ == "__main__":
    # A customer is waiting on this queue, so an idle worker looks again every half second, not every two (one small
    # query each time). The reply gather (REPLY_GATHER_SECONDS) already holds every job back on purpose.
    run_worker_process(QUEUE, _run_job, worker_name="draft_reply", idle_sleep=0.5)
