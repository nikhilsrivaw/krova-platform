"""
The ledger - what a business is owed, and what it owes.

This is the screen the product exists for. An owner opens Krova to answer one
question they cannot answer today: what has been promised, by whom, and what
is late. Their accounts will tell them weeks from now; the conversations
already know.

Two things make it different from every other number on a dashboard.

Every figure is clickable. `GET /ledger/commitments/{id}` returns the actual
messages the promise was read from. For a product whose whole premise is
telling people things about their money, being able to show the working is the
reason they will believe the number at all.

Nothing uncertain is presented as fact. Commitments the extractor was unsure
about arrive as `unconfirmed` and sit in a separate queue for the owner to
accept or reject. They never inflate a total.
"""

import uuid
from datetime import datetime, timezone
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select

from services.api.dependencies import OwnerOrAdminDep, CurrentUserDep, DbDep
from shared.auth.encryption import decrypt
from shared.channels.whatsapp.client import WhatsAppClient, WhatsAppError
from shared.billing import limits as plan_limits
from shared.db.models import (
    Business,
    Channel,
    ChannelConnection,
    Commitment,
    CommitmentDirection,
    CommitmentKind,
    CommitmentStatus,
    ConnectionStatus,
    Customer,
    CustomerIdentity,
    CustomerIntelligence,
    CustomerTag,
    IdentityKind,
    InstallmentPlan,
    Message,
    TagStatus,
)
from shared.care import ledger_queries
from shared.care.commitment_payments import PaymentError, record_payment
from shared.identity import importer
from shared.reports import tally_export
from shared.team import access
from shared.utils.logging import get_logger

logger = get_logger(__name__)



def _memory_on() -> bool:
    from shared.config.settings import settings

    return settings.customer_memory_ai

router = APIRouter(prefix="/ledger", tags=["ledger"])


class CommitmentOut(BaseModel):
    id: str
    direction: str
    kind: str
    description: str
    amount_paise: int | None
    amount_display: str | None
    # Received so far and still owed - see shared/care/
    # commitment_payments.py. amount_paise stays what was promised.
    amount_received_paise: int = 0
    outstanding_paise: int | None = None
    outstanding_display: str | None = None
    currency: str
    due_at: str | None
    due_at_explicit: bool
    overdue: bool
    status: str
    confidence: float
    source_quote: str | None
    customer_id: str
    customer_name: str | None
    created_at: str


class LedgerSummary(BaseModel):
    owed_to_us_paise: int
    owed_by_us_paise: int
    # Both directions combined. A UI presenting this as receivables should
    # use overdue_they_owe_paise/count instead - see LedgerTotals' own
    # comment in shared/care/ledger_queries.py.
    overdue_count: int
    overdue_paise: int
    overdue_they_owe_count: int
    overdue_they_owe_paise: int
    overdue_we_owe_count: int
    overdue_we_owe_paise: int
    open_count: int
    # Kept separate from every total above: these are guesses awaiting a human,
    # and folding them into a figure would present uncertainty as fact.
    unconfirmed_count: int


class DeliveryPromiseOut(BaseModel):
    commitment_id: str
    customer_name: str
    description: str
    due_at: datetime | None
    overdue: bool
    source_quote: str | None


class MissingAdvanceOut(BaseModel):
    quotation_id: str
    reference: str | None
    customer_name: str
    total_paise: int | None
    won_at: datetime | None


class PriceInconsistencyQuoteOut(BaseModel):
    quotation_id: str
    reference: str | None
    customer_name: str
    unit_price_paise: int


class PriceInconsistencyOut(BaseModel):
    variant_id: str
    variant_title: str | None
    price_tier: str | None
    quotes: list[PriceInconsistencyQuoteOut]


class InstallmentIn(BaseModel):
    amount_paise: int = Field(gt=0)
    due_at: datetime | None = None


class InstallmentPlanIn(BaseModel):
    customer_id: uuid.UUID
    description: str = Field(min_length=1)
    installments: list[InstallmentIn] = Field(min_length=1, max_length=36)


class InstallmentOut(BaseModel):
    commitment_id: str
    installment_number: int | None
    amount_paise: int | None
    due_at: datetime | None
    status: str
    outstanding_paise: int | None


class InstallmentPlanOut(BaseModel):
    plan_id: str
    customer_id: str
    customer_name: str
    description: str
    total_paise: int
    paid_paise: int
    installments: list[InstallmentOut]


class EvidenceMessage(BaseModel):
    id: str
    channel: str
    direction: str
    text: str | None
    occurred_at: str


class CommitmentDetail(CommitmentOut):
    evidence: list[EvidenceMessage]


def _rupees(paise: int | None) -> str | None:
    if paise is None:
        return None
    return f"₹{paise / 100:,.0f}"


def _to_out(c: Commitment, customer_name: str | None, now: datetime) -> CommitmentOut:
    status_value = c.status.value if hasattr(c.status, "value") else str(c.status)
    return CommitmentOut(
        id=str(c.id),
        direction=c.direction.value if hasattr(c.direction, "value") else str(c.direction),
        kind=c.kind.value if hasattr(c.kind, "value") else str(c.kind),
        description=c.description,
        amount_paise=c.amount_paise,
        amount_display=_rupees(c.amount_paise),
        amount_received_paise=c.amount_received_paise or 0,
        outstanding_paise=c.outstanding_paise,
        outstanding_display=_rupees(c.outstanding_paise),
        currency=c.currency,
        due_at=c.due_at.isoformat() if c.due_at else None,
        due_at_explicit=c.due_at_explicit,
        overdue=bool(
            c.due_at and c.due_at < now and status_value == CommitmentStatus.open.value
        ),
        status=status_value,
        confidence=c.confidence,
        source_quote=c.source_quote,
        customer_id=str(c.customer_id),
        customer_name=customer_name,
        created_at=c.created_at.isoformat(),
    )


@router.get("/summary", response_model=LedgerSummary)
async def ledger_summary(current_user: CurrentUserDep, db: DbDep) -> LedgerSummary:
    """
    The position, in one call.

    Only confirmed, open commitments count toward money. An unconfirmed
    extraction is a question, not a receivable.

    Delegates to shared/care/ledger_queries.py rather than querying
    directly - the same numbers this endpoint has always returned, now
    also readable by a non-HTTP caller (the owner voice interface's
    shared/ai/context.py::build_owner()).
    """
    await access.require(db, current_user, "see_money")
    t = await ledger_queries.totals(
        current_user.business, db, only=await access.visible_ids(db, current_user)
    )
    return LedgerSummary(
        owed_to_us_paise=t.owed_to_us_paise,
        owed_by_us_paise=t.owed_by_us_paise,
        overdue_count=t.overdue_count,
        overdue_paise=t.overdue_paise,
        overdue_they_owe_count=t.overdue_they_owe_count,
        overdue_they_owe_paise=t.overdue_they_owe_paise,
        overdue_we_owe_count=t.overdue_we_owe_count,
        overdue_we_owe_paise=t.overdue_we_owe_paise,
        open_count=t.open_count,
        unconfirmed_count=t.unconfirmed_count,
    )


@router.get("/delivery-promises", response_model=list[DeliveryPromiseOut])
async def delivery_promises(current_user: CurrentUserDep, db: DbDep) -> list[DeliveryPromiseOut]:
    """
    What this business promised to deliver, and what's already late - Type
    1 backlog #3. See shared/care/ledger_queries.py::open_delivery_promises.
    """
    rows = await ledger_queries.open_delivery_promises(
        current_user.business, db, only=await access.visible_ids(db, current_user)
    )
    return [
        DeliveryPromiseOut(
            commitment_id=str(r.commitment_id), customer_name=r.customer_name,
            description=r.description, due_at=r.due_at, overdue=r.overdue,
            source_quote=r.source_quote,
        )
        for r in rows
    ]


@router.get("/missing-advances", response_model=list[MissingAdvanceOut])
async def missing_advances(current_user: CurrentUserDep, db: DbDep) -> list[MissingAdvanceOut]:
    """
    Won quotes with no advance/proforma payment on the Ledger yet - Type 1
    backlog #2. See shared/care/ledger_queries.py::quotations_missing_advance.
    Record one against a quote with quotations.py's record-advance endpoint.
    """
    await access.require(db, current_user, "see_money")
    rows = await ledger_queries.quotations_missing_advance(current_user.business, db)
    return [
        MissingAdvanceOut(
            quotation_id=str(r.quotation_id), reference=r.reference,
            customer_name=r.customer_name, total_paise=r.total_paise, won_at=r.won_at,
        )
        for r in rows
    ]


@router.get("/price-inconsistencies", response_model=list[PriceInconsistencyOut])
async def price_inconsistencies(current_user: CurrentUserDep, db: DbDep) -> list[PriceInconsistencyOut]:
    """
    The same product quoted at different prices within the same pricing
    tier - Type 1 backlog #1. See shared/care/ledger_queries.py::
    price_inconsistencies for why this is grouped by (variant, price_tier)
    rather than by variant alone. Set a customer's tier from the CRM page
    first, or every tiered business sees only noise here.
    """
    await access.require(db, current_user, "see_money")
    rows = await ledger_queries.price_inconsistencies(current_user.business, db)
    return [
        PriceInconsistencyOut(
            variant_id=str(r.variant_id), variant_title=r.variant_title, price_tier=r.price_tier,
            quotes=[
                PriceInconsistencyQuoteOut(
                    quotation_id=str(qid), reference=ref, customer_name=name, unit_price_paise=price,
                )
                for qid, ref, name, price in r.quotes
            ],
        )
        for r in rows
    ]


@router.post("/installment-plans", response_model=InstallmentPlanOut)
async def create_installment_plan(
    body: InstallmentPlanIn, current_user: CurrentUserDep, db: DbDep
) -> InstallmentPlanOut:
    """
    Record "₹60,000 in 3 installments" as a real, chased series - Type 2's
    biggest known gap. Each installment is its own ordinary Commitment
    (they_owe/payment) linked by installment_plan_id, in order - see
    InstallmentPlan's own docstring for why. Deliberately manual: amounts
    and dates typed by staff, never guessed at from a total - the same
    "never invent a fact" discipline commitments.py's own extraction
    follows. total_paise is derived as the sum of what was actually typed,
    not a separately-entered number that could drift from it.
    """
    customer = await access.check_id(db, current_user, body.customer_id)
    await access.require(db, current_user, "take_payments")

    total = sum(i.amount_paise for i in body.installments)
    plan = InstallmentPlan(
        business_id=current_user.business, customer_id=customer.id,
        description=body.description, total_paise=total, source_message_ids=[],
    )
    db.add(plan)
    await db.flush()

    installments = []
    for number, item in enumerate(body.installments, start=1):
        c = Commitment(
            business_id=current_user.business,
            customer_id=customer.id,
            installment_plan_id=plan.id,
            installment_number=number,
            direction=CommitmentDirection.they_owe,
            kind=CommitmentKind.payment,
            description=f"{body.description} - installment {number} of {len(body.installments)}",
            amount_paise=item.amount_paise,
            due_at=item.due_at,
            due_at_explicit=item.due_at is not None,
            status=CommitmentStatus.open,
            confidence=1.0,
            source_message_ids=[],
        )
        db.add(c)
        installments.append(c)
    await db.commit()

    return InstallmentPlanOut(
        plan_id=str(plan.id), customer_id=str(customer.id), customer_name=customer.display_name,
        description=plan.description, total_paise=total, paid_paise=0,
        installments=[
            InstallmentOut(
                commitment_id=str(c.id), installment_number=c.installment_number,
                amount_paise=c.amount_paise, due_at=c.due_at, status=c.status.value,
                outstanding_paise=c.outstanding_paise,
            )
            for c in installments
        ],
    )


@router.get("/installment-plans", response_model=list[InstallmentPlanOut])
async def list_installment_plans(
    current_user: CurrentUserDep, db: DbDep, customer_id: uuid.UUID | None = Query(default=None),
) -> list[InstallmentPlanOut]:
    """Every installment plan for this business, or one customer's if filtered."""
    rows = await ledger_queries.installment_plans(
        current_user.business, db, customer_id=customer_id, only=await access.visible_ids(db, current_user)
    )
    return [
        InstallmentPlanOut(
            plan_id=str(r.plan_id), customer_id=str(r.customer_id), customer_name=r.customer_name,
            description=r.description, total_paise=r.total_paise, paid_paise=r.paid_paise,
            installments=[
                InstallmentOut(
                    commitment_id=str(i.commitment_id), installment_number=i.installment_number,
                    amount_paise=i.amount_paise, due_at=i.due_at, status=i.status.value,
                    outstanding_paise=i.outstanding_paise,
                )
                for i in r.installments
            ],
        )
        for r in rows
    ]


@router.get("/commitments", response_model=list[CommitmentOut])
async def list_commitments(
    current_user: CurrentUserDep,
    db: DbDep,
    direction: Literal["we_owe", "they_owe"] | None = None,
    status_filter: Literal["open", "met", "missed", "cancelled", "unconfirmed"] | None = Query(
        default=None, alias="status"
    ),
    overdue_only: bool = False,
    customer_id: uuid.UUID | None = None,
    limit: int = Query(default=50, le=200),
) -> list[CommitmentOut]:
    """
    Promises, most urgent first.

    Ordered by due date with undated ones last: what is late matters more than
    what is recent, which is the opposite of how a message list sorts.
    """
    now = datetime.now(timezone.utc)
    conditions = [Commitment.business_id == current_user.business]

    if direction:
        conditions.append(Commitment.direction == direction)
    if status_filter:
        conditions.append(Commitment.status == status_filter)
    if customer_id:
        conditions.append(Commitment.customer_id == customer_id)
    only = await access.visible_ids(db, current_user)
    if only is not None:
        conditions.append(Commitment.customer_id.in_(only))
    if overdue_only:
        conditions.extend(
            [Commitment.due_at < now, Commitment.status == CommitmentStatus.open]
        )

    result = await db.execute(
        select(Commitment, Customer.display_name)
        .join(Customer, Customer.id == Commitment.customer_id)
        .where(*conditions)
        .order_by(Commitment.due_at.asc().nullslast(), Commitment.created_at.desc())
        .limit(limit)
    )
    return [_to_out(c, name, now) for c, name in result.all()]


@router.get("/commitments/{commitment_id}", response_model=CommitmentDetail)
async def commitment_detail(
    commitment_id: uuid.UUID, current_user: CurrentUserDep, db: DbDep
) -> CommitmentDetail:
    """
    One promise, with the messages it was read from.

    This is the endpoint that makes the number trustworthy: an owner can see
    exactly what was said, by whom, and when. Nobody else in this market can
    show that, because nobody else is reading the conversations.
    """
    commitment = await db.get(Commitment, commitment_id)
    if commitment is None or commitment.business_id != current_user.business:
        # Same response whether it does not exist or belongs to someone else -
        # a 403 here would confirm the id is real.
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Commitment not found"
        )

    customer = await access.check_id(db, current_user, commitment.customer_id)
    evidence_rows = await db.execute(
        select(Message)
        .where(
            Message.id.in_(commitment.source_message_ids),
            Message.business_id == current_user.business,
        )
        .order_by(Message.occurred_at)
    )

    base = _to_out(commitment, customer.display_name if customer else None,
                   datetime.now(timezone.utc))
    return CommitmentDetail(
        **base.model_dump(),
        evidence=[
            EvidenceMessage(
                id=str(m.id),
                channel=m.channel.value if hasattr(m.channel, "value") else str(m.channel),
                direction=(
                    m.direction.value if hasattr(m.direction, "value") else str(m.direction)
                ),
                text=m.content,
                occurred_at=m.occurred_at.isoformat(),
            )
            for m in evidence_rows.scalars().all()
        ],
    )


class ResolveBody(BaseModel):
    outcome: Literal["met", "missed", "cancelled"]


@router.post("/commitments/{commitment_id}/confirm", response_model=CommitmentOut)
async def confirm_commitment(
    commitment_id: uuid.UUID, current_user: CurrentUserDep, db: DbDep
) -> CommitmentOut:
    """
    Accept a commitment the extractor was unsure about.

    Until an owner does this, an uncertain promise counts toward nothing.
    """
    commitment = await _owned(commitment_id, current_user, db)
    commitment.status = CommitmentStatus.open
    commitment.confirmed_by_user_id = current_user.id
    commitment.confidence = 1.0
    customer = await db.get(Customer, commitment.customer_id)
    return _to_out(commitment, customer.display_name if customer else None,
                   datetime.now(timezone.utc))


@router.post("/commitments/{commitment_id}/resolve", response_model=CommitmentOut)
async def resolve_commitment(
    commitment_id: uuid.UUID, body: ResolveBody, current_user: CurrentUserDep, db: DbDep
) -> CommitmentOut:
    """Close a promise: paid, missed, or called off."""
    commitment = await _owned(commitment_id, current_user, db)
    commitment.status = body.outcome
    commitment.resolved_at = datetime.now(timezone.utc)
    commitment.confirmed_by_user_id = current_user.id
    customer = await db.get(Customer, commitment.customer_id)
    return _to_out(commitment, customer.display_name if customer else None,
                   datetime.now(timezone.utc))


class PaymentBody(BaseModel):
    amount_paise: int = Field(gt=0)


@router.post("/commitments/{commitment_id}/payments", response_model=CommitmentOut)
async def record_commitment_payment(
    commitment_id: uuid.UUID, body: PaymentBody, current_user: CurrentUserDep, db: DbDep
) -> CommitmentOut:
    """
    Record money received against an open commitment - all of it or part.
    Closes the commitment as met once the promised amount has arrived. See
    shared/care/commitment_payments.py.
    """
    commitment = await _owned(commitment_id, current_user, db)
    await access.require(db, current_user, "take_payments")
    try:
        closed = record_payment(
            commitment, amount_paise=body.amount_paise, source="manual",
            recorded_by_user_id=current_user.id,
        )
    except PaymentError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    if closed:
        commitment.confirmed_by_user_id = current_user.id
    from shared.payments.links import fire_payment_received

    await fire_payment_received(db, commitment, body.amount_paise)
    customer = await db.get(Customer, commitment.customer_id)
    return _to_out(commitment, customer.display_name if customer else None,
                   datetime.now(timezone.utc))


class RequestPaymentBody(BaseModel):
    # Which approved order-details template to send - explicit, not
    # auto-detected, the same "you choose" discipline campaigns already
    # use for picking a template.
    template_name: str
    template_language: str = "en"


@router.post("/commitments/{commitment_id}/request-payment")
async def request_payment(
    commitment_id: uuid.UUID, body: RequestPaymentBody, current_user: CurrentUserDep, db: DbDep
) -> dict:
    """
    Send a real, Meta-native WhatsApp payment request against an open
    they-owe commitment - not a link Krova generates, a payment button
    inside the chat itself.

    UNVERIFIED AGAINST A LIVE WABA - see WhatsAppClient.send_order_details's
    own docstring. Confirm with a real test send before trusting this
    with a real customer's money.
    """
    commitment = await _owned(commitment_id, current_user, db)
    await access.require(db, current_user, "take_payments")
    if commitment.direction != CommitmentDirection.they_owe:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "Only a commitment where the customer owes you can request payment",
        )
    if commitment.status != CommitmentStatus.open:
        raise HTTPException(
            status.HTTP_409_CONFLICT, f"This commitment is already {commitment.status.value}"
        )
    if not commitment.outstanding_paise:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "Nothing left to request on this commitment"
            if commitment.amount_paise else "This commitment has no amount to request",
        )

    connection = (
        await db.execute(
            select(ChannelConnection).where(
                ChannelConnection.business_id == current_user.business,
                ChannelConnection.channel == Channel.whatsapp,
                ChannelConnection.status == ConnectionStatus.active,
            )
        )
    ).scalars().first()
    if connection is None or not connection.access_token:
        raise HTTPException(status.HTTP_409_CONFLICT, "Connect WhatsApp first")

    payment_configuration_id = (connection.extra or {}).get("payment_configuration_id")
    if not payment_configuration_id:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "Set up WhatsApp Payments on the WhatsApp Hub page first - "
            "Meta hands you a Payment Configuration ID once you add a "
            "payment method on your own Facebook Business Account.",
        )

    phone = (
        await db.execute(
            select(CustomerIdentity.value).where(
                CustomerIdentity.customer_id == commitment.customer_id,
                CustomerIdentity.kind == IdentityKind.phone,
            )
        )
    ).scalars().first()
    if not phone:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY, "This customer has no phone number on file"
        )

    client = WhatsAppClient(decrypt(connection.access_token), connection.external_account_id)
    try:
        result = await client.send_order_details(
            phone,
            body.template_name,
            language=body.template_language,
            # The commitment's own id is the reference_id - the same
            # value the payment-status webhook/lookup will echo back,
            # so a payment can be matched to exactly one promise.
            reference_id=str(commitment.id),
            payment_configuration=payment_configuration_id,
            # What is still owed - after a part-payment, asking for the
            # full original amount would ask for money already received.
            amount_paise=commitment.outstanding_paise,
            description=commitment.description or "Payment due",
        )
    except WhatsAppError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc

    logger.info(
        "payment request sent business=%s commitment=%s message=%s",
        current_user.business, commitment.id, result.external_id,
    )
    return {"sent": True, "message_id": result.external_id}


@router.get("/customers", response_model=list[dict])
async def list_customers(
    current_user: CurrentUserDep, db: DbDep, limit: int = Query(default=50, le=200),
    q: str | None = Query(default=None, max_length=100),
    customer_id: uuid.UUID | None = Query(default=None),
) -> list[dict]:
    """
    Everyone this business talks to, most recent first - with the compressed
    profile the nightly worker already computed, so the list carries a real
    health score and summary rather than the client inventing a placeholder.

    `q` searches every customer by name or phone / handle (not only the most recent page), and `customer_id`
    returns just that one - what the phone app's search and customer screen use. An agent gets only
    the customers they may see (shared/team/access.py).
    """
    query = select(Customer).where(Customer.business_id == current_user.business)
    rule = await access.customer_rule(db, current_user)
    if rule is not None:
        query = query.where(rule)
    if customer_id is not None:
        query = query.where(Customer.id == customer_id)
    if q and q.strip():
        like = f"%{q.strip()}%"
        digits = "".join(ch for ch in q if ch.isdigit())
        matching_ids = select(CustomerIdentity.customer_id).where(
            or_(CustomerIdentity.value.ilike(like), *(
                [CustomerIdentity.value.like(f"%{digits}%")] if len(digits) >= 4 else []
            ))
        )
        query = query.where(or_(Customer.display_name.ilike(like), Customer.id.in_(matching_ids)))
    result = await db.execute(
        query.order_by(Customer.last_contact_at.desc().nullslast()).limit(limit)
    )
    customers = list(result.scalars().all())
    if not customers:
        return []

    ids = [c.id for c in customers]
    allowed = await access.permissions(db, current_user)

    intelligence = dict(
        (row.customer_id, row)
        for row in (
            await db.execute(
                select(CustomerIntelligence).where(CustomerIntelligence.customer_id.in_(ids))
            )
        ).scalars().all()
    )

    tags_by_customer: dict[uuid.UUID, list[str]] = {}
    for customer_id, label in (
        await db.execute(
            select(CustomerTag.customer_id, CustomerTag.label).where(
                CustomerTag.customer_id.in_(ids), CustomerTag.status == TagStatus.confirmed,
            )
        )
    ).all():
        tags_by_customer.setdefault(customer_id, []).append(label)

    # Who pays for whom, both directions, for everyone on this page - named
    # so the CRM can show "Paid by Mrs Sharma" / "Pays for Aarav, Diya"
    # without a lookup per row.
    payer_ids = {c.paid_by_customer_id for c in customers if c.paid_by_customer_id}
    payer_names = dict(
        (
            await db.execute(select(Customer.id, Customer.display_name).where(Customer.id.in_(payer_ids)))
        ).all()
    ) if payer_ids else {}
    pays_for: dict[uuid.UUID, list[dict]] = {}
    for pid, name, payer_id in (
        await db.execute(
            select(Customer.id, Customer.display_name, Customer.paid_by_customer_id).where(
                Customer.paid_by_customer_id.in_(ids)
            )
        )
    ).all():
        pays_for.setdefault(payer_id, []).append({"id": str(pid), "name": name})

    out = []
    for c in customers:
        identities = await db.execute(
            select(CustomerIdentity).where(CustomerIdentity.customer_id == c.id)
        )
        open_count = await db.execute(
            select(func.count(Commitment.id)).where(
                Commitment.customer_id == c.id,
                Commitment.status == CommitmentStatus.open,
            )
        )
        intel = intelligence.get(c.id)
        out.append(
            {
                "id": str(c.id),
                "name": c.display_name,
                "identities": access.identities_out([
                    {
                        "kind": i.kind.value if hasattr(i.kind, "value") else str(i.kind),
                        "value": i.value,
                    }
                    for i in identities.scalars().all()
                ], not allowed["see_phones"]),
                "last_contact_at": (
                    c.last_contact_at.isoformat() if c.last_contact_at else None
                ),
                "open_commitments": int(open_count.scalar_one()),
                "is_private": c.is_private,
                "stage": c.stage,
                "paid_by_customer_id": str(c.paid_by_customer_id) if c.paid_by_customer_id else None,
                "paid_by_name": payer_names.get(c.paid_by_customer_id),
                "pays_for": pays_for.get(c.id, []),
                "deal_value_paise": c.deal_value_paise if allowed["see_money"] else None,
                "tags": tags_by_customer.get(c.id, []),
                "health_score": intel.health_score if intel else None,
                "outstanding_paise": intel.outstanding_paise if intel else 0,
                # The AI's written profile - not shown once CUSTOMER_MEMORY_AI is off (it would only grow stale).
                "summary": intel.summary if intel and _memory_on() else None,
                "preferred_channel": intel.preferred_channel if intel else None,
                "marketing_opt_in": c.marketing_opt_in,
            }
        )
    return out


class ContactImportRow(BaseModel):
    phone: str = Field(min_length=1, max_length=32)
    name: str | None = Field(default=None, max_length=255)


class ContactImportIn(BaseModel):
    # The biggest plan's size; the business's own plan limit is checked in the endpoint.
    contacts: list[ContactImportRow] = Field(min_length=1, max_length=50_000)
    # When a big file is sent in batches: how many rows the whole file has, so the plan's import size
    # is checked against the file and not against one batch.
    total: int | None = Field(default=None, ge=1, le=1_000_000)


class ContactImportRowOut(BaseModel):
    row_number: int
    phone: str
    outcome: str
    reason: str | None
    customer_id: str | None


class ContactImportOut(BaseModel):
    created: int
    already_existed: int
    invalid: int
    rows: list[ContactImportRowOut]


@router.post("/customers/import", response_model=ContactImportOut)
async def import_customers(
    body: ContactImportIn, current_user: OwnerOrAdminDep, db: DbDep
) -> ContactImportOut:
    """
    Seed the customer list from an existing spreadsheet.

    A business switching from another platform, or with a customer base that
    has simply never texted this number, has customers to reach on day one -
    not customers who trickle in over the following weeks as they happen to
    write first. CSV parsing and column mapping happen in the browser; this
    takes the already-structured rows.
    """
    business = await db.get(Business, current_user.business)
    plan = business.plan if business else None
    file_rows = max(body.total or 0, len(body.contacts))
    if plan_limits.limits_for(plan) is None and file_rows > importer.LEGACY_ROWS_PER_IMPORT:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            f"Import up to {importer.LEGACY_ROWS_PER_IMPORT:,} contacts at a time.",
        )
    plan_limits.check_size(plan, "import_rows", "contacts in one import", file_rows)
    rows = [
        importer.ImportRow(row_number=i + 1, phone=c.phone, name=c.name)
        for i, c in enumerate(body.contacts)
    ]
    result = await importer.import_contacts(current_user.business, rows, db)
    return ContactImportOut(
        created=result.created,
        already_existed=result.already_existed,
        invalid=result.invalid,
        rows=[
            ContactImportRowOut(
                row_number=r.row_number, phone=r.phone, outcome=r.outcome,
                reason=r.reason, customer_id=r.customer_id,
            )
            for r in result.rows
        ],
    )


@router.get("/export/tally")
async def export_tally_receipts(
    current_user: OwnerOrAdminDep,
    db: DbDep,
    date_from: datetime | None = Query(default=None, alias="from"),
    date_to: datetime | None = Query(default=None, alias="to"),
) -> Response:
    """
    Settled payments as a Tally-importable Receipt Voucher XML file, for
    handing to a CA. Scope is deliberately narrow - see
    shared/reports/tally_export.py's own docstring for why this covers
    payments received only, not outstanding balances or expenses.

    Import the downloaded file into Tally once per date range - re-importing
    the same range creates duplicate vouchers, Tally has no dedupe for this.
    """
    conditions = [
        Commitment.business_id == current_user.business,
        Commitment.kind == CommitmentKind.payment,
        Commitment.direction == CommitmentDirection.they_owe,
        Commitment.status == CommitmentStatus.met,
    ]
    if date_from:
        conditions.append(Commitment.resolved_at >= date_from)
    if date_to:
        conditions.append(Commitment.resolved_at <= date_to)

    rows = (
        await db.execute(
            select(Commitment).where(*conditions).order_by(Commitment.resolved_at.asc())
        )
    ).scalars().all()
    if not rows:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No settled payments in this range")

    customer_ids = {c.customer_id for c in rows}
    customer_rows = (
        await db.execute(select(Customer).where(Customer.id.in_(customer_ids)))
    ).scalars().all()
    customers = {c.id: c for c in customer_rows}

    xml_bytes = tally_export.build_tally_receipts_xml(list(rows), customers)
    return Response(
        content=xml_bytes,
        media_type="application/xml",
        headers={"Content-Disposition": "attachment; filename=krova_tally_receipts.xml"},
    )


async def _owned(commitment_id: uuid.UUID, current_user, db: DbDep) -> Commitment:
    commitment = await db.get(Commitment, commitment_id)
    if commitment is None or commitment.business_id != current_user.business:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Commitment not found"
        )
    await access.check_id(db, current_user, commitment.customer_id)
    return commitment
