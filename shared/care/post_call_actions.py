"""
The trigger-to-action bridge - interprets PostCallActionRule rows.

No rules engine, or anything like it, exists anywhere else in this
codebase - every other conditional action here is a hardcoded Python
function wired as one fixed scheduler job (cod_call_failsafe.py's
WhatsApp-unanswered -> call -> escalate chain is the closest analog).
This is genuinely new infrastructure: a business picks a trigger and an
action themselves, rather than a developer hardcoding the pairing.

Named and tabled for its original scope (started as the voice-to-action
bridge, "when a call ends this way, do that") but the mechanism was
already generic - trigger_type is an arbitrary string, never FK-
constrained to call.* specifically. Now called from every place a
WebhookEventType already fires with a resolvable customer (ingest.py's
message.received, booking.py's appointment events, the flow-completion
path in webhooks.py, ...), not only the two call-outcome hook points.
The table keeps its original name (shared/db/models/integrations.py's
PostCallActionRule) rather than a rename migration for a naming-only
gain - see services/api/routers/post_call_rules.py's own _VALID_TRIGGERS
for the current, cross-channel list.

A rule can hold several ordered AutomationStep rows (see that model's own
docstring) - each with its own optional condition and optional delay, no
branching between them (a condition gates one step, it never halts the
ones after it). A business-configurable visual canvas UI is a later round
(Nikhil's own direction); this stays a step list, deliberately not an
open-ended action language (arbitrary webhooks, arbitrary email
templates). Adding a new action type is a new `if` in _run_step_action,
not a schema change - action_config is already free-form JSON per step.
"""

import re
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db.models import (
    AutomationRuleCustomer,
    AutomationRunLog,
    AutomationStep,
    AutomationStepRun,
    Business,
    Customer,
    Direction,
    Message,
    PostCallActionRule,
)
from shared.utils.logging import get_logger

logger = get_logger(__name__)

# The real, honest fields available to a condition for each trigger_type -
# built from what that trigger's own dispatch site already has in hand
# (see apply_rules' own callers), never an open query language over
# arbitrary columns. The API layer (services/api/routers/post_call_rules.py)
# validates a condition's `field` against this same allowlist per
# trigger_type, so a rule can never be saved referencing data that trigger
# will never actually carry.
CONDITION_FIELDS: dict[str, tuple[str, ...]] = {
    # "number" is the id of the business's voice number the call was on (Voice page: each number its own job).
    "call.completed": ("duration_seconds", "outcome", "sentiment", "escalated", "topic", "requested_service", "number"),
    "call.voicemail": ("campaign_objective", "number"),
    "call.no_answer": ("campaign_objective", "number"),
    "message.received": ("text",),
    "comment.received": ("text",),
    "story_reply.received": ("text",),
    "flow.completed": ("flow_id",),
    "appointment.booked": ("starts_at", "intake_channel"),
    "appointment.cancelled": ("starts_at", "intake_channel", "reason"),
    "appointment.rescheduled": ("starts_at", "intake_channel"),
    # category deliberately NOT a condition field here - it's stamped by a
    # cold-path sweep (shared/care/escalation_failsafe.py::
    # categorize_new_escalations) AFTER notify_escalation()'s own
    # real-time apply_rules() call already fired with context={"reason":
    # reason} - category is never actually in scope at dispatch time, so
    # a condition on it could never match anything. Exposed for display
    # (the /escalations card badge) and, once true dispatch-time timing
    # allows it, a real future condition field - not this round.
    "escalation.raised": ("reason",),
    # source is the lead platform's own key ("justdial", "indiamart",
    # "magicbricks", "99acres", "housing", "generic"/"other", "email") -
    # see shared/leads/platforms.py and services/api/routers/leads_import.py
    # for where each value actually comes from.
    "lead.received": ("source", "name", "query"),
    "queue_token.issued": ("shift", "queue_number"),
    "competitor.mentioned": ("severity", "title", "body"),
    "churn_risk.detected": ("severity", "title", "body"),
    "demo.requested": ("severity", "title", "body"),
    "pricing_question.asked": ("severity", "title", "body"),
    "bug.detected": ("severity", "title", "body"),
    "feature_request.detected": ("severity", "title", "body"),
    "complaint.detected": ("severity", "title", "body"),
    "praise.detected": ("severity", "title", "body"),
    "overdue_followup.detected": ("severity", "title", "body"),
    "report_not_collected.detected": ("severity", "title", "body"),
    "overdue_refund.detected": ("severity", "title", "body"),
    "callback_overdue.detected": ("severity", "title", "body"),
    "intent_leakage.detected": ("severity", "title", "body"),
    "rto_risk.detected": ("severity", "title", "body"),
    "claim.status_changed": ("severity", "title", "body"),
    # The time-based triggers (shared/care/date_triggers.py). These are
    # the ones a condition is genuinely *required* on to be useful - every
    # other trigger here is already specific ("a complaint was detected"),
    # while "a commitment is due" fires for every open commitment every
    # day. days_until / days_overdue / days_open with the numeric
    # operators that already exist is how a business sets its own timing
    # instead of inheriting ours. `kind` and `direction` are the
    # Commitment enums' own string values (payment/delivery/callback/...,
    # we_owe/they_owe), so "chase only money customers owe me" is
    # two conditions on two steps, not a feature we have to build.
    # amount_outstanding_paise is what is still owed after any part-
    # payment, so "chase only if more than ₹500 is left" is a condition.
    "commitment.due_soon": (
        "days_until", "kind", "direction", "amount_paise", "amount_outstanding_paise", "description",
    ),
    "commitment.overdue": (
        "days_overdue", "kind", "direction", "amount_paise", "amount_outstanding_paise", "description",
    ),
    "quotation.aging": ("days_open", "status", "amount_paise", "reference"),
    # minutes_waiting is how long the customer's latest message has gone unanswered;
    # assigned is whether a team member owns the chat.
    "reply.overdue": ("minutes_waiting", "assigned"),
    # digit is the key pressed ("0"-"9"), key_name the name the owner gave it, action
    # what it does (transfer / say / ai).
    "keypad.pressed": ("digit", "key_name", "action"),
    # days_since_customer_message counts only what the CUSTOMER sent -
    # Customer.last_contact_at is not used because it also moves when the
    # business messages them, so a reminder nobody answered would make a
    # silent customer look active. days_since_last_visit is None for a
    # customer with no past booking, and a numeric condition on None
    # fails closed (OPERATORS), so "no visit in 14 days" never fires for
    # someone who never booked at all. has_upcoming_visit lets a rule skip
    # anyone who already has a booking coming. stage is the business's
    # own pipeline word, so "only members, not leads" is a condition.
    # None is a real value here - a customer with no stage yet, or one
    # whose stage was cleared - so "to_stage equals Joined" and
    # "from_stage equals Lead" both behave as a business would expect.
    "customer.stage_changed": ("from_stage", "to_stage"),
    # label is the business's own name for the date ("Renewal"); days_until
    # is negative once the date has passed (-1 = yesterday), so "the day
    # after the AMC expired" is `days_until equals -1`. {{date}} renders
    # the date itself in a message ("30 Oct").
    "customer.date_approaching": ("label", "days_until", "date", "note"),
    "customer.inactive": (
        "days_since_customer_message", "days_since_any_message",
        "days_since_last_visit", "has_upcoming_visit", "stage",
    ),
    # What happened after a booking, an order or a bill - the outcome events (fire_safely callers).
    # visit_number is how many visits this customer has now had, this one included, so "their first
    # visit" is `visit_number equals 1`; no_show_count the same for missed bookings.
    "appointment.visited": ("starts_at", "intake_channel", "provider", "visit_number"),
    "appointment.no_show": ("starts_at", "intake_channel", "provider", "no_show_count"),
    "queue_token.done": ("shift", "queue_number", "visit_number"),
    "queue_token.skipped": ("shift", "queue_number"),
    # status / previous_status are OrderStatus values (paid, fulfilled, delivered, cancelled, ...).
    "order.status_changed": ("status", "previous_status", "order_number", "total_paise", "is_cod"),
    # Money arrived against something the customer owed - a payment link paid or a receipt recorded.
    "payment.received": ("amount_paise", "amount_outstanding_paise", "fully_paid", "description"),
    # escalation_rate.detected / account_health.detected deliberately
    # absent - business-level Insight kinds with no customer_id, so they
    # never reach apply_rules at all (see shared/care/signal_dispatch.py).
    # A condition field here would gate a step that can never run.
}

# Usable on every trigger: when it is happening, in the business's own time - so "only after 8 pm" or "only on
# Sunday" (an away message, a weekend rule) is a condition, not a feature. weekday is the lowercase English name.
TIME_FIELDS = ("hour_of_day", "weekday")
_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


def time_context(business: Business, now: datetime) -> dict:
    local = now.astimezone(_tz(business))
    return {"hour_of_day": local.hour, "weekday": _WEEKDAYS[local.weekday()]}


def fields_for(trigger_type: str) -> tuple[str, ...]:
    """Every condition field a rule on this trigger may use."""
    return tuple(CONDITION_FIELDS.get(trigger_type, ())) + TIME_FIELDS


# Deliberately this short list, not an expression language - a condition is
# {"field": ..., "operator": ..., "value": ...}, one comparison, no AND/OR
# grouping. Research into how Zapier/n8n/Make model this found real SMB
# usage rarely goes past a single filter condition; nested boolean groups
# are the exception, not the common case, and can be added later against
# real demand rather than guessed at now.
# Public - services/api/routers/post_call_rules.py validates a new
# condition's operator against this same set before it's ever saved.
OPERATORS = {
    "equals": lambda a, b: a == b,
    "not_equals": lambda a, b: a != b,
    "contains": lambda a, b: isinstance(a, str) and isinstance(b, str) and b.lower() in a.lower(),
    "greater_than": lambda a, b: a is not None and a > b,
    "less_than": lambda a, b: a is not None and a < b,
    "greater_than_or_equal": lambda a, b: a is not None and a >= b,
    "less_than_or_equal": lambda a, b: a is not None and a <= b,
}


# A ceiling, not a discovered limit - enough for "days_until equals 3 and
# kind equals payment and direction equals they_owe and amount over X"
# with room to spare. Past this a rule is usually two rules pretending to
# be one. The API validates against it (post_call_rules.py).
MAX_CONDITIONS_PER_STEP = 5


def normalize_conditions(condition: dict | list | None) -> list[dict]:
    """
    Every stored shape of a step's condition, as a plain list.

    None/empty -> [] (always runs). A bare {"field", ...} dict -> [dict] -
    the only shape that existed before a step could hold more than one,
    and still what an AutomationStepRun queued before this change carries
    in its snapshot. A list -> itself. So old rules, old queued chains and
    new rules all run through the one evaluator below with no migration.
    """
    if not condition:
        return []
    if isinstance(condition, dict):
        return [condition]
    return [c for c in condition if isinstance(c, dict)]


def _evaluate_one(condition: dict, context: dict) -> tuple[bool, str | None]:
    field = condition.get("field")
    operator = condition.get("operator")
    value = condition.get("value")
    if field not in context:
        logger.warning(
            "condition field %r not available in this trigger's context %r - skipping step",
            field, sorted(context.keys()),
        )
        return False, (
            f"{field!r} was not available on this trigger "
            f"(it carries: {', '.join(sorted(context.keys())) or 'nothing'})"
        )
    op_fn = OPERATORS.get(operator or "")
    if op_fn is None:
        logger.warning("unknown condition operator %r - skipping step", operator)
        return False, f"unknown operator {operator!r}"
    try:
        held = bool(op_fn(context[field], value))
    except TypeError:
        logger.warning(
            "condition %r could not be evaluated against %r - skipping step", condition, context.get(field),
        )
        return False, f"{field} could not be compared to {value!r} (actual: {context.get(field)!r})"
    if held:
        return True, None
    return False, f"{field} {operator} {value!r} - actual value was {context[field]!r}"


def _evaluate_condition(condition: dict | list | None, context: dict) -> tuple[bool, str | None]:
    """
    Whether a step's conditions ALL hold against this trigger's real
    context, and - when they don't - a plain sentence saying which one
    failed and why, in the business's own terms.

    No conditions always holds, preserving the original unconditional
    behaviour. A condition naming a field that isn't actually in
    `context`, or an operator this codebase doesn't know, fails closed
    (the step is skipped, logged) rather than running on data that was
    never really checked - the same "never silently do more than was
    verified" instinct as the agent's own escalate-rather-than-guess rule.

    Stops at the first failure and names it. With several conditions the
    owner needs to know *which* one blocked the step, not merely that one
    did - "2 of 3 conditions failed" answers nothing. The reason string
    feeds AutomationRunLog.detail and the builder's own test panel.
    """
    conditions = normalize_conditions(condition)
    for i, one in enumerate(conditions):
        held, reason = _evaluate_one(one, context)
        if not held:
            if len(conditions) > 1:
                reason = f"condition {i + 1} of {len(conditions)}: {reason}"
            return False, reason
    return True, None


def _snapshot_step(step: AutomationStep) -> dict:
    """The plain-dict shape a chain is built from and resumed from - see
    AutomationStepRun.remaining_steps' own docstring for why a resumed
    chain never re-reads the live AutomationStep rows."""
    return {
        "position": step.position,
        "action_type": step.action_type,
        "action_config": step.action_config or {},
        "condition": step.condition,
        "delay_seconds": step.delay_seconds,
    }


async def fire_safely(
    db: AsyncSession, *, business_id: uuid.UUID, trigger_type: str, customer_id: uuid.UUID | None,
    channel: str | None = None, context: dict | None = None,
) -> None:
    """apply_rules for an outcome event (a visit marked, an order moved, money received): whatever the rules do,
    the thing that already happened stands, so a failure is logged and never raised."""
    try:
        await apply_rules(
            db, business_id=business_id, trigger_type=trigger_type, customer_id=customer_id,
            channel=channel, context=context or {},
        )
    except Exception:
        logger.exception("automations failed trigger=%s business=%s customer=%s", trigger_type, business_id, customer_id)


# ── "stop if they replied / booked / paid" ────────────────────────────────
# A step's action_config["stop_if"] holds a comma list of these. When the chain reaches that step after a wait, and
# the customer has done any of them since the rule started, that step and every step after it are dropped - the
# way a lead cadence stops once the person answers (Follow Up Boss, HubSpot sequences). A step with no wait before
# it has nothing to check against, so it always runs. See docs/new/automation-needs-research.md (G2).
STOP_KINDS = ("replied", "booked", "paid")


def stop_kinds(config: dict | None) -> list[str]:
    raw = (config or {}).get("stop_if") or ""
    return [k.strip() for k in str(raw).split(",") if k.strip()]


async def progress_since(db: AsyncSession, customer_id: uuid.UUID, since: datetime, kinds: list[str]) -> str | None:
    """Which of `kinds` the customer has done since `since`, as a sentence for the log; None if none."""
    from shared.db.models import (
        Appointment, AppointmentStatus, Commitment, CommitmentDirection, CommitmentKind, CommitmentStatus,
        PaymentLink, QueueEntry, QueueStatus,
    )

    if "replied" in kinds:
        hit = (await db.execute(
            select(Message.id).where(
                Message.customer_id == customer_id, Message.direction == Direction.inbound, Message.occurred_at > since,
            ).limit(1)
        )).first()
        if hit:
            return "the customer replied"
    if "booked" in kinds:
        hit = (await db.execute(
            select(Appointment.id).where(
                Appointment.customer_id == customer_id, Appointment.created_at > since,
                Appointment.status != AppointmentStatus.cancelled,
            ).limit(1)
        )).first() or (await db.execute(
            select(QueueEntry.id).where(
                QueueEntry.customer_id == customer_id, QueueEntry.created_at > since,
                QueueEntry.status != QueueStatus.cancelled,
            ).limit(1)
        )).first()
        if hit:
            return "the customer booked"
    if "paid" in kinds:
        hit = (await db.execute(
            select(PaymentLink.id).join(Commitment, Commitment.id == PaymentLink.commitment_id).where(
                Commitment.customer_id == customer_id, PaymentLink.paid_at > since,
            ).limit(1)
        )).first() or (await db.execute(
            select(Commitment.id).where(
                Commitment.customer_id == customer_id, Commitment.kind == CommitmentKind.payment,
                Commitment.direction == CommitmentDirection.they_owe, Commitment.status == CommitmentStatus.met,
                Commitment.resolved_at > since,
            ).limit(1)
        )).first()
        if hit:
            return "the customer paid"
    return None


async def _stopped(db: AsyncSession, step: dict, customer_id: uuid.UUID, context: dict) -> str | None:
    kinds = stop_kinds(step.get("action_config"))
    started = context.get("_started_at")
    if not kinds or not started:
        return None
    try:
        since = datetime.fromisoformat(started)
    except ValueError:
        return None
    return await progress_since(db, customer_id, since, kinds)


# ── quiet hours and a daily cap per customer ──────────────────────────────
# Business.settings["automation_limits"]. Applies only to steps that reach the customer (not INTERNAL_ACTIONS), and
# never while the customer is in a live conversation (wrote in the last hour) - a reply to someone who just messaged
# at 10pm is service, not a nudge. A step that lands in quiet hours waits for them to end; one over the day's cap is
# skipped and logged. See docs/new/automation-needs-research.md (G3).
DEFAULT_LIMITS = {"quiet_hours": True, "quiet_start": 21, "quiet_end": 9, "daily_limit": 2}
_ACTIVE_WINDOW = timedelta(hours=1)


def sending_limits(business: Business) -> dict:
    saved = ((business.settings or {}).get("automation_limits") or {})
    return {**DEFAULT_LIMITS, **{k: v for k, v in saved.items() if k in DEFAULT_LIMITS}}


def _tz(business: Business):
    from zoneinfo import ZoneInfo

    try:
        return ZoneInfo(business.timezone or "Asia/Kolkata")
    except Exception:
        return ZoneInfo("Asia/Kolkata")


def quiet_until(limits: dict, local_now: datetime) -> datetime | None:
    """When the quiet hours covering `local_now` end (local time), or None if it is not quiet. Pure."""
    if not limits.get("quiet_hours"):
        return None
    start, end = int(limits["quiet_start"]) % 24, int(limits["quiet_end"]) % 24
    if start == end:
        return None
    h = local_now.hour
    quiet = (h >= start or h < end) if start > end else (start <= h < end)
    if not quiet:
        return None
    until = local_now.replace(hour=end, minute=0, second=0, microsecond=0)
    if until <= local_now:
        until += timedelta(days=1)
    return until


async def _send_gate(
    db: AsyncSession, business: Business, customer_id: uuid.UUID, action_type: str, now: datetime,
) -> tuple[str, object] | None:
    """None = send now; ("hold", utc_datetime) = wait for quiet hours to end; ("skip", reason) = over today's cap."""
    if action_type in INTERNAL_ACTIONS:
        return None
    active = (await db.execute(
        select(Message.id).where(
            Message.customer_id == customer_id, Message.direction == Direction.inbound,
            Message.occurred_at > now - _ACTIVE_WINDOW,
        ).limit(1)
    )).first()
    if active:
        return None
    limits = sending_limits(business)
    local_now = now.astimezone(_tz(business))
    until = quiet_until(limits, local_now)
    if until is not None:
        return ("hold", until.astimezone(timezone.utc))
    cap = int(limits.get("daily_limit") or 0)
    if cap > 0:
        day_start = local_now.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
        sent = len((await db.execute(
            select(AutomationRunLog.id).where(
                AutomationRunLog.customer_id == customer_id, AutomationRunLog.status == "ran",
                AutomationRunLog.action_type.not_in(INTERNAL_ACTIONS), AutomationRunLog.created_at >= day_start,
            )
        )).all())
        if sent >= cap:
            return ("skip", f"already sent {sent} automated message{'s' if sent != 1 else ''} to this customer today (limit {cap})")
    return None


def _held_detail(business: Business, until_utc: datetime) -> str:
    return "held for quiet hours until " + until_utc.astimezone(_tz(business)).strftime("%I:%M %p").lstrip("0")


async def ensure_default_lead_automation(db: AsyncSession, business_id: uuid.UUID) -> None:
    """
    The first time a business connects any lead source, give it one rule for
    free instead of a silent gap: notify the team, send the lead a WhatsApp
    acknowledgement, and call them - all three, immediately, no human review.

    Why all three rather than the single notify-only step this used to seed:
    speed-to-lead research is consistent that minutes matter (a lead called
    within 5 minutes converts far better than one called in hours), and
    WhatsApp read rates (92-97%) beat a cold call's pickup rate (~40%) - so
    reaching for both channels at once, the moment a lead arrives, is the
    actual point of building this rather than a feature nobody's business
    ever turns on. This is a real behaviour change from "visibility" to
    "autonomous outreach" - it is why it stays fully visible and editable on
    the Automations page (delete a step, turn the rule off, or change its
    wording there), never a hidden background job.

    What actually fires depends on what the business has already connected,
    same as every other automation step - nothing here is new leniency:
    - create_escalation_task always runs (no prerequisite beyond a customer).
    - whatsapp_followup needs the post_call_followup WhatsApp template
      approved in Meta's WhatsApp Manager (shared/scheduling/notify.py) -
      silently skipped and logged otherwise, same as any other rule.
    - place_call needs a connected, KYC-approved voice number - skipped and
      logged otherwise. Real cost applies per call once it is connected;
      this is not gated on the number-series/DND checks call_campaigns.py's
      bulk-send path enforces, because this is one adhoc call per lead, the
      same mechanism commitment_deadline_calls.py's reminder calls already
      use unconditionally.

    Idempotent and silent: called from every lead-source "generate a URL/
    address" endpoint, so it does nothing once a lead.received rule already
    exists for this business - whether that's this seeded one, left alone, or
    one the business edited, replaced, or deactivated itself. Never touches
    an existing row.
    """
    existing = (
        await db.execute(
            select(PostCallActionRule).where(
                PostCallActionRule.business_id == business_id,
                PostCallActionRule.trigger_type == "lead.received",
            )
        )
    ).scalars().first()
    if existing is not None:
        return

    escalation_reason = "A new lead came in - see the Leads page for who and from where."
    whatsapp_message = "Thanks for your enquiry! Our team will call you shortly to help."
    call_reason = "Follow up on a new lead"

    rule = PostCallActionRule(
        business_id=business_id,
        name="Reach out to every new lead automatically",
        trigger_type="lead.received",
        channel=None,
        # Mirror of step 0 - these two columns are NOT NULL and nothing else
        # reads them (see this module's own docstring).
        action_type="create_escalation_task",
        action_config={"reason": escalation_reason},
        is_active=True,
    )
    db.add(rule)
    await db.flush()

    steps = [
        AutomationStep(
            rule_id=rule.id, position=0, action_type="create_escalation_task",
            action_config={"reason": escalation_reason},
        ),
        AutomationStep(
            rule_id=rule.id, position=1, action_type="whatsapp_followup",
            action_config={"message": whatsapp_message},
        ),
        AutomationStep(
            rule_id=rule.id, position=2, action_type="place_call",
            action_config={"reason": call_reason},
        ),
    ]
    for step in steps:
        db.add(step)
    await db.flush()


async def apply_rules(
    db: AsyncSession, *, business_id: uuid.UUID, trigger_type: str, customer_id: uuid.UUID | None,
    call_id: uuid.UUID | None = None, channel: str | None = None, context: dict | None = None,
    log_skips: bool = True,
) -> int:
    """
    Run every active rule matching this trigger for this business. Returns
    how many actions ran synchronously (a step queued for later via a
    delay is not counted here - see run_due_steps).

    `channel` is which real channel this trigger fired from (voice,
    whatsapp, instagram, email, web) - every dispatch site now has a real
    value to pass, since it always knows. A rule with no `channel` set
    fires regardless (today's original, unfiltered behaviour); a rule that
    picked a specific channel is skipped when this trigger came from
    somewhere else. Without this, message.received - which fires
    identically for a WhatsApp message, an Instagram DM, and every single
    utterance on a live voice call - could fire a WhatsApp-authored rule
    mid-phone-call.

    `context` is this trigger's own real data, keyed to match
    CONDITION_FIELDS[trigger_type] - what a step's condition is actually
    checked against. None (the default) means no dispatch site has wired
    one yet for this trigger_type; every step's condition then simply
    fails closed (see _condition_holds), same as a step whose condition
    names a field genuinely missing from what was passed.

    `log_skips=False` stops a step whose condition didn't hold from being
    written to AutomationRunLog. Only the daily time-based sweep
    (date_triggers.py) passes it: it fires every rule for every open
    commitment and every quiet customer, every day, and for all but one of
    those days the condition is *supposed* to fail. Logging each of those
    as "skipped" would bury the handful of real runs under thousands of
    non-events, which defeats the whole point of the log. For an event
    trigger a skip is real information ("a complaint came in, and your
    condition didn't match it"), so it stays logged there.

    Runs each rule's steps in position order via _run_chain - a rule can
    hold more than one step, each independently gated by its own
    condition and delay (no branching, no step depends on a previous
    step's outcome - see shared/db/models/integrations.py::AutomationStep's
    own docstring for why that's deliberate, not a gap).
    """
    if customer_id is None:
        # Every action type today needs a customer (a WhatsApp send, an
        # Escalation row tied to who the call was about) - nothing to do
        # for a call with no resolved customer at all.
        return 0

    result = await db.execute(
        select(PostCallActionRule).where(
            PostCallActionRule.business_id == business_id,
            PostCallActionRule.trigger_type == trigger_type,
            PostCallActionRule.is_active.is_(True),
        )
    )
    rules = [
        r for r in result.scalars().all()
        if not r.channel or r.channel == channel
    ]
    if not rules:
        return 0

    customer = await db.get(Customer, customer_id)
    if customer is None:
        return 0

    business = await db.get(Business, business_id)
    if business is None:
        return 0

    now = datetime.now(timezone.utc)
    context = {**(context or {}), **time_context(business, now)}

    steps_by_rule: dict[uuid.UUID, list[dict]] = {}
    steps_result = await db.execute(
        select(AutomationStep)
        .where(AutomationStep.rule_id.in_([r.id for r in rules]))
        .order_by(AutomationStep.position)
    )
    for step in steps_result.scalars().all():
        steps_by_rule.setdefault(step.rule_id, []).append(_snapshot_step(step))

    ran = 0
    for rule in rules:
        steps = steps_by_rule.get(rule.id, [])
        if not steps:
            continue
        marker = None
        if rule.reentry_days is not None:
            marker = (await db.execute(
                select(AutomationRuleCustomer).where(
                    AutomationRuleCustomer.rule_id == rule.id, AutomationRuleCustomer.customer_id == customer_id,
                )
            )).scalar_one_or_none()
            if marker is not None and not reentry_allowed(rule.reentry_days, marker.last_started_at, now):
                if log_skips:
                    _log_run(
                        db, rule_id=rule.id, business_id=business_id, customer_id=customer_id,
                        trigger_type=trigger_type, position=steps[0].get("position", 0),
                        action_type=steps[0]["action_type"], status="skipped",
                        detail=_reentry_detail(rule.reentry_days, marker.last_started_at), context=context,
                    )
                continue
        acted: list[bool] = []
        ran += await _run_chain(
            db, business=business, customer=customer, business_id=business_id, customer_id=customer_id,
            call_id=call_id, channel=channel, trigger_type=trigger_type, context=context,
            rule_id=rule.id, steps=steps, start_index=0, log_ref=str(rule.id),
            log_skips=log_skips, acted=acted,
        )
        if rule.reentry_days is not None and acted:
            if marker is None:
                db.add(AutomationRuleCustomer(rule_id=rule.id, customer_id=customer_id, last_started_at=now, times=1))
            else:
                marker.last_started_at, marker.times = now, (marker.times or 0) + 1

    return ran


def reentry_allowed(reentry_days: int | None, last_started_at: datetime | None, now: datetime) -> bool:
    """May the rule start again for this customer? None = always; 0 = only the first time; N = N days on. Pure."""
    if reentry_days is None or last_started_at is None:
        return True
    if reentry_days == 0:
        return False
    if last_started_at.tzinfo is None:
        last_started_at = last_started_at.replace(tzinfo=timezone.utc)
    return now - last_started_at >= timedelta(days=reentry_days)


def _reentry_detail(reentry_days: int, last: datetime) -> str:
    when = last.strftime("%d %b").lstrip("0")
    if reentry_days == 0:
        return f"already ran for this customer on {when} (set to run once per customer)"
    return f"already ran for this customer on {when} (at most once every {reentry_days} days)"


async def _run_chain(
    db: AsyncSession, *, business: Business, customer: Customer, business_id: uuid.UUID, customer_id: uuid.UUID,
    call_id: uuid.UUID | None, channel: str | None, trigger_type: str, context: dict,
    rule_id: uuid.UUID, steps: list[dict], start_index: int, log_ref: str,
    log_skips: bool = True, acted: list[bool] | None = None,
) -> int:
    """
    Runs a rule's steps starting at steps[start_index], in position order,
    until either the chain runs out or a step with its own delay pauses it
    - queuing an AutomationStepRun that resumes exactly here once that
    delay elapses (see run_due_steps). A step whose condition doesn't hold
    is skipped, not treated as ending the chain - the rest still runs, per
    this engine's own no-branching design (a condition gates one step, it
    never halts the ones after it).

    Returns how many actions actually ran synchronously in this call.
    """
    ran = 0
    for i in range(start_index, len(steps)):
        step = steps[i]
        # A step snapshotted before AutomationStep.position was carried
        # through (an AutomationStepRun queued by an older build) falls
        # back to its index in the chain - close enough to line the log
        # row up with the builder, and never a reason to drop the log.
        position = step.get("position", i)
        held, reason = _evaluate_condition(step["condition"], context)
        if not held:
            if not log_skips:
                continue
            _log_run(
                db, rule_id=rule_id, business_id=business_id, customer_id=customer_id,
                trigger_type=trigger_type, position=position, action_type=step["action_type"],
                status="skipped", detail=f"condition not met: {reason}", context=context,
            )
            continue

        if step["delay_seconds"]:
            # remaining_steps starts at this step (not i+1) - it's the one
            # whose delay just got queued, and run_due_steps runs it first
            # (unconditionally - its condition already passed, right above)
            # before resuming the chain at i+1 with its own fresh checks.
            # _started_at rides along so a later "stop if they replied" knows since when.
            context = {**context, "_started_at": context.get("_started_at") or datetime.now(timezone.utc).isoformat()}
            db.add(AutomationStepRun(
                rule_id=rule_id, business_id=business_id, customer_id=customer_id,
                call_id=call_id, channel=channel, trigger_type=trigger_type, context=context,
                remaining_steps=steps[i:],
                due_at=datetime.now(timezone.utc) + timedelta(seconds=step["delay_seconds"]),
            ))
            _log_run(
                db, rule_id=rule_id, business_id=business_id, customer_id=customer_id,
                trigger_type=trigger_type, position=position, action_type=step["action_type"],
                status="queued", detail=_describe_delay(step["delay_seconds"]), context=context,
            )
            if acted is not None:
                acted.append(True)
            return ran

        stopped = await _stopped(db, step, customer_id, context)
        if stopped:
            _log_run(
                db, rule_id=rule_id, business_id=business_id, customer_id=customer_id,
                trigger_type=trigger_type, position=position, action_type=step["action_type"],
                status="skipped", detail=f"stopped here: {stopped}", context=context,
            )
            return ran

        gate = await _send_gate(db, business, customer_id, step["action_type"], datetime.now(timezone.utc))
        if gate and gate[0] == "hold":
            db.add(AutomationStepRun(
                rule_id=rule_id, business_id=business_id, customer_id=customer_id,
                call_id=call_id, channel=channel, trigger_type=trigger_type,
                context={**context, "_started_at": context.get("_started_at") or datetime.now(timezone.utc).isoformat()},
                remaining_steps=steps[i:], due_at=gate[1],
            ))
            _log_run(
                db, rule_id=rule_id, business_id=business_id, customer_id=customer_id,
                trigger_type=trigger_type, position=position, action_type=step["action_type"],
                status="queued", detail=_held_detail(business, gate[1]), context=context,
            )
            if acted is not None:
                acted.append(True)
            return ran
        if gate and gate[0] == "skip":
            _log_run(
                db, rule_id=rule_id, business_id=business_id, customer_id=customer_id,
                trigger_type=trigger_type, position=position, action_type=step["action_type"],
                status="skipped", detail=str(gate[1]), context=context,
            )
            continue

        try:
            did = await _run_step_action(
                db, business=business, customer=customer, business_id=business_id, customer_id=customer_id,
                call_id=call_id, channel=channel, trigger_type=trigger_type, context=context,
                action_type=step["action_type"], action_config=step["action_config"],
                log_ref=f"{log_ref}[{i}]",
            )
        except NoRecipient as exc:
            _log_run(
                db, rule_id=rule_id, business_id=business_id, customer_id=customer_id,
                trigger_type=trigger_type, position=position, action_type=step["action_type"],
                status="no_action", detail=str(exc), context=context,
            )
            continue
        except Exception as exc:
            logger.exception("automation rule=%s step[%s] failed to apply", rule_id, i)
            _log_run(
                db, rule_id=rule_id, business_id=business_id, customer_id=customer_id,
                trigger_type=trigger_type, position=position, action_type=step["action_type"],
                status="failed", detail=str(exc) or exc.__class__.__name__, context=context,
            )
            continue

        if did:
            ran += 1
            if acted is not None:
                acted.append(True)
        _log_run(
            db, rule_id=rule_id, business_id=business_id, customer_id=customer_id,
            trigger_type=trigger_type, position=position, action_type=step["action_type"],
            status="ran" if did else "no_action",
            detail=None if did else _NO_ACTION_DETAIL.get(step["action_type"], _NO_ACTION_DEFAULT),
            context=context,
        )

    return ran


# Why a step that ran but did nothing - _run_step_action returning False -
# is a real, expected outcome rather than a failure, per action type. The
# owner reading the history needs the actual reason ("this customer has no
# phone number on file"), not "no action", which just restates the status.
_NO_ACTION_DEFAULT = "nothing to do - the prerequisites for this action were not met"
_NO_ACTION_DETAIL = {
    "whatsapp_followup": "no WhatsApp number on this customer, or WhatsApp is not connected",
    "instagram_followup": "this customer has no Instagram identity, or Instagram is not connected",
    "instagram_comment_reply": "this trigger carried no Instagram comment to reply to",
    "place_call": "no phone number on this customer, or voice is not provisioned",
    "send_sms": "no phone number on this customer, or SMS is not configured",
    "send_email": "no email address on this customer, or no email sender is connected",
    "send_flow": "the flow is missing, not published, or the customer has no WhatsApp number",
    "send_carousel": (
        "the carousel is missing or not sendable (a WhatsApp one must be an approved template "
        "with no variables), or the customer can't be reached on that channel"
    ),
    "add_tag": "this customer already carries that tag",
}


def _describe_delay(seconds: int) -> str:
    """"waiting 2 hours" - the delay in the units the builder shows it in."""
    if seconds % 86400 == 0:
        n = seconds // 86400
        return f"waiting {n} day{'s' if n != 1 else ''}"
    if seconds % 3600 == 0:
        n = seconds // 3600
        return f"waiting {n} hour{'s' if n != 1 else ''}"
    n = max(1, seconds // 60)
    return f"waiting {n} minute{'s' if n != 1 else ''}"


def _log_run(
    db: AsyncSession, *, rule_id: uuid.UUID, business_id: uuid.UUID, customer_id: uuid.UUID | None,
    trigger_type: str, position: int, action_type: str, status: str, detail: str | None, context: dict,
) -> None:
    """
    Record one step outcome. Added to the session, never committed here -
    the caller's own transaction owns it, same as every other write in
    this module.

    Deliberately not wrapped in a try/except: a failure to write the log
    should surface, not be swallowed into the silence this table exists to
    end.
    """
    db.add(AutomationRunLog(
        rule_id=rule_id, business_id=business_id, customer_id=customer_id,
        trigger_type=trigger_type, step_position=position, action_type=action_type,
        status=status, detail=detail, context=context or {},
    ))


async def run_due_steps(db: AsyncSession) -> int:
    """
    Resume every AutomationStepRun whose delay has elapsed. Returns how
    many actions actually ran (a skip for a real reason - customer/
    business gone, missing prerequisites - still counts as processed, not
    as ran; a step further down the chain hitting its own delay pauses it
    again rather than counting as done).

    Same one-shot sweep shape as shared/care/escalation_failsafe.py and
    cod_call_failsafe.py: `executed_at` is stamped the moment a row is
    picked up, before the action itself runs, so a crash mid-action never
    causes it to fire twice on the next sweep.
    """
    now = datetime.now(timezone.utc)
    due = (
        await db.execute(
            select(AutomationStepRun).where(
                AutomationStepRun.due_at <= now, AutomationStepRun.executed_at.is_(None),
            )
        )
    ).scalars().all()
    if not due:
        return 0

    ran = 0
    for run in due:
        run.executed_at = now

        steps = run.remaining_steps or []
        if not steps:
            continue

        business = await db.get(Business, run.business_id)
        customer = await db.get(Customer, run.customer_id)
        if business is None or customer is None:
            logger.info("automation_step_run=%s skipped - business or customer no longer exists", run.id)
            continue

        # steps[0] is the one this row was waiting on - its condition
        # already passed once, before it was queued (see _run_chain), so
        # it runs unconditionally here rather than being re-checked.
        first = steps[0]
        first_position = first.get("position", 0)
        context = {**(run.context or {}), **time_context(business, now)}

        stopped = await _stopped(db, first, run.customer_id, context)
        if stopped:
            _log_run(
                db, rule_id=run.rule_id, business_id=run.business_id, customer_id=run.customer_id,
                trigger_type=run.trigger_type, position=first_position, action_type=first["action_type"],
                status="skipped", detail=f"stopped here: {stopped}", context=context,
            )
            continue

        gate = await _send_gate(db, business, run.customer_id, first["action_type"], now)
        if gate and gate[0] == "hold":
            db.add(AutomationStepRun(
                rule_id=run.rule_id, business_id=run.business_id, customer_id=run.customer_id,
                call_id=run.call_id, channel=run.channel, trigger_type=run.trigger_type, context=context,
                remaining_steps=steps, due_at=gate[1],
            ))
            _log_run(
                db, rule_id=run.rule_id, business_id=run.business_id, customer_id=run.customer_id,
                trigger_type=run.trigger_type, position=first_position, action_type=first["action_type"],
                status="queued", detail=_held_detail(business, gate[1]), context=context,
            )
            continue
        if gate and gate[0] == "skip":
            _log_run(
                db, rule_id=run.rule_id, business_id=run.business_id, customer_id=run.customer_id,
                trigger_type=run.trigger_type, position=first_position, action_type=first["action_type"],
                status="skipped", detail=str(gate[1]), context=context,
            )
            ran += await _run_chain(
                db, business=business, customer=customer, business_id=run.business_id, customer_id=run.customer_id,
                call_id=run.call_id, channel=run.channel, trigger_type=run.trigger_type, context=context,
                rule_id=run.rule_id, steps=steps, start_index=1, log_ref=f"{run.rule_id}[resume]",
            )
            continue

        try:
            did = await _run_step_action(
                db, business=business, customer=customer, business_id=run.business_id, customer_id=run.customer_id,
                call_id=run.call_id, channel=run.channel, trigger_type=run.trigger_type, context=run.context or {},
                action_type=first["action_type"], action_config=first["action_config"],
                log_ref=f"{run.rule_id}[resume]",
            )
        except NoRecipient as exc:
            _log_run(
                db, rule_id=run.rule_id, business_id=run.business_id, customer_id=run.customer_id,
                trigger_type=run.trigger_type, position=first_position, action_type=first["action_type"],
                status="no_action", detail=str(exc), context=run.context or {},
            )
        except Exception as exc:
            logger.exception("automation_step_run=%s failed to apply", run.id)
            _log_run(
                db, rule_id=run.rule_id, business_id=run.business_id, customer_id=run.customer_id,
                trigger_type=run.trigger_type, position=first_position, action_type=first["action_type"],
                status="failed", detail=str(exc) or exc.__class__.__name__, context=run.context or {},
            )
        else:
            if did:
                ran += 1
            _log_run(
                db, rule_id=run.rule_id, business_id=run.business_id, customer_id=run.customer_id,
                trigger_type=run.trigger_type, position=first_position, action_type=first["action_type"],
                status="ran" if did else "no_action",
                detail=None if did else _NO_ACTION_DETAIL.get(first["action_type"], _NO_ACTION_DEFAULT),
                context=run.context or {},
            )

        # Resume the rest of the chain (if any) - each of these still gets
        # its own condition/delay check, same as a fresh trigger would.
        ran += await _run_chain(
            db, business=business, customer=customer, business_id=run.business_id, customer_id=run.customer_id,
            call_id=run.call_id, channel=run.channel, trigger_type=run.trigger_type, context=run.context or {},
            rule_id=run.rule_id, steps=steps, start_index=1, log_ref=f"{run.rule_id}[resume]",
        )

    return ran


# How long a business can look back at what its automations did. Long
# enough to cover "it didn't fire last month either" and short enough that
# a busy account's log never becomes the biggest table in the database.
# Not a discovered number - the same order as every other retention window
# a tool like this ships with, and the one knob to turn if it proves wrong.
RUN_LOG_RETENTION_DAYS = 60


async def prune_run_logs(db: AsyncSession) -> int:
    """
    Delete AutomationRunLog rows past the retention window. Returns how
    many went.

    This is the cost control that lets the log be written unconditionally
    rather than behind a per-business setting - see AutomationRunLog's own
    docstring for why a log you have to switch on is worthless.
    """
    cutoff = datetime.now(timezone.utc) - timedelta(days=RUN_LOG_RETENTION_DAYS)
    result = await db.execute(delete(AutomationRunLog).where(AutomationRunLog.created_at < cutoff))
    await db.commit()
    return result.rowcount or 0


async def _run_step_action(
    db: AsyncSession, *, business: Business, customer: Customer, business_id: uuid.UUID, customer_id: uuid.UUID,
    call_id: uuid.UUID | None, channel: str | None, trigger_type: str, context: dict, action_type: str,
    action_config: dict, log_ref: str,
) -> bool:
    """
    Runs one already-resolved action. Shared by apply_rules (immediate
    steps) and run_due_steps (delayed steps) - the actual side effect is
    identical either way, only when it happens differs.

    `action_config["send_to"] == "payer"` redirects a messaging step to
    whoever pays for this customer (Customer.paid_by_customer_id) - "fees
    due → WhatsApp the parent". The payer's own name, phone and channels
    are used; the original customer's name is available to the message as
    {{participant_name}}. With no payer linked the step does nothing and
    says so (NoRecipient), rather than quietly messaging the customer: a
    fee reminder meant for a parent must never land on the child instead.
    """
    # A paused plan switches off what reaches customers; internal steps (a task for the team, a tag, an alert)
    # keep working so nothing important goes quiet.
    if action_type not in INTERNAL_ACTIONS:
        from shared.billing.guards import plan_blocked

        if await plan_blocked(db, business_id):
            raise NoRecipient("the plan is paused, so this step is off")

    if (action_config or {}).get("send_to") == "payer":
        if action_type not in PAYER_ACTIONS:
            raise NoRecipient(f"{action_type} can't be sent to a payer")
        payer = (
            await db.get(Customer, customer.paid_by_customer_id)
            if customer.paid_by_customer_id else None
        )
        if payer is None or payer.business_id != business_id:
            raise NoRecipient("no payer is linked to this customer")
        if payer.is_private:
            raise NoRecipient("the linked payer is marked private")
        context = {**context, "participant_name": customer.display_name or ""}
        customer, customer_id = payer, payer.id
    if action_type == "whatsapp_followup":
        from shared.scheduling import notify

        message = (action_config or {}).get("message") or ""
        template_name = (action_config or {}).get("template_name") or ""
        if template_name and template_name != notify.POST_CALL_FOLLOWUP_TEMPLATE_NAME:
            # The business picked one of its own approved templates (a marketing one for an offer, say) - see
            # notify.send_followup_template for the "at most one blank" rule.
            return await notify.send_followup_template(
                db, business=business, customer=customer, template_name=template_name,
                message=_resolve_tokens(message, context).strip(),
            )
        if not message:
            logger.warning("automation_step=%s has no message configured, skipping", log_ref)
            return False
        message = _resolve_tokens(message, context).strip()
        if not message:
            logger.warning(
                "automation_step=%s left empty after resolving its tokens, skipping", log_ref,
            )
            return False
        return await notify.send_post_call_followup(db, business=business, customer=customer, message=message)

    if action_type == "create_escalation_task":
        from shared.ai import agent as agent_module

        reason = (action_config or {}).get("reason") or f"Post-call follow-up needed ({trigger_type})"
        # via_automation=True: this escalation was itself raised by a rule,
        # so it must not re-enter apply_rules for escalation.raised - a
        # rule mapping that trigger back to create_escalation_task would
        # otherwise cascade forever.
        #
        # channel or "voice": real value when the caller knows it (every
        # dispatch site does, as of this session's channel-filter work) -
        # "voice" only as a last resort for a call site that predates it
        # and still passes none, not a claim this always came from voice.
        await agent_module.notify_escalation(
            business_id, reason=reason, customer_id=customer_id, channel=channel or "voice", db=db,
            via_automation=True,
        )
        return True

    if action_type == "add_tag":
        return await _add_tag(business_id, customer_id, action_config or {}, db, context)

    if action_type == "instagram_followup":
        message = (action_config or {}).get("message") or ""
        message = _resolve_tokens(message, context).strip()
        return await _send_instagram_followup(business_id, customer_id, {"message": message}, db)

    if action_type == "instagram_comment_reply":
        message = (action_config or {}).get("message") or ""
        message = _resolve_tokens(message, context).strip()
        return await _send_instagram_comment_reply(
            business_id, customer_id, {"message": message}, context, db,
        )

    if action_type == "send_flow":
        return await _send_flow(business_id, customer_id, action_config or {}, db, context=context, call_id=call_id)

    if action_type == "send_carousel":
        return await _send_carousel(business_id, customer_id, action_config or {}, db)

    if action_type == "place_call":
        if trigger_type in PUBLIC_TRIGGERS:
            await _check_public_call(db, business_id, customer_id)
        return await _place_call(business_id, customer_id, action_config or {}, db)

    if action_type == "send_sms":
        return await _send_sms(business_id, customer_id, action_config or {}, db)

    if action_type == "notify_team":
        return await _notify_team(db, business_id, customer, action_config or {}, context)

    if action_type == "assign_to_agent":
        return await _assign_to_agent(db, business_id, customer, action_config or {})

    if action_type == "set_stage":
        return await _set_stage(customer, action_config or {})

    if action_type == "send_email":
        return await _send_email(business_id, customer_id, action_config or {}, db)

    if action_type == "send_payment_link":
        return await _send_payment_link(db, business, action_config or {}, context, log_ref)

    logger.warning("automation_step=%s has unrecognised action_type=%s", log_ref, action_type)
    return False


# The actions that reach a person on a channel, and so can be pointed at
# the payer. add_tag and create_escalation_task are about the customer
# themselves, and an Instagram comment reply belongs to whoever commented.
# Steps that stay inside the business: they cost nothing and must not go quiet when a plan is paused.
async def _send_payment_link(db: AsyncSession, business: Business, config: dict, context: dict, log_ref: str) -> bool:
    """
    The fee link for the token or appointment this rule fired on (queue.token_issued / appointment.booked), from the
    business's own gateway. Amount: the step's own, else the doctor's fee, else the default fee. Once per booking,
    whichever rule, switch or person sends it first. Outside WhatsApp's 24 hours it needs the step's template.
    """
    from shared.payments import links as payment_links

    amount = config.get("amount_paise")
    if context.get("commitment_id") and not (context.get("queue_entry_id") or context.get("appointment_id")):
        # A due / overdue promise: a link for what is still owed on it (or the step's amount, as a part).
        from shared.db.models import Commitment

        commitment = await db.get(Commitment, uuid.UUID(str(context["commitment_id"])))
        if commitment is None or commitment.business_id != business.id:
            return False
        try:
            _link, sent, reason = await payment_links.send_link(
                db, business=business, commitment=commitment, user_id=None,
                template_name=config.get("template_name") or None,
                template_language=config.get("template_language") or "en",
                amount_paise=int(amount) if amount else None,
            )
        except (payment_links.LinkError, ValueError) as exc:
            raise NoRecipient(f"payment link not sent: {exc}") from exc
        if not sent:
            raise NoRecipient(f"payment link made but not sent: {reason}")
        return True
    if context.get("queue_entry_id"):
        kind, ref = "token", context["queue_entry_id"]
    elif context.get("appointment_id"):
        kind, ref = "appointment", context["appointment_id"]
    else:
        logger.info("automation_step=%s send_payment_link on a trigger with no booking, skipping", log_ref)
        return False
    try:
        link, sent, reason = await payment_links.send_fee_link(
            db, business=business, kind=kind, ref_id=uuid.UUID(str(ref)),
            amount_paise=int(amount) if amount else None,
            template_name=config.get("template_name") or None, template_language=config.get("template_language") or "en",
            advance=True,
        )
    except (payment_links.LinkError, ValueError) as exc:
        logger.info("automation_step=%s payment link not sent: %s", log_ref, exc)
        return False
    if not sent:
        logger.info("automation_step=%s payment link not sent: %s", log_ref, reason)
    return sent


INTERNAL_ACTIONS = frozenset({"create_escalation_task", "add_tag", "set_stage", "notify_team", "assign_to_agent"})

# Who a notify_team step can alert.
NOTIFY_TARGETS = frozenset({"owner", "admins", "assigned", "everyone"})


async def _notify_team(db: AsyncSession, business_id: uuid.UUID, customer: Customer, config: dict, context: dict) -> bool:
    """Push a message to the owner / admins / the chat's owner / everyone with the app."""
    from shared.db.models import BusinessMember, BusinessRole
    from shared.integrations import web_push

    message = _resolve_tokens(config.get("message") or "", context).strip()
    if not message:
        return False
    payload = {
        "title": customer.display_name or "Automation",
        "body": message[:140],
        "url": f"/app/inbox/{customer.id}",
    }
    target = config.get("to")
    if target == "everyone":
        sent = await web_push.send_to_business(db, business_id=business_id, payload=payload, kind="team_alert")
    else:
        roles = (BusinessRole.owner,) if target == "owner" else (BusinessRole.owner, BusinessRole.admin)
        users: list[uuid.UUID] = []
        if target == "assigned" and customer.assigned_to_user_id:
            users = [customer.assigned_to_user_id]
        else:
            # "assigned" with nobody assigned falls back to the admins, so an alert is never lost.
            rows = await db.execute(
                select(BusinessMember.user_id).where(
                    BusinessMember.business_id == business_id, BusinessMember.role.in_(roles),
                )
            )
            users = list(rows.scalars().all())
        sent = await web_push.send_to_users(
            db, business_id=business_id, user_ids=users, payload=payload, kind="team_alert",
        )
    if not sent:
        raise NoRecipient("nobody received the alert - no one has the app installed, or they turned these alerts off")
    return True


async def _assign_to_agent(db: AsyncSession, business_id: uuid.UUID, customer: Customer, config: dict) -> bool:
    """Hand the chat to a team member, or to whoever is next in line. Never takes a chat someone already owns."""
    from shared.team import routing

    if customer.assigned_to_user_id is not None:
        raise NoRecipient("the chat already has an owner")
    target = config.get("to")
    assigned = await routing.assign(
        db, business_id=business_id, customer_id=customer.id,
        user_id=None if target == "round_robin" else uuid.UUID(str(target)),
    )
    if assigned is None:
        raise NoRecipient("nobody available to take the chat")
    return True


async def _set_stage(customer: Customer, config: dict) -> bool:
    """Move the customer along the business's own pipeline. Does not itself trigger stage-change rules, so two rules can never loop."""
    stage = (config.get("stage") or "").strip()[:60]
    if not stage:
        return False
    customer.stage = stage
    return True


PAYER_ACTIONS = frozenset({"whatsapp_followup", "send_sms", "send_email", "place_call", "send_flow"})


# Triggers anyone can set off from outside - a lead form on a public page takes any number typed into it. A call
# from one of these rules rings that number, so a prank, a rival or a bot could ring strangers on the business's
# wallet and caller ID. Each number is rung at most once per LEAD_CALL_GAP, and at most LEAD_CALLS_PER_HOUR in all.
PUBLIC_TRIGGERS = frozenset({"lead.received"})
LEAD_CALL_GAP = timedelta(hours=24)
LEAD_CALLS_PER_HOUR = 20


async def _check_public_call(db: AsyncSession, business_id: uuid.UUID, customer_id: uuid.UUID) -> None:
    """Raises NoRecipient (logged on the rule's run log, with why) when this call would go past either limit."""
    from sqlalchemy import func

    now = datetime.now(timezone.utc)
    ran = (
        AutomationRunLog.business_id == business_id,
        AutomationRunLog.action_type == "place_call",
        AutomationRunLog.status == "ran",
        AutomationRunLog.trigger_type.in_(PUBLIC_TRIGGERS),
    )
    recent_for_number = (
        await db.execute(
            select(func.count()).select_from(AutomationRunLog).where(
                *ran, AutomationRunLog.customer_id == customer_id,
                AutomationRunLog.created_at >= now - LEAD_CALL_GAP,
            )
        )
    ).scalar_one()
    if recent_for_number:
        raise NoRecipient("this number was already called from a form in the last 24 hours")
    last_hour = (
        await db.execute(
            select(func.count()).select_from(AutomationRunLog).where(
                *ran, AutomationRunLog.created_at >= now - timedelta(hours=1),
            )
        )
    ).scalar_one()
    if last_hour >= LEAD_CALLS_PER_HOUR:
        logger.warning("form call limit reached business=%s calls_last_hour=%s", business_id, last_hour)
        raise NoRecipient(f"{LEAD_CALLS_PER_HOUR} calls from forms already in the last hour - paused to stop misuse")


class NoRecipient(Exception):
    """A step that has nobody to send to - logged as no_action with this
    message as the reason, not as a failure."""


def _resolve_tokens(text: str, context: dict) -> str:
    """
    Substitutes any {{key}} token in `text` with context.get(key) - the
    same `context` dict a step's own condition is already checked against
    (shared/care/post_call_actions.py's own CONDITION_FIELDS names what's
    real per trigger_type). A key genuinely missing from context, or set
    to a falsy value (e.g. requested_service unset), resolves to blank
    rather than sending a business the literal unresolved token.

    Generalizes what was previously whatsapp_followup's own one-token,
    {{summary}}-only substitution (backed by its own extra Call row
    lookup) into something any action's text/data fields can use for free
    - {{summary}} keeps working exactly as before because relay.py's own
    call.completed dispatch already folds Call.summary into context.
    """
    def _sub(match: re.Match) -> str:
        value = context.get(match.group(1))
        return str(value) if value else ""

    return re.sub(r"\{\{(\w+)\}\}", _sub, text)


async def _place_call(business_id: uuid.UUID, customer_id: uuid.UUID, config: dict, db: AsyncSession) -> bool:
    """
    Ring the customer - reuses shared/channels/voice/outbound.py's own
    place_adhoc_call verbatim (the same function commitment_deadline_calls.py
    already uses for proactive reminders), rather than a second connection/
    subaccount lookup for the same call. That function already logs its
    own skip reasons (no phone on file, no voice number connected) and
    returns False rather than raising for any of them.
    """
    reason = str(config.get("reason") or "").strip()
    if not reason:
        logger.warning("place_call rule for business=%s has no reason configured, skipping", business_id)
        return False

    from shared.channels.voice import outbound

    return await outbound.place_adhoc_call(business_id, customer_id, reason, db)


async def _send_sms(business_id: uuid.UUID, customer_id: uuid.UUID, config: dict, db: AsyncSession) -> bool:
    """
    Same connection/credential resolution as shared/care/
    escalation_failsafe.py's own SMS send, verbatim - ChannelConnection.
    access_token decrypted as the subaccount auth_token, connection.extra
    ["subaccount_auth_id"] as the auth_id, connection.external_account_id
    as the from_number - not a second lookup path for the same three
    fields. Sends to the customer's own phone identity, unlike the
    failsafe (which sends to the business's staff_phone_number instead).
    """
    message = str(config.get("message") or "").strip()
    if not message:
        logger.warning("send_sms rule for business=%s has no message configured, skipping", business_id)
        return False

    from shared.auth.encryption import decrypt
    from shared.channels.voice import plivo_client
    from shared.db.models import Channel, ChannelConnection, ConnectionStatus, CustomerIdentity, IdentityKind

    from shared.channels.voice import numbers as voice_numbers

    connection = await voice_numbers.pick_outbound(db, business_id, purpose="service")
    if connection is None or not connection.access_token:
        logger.info("send_sms rule skipped business=%s: no voice number connected", business_id)
        return False

    auth_id = (connection.extra or {}).get("subaccount_auth_id")
    if not auth_id:
        logger.warning("send_sms rule skipped business=%s: voice connection missing subaccount id", business_id)
        return False

    to_number = (
        await db.execute(
            select(CustomerIdentity.value).where(
                CustomerIdentity.customer_id == customer_id, CustomerIdentity.kind == IdentityKind.phone,
            )
        )
    ).scalars().first()
    if to_number is None:
        logger.info("send_sms rule skipped business=%s customer=%s: no phone on file", business_id, customer_id)
        return False

    try:
        await plivo_client.send_sms(
            auth_id=auth_id, auth_token=decrypt(connection.access_token),
            from_number=connection.external_account_id, to_number=to_number, text=message,
        )
    except plivo_client.PlivoError:
        logger.exception("send_sms rule failed business=%s customer=%s", business_id, customer_id)
        return False
    return True


async def _send_instagram_followup(business_id: uuid.UUID, customer_id: uuid.UUID, config: dict, db: AsyncSession) -> bool:
    """
    A plain Instagram DM to the customer's own IGSID on file - the
    keyword-triggered "reply to a greeting" case this action exists for,
    not a private comment-reply (that stays send_draft.py's job, since it
    needs the source comment_id a rule's own trigger context doesn't
    carry). Same "resolve connection, resolve identity, send, ingest"
    shape as _send_sms/_send_email above - not a second lookup path.

    Free-text, unlike WhatsApp's whatsapp_followup: Instagram has no
    approved-template requirement for messaging inside an open
    conversation window, so this sends the configured message as-is.
    """
    message = str(config.get("message") or "").strip()
    if not message:
        logger.warning("instagram_followup rule for business=%s has no message configured, skipping", business_id)
        return False

    from shared.auth.encryption import decrypt
    from shared.channels import ingest
    from shared.channels.instagram.client import InstagramClient, InstagramSendError
    from shared.db.models import Channel, ChannelConnection, ConnectionStatus, CustomerIdentity, Direction, IdentityKind

    connection = (
        await db.execute(
            select(ChannelConnection).where(
                ChannelConnection.business_id == business_id,
                ChannelConnection.channel == Channel.instagram,
                ChannelConnection.status == ConnectionStatus.active,
            )
        )
    ).scalars().first()
    if connection is None or not connection.access_token:
        logger.info("instagram_followup rule skipped business=%s: no Instagram connection", business_id)
        return False

    to = (
        await db.execute(
            select(CustomerIdentity.value).where(
                CustomerIdentity.customer_id == customer_id, CustomerIdentity.kind == IdentityKind.instagram,
            )
        )
    ).scalars().first()
    if not to:
        logger.info("instagram_followup rule skipped business=%s customer=%s: no Instagram id on file", business_id, customer_id)
        return False

    client = InstagramClient.for_connection(connection)
    try:
        sent = await client.send_text(to, message)
    except InstagramSendError:
        logger.exception("instagram_followup rule failed business=%s customer=%s", business_id, customer_id)
        return False

    from datetime import datetime, timezone

    await ingest.ingest(
        business_id=business_id, channel=Channel.instagram, direction=Direction.outbound,
        identity_kind=IdentityKind.instagram, identity_value=to,
        external_id=sent.external_id or None, text=message, occurred_at=datetime.now(timezone.utc),
        connection_id=connection.id, enqueue_analysis=False, db=db,
    )
    return True


async def _send_carousel(business_id: uuid.UUID, customer_id: uuid.UUID, config: dict, db: AsyncSession) -> bool:
    """
    Send a carousel the business already built, to the customer who fired
    the rule. Two kinds, picked in the rule:

      instagram - a saved InstagramCarousel (Instagram page -> Saved
                  carousels). A free-form Generic Template, so it needs
                  no Meta review - but Instagram only delivers inside the
                  24-hour window, so a time-based trigger firing later can
                  be refused (logged, returns False).
      whatsapp  - an APPROVED carousel message template. Sendable outside
                  the window too, since it is a template.

    A WhatsApp carousel with {{variables}} is skipped rather than guessed
    at: a rule has no per-customer values for a card's text the way a
    campaign's audience does, and sending Meta a blank placeholder just
    delivers the literal {{1}}.
    """
    kind = config.get("kind")
    if kind == "instagram":
        return await _send_instagram_carousel(business_id, customer_id, config, db)
    if kind == "whatsapp":
        return await _send_whatsapp_carousel(business_id, customer_id, config, db)
    logger.warning("send_carousel rule for business=%s has no valid kind, skipping", business_id)
    return False


async def _send_instagram_carousel(
    business_id: uuid.UUID, customer_id: uuid.UUID, config: dict, db: AsyncSession,
) -> bool:
    from shared.channels import carousel_send
    from shared.db.models import InstagramCarousel

    try:
        carousel_id = uuid.UUID(str(config.get("carousel_id")))
    except ValueError:
        logger.warning("send_carousel rule for business=%s has an invalid carousel_id, skipping", business_id)
        return False
    carousel = await db.get(InstagramCarousel, carousel_id)
    if carousel is None or carousel.business_id != business_id:
        logger.warning("send_carousel rule for business=%s points at a missing carousel, skipping", business_id)
        return False
    return await carousel_send.send_instagram_carousel(business_id, customer_id, carousel, db)


async def _send_whatsapp_carousel(
    business_id: uuid.UUID, customer_id: uuid.UUID, config: dict, db: AsyncSession,
) -> bool:
    from shared.channels import carousel_send
    from shared.db.models import MessageTemplate

    name = str(config.get("template_name") or "").strip()
    language = str(config.get("template_language") or "en").strip()
    template = (
        await db.execute(
            select(MessageTemplate).where(
                MessageTemplate.business_id == business_id,
                MessageTemplate.name == name,
                MessageTemplate.language == language,
            )
        )
    ).scalars().first()
    if template is None:
        logger.warning("send_carousel rule for business=%s names a missing template %r, skipping", business_id, name)
        return False
    return await carousel_send.send_whatsapp_carousel(business_id, customer_id, template, db)


async def _send_instagram_comment_reply(
    business_id: uuid.UUID, customer_id: uuid.UUID, config: dict, context: dict, db: AsyncSession,
) -> bool:
    """
    A private reply to the comment that triggered this rule - the gap
    _send_instagram_followup's own docstring already named: a keyword
    rule on comment.received needs the source comment_id, which only
    that trigger's context carries (see ingest.py's comment.received
    dispatch). Same Graph contract as send_draft.py's own private-reply
    path (comment_id, not the commenter's IGSID) - one 7-day-window,
    once-per-comment reply, enforced by Meta, not re-checked here.
    """
    message = str(config.get("message") or "").strip()
    if not message:
        logger.warning("instagram_comment_reply rule for business=%s has no message configured, skipping", business_id)
        return False

    comment_id = context.get("comment_id")
    if not comment_id:
        logger.warning(
            "instagram_comment_reply rule for business=%s has no comment_id in context, skipping", business_id,
        )
        return False

    from shared.channels import ingest
    from shared.channels.instagram.client import InstagramClient, InstagramSendError
    from shared.db.models import Channel, ChannelConnection, ConnectionStatus, CustomerIdentity, Direction, IdentityKind

    connection = (
        await db.execute(
            select(ChannelConnection).where(
                ChannelConnection.business_id == business_id,
                ChannelConnection.channel == Channel.instagram,
                ChannelConnection.status == ConnectionStatus.active,
            )
        )
    ).scalars().first()
    if connection is None or not connection.access_token:
        logger.info("instagram_comment_reply rule skipped business=%s: no Instagram connection", business_id)
        return False

    to = (
        await db.execute(
            select(CustomerIdentity.value).where(
                CustomerIdentity.customer_id == customer_id, CustomerIdentity.kind == IdentityKind.instagram,
            )
        )
    ).scalars().first()

    client = InstagramClient.for_connection(connection)
    try:
        sent = await client.send_private_reply(comment_id, message)
    except InstagramSendError:
        logger.exception(
            "instagram_comment_reply rule failed business=%s customer=%s comment=%s",
            business_id, customer_id, comment_id,
        )
        return False

    if to:
        # Attributable to the customer's own identity when we have one on
        # file; a private reply to a first-time commenter with no prior
        # DM still sent successfully above even when this lookup is
        # empty - not attributing it to a timeline is not the same as
        # the send having failed.
        from datetime import datetime, timezone

        await ingest.ingest(
            business_id=business_id, channel=Channel.instagram, direction=Direction.outbound,
            identity_kind=IdentityKind.instagram, identity_value=to,
            external_id=sent.external_id or None, text=message, occurred_at=datetime.now(timezone.utc),
            connection_id=connection.id, enqueue_analysis=False, db=db,
        )
    return True


async def _send_email(business_id: uuid.UUID, customer_id: uuid.UUID, config: dict, db: AsyncSession) -> bool:
    """
    Same "verified EmailSendConnection + customer's own email identity"
    shape shared/scheduling/notify.py's own onboarding/expansion nudges
    already use for their email fallback, not a second lookup path for
    the same two things.
    """
    subject = str(config.get("subject") or "").strip()
    body = str(config.get("body") or "").strip()
    if not subject or not body:
        logger.warning("send_email rule for business=%s is missing subject/body, skipping", business_id)
        return False

    from shared.db.models import CustomerIdentity, EmailSendConnection, IdentityKind
    from shared.integrations import postmark

    connection = (
        await db.execute(
            select(EmailSendConnection).where(
                EmailSendConnection.business_id == business_id,
                EmailSendConnection.verified.is_(True),
            )
        )
    ).scalar_one_or_none()
    if connection is None:
        logger.info("send_email rule skipped business=%s: no verified email connection", business_id)
        return False

    to_email = (
        await db.execute(
            select(CustomerIdentity.value).where(
                CustomerIdentity.customer_id == customer_id, CustomerIdentity.kind == IdentityKind.email,
            )
        )
    ).scalars().first()
    if to_email is None:
        logger.info("send_email rule skipped business=%s customer=%s: no email on file", business_id, customer_id)
        return False

    try:
        await postmark.send_email(from_email=connection.from_email, to=to_email, subject=subject, text_body=body)
    except postmark.PostmarkError:
        logger.exception("send_email rule failed business=%s customer=%s", business_id, customer_id)
        return False
    return True


async def _add_tag(
    business_id: uuid.UUID, customer_id: uuid.UUID, config: dict, db: AsyncSession, context: dict,
) -> bool:
    """
    Same shape as crm.py's own add_tag endpoint, minus a human user - a
    rule's own reasoning fills where that endpoint records who typed it.

    The tag text accepts a {{field}} token the same way a WhatsApp follow-up's
    message does (_resolve_tokens) - e.g. tag: "lead-{{source}}" on a
    lead.received rule tags a Justdial lead "lead-justdial" and an IndiaMART
    one "lead-indiamart" from the same rule, instead of needing one rule per
    source just to vary the tag text.
    """
    from shared.db.models import CustomerTag, TagStatus

    label = _resolve_tokens(str(config.get("tag") or ""), context).strip().lower()
    if not label:
        logger.warning("add_tag rule for business=%s has no tag configured, skipping", business_id)
        return False

    existing = (
        await db.execute(
            select(CustomerTag).where(CustomerTag.customer_id == customer_id, CustomerTag.label == label)
        )
    ).scalar_one_or_none()
    if existing is not None:
        existing.status = TagStatus.confirmed
        return True

    db.add(
        CustomerTag(
            business_id=business_id,
            customer_id=customer_id,
            label=label,
            status=TagStatus.confirmed,
            reasoning="Added automatically by an automation rule",
        )
    )
    return True


async def _send_flow(
    business_id: uuid.UUID, customer_id: uuid.UUID, config: dict, db: AsyncSession, *,
    context: dict, call_id: uuid.UUID | None,
) -> bool:
    """
    Same mechanics as services/api/routers/flows.py's own send_flow
    endpoint - resolve the flow, the customer's phone, the service window,
    the WhatsApp connection, send, log. Duplicated rather than imported
    because that endpoint is current_user-scoped (a human clicking Send);
    this path has no user, only a business_id and a rule that fired.

    Only ever sends a *published* flow - never draft/test mode, since
    nobody is standing by as an app tester for a rule that fires
    unattended.

    `body` and every string value in `data` go through `_resolve_tokens`
    against this trigger's own `context` - e.g. a call.completed rule can
    send `{"reason": "{{requested_service}}"}` so the Flow (and its own
    doctor/service pre-fill, if the vertical's flow template reads it)
    carries what the caller actually asked for, not a generic message.
    `call_id`, when this fired from a voice call, is recorded on the
    outbound Message's own `raw` metadata as `origin_call_id` - enough to
    tell a voice-triggered WhatsApp booking apart from a plain one without
    a new IntakeChannel value (channel and "what triggered it" are
    different axes; every WhatsApp Flow booking is still, correctly,
    IntakeChannel.whatsapp).
    """
    import datetime as _dt

    from shared.auth.encryption import decrypt
    from shared.channels import ingest
    from shared.channels.whatsapp.client import WhatsAppClient, WhatsAppError, within_service_window
    from shared.db.models import (
        Channel,
        ChannelConnection,
        ConnectionStatus,
        CustomerIdentity,
        Direction,
        FlowSendLog,
        FlowStatus,
        IdentityKind,
        Message,
        WhatsAppFlow,
    )

    flow_id_raw = config.get("flow_id")
    body = _resolve_tokens(str(config.get("body") or ""), context).strip()
    screen = str(config.get("screen") or "").strip()
    cta = str(config.get("cta") or "Open").strip()
    data = {
        k: (_resolve_tokens(v, context) if isinstance(v, str) else v)
        for k, v in (config.get("data") or {}).items()
    }
    if not (flow_id_raw and body and screen):
        logger.warning("send_flow rule for business=%s is missing flow_id/body/screen, skipping", business_id)
        return False
    try:
        flow_id = uuid.UUID(str(flow_id_raw))
    except ValueError:
        logger.warning("send_flow rule for business=%s has an invalid flow_id, skipping", business_id)
        return False

    flow = await db.get(WhatsAppFlow, flow_id)
    if flow is None or flow.business_id != business_id or flow.status != FlowStatus.published:
        logger.warning("send_flow rule for business=%s points at a missing/unpublished flow, skipping", business_id)
        return False

    identity = (
        await db.execute(
            select(CustomerIdentity.value).where(
                CustomerIdentity.customer_id == customer_id, CustomerIdentity.kind == IdentityKind.phone,
            )
        )
    ).scalars().first()
    if identity is None:
        return False

    last_inbound = (
        await db.execute(
            select(Message.occurred_at)
            .where(Message.customer_id == customer_id, Message.direction == Direction.inbound)
            .order_by(Message.occurred_at.desc())
            .limit(1)
        )
    ).scalars().first()
    if not within_service_window(last_inbound):
        return False

    connection = (
        await db.execute(
            select(ChannelConnection).where(
                ChannelConnection.business_id == business_id,
                ChannelConnection.channel == Channel.whatsapp,
                ChannelConnection.status == ConnectionStatus.active,
            )
        )
    ).scalars().first()
    if connection is None or not connection.access_token:
        return False

    client = WhatsAppClient(decrypt(connection.access_token), connection.external_account_id)
    flow_token = str(uuid.uuid4())
    try:
        result = await client.send_flow_message(
            identity, body, flow_id=flow.meta_flow_id, flow_token=flow_token,
            flow_cta=cta, screen=screen, data=data, draft=False,
        )
    except WhatsAppError:
        logger.exception("send_flow rule for business=%s failed to send", business_id)
        return False

    db.add(FlowSendLog(business_id=business_id, flow_id=flow.id, customer_id=customer_id, flow_token=flow_token))
    await ingest.ingest(
        business_id=business_id,
        channel=Channel.whatsapp,
        direction=Direction.outbound,
        identity_kind=IdentityKind.phone,
        identity_value=identity,
        external_id=result.external_id,
        text=body,
        occurred_at=_dt.datetime.now(_dt.timezone.utc),
        connection_id=connection.id,
        raw={
            "flow_id": flow.meta_flow_id, "screen": screen, "flow_token": flow_token, "automation": True,
            **({"origin_call_id": str(call_id)} if call_id is not None else {}),
        },
        media={"kind": "flow_open", "flow_name": flow.name},
        enqueue_analysis=False,
        db=db,
    )
    return True
# Public aliases for the two helpers the rule builder's own test endpoint
# needs (services/api/routers/post_call_rules.py::test_rule). Both stay
# private-by-convention inside this module's execution path; the preview
# reuses the exact same functions rather than a second, drifting copy of
# "would this condition hold" and "what would the message say", which is
# the only way a preview can be trusted to match what actually runs.
evaluate_condition = _evaluate_condition
resolve_tokens = _resolve_tokens
describe_delay = _describe_delay
