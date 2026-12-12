"""
Campaigns.

The preview is the important endpoint here, not the send. A business about to
message forty people should see who they are, what it will cost, which
category Meta will bill it as, and how many will not receive it — before
anything leaves.

Blasting first and reporting after is how numbers get their quality rating
destroyed. Quality falls, Meta lowers the sending limit, and a business that
was reaching 250 people a day is suddenly reaching 50 with no idea why.
"""

import asyncio
import uuid
from datetime import datetime, timezone
from typing import Literal

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from services.api.dependencies import OwnerOrAdminDep, CurrentUserDep, DbDep
from shared.auth.encryption import decrypt
from shared.billing import limits as plan_limits
from shared.campaigns import audience as audience_module
from shared.channels import ingest
from shared.channels.whatsapp.client import CarouselSendCard, WhatsAppClient, WhatsAppError
from shared.db.models import (
    Audience,
    Business,
    Campaign,
    CampaignRecipient,
    CampaignStatus,
    CampaignStep,
    CampaignStepRecipient,
    CallScript,
    Channel,
    ChannelConnection,
    ConnectionStatus,
    Direction,
    FlowSendLog,
    FlowStatus,
    IdentityKind,
    MessageTemplate,
    TemplateStatus,
    WhatsAppFlow,
)
from shared.audit import activity
from shared.utils.logging import get_logger

logger = get_logger(__name__)

router = APIRouter(prefix="/campaigns", tags=["campaigns"])

# 4 messages/second - comfortably under Meta's 80/s hard throughput limit,
# while still visibly paced rather than bursted. See send_campaign's own
# comment at the call site for why pacing matters even under the hard limit.
SEND_PACE_SECONDS = 0.25

AUDIENCE_LABELS = {
    Audience.owes_money: "Everyone who owes you money",
    Audience.overdue: "Everyone whose payment is overdue",
    Audience.we_promised: "Everyone you promised something to",
    Audience.gone_quiet: "Everyone who has gone quiet",
    Audience.by_tag: "Everyone with a chosen CRM tag",
    Audience.all_customers: "Every customer",
    Audience.numbers: "Specific phone numbers",
}


def _audience_label(audience: Audience, params: dict) -> str:
    if audience == Audience.by_tag:
        tag = (params or {}).get("tag")
        return f"Tagged '{tag}'" if tag else AUDIENCE_LABELS[Audience.by_tag]
    if audience == Audience.numbers:
        count = len((params or {}).get("numbers") or [])
        return f"{count} specific number{'s' if count != 1 else ''}"
    return AUDIENCE_LABELS.get(audience, _value(audience))


class CampaignCardIn(BaseModel):
    media_id: str = Field(min_length=1)
    variable_mapping: list[str] = Field(default_factory=list)


class CampaignIn(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    audience: Literal[
        "owes_money", "overdue", "we_promised", "gone_quiet", "by_tag", "all_customers", "numbers"
    ]
    audience_params: dict = Field(default_factory=dict)
    template_name: str
    template_language: str = "en"
    # Which of the recipient's own values fill the template's variables, in
    # order: ["customer_name", "amount", "due_date"]
    variable_mapping: list[str] = Field(default_factory=list)
    # Present only when template_name is a carousel template - one entry per
    # card, same order the template was approved with.
    carousel_cards: list[CampaignCardIn] = Field(default_factory=list)
    # Present only when template_name refers to a template with a FLOW-type
    # button (created that way on Meta's own side) - which published Flow
    # it opens isn't auto-detected (Meta's template API doesn't expose it
    # back reliably), so the business names it explicitly, same as picking
    # a template in the first place.
    flow_id: str | None = None
    # A feedback campaign (Feedback campaigns page): the questions in order - the first names what the template itself
    # asks, the rest are sent one at a time in the chat as each is answered (shared/care/surveys.py).
    feedback_questions: list[str] = Field(default_factory=list)


class RecipientPreview(BaseModel):
    customer_id: str
    name: str | None
    phone_masked: str
    message_preview: str


class CampaignPreview(BaseModel):
    audience: str
    audience_label: str
    will_reach: int
    will_skip: int
    skipped_reasons: list[dict]
    total_outstanding: str | None
    template: str
    template_status: str
    category: str | None
    cost_note: str
    daily_limit_note: str | None
    sample: list[RecipientPreview]


class CampaignOut(BaseModel):
    id: str
    name: str
    audience: str
    audience_label: str
    status: str
    template_name: str | None
    flow_id: str | None
    category: str | None
    recipients: int
    sent_count: int
    failed_count: int
    skipped_count: int
    created_at: str
    completed_at: str | None


def _value(v) -> str:
    return v.value if hasattr(v, "value") else str(v)


def _mask(phone: str) -> str:
    return f"{phone[:5]}…{phone[-3:]}" if len(phone) > 8 else phone


def _fill(template_body: str, values: dict, mapping: list[str]) -> str:
    """Render what this recipient will actually read."""
    text = template_body or ""
    for index, key in enumerate(mapping, start=1):
        text = text.replace(f"{{{{{index}}}}}", values.get(key, ""))
    for key, value in values.items():
        text = text.replace(f"{{{{{key}}}}}", value)
    return text


async def _connection(business_id: uuid.UUID, db: DbDep) -> ChannelConnection:
    result = await db.execute(
        select(ChannelConnection).where(
            ChannelConnection.business_id == business_id,
            ChannelConnection.channel == Channel.whatsapp,
            ChannelConnection.status == ConnectionStatus.active,
        )
    )
    connection = result.scalars().first()
    if connection is None or not connection.access_token:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="Connect WhatsApp first"
        )
    return connection


async def _template(
    business_id: uuid.UUID, name: str, language: str, db: DbDep
) -> MessageTemplate:
    result = await db.execute(
        select(MessageTemplate).where(
            MessageTemplate.business_id == business_id,
            MessageTemplate.name == name,
            MessageTemplate.language == language,
        )
    )
    template = result.scalars().first()
    if template is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No template called '{name}' in {language}",
        )
    return template


@router.get("/audiences")
async def list_audiences(current_user: CurrentUserDep) -> list[dict]:
    """The questions a campaign can ask of the ledger."""
    return [
        {
            "value": a.value,
            "label": AUDIENCE_LABELS[a],
            "needs_params": a in (Audience.gone_quiet, Audience.by_tag, Audience.numbers),
        }
        for a in Audience
    ]


@router.post("/preview", response_model=CampaignPreview)
async def preview(
    body: CampaignIn, current_user: CurrentUserDep, db: DbDep
) -> CampaignPreview:
    """
    Who this reaches, what it costs, and who it misses — before sending.

    The endpoint that stops a business destroying its own quality rating.
    """
    business_id = current_user.business
    template = await _template(business_id, body.template_name, body.template_language, db)
    category = _value(template.category)

    result = await audience_module.resolve(
        business_id, Audience(body.audience), body.audience_params, db,
        require_marketing_opt_in=(category == "MARKETING"),
        # A preview re-runs as someone types - it must never create a
        # customer for a number they have not finished entering.
        create_missing=False,
    )
    if category == "MARKETING":
        cost_note = (
            "Marketing templates are always charged by Meta, and are the most "
            "likely to be marked as spam. If this is a payment reminder or a "
            "confirmation, a utility template costs less and lands better."
        )
    elif category == "UTILITY":
        cost_note = (
            "Utility templates cost a fraction of marketing ones (inside the 24-hour "
            "window too, since October 2026). This is the right category for reminders."
        )
    else:
        cost_note = "Authentication templates are for verification codes only."

    limit_note = None
    used = await audience_module.sent_today(business_id, db)
    # Nested under "health" - shared/channels/whatsapp/health_monitor.py's
    # own write shape. A flat top-level key here was never written by
    # anything, which silently made this whole guard a no-op.
    health = ((await _connection(business_id, db)).extra or {}).get("health") or {}
    daily = {"TIER_250": 250, "TIER_1K": 1000, "TIER_10K": 10000}.get(
        health.get("messaging_limit_tier", ""), None
    )
    if daily and used + result.count > daily:
        limit_note = (
            f"You have messaged {used} people today and your limit is {daily}. "
            f"About {max(0, daily - used)} of these {result.count} will send "
            "today; the rest will go out tomorrow."
        )
    plan_cap = plan_limits.limits_for((await db.get(Business, business_id)).plan)
    if plan_cap is not None and result.count > plan_cap.campaign_audience:
        over = (
            f"Your plan allows {plan_cap.campaign_audience:,} people in one campaign and this reaches "
            f"{result.count:,}. Narrow the audience, or move to a bigger plan on the Billing page."
        )
        limit_note = f"{limit_note} {over}" if limit_note else over

    sample = [
        RecipientPreview(
            customer_id=str(r.customer_id) if r.customer_id else "new",
            name=r.name,
            phone_masked=_mask(r.phone),
            message_preview=_fill(template.body_text or "", r.values, body.variable_mapping),
        )
        for r in result.recipients[:5]
    ]

    return CampaignPreview(
        audience=body.audience,
        audience_label=_audience_label(Audience(body.audience), body.audience_params),
        will_reach=result.count,
        will_skip=len(result.skipped),
        skipped_reasons=result.skipped[:10],
        total_outstanding=(
            f"₹{result.total_amount_paise / 100:,.0f}"
            if result.total_amount_paise
            else None
        ),
        template=template.name,
        template_status=_value(template.status),
        category=category,
        cost_note=cost_note,
        daily_limit_note=limit_note,
        sample=sample,
    )


async def _start_feedback(db, campaign: Campaign, recipient) -> None:
    """A feedback campaign's template just reached this person: their reply now answers question 1 (surveys.py)."""
    script_id = (campaign.extra or {}).get("feedback_script_id")
    if not script_id or recipient.customer_id is None:
        return
    from shared.care import surveys
    from shared.identity.normalise import InvalidIdentifier, normalise_phone

    try:
        name = ((campaign.extra or {}).get("names") or {}).get(normalise_phone(recipient.phone))
    except InvalidIdentifier:
        name = None
    await surveys.start(
        db, business_id=campaign.business_id, script_id=uuid.UUID(script_id), customer_id=recipient.customer_id,
        campaign_id=campaign.id, name=name,
    )


@router.post("", response_model=CampaignOut, status_code=status.HTTP_201_CREATED)
async def create_campaign(
    body: CampaignIn, current_user: OwnerOrAdminDep, db: DbDep
) -> CampaignOut:
    """Save a campaign. Nothing sends until it is started."""
    template = await _template(
        current_user.business, body.template_name, body.template_language, db
    )
    if template.status != TemplateStatus.approved:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"That template is {_value(template.status).lower()}. Only "
                "approved templates can be sent."
            ),
        )

    flow_uuid: uuid.UUID | None = None
    if body.flow_id:
        try:
            flow_uuid = uuid.UUID(body.flow_id)
        except ValueError:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid flow_id")
        flow = await db.get(WhatsAppFlow, flow_uuid)
        if flow is None or flow.business_id != current_user.business or flow.status != FlowStatus.published:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "That flow doesn't exist or isn't published - only a published flow can be attached to a campaign",
            )

    extra: dict = {}
    if body.feedback_questions:
        from services.api.routers.call_campaigns import _clean_questions
        from shared.care import surveys
        from shared.channels.voice.announce import split_numbers

        questions = _clean_questions(body.feedback_questions)
        if questions:
            script = CallScript(
                business_id=current_user.business, name=f"{body.name.strip()[:220]} (feedback)", purpose="survey",
                questions=questions,
            )
            db.add(script)
            await db.flush()
            _numbers, names = split_numbers(list((body.audience_params or {}).get("numbers") or []))
            extra = {surveys.SCRIPT_KEY: str(script.id), "names": names}
            row_fields = (body.audience_params or {}).get("row_fields")
            if row_fields:
                from shared.channels.voice.announce import VALUES_KEY, values_for

                # An uploaded list's columns, for {Header} in the questions sent in the chat (surveys.py).
                extra[VALUES_KEY] = values_for(row_fields)

    campaign = Campaign(
        business_id=current_user.business,
        name=body.name.strip(),
        audience=Audience(body.audience),
        audience_params=body.audience_params,
        template_name=body.template_name,
        template_language=body.template_language,
        variable_mapping=body.variable_mapping,
        carousel_cards=[
            {"media_id": c.media_id, "variable_mapping": c.variable_mapping}
            for c in body.carousel_cards
        ],
        flow_id=flow_uuid,
        category=_value(template.category),
        created_by_user_id=current_user.id,
        status=CampaignStatus.draft,
        extra=extra,
    )
    db.add(campaign)
    await db.flush()
    return _out(campaign)


class CampaignStepIn(BaseModel):
    delay_days: int = Field(ge=1, le=90)
    # "always" fires regardless; "no_reply" only if the recipient hasn't
    # written back since their previous step - the one real condition a
    # drip sequence needs, not an authored expression.
    condition: Literal["always", "no_reply"] = "no_reply"
    stop_on_reply: bool = True
    template_name: str
    template_language: str = "en"
    variable_mapping: list[str] = Field(default_factory=list)
    carousel_cards: list[CampaignCardIn] = Field(default_factory=list)
    # Same FLOW-button-template mechanism as the base campaign's own
    # flow_id - a follow-up step can open a Flow too.
    flow_id: str | None = None


class CampaignStepOut(BaseModel):
    id: str
    step_order: int
    delay_days: int
    condition: str
    stop_on_reply: bool
    template_name: str
    template_language: str
    flow_id: str | None
    sent_count: int
    failed_count: int
    skipped_count: int


def _step_out(step: CampaignStep, counts: dict[str, int]) -> CampaignStepOut:
    return CampaignStepOut(
        id=str(step.id),
        step_order=step.step_order,
        delay_days=step.delay_days,
        condition=step.condition,
        stop_on_reply=step.stop_on_reply,
        template_name=step.template_name,
        template_language=step.template_language,
        flow_id=str(step.flow_id) if step.flow_id else None,
        sent_count=counts.get("sent", 0),
        failed_count=counts.get("failed", 0),
        skipped_count=counts.get("skipped", 0),
    )


async def _owned_campaign(campaign_id: uuid.UUID, current_user: CurrentUserDep, db: DbDep) -> Campaign:
    from shared.billing.guards import require_active_plan

    await require_active_plan(db, current_user.business)
    campaign = await db.get(Campaign, campaign_id)
    if campaign is None or campaign.business_id != current_user.business:
        raise HTTPException(status_code=404, detail="Campaign not found")
    return campaign


@router.post(
    "/{campaign_id}/steps", response_model=CampaignStepOut, status_code=status.HTTP_201_CREATED
)
async def add_campaign_step(
    campaign_id: uuid.UUID, body: CampaignStepIn, current_user: OwnerOrAdminDep, db: DbDep
) -> CampaignStepOut:
    """
    Add one follow-up step to a not-yet-sent campaign - a drip sequence is
    nothing more than several of these in order. See
    shared/campaigns/sequencer.py for how a step actually fires: it
    re-asks the campaign's own audience question rather than freezing a
    list, so someone who has since paid or replied drops out on their own.

    Only while the campaign is still draft - once step 0 has gone out,
    changing what a later step will say would retroactively surprise
    whoever's step already landed differently.
    """
    campaign = await _owned_campaign(campaign_id, current_user, db)
    if campaign.status != CampaignStatus.draft:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "Steps can only be added before the campaign is sent"
        )
    template = await _template(current_user.business, body.template_name, body.template_language, db)
    if template.status != TemplateStatus.approved:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"That template is {_value(template.status).lower()}. Only approved templates can be used in a step.",
        )

    flow_uuid: uuid.UUID | None = None
    if body.flow_id:
        try:
            flow_uuid = uuid.UUID(body.flow_id)
        except ValueError:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid flow_id")
        flow = await db.get(WhatsAppFlow, flow_uuid)
        if flow is None or flow.business_id != current_user.business or flow.status != FlowStatus.published:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "That flow doesn't exist or isn't published - only a published flow can be attached to a step",
            )

    existing_max = (
        await db.execute(
            select(func.max(CampaignStep.step_order)).where(CampaignStep.campaign_id == campaign_id)
        )
    ).scalar()
    step = CampaignStep(
        campaign_id=campaign_id,
        step_order=(existing_max or 0) + 1,
        delay_days=body.delay_days,
        condition=body.condition,
        stop_on_reply=body.stop_on_reply,
        template_name=body.template_name,
        template_language=body.template_language,
        variable_mapping=body.variable_mapping,
        carousel_cards=[
            {"media_id": c.media_id, "variable_mapping": c.variable_mapping} for c in body.carousel_cards
        ],
        flow_id=flow_uuid,
    )
    db.add(step)
    await db.flush()
    return _step_out(step, {})


@router.get("/{campaign_id}/steps", response_model=list[CampaignStepOut])
async def list_campaign_steps(
    campaign_id: uuid.UUID, current_user: CurrentUserDep, db: DbDep
) -> list[CampaignStepOut]:
    await _owned_campaign(campaign_id, current_user, db)
    steps = (
        await db.execute(
            select(CampaignStep)
            .where(CampaignStep.campaign_id == campaign_id)
            .order_by(CampaignStep.step_order)
        )
    ).scalars().all()

    out = []
    for step in steps:
        rows = (
            await db.execute(
                select(CampaignStepRecipient.status, func.count())
                .where(CampaignStepRecipient.step_id == step.id)
                .group_by(CampaignStepRecipient.status)
            )
        ).all()
        out.append(_step_out(step, dict(rows)))
    return out


@router.delete("/{campaign_id}/steps/{step_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_campaign_step(
    campaign_id: uuid.UUID, step_id: uuid.UUID, current_user: OwnerOrAdminDep, db: DbDep
) -> None:
    campaign = await _owned_campaign(campaign_id, current_user, db)
    if campaign.status != CampaignStatus.draft:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "Steps can only be removed before the campaign is sent"
        )
    step = await db.get(CampaignStep, step_id)
    if step is None or step.campaign_id != campaign_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Step not found")
    await db.delete(step)


@router.post("/{campaign_id}/send", response_model=CampaignOut)
async def send_campaign(
    campaign_id: uuid.UUID, current_user: OwnerOrAdminDep, db: DbDep
) -> CampaignOut:
    """
    Send it.

    Stops cleanly at the daily limit rather than burning through it: the
    remainder is left pending and the campaign pauses, so tomorrow it
    continues instead of the last hundred people silently failing.
    """
    campaign = await db.get(Campaign, campaign_id)
    if campaign is None or campaign.business_id != current_user.business:
        raise HTTPException(status_code=404, detail="Campaign not found")
    if campaign.status not in (CampaignStatus.draft, CampaignStatus.paused):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"This campaign is already {_value(campaign.status)}",
        )

    connection = await _connection(current_user.business, db)
    template = await _template(
        current_user.business, campaign.template_name or "", campaign.template_language, db
    )

    result = await audience_module.resolve(
        current_user.business, campaign.audience, campaign.audience_params, db,
        require_marketing_opt_in=(_value(template.category) == "MARKETING"),
    )
    business_row = await db.get(Business, current_user.business)
    plan_limits.check_size(
        business_row.plan if business_row else None, "campaign_audience",
        "people in one campaign", result.count,
    )

    used = await audience_module.sent_today(current_user.business, db)
    # Nested under "health" - same fix as the preview endpoint's own copy
    # of this lookup (see the messaging-tier bug fix). A second, separate
    # instance of the same flat-key bug, in the path that actually caps
    # real sends rather than just warning about them - found while
    # working on opt-in enforcement in this same function.
    health = (connection.extra or {}).get("health") or {}
    daily = {"TIER_250": 250, "TIER_1K": 1000, "TIER_10K": 10000}.get(
        health.get("messaging_limit_tier", ""), 250
    )
    remaining = max(0, daily - used)

    now = datetime.now(timezone.utc)
    campaign.status = CampaignStatus.sending
    campaign.started_at = now
    campaign.recipients = result.count
    campaign.skipped_count = len(result.skipped)

    # Resuming a paused campaign (daily limit hit mid-send) re-resolves the
    # full audience above - without this, every recipient already reached
    # in an earlier run would be re-sent to and get a second
    # CampaignRecipient row. already_sent is the real fix: never touched
    # again. stale_rows (pending/failed from an earlier run) are updated
    # in place instead of duplicated, so a retried send corrects its own
    # row rather than leaving a stale one behind alongside a new one.
    existing_rows = (
        await db.execute(select(CampaignRecipient).where(CampaignRecipient.campaign_id == campaign.id))
    ).scalars().all()
    already_sent = {r.customer_id for r in existing_rows if r.status == "sent"}
    stale_rows = {r.customer_id: r for r in existing_rows if r.status != "sent"}

    client = WhatsAppClient(decrypt(connection.access_token), connection.external_account_id)

    sent_this_run = 0
    for recipient in result.recipients:
        if recipient.customer_id in already_sent:
            continue
        existing = stale_rows.pop(recipient.customer_id, None)

        if sent_this_run >= remaining:
            if existing is None:
                db.add(
                    CampaignRecipient(
                        campaign_id=campaign.id,
                        customer_id=recipient.customer_id,
                        status="pending",
                        reason="Daily limit reached - will send tomorrow",
                        created_at=now,
                    )
                )
            else:
                existing.status = "pending"
                existing.reason = "Daily limit reached - will send tomorrow"
            continue

        variables = [recipient.values.get(k, "") for k in campaign.variable_mapping]
        carousel_cards = [
            CarouselSendCard(
                media_id=card["media_id"],
                body_params=[recipient.values.get(k, "") for k in card.get("variable_mapping", [])],
            )
            for card in campaign.carousel_cards
        ]

        # Paced, not bursted. Meta's hard throughput limit (80 msg/s default)
        # is not the risk for a business-sized campaign - quality rating is:
        # a tight burst of business-initiated messages reads as spam-like to
        # Meta's algorithms even well under the daily tier cap, the same
        # reasoning this module's own docstring warns about. Every BSP
        # (Wati, AiSensy, Gupshup) paces broadcast sends for this reason,
        # even though Meta publishes no exact recommended rate.
        await asyncio.sleep(SEND_PACE_SECONDS)

        # Own token per recipient, same as a one-off Flow send - Meta's
        # webhook only ever carries the token back, never the campaign or
        # flow id, so this is the only way a later completion can be
        # matched to anything.
        flow_token = str(uuid.uuid4()) if campaign.flow_id else None
        try:
            outcome = await client.send_template(
                recipient.phone,
                campaign.template_name,
                campaign.template_language,
                body_params=variables or None,
                carousel_cards=carousel_cards or None,
                flow_token=flow_token,
            )
        except WhatsAppError as exc:
            if existing is None:
                db.add(
                    CampaignRecipient(
                        campaign_id=campaign.id,
                        customer_id=recipient.customer_id,
                        status="failed",
                        reason=str(exc),
                        variables=variables,
                        created_at=now,
                    )
                )
            else:
                existing.status = "failed"
                existing.reason = str(exc)
                existing.variables = variables
            continue

        stored = await ingest.ingest(
            business_id=current_user.business,
            channel=Channel.whatsapp,
            direction=Direction.outbound,
            identity_kind=IdentityKind.phone,
            identity_value=recipient.phone,
            external_id=outcome.external_id,
            text=_fill(template.body_text or "", recipient.values, campaign.variable_mapping),
            occurred_at=datetime.now(timezone.utc),
            connection_id=connection.id,
            raw={"campaign_id": str(campaign.id), "template": campaign.template_name},
            enqueue_analysis=False,
            db=db,
        )
        if flow_token:
            db.add(
                FlowSendLog(
                    business_id=current_user.business,
                    flow_id=campaign.flow_id,
                    customer_id=recipient.customer_id,
                    flow_token=flow_token,
                )
            )
        sent_this_run += 1
        await _start_feedback(db, campaign, recipient)
        if existing is None:
            db.add(
                CampaignRecipient(
                    campaign_id=campaign.id,
                    customer_id=recipient.customer_id,
                    status="sent",
                    variables=variables,
                    message_id=stored.message.id if stored.message else None,
                    sent_at=datetime.now(timezone.utc),
                    created_at=now,
                )
            )
        else:
            existing.status = "sent"
            existing.variables = variables
            existing.message_id = stored.message.id if stored.message else None
            existing.sent_at = datetime.now(timezone.utc)

    # Recomputed fresh from the actual rows rather than accumulated through
    # the loop above - correct regardless of how many times this campaign
    # has been paused and resumed, since every branch above updates a row
    # in place rather than always adding a new one.
    await db.flush()
    counts = dict(
        (
            await db.execute(
                select(CampaignRecipient.status, func.count())
                .where(CampaignRecipient.campaign_id == campaign.id)
                .group_by(CampaignRecipient.status)
            )
        ).all()
    )
    campaign.sent_count = counts.get("sent", 0)
    campaign.failed_count = counts.get("failed", 0)
    held_back = counts.get("pending", 0)
    campaign.status = CampaignStatus.paused if held_back > 0 else CampaignStatus.sent
    campaign.completed_at = None if held_back > 0 else datetime.now(timezone.utc)

    logger.info(
        "campaign %s: %s sent, %s failed, %s held for tomorrow",
        campaign.id, campaign.sent_count, campaign.failed_count, held_back,
    )
    activity.note(
        recipients=campaign.recipients, sent=campaign.sent_count, failed=campaign.failed_count,
        held_for_tomorrow=held_back, template=campaign.template_name,
    )
    return _out(campaign)


@router.get("", response_model=list[CampaignOut])
async def list_campaigns(current_user: CurrentUserDep, db: DbDep) -> list[CampaignOut]:
    result = await db.execute(
        select(Campaign)
        .where(Campaign.business_id == current_user.business)
        .order_by(Campaign.created_at.desc())
    )
    return [_out(c) for c in result.scalars().all()]


def _out(c: Campaign) -> CampaignOut:
    return CampaignOut(
        id=str(c.id),
        name=c.name,
        audience=_value(c.audience),
        audience_label=_audience_label(c.audience, c.audience_params),
        status=_value(c.status),
        template_name=c.template_name,
        flow_id=str(c.flow_id) if c.flow_id else None,
        category=c.category,
        recipients=c.recipients,
        sent_count=c.sent_count,
        failed_count=c.failed_count,
        skipped_count=c.skipped_count,
        created_at=c.created_at.isoformat(),
        completed_at=c.completed_at.isoformat() if c.completed_at else None,
    )
