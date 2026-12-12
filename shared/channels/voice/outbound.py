"""
Placing outbound calls for a call campaign, and building what the live
pipeline needs once one connects.

The AI-answered conversation itself is not reimplemented here - once a
call connects, relay.py drives the exact same CallPipeline (barge-in,
reply generation, booking, transfer) any inbound call already uses. This
module owns only what's genuinely different about an outbound call:
placing it, and building its opening line + route from a known
CallCampaignRecipient rather than a dialled phone number.

Correlation is by recipient_id in the URL, not by call_uuid: Plivo's Make
Call API only returns a request_uuid at the moment of placing a call, not
the eventual call_uuid (that only exists once Plivo actually dials out,
and only ever arrives later - as CallUUID - inside the answer_url/
hangup_url payloads themselves). So nothing here can key anything on
call_uuid in advance; recipient_id travels in the webhook URLs' own query
string instead, resolved fresh from the database on each callback rather
than relying on any in-process stash.

Real-world note, not enforced here: automated outbound calling in India
needs a business phone number in the right TRAI-registered series (140
promotional, 160 BFSI-only transactional/service) and DLT registration -
neither is Plivo's normal searchable/instant-buy inventory (confirmed:
nothing listed under 160 in Plivo's own number search), and 160-series
doesn't apply to most of KROVA's actual customer base (not BFSI). This
module places calls on whatever voice number IS connected to a business;
getting a compliant number connected is a real-world provisioning step,
not this module's job.
"""

import re
import uuid
from dataclasses import dataclass
from urllib.parse import urlencode

from fastapi import APIRouter, Header, Request, Response, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.ai import context as agent_context
from shared.ai import outbound_opener
from shared.auth.encryption import decrypt
from shared.billing import usage
from shared.channels.voice import announce, plivo_client
from shared.channels.voice.call_registry import attach_opening_line, remember
from shared.channels.voice.plivo_signature import InvalidSignature, verify
from shared.channels.voice import numbers as voice_numbers
from shared.channels.voice.tenant import VoiceRoute, resolve_by_business
from shared.channels.voice.xml import hangup_response, stream_response
from shared.config.settings import settings
from shared.db.models import (
    Call,
    CallCampaign,
    CallCampaignRecipient,
    CallCampaignRecipientStatus,
    Channel,
    ChannelConnection,
    ConnectionStatus,
    CustomerIdentity,
    IdentityKind,
    UsageEventType,
)
from shared.db.session import AsyncSessionLocal
from shared.utils.logging import get_logger

logger = get_logger(__name__)

router = APIRouter()


class OutboundCallError(Exception):
    """Could not place this call. The recipient's own status/reason records why."""


@dataclass(slots=True)
class OutboundCallContext:
    """Everything relay.py's stream() needs to drive an outbound call, once Plivo connects it."""

    route: VoiceRoute
    customer_id: uuid.UUID
    customer_phone: str
    opening_line: str
    # None (the default) is every existing campaign call, unchanged - see
    # CallCampaign.call_script_id's own docstring for what sets these two.
    call_script_id: uuid.UUID | None = None
    scripted_context: "agent_context.ScriptedContext | None" = None
    # A message-only campaign (shared/channels/voice/announce.py): opening_line is the whole call, then it hangs up.
    announce: bool = False
    # The voice to start in when the call's own words say which (a feedback call whose questions are in Hindi or
    # Hinglish starts in the Hindi voice); None = the customer's own language or the number's, as before.
    language: str | None = None


async def _customer_phone(customer_id: uuid.UUID, db: AsyncSession) -> str | None:
    result = await db.execute(
        select(CustomerIdentity.value).where(
            CustomerIdentity.customer_id == customer_id,
            CustomerIdentity.kind == IdentityKind.phone,
        )
    )
    return result.scalars().first()


# Roman-script Hindi words that mark a question as Hinglish, so the opening line is said the same way.
_HINGLISH = re.compile(
    r"\b(aap|aapka|aapki|aapke|kaisa|kaisi|kaise|kya|hai|hain|mein|kitna|kitne|batayiye|bataiye|lag|raha|rahi|"
    r"theek|accha|achha|behtar|koi|kuch|se|ko|ki|ke)\b",
    re.I,
)


def feedback_opening(business_name: str, first_question: str, own_line: str = "") -> str:
    """
    Who is calling and why - for feedback - then question 1, in the language question 1 is written in. `own_line` is
    the business's own opening from the campaign, said instead of the default one.
    """
    if own_line.strip():
        return f"{own_line.strip()} {first_question}".strip()
    if re.search(r"[\u0900-\u097F]", first_question):
        return f"नमस्ते, {business_name} की तरफ़ से फ़ीडबैक के लिए कॉल किया है। {first_question}"
    if len(_HINGLISH.findall(first_question)) >= 2:
        return f"Namaste, {business_name} ki taraf se feedback ke liye call kiya hai. {first_question}"
    return f"Hello, this is {business_name}, calling for your feedback. {first_question}"


async def build_context(
    recipient_id: uuid.UUID, db: AsyncSession, *, skip_opener: bool = False,
) -> OutboundCallContext | None:
    """
    Called from /voice/outbound-answer once a human picks up - resolves
    the route and drafts the opening line from the campaign's own
    objective. Returns None for anything that means this call should not
    proceed (recipient/campaign vanished, no phone on file, voice
    connection gone) - the caller hangs up cleanly rather than guessing.

    `skip_opener` returns everything except the drafted opening line. The
    answer webhook only ever used this to decide "can this call proceed at
    all", then threw the opener away and let relay.py's stream() build the
    whole thing over again a second later - two full context builds and
    two Claude calls per call, back to back, with the person who just
    picked up listening to silence through both. The webhook now skips the
    drafting half; stream(), which actually speaks the line, still does it.
    """
    recipient = await db.get(CallCampaignRecipient, recipient_id)
    if recipient is None:
        return None
    campaign = await db.get(CallCampaign, recipient.call_campaign_id)
    if campaign is None:
        return None

    route = await resolve_by_business(
        campaign.business_id, db, purpose=campaign.purpose, preferred=campaign.connection_id,
    )
    if route is None:
        return None

    phone = await _customer_phone(recipient.customer_id, db)
    if not phone:
        return None

    message = announce.line_for(campaign.extra, phone)
    if message:
        # Says the business's own message and ends - no opener drafting, no conversation (announce.py).
        return OutboundCallContext(
            route=route, customer_id=recipient.customer_id, customer_phone=phone, opening_line=message, announce=True,
        )

    if campaign.call_script_id is not None:
        # A CallScript call skips outbound_opener's objective-based
        # drafting entirely - there is no "why we're calling" to improvise,
        # the questions themselves are the point. A short, fixed intro
        # asking permission to continue, same as any cold call would open
        # with; the real question-asking happens live once the caller says
        # yes, driven by stream_scripted_reply.
        from shared.db.models import CallScript

        script = await db.get(CallScript, campaign.call_script_id)
        if script is None:
            return None
        # A feedback campaign's questions may name the person the call is about: "{name}" is the name typed beside
        # this number (announce.py's same names list), left out when there is none.
        questions = [announce.fill_name(q, campaign.extra, phone) for q in (script.questions or [])]
        from shared.care.feedback import SCRIPT_NAME as AUTO_FEEDBACK_SCRIPT

        # A feedback call (a feedback campaign, or Feedback's own automatic calls) only collects answers: it opens by
        # saying so and asks question 1 straight away, in the language the questions are written in, and is given no
        # business knowledge to answer other questions from (context.FEEDBACK_ONLY).
        # Every survey script counts - a campaign started with a feedback script picked by hand (no "feedback" flag on the
        # campaign) opened with the old "couple of minutes" line (2026-12-13); only lead qualification keeps that.
        feedback_only = (
            bool((campaign.extra or {}).get("feedback"))
            or script.name == AUTO_FEEDBACK_SCRIPT
            or (script.purpose or "survey") != "lead_qualification"
        )
        language = None
        if feedback_only and questions:
            own_line = announce.fill_tokens(str((campaign.extra or {}).get("opening") or ""), campaign.extra, phone)
            opening = feedback_opening(route.business_name, questions[0], own_line)
            hindi = bool(re.search(r"[\u0900-\u097F]", opening)) or len(_HINGLISH.findall(opening)) >= 2
            if hindi and route.language_mode != "fixed":
                language = "hi-IN"
        else:
            hindi = str(route.language or "").lower().startswith("hi")
            opening = (
                f"Namaste, {route.business_name} ki taraf se call hai. "
                "Kya aapke paas do minute hain? Kuch chhote sawaal poochne the."
                if hindi else
                f"Hi, this is calling on behalf of {route.business_name} - "
                "do you have a couple of minutes for a quick question or two?"
            )
        return OutboundCallContext(
            route=route,
            customer_id=recipient.customer_id,
            customer_phone=phone,
            opening_line=opening,
            language=language,
            call_script_id=script.id,
            scripted_context=agent_context.ScriptedContext(
                business_name=route.business_name, purpose=script.purpose, questions=questions,
                feedback_only=feedback_only,
                knowledge=[] if feedback_only else await agent_context.business_knowledge(campaign.business_id, db),
            ),
        )

    if skip_opener:
        return OutboundCallContext(
            route=route, customer_id=recipient.customer_id, customer_phone=phone, opening_line="",
        )

    context = await agent_context.build(campaign.business_id, recipient.customer_id, db)
    opener = await outbound_opener.draft(context, reason=campaign.objective)
    if opener.cost_paise:
        usage.record(
            business_id=campaign.business_id,
            event_type=UsageEventType.ai_reply_generated,
            channel="voice",
            quantity=1,
            unit="call",
            krova_cost_paise=opener.cost_paise,
            source_type="call_campaign_recipient",
            source_id=recipient.id,
            db=db,
        )

    return OutboundCallContext(
        route=route,
        customer_id=recipient.customer_id,
        customer_phone=phone,
        opening_line=opener.text,
    )


async def build_adhoc_context(
    business_id: uuid.UUID, customer_id: uuid.UUID, reason: str, db: AsyncSession,
    *, skip_opener: bool = False,
) -> OutboundCallContext | None:
    """
    build_context's sibling for a call with no CallCampaign behind it - a
    business event (shared/care/commitment_deadline_calls.py today) firing
    a single proactive call directly, not a campaign someone created in the
    UI. Same steps as build_context, minus the CallCampaignRecipient/
    CallCampaign lookup: business_id/customer_id/reason arrive already
    resolved rather than being read off a recipient row.
    """
    route = await resolve_by_business(business_id, db, purpose="service")
    if route is None:
        return None

    phone = await _customer_phone(customer_id, db)
    if not phone:
        return None

    # See build_context's own skip_opener note - the answer webhook only
    # needs to know this call can proceed, not what to say on it.
    if skip_opener:
        return OutboundCallContext(
            route=route, customer_id=customer_id, customer_phone=phone, opening_line="",
        )

    context = await agent_context.build(business_id, customer_id, db)
    opener = await outbound_opener.draft(context, reason=reason)
    if opener.cost_paise:
        usage.record(
            business_id=business_id,
            event_type=UsageEventType.ai_reply_generated,
            channel="voice",
            quantity=1,
            unit="call",
            krova_cost_paise=opener.cost_paise,
            source_type="commitment",
            db=db,
        )

    return OutboundCallContext(
        route=route,
        customer_id=customer_id,
        customer_phone=phone,
        opening_line=opener.text,
    )


async def place_call(recipient_id: uuid.UUID, db: AsyncSession) -> None:
    """
    Dial one campaign recipient. Marks the recipient `calling` on success,
    `failed`/`skipped` (with why) on anything that stops the call from
    being placed at all - a Plivo error, a missing phone number, a
    disconnected voice channel. What happens AFTER the call connects
    (answered, voicemail, no answer) is recorded separately, by
    /voice/outbound-answer and /voice/outbound-hangup below - this
    function's job ends the moment the call is either fired or fails to
    fire. Caller commits.
    """
    recipient = await db.get(CallCampaignRecipient, recipient_id)
    if recipient is None:
        return
    campaign = await db.get(CallCampaign, recipient.call_campaign_id)
    if campaign is None:
        recipient.status = CallCampaignRecipientStatus.failed
        recipient.reason = "Campaign no longer exists"
        return

    to_number = await _customer_phone(recipient.customer_id, db)
    if not to_number:
        recipient.status = CallCampaignRecipientStatus.skipped
        recipient.reason = "No phone number on file"
        return

    connection = await voice_numbers.pick_outbound(
        db, campaign.business_id, purpose=campaign.purpose, preferred=campaign.connection_id,
    )
    if connection is None or not connection.access_token:
        recipient.status = CallCampaignRecipientStatus.failed
        recipient.reason = "No voice number connected"
        return

    auth_id = (connection.extra or {}).get("subaccount_auth_id")
    if not auth_id:
        recipient.status = CallCampaignRecipientStatus.failed
        recipient.reason = "Voice connection is missing its subaccount id"
        return

    base = settings.public_base_url.rstrip("/")
    try:
        await plivo_client.make_call(
            auth_id=auth_id,
            auth_token=decrypt(connection.access_token),
            from_number=connection.external_account_id,
            to_number=to_number,
            answer_url=f"{base}/voice/outbound-answer?recipient_id={recipient.id}",
            hangup_url=f"{base}/voice/outbound-hangup?recipient_id={recipient.id}",
        )
    except plivo_client.PlivoError as exc:
        recipient.status = CallCampaignRecipientStatus.failed
        recipient.reason = str(exc)
        logger.warning("outbound call failed to place recipient=%s: %s", recipient.id, exc)
        return

    recipient.status = CallCampaignRecipientStatus.calling
    logger.info("outbound call placed recipient=%s to=%s", recipient.id, to_number)


async def place_adhoc_call(
    business_id: uuid.UUID, customer_id: uuid.UUID, reason: str, db: AsyncSession,
) -> bool:
    """
    place_call's sibling for a call with no CallCampaignRecipient to stamp
    - see build_adhoc_context. Same connection/subaccount/phone lookup,
    verbatim, so the two never drift apart on what a valid voice
    connection looks like. Returns whether the call was actually placed;
    the caller (shared/scheduling/notify.py's _send_voice_call) owns its
    own dedupe column, since there is no recipient row here to stamp.
    """
    from shared.billing.guards import voice_calls_blocked

    if await voice_calls_blocked(db, business_id):
        logger.info("adhoc call skipped business=%s: plan paused or wallet empty", business_id)
        return False

    to_number = await _customer_phone(customer_id, db)
    if not to_number:
        logger.info("adhoc call skipped business=%s customer=%s: no phone on file", business_id, customer_id)
        return False

    connection = await voice_numbers.pick_outbound(db, business_id, purpose="service")
    if connection is None or not connection.access_token:
        logger.info("adhoc call skipped business=%s: no voice number connected", business_id)
        return False

    auth_id = (connection.extra or {}).get("subaccount_auth_id")
    if not auth_id:
        logger.warning("adhoc call skipped business=%s: voice connection missing subaccount id", business_id)
        return False

    # Drafted here, before the number is dialled, rather than when someone
    # picks up. A phone spends seconds ringing and nobody is waiting
    # through them, so this generation is free; done at pickup instead it
    # is the single longest thing the person who answered listens to
    # silence through. Travels to the answer webhook in the URL and on to
    # the stream via call_registry - see attach_opening_line. Failure is
    # not fatal: the stream still drafts its own line the old way.
    opening = ""
    try:
        context = await agent_context.build(business_id, customer_id, db)
        opener = await outbound_opener.draft(context, reason=reason)
        opening = opener.text
        if opener.cost_paise:
            usage.record(
                business_id=business_id,
                event_type=UsageEventType.ai_reply_generated,
                channel="voice",
                quantity=1,
                unit="call",
                krova_cost_paise=opener.cost_paise,
                source_type="commitment",
                db=db,
            )
    except Exception:
        logger.exception(
            "could not pre-draft an opening line business=%s customer=%s - "
            "the stream will draft one itself",
            business_id, customer_id,
        )

    base = settings.public_base_url.rstrip("/")
    query = {
        "business_id": str(business_id),
        "customer_id": str(customer_id),
        "reason": reason,
    }
    if opening:
        query["opening"] = opening
    params = urlencode(query)
    try:
        await plivo_client.make_call(
            auth_id=auth_id,
            auth_token=decrypt(connection.access_token),
            from_number=connection.external_account_id,
            to_number=to_number,
            answer_url=f"{base}/voice/adhoc-answer?{params}",
            hangup_url=f"{base}/voice/adhoc-hangup",
        )
    except plivo_client.PlivoError as exc:
        logger.warning("adhoc call failed to place business=%s customer=%s: %s", business_id, customer_id, exc)
        return False

    logger.info("adhoc call placed business=%s customer=%s to=%s", business_id, customer_id, to_number)
    return True


# ── webhooks ─────────────────────────────────────────────────────────────

@router.post("/voice/outbound-answer")
async def outbound_answer(
    recipient_id: uuid.UUID,
    request: Request,
    x_plivo_signature_ma_v3: str | None = Header(default=None),
    x_plivo_signature_v3_nonce: str | None = Header(default=None),
) -> Response:
    """
    Plivo hits this once a human picks up an outbound call - never fired
    at all when machine_detection="hangup" catches a machine, since Plivo
    hangs up before ever reaching an answer_url in that case (see
    outbound_hangup below, where that outcome is actually recorded).

    Verified the same way /voice/answer already is - Ma-V3, Krova's own
    parent token, regardless of which business's subaccount placed the
    call. Signed over the raw received query string (request.url.query),
    not a rebuilt one, so nothing here can mismatch what Plivo actually
    signed - same reasoning as /voice/transfer-xml.
    """
    body = await request.form()
    params = {k: str(v) for k, v in body.items()}

    try:
        verify(
            uri=f"{settings.public_base_url.rstrip('/')}/voice/outbound-answer?{request.url.query}",
            signature=x_plivo_signature_ma_v3,
            nonce=x_plivo_signature_v3_nonce,
            method="POST",
            params=params,
        )
    except InvalidSignature:
        logger.warning("rejected /voice/outbound-answer - bad plivo signature")
        return Response(status_code=status.HTTP_403_FORBIDDEN)

    call_uuid = body.get("CallUUID") or body.get("callId")
    to_number = body.get("To") or body.get("to")
    from_number = body.get("From") or body.get("from")
    if call_uuid:
        # Same stash relay.py's inbound flow already reads from - not used
        # for outbound routing (recipient_id in the URL covers that), only
        # so the eventual /voice/stream logging has real to/from numbers
        # to show, the same as an inbound call would.
        remember(str(call_uuid), to_number=str(to_number or ""), from_number=str(from_number or ""))

    async with AsyncSessionLocal() as db:
        context = await build_context(recipient_id, db, skip_opener=True)
        await db.commit()

    if context is None:
        logger.warning("outbound-answer for recipient=%s could not build a call context", recipient_id)
        return Response(content=hangup_response("could not build outbound call context"), media_type="application/xml")

    ws_url = (
        f"{settings.public_base_url.replace('https://', 'wss://')}"
        f"/voice/stream?recipient_id={recipient_id}"
    )
    return Response(
        content=stream_response(ws_url, status_callback_url=f"{settings.public_base_url}/voice/status"),
        media_type="application/xml",
    )


@router.post("/voice/outbound-hangup")
async def outbound_hangup(
    recipient_id: uuid.UUID,
    request: Request,
    x_plivo_signature_ma_v3: str | None = Header(default=None),
    x_plivo_signature_v3_nonce: str | None = Header(default=None),
) -> dict:
    """
    Plivo's outbound hangup callback - fires for every outbound call
    regardless of outcome, including the synchronous-AMD case where a
    machine was detected and the call never reached outbound_answer at
    all. `machine` == "true" is Plivo's own confirmed field for that case
    (docs.plivo confirmed, not guessed) - checked here rather than assumed
    from any other field.
    """
    body = await request.form()
    params = {k: str(v) for k, v in body.items()}

    try:
        verify(
            uri=f"{settings.public_base_url.rstrip('/')}/voice/outbound-hangup?{request.url.query}",
            signature=x_plivo_signature_ma_v3,
            nonce=x_plivo_signature_v3_nonce,
            method="POST",
            params=params,
        )
    except InvalidSignature:
        logger.warning("rejected /voice/outbound-hangup - bad plivo signature")
        return {"received": False}

    is_machine = (body.get("machine") or "").lower() == "true"
    call_uuid = body.get("CallUUID") or body.get("callId")

    async with AsyncSessionLocal() as db:
        recipient = await db.get(CallCampaignRecipient, recipient_id)
        if recipient is not None and recipient.status == CallCampaignRecipientStatus.calling:
            recipient.status = (
                CallCampaignRecipientStatus.voicemail if is_machine
                else CallCampaignRecipientStatus.completed
            )
            logger.info(
                "outbound call finished recipient=%s outcome=%s",
                recipient_id, recipient.status.value,
            )

            # This handler fires for every outbound call regardless of
            # whether it ever connected - a genuinely answered call already
            # has its own Call row (created once /voice/stream connects)
            # and already dispatched call.completed from relay.py's
            # _analyze_call. Dispatching a voicemail/no_answer trigger here
            # too, unconditionally, would double-fire for every real
            # conversation - checked by whether a Call row exists for this
            # call_uuid at all, not by is_machine alone.
            existing_call_id = None
            if call_uuid:
                existing_call_id = (
                    await db.execute(select(Call.id).where(Call.external_id == call_uuid).limit(1))
                ).scalars().first()

            if existing_call_id is None:
                from shared.db.models import WebhookEventType
                from shared.integrations import webhooks
                from shared.care import post_call_actions

                trigger = (
                    WebhookEventType.call_voicemail.value if is_machine
                    else WebhookEventType.call_no_answer.value
                )
                campaign = await db.get(CallCampaign, recipient.call_campaign_id)
                if campaign is not None:
                    try:
                        await webhooks.dispatch_event(
                            db, business_id=campaign.business_id, event_type=trigger,
                            payload={
                                "recipient_id": str(recipient.id),
                                "customer_id": str(recipient.customer_id),
                            },
                        )
                    except Exception:
                        logger.exception(
                            "post-call webhook dispatch failed recipient=%s trigger=%s",
                            recipient.id, trigger,
                        )
                    try:
                        # The number this campaign actually calls from - named on it, or the one chosen for it.
                        line = campaign.connection_id or getattr(await voice_numbers.pick_outbound(
                            db, campaign.business_id, purpose=campaign.purpose,
                        ), "id", None)
                        await post_call_actions.apply_rules(
                            db, business_id=campaign.business_id, trigger_type=trigger,
                            customer_id=recipient.customer_id, channel="voice",
                            context={
                                "campaign_objective": campaign.objective,
                                "number": str(line) if line else None,
                            },
                        )
                    except Exception:
                        logger.exception(
                            "post-call action rules failed recipient=%s trigger=%s",
                            recipient.id, trigger,
                        )
        await db.commit()

    return {"received": True}


@router.post("/voice/adhoc-answer")
async def adhoc_answer(
    business_id: uuid.UUID,
    customer_id: uuid.UUID,
    reason: str,
    request: Request,
    opening: str | None = None,
    x_plivo_signature_ma_v3: str | None = Header(default=None),
    x_plivo_signature_v3_nonce: str | None = Header(default=None),
) -> Response:
    """
    outbound_answer's sibling for place_adhoc_call - identical shape, no
    CallCampaignRecipient to resolve since business_id/customer_id/reason
    already travelled here in the signed query string.

    `opening` is the line place_adhoc_call already drafted while the phone
    was ringing. Stashed for /voice/stream rather than used here, so the
    person who picked up hears it as soon as TTS can say it instead of
    waiting on a generation that starts only now.
    """
    body = await request.form()
    params = {k: str(v) for k, v in body.items()}

    try:
        verify(
            uri=f"{settings.public_base_url.rstrip('/')}/voice/adhoc-answer?{request.url.query}",
            signature=x_plivo_signature_ma_v3,
            nonce=x_plivo_signature_v3_nonce,
            method="POST",
            params=params,
        )
    except InvalidSignature:
        logger.warning("rejected /voice/adhoc-answer - bad plivo signature")
        return Response(status_code=status.HTTP_403_FORBIDDEN)

    call_uuid = body.get("CallUUID") or body.get("callId")
    to_number = body.get("To") or body.get("to")
    from_number = body.get("From") or body.get("from")
    if call_uuid:
        remember(str(call_uuid), to_number=str(to_number or ""), from_number=str(from_number or ""))
        if opening:
            attach_opening_line(str(call_uuid), opening)

    async with AsyncSessionLocal() as db:
        context = await build_adhoc_context(business_id, customer_id, reason, db, skip_opener=True)
        await db.commit()

    if context is None:
        logger.warning(
            "adhoc-answer for business=%s customer=%s could not build a call context",
            business_id, customer_id,
        )
        return Response(content=hangup_response("could not build call context"), media_type="application/xml")

    params_q = urlencode({
        "business_id": str(business_id), "customer_id": str(customer_id), "reason": reason,
    })
    ws_url = (
        f"{settings.public_base_url.replace('https://', 'wss://')}"
        f"/voice/stream?{params_q}"
    )
    return Response(
        content=stream_response(ws_url, status_callback_url=f"{settings.public_base_url}/voice/status"),
        media_type="application/xml",
    )


@router.post("/voice/adhoc-hangup")
async def adhoc_hangup(
    request: Request,
    x_plivo_signature_ma_v3: str | None = Header(default=None),
    x_plivo_signature_v3_nonce: str | None = Header(default=None),
) -> dict:
    """
    Plivo's hangup callback for an adhoc call - nothing to record beyond
    what /voice/stream's own Call row already captures once connected;
    exists only because make_call requires a hangup_url, same reasoning
    as cod_hangup in cod_ivr.py.
    """
    body = await request.form()
    params = {k: str(v) for k, v in body.items()}
    try:
        verify(
            uri=f"{settings.public_base_url.rstrip('/')}/voice/adhoc-hangup?{request.url.query}",
            signature=x_plivo_signature_ma_v3,
            nonce=x_plivo_signature_v3_nonce,
            method="POST",
            params=params,
        )
    except InvalidSignature:
        logger.warning("rejected /voice/adhoc-hangup - bad plivo signature")
        return {"received": False}
    return {"received": True}
