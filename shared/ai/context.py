"""
Assembling what the agent needs to know.

The layer that makes an answer sound like this business rather than a
chatbot. Four tiers, each changing at a different rate, and the split exists
because of cost: a customer's whole history cannot go into every prompt, and
quality drops as context grows even when the budget allows it.

  business DNA        rarely changes    who they are, what they must not say
  customer profile    slowly            this person, compressed by the cold path
  recent turns        constantly        verbatim, the last few messages
  open commitments    per event         what is outstanding with this person

The compression is the point. The overnight worker turns two hundred messages
into five lines; the agent reads the five lines. That is what makes a reply
possible inside a phone call's latency budget, and it is why the cold path
exists at all.
"""

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from shared import verticals
from shared.care import ledger_queries
from shared.channels.whatsapp.carousel_media import (
    describe_instagram_slots,
    describe_slots,
    whatsapp_carousel_spec,
)
from shared.db.models import (
    Appointment,
    AppointmentStatus,
    Business,
    BusinessDNA,
    Case,
    CaseStatus,
    Commitment,
    CommitmentStatus,
    CustomerDate,
    Customer,
    CustomerIdentity,
    CustomerIntelligence,
    Direction,
    Doctor,
    Escalation,
    InstagramCarousel,
    InsuranceClaim,
    KnowledgeItem,
    Message,
    MessageTemplate,
    TemplateStatus,
    TeamRequest,
    Order,
    Property,
)
from shared.scheduling import availability as scheduling_availability
from shared.scheduling import queue_booking
from shared.payments import fee_list
from shared.verticals import knowledge_card, knowledge_lookup, labels

# Doctors listed per reply, when the business has the scheduling capability.
# Bounded deliberately - this sits on the same latency-sensitive path as the
# rest of AgentContext.build(), and each doctor costs its own slot scan.
# 8, not 5: a provider is any bookable calendar, and a showroom's sales
# executives plus its demo vehicles passed 5 (about 30 tokens a line).
MAX_DOCTORS_IN_CONTEXT = 8

# Orders listed per reply, when the business has order_sync. A WISMO
# question is almost always about the most recent order, occasionally the
# one before it - never a customer's entire purchase history.
MAX_ORDERS_IN_CONTEXT = 3

# Properties listed per reply, when the business has property_listings.
# Deliberately the *customer's own* viewing history, not the agency's whole
# inventory - a portfolio can run to hundreds of listings, and dumping all
# of it into every reply would neither fit the budget nor answer what a
# customer actually asked. Full inventory search is a real, separate
# feature this pass does not attempt - see VERTICAL_TEMPLATES.md.
MAX_PROPERTIES_IN_CONTEXT = 5

# How much verbatim history to include. Enough for the thread to make sense,
# not so much that a chatty customer costs a fortune on every reply.
RECENT_TURNS = 20

# A quiet gap this long ends a conversation: the next message starts a new one. Only the new one is "the
# conversation so far" - someone who complained three weeks ago and writes "hi" today is not still complaining.
# A day matches WhatsApp's own service window. What came before is shown apart, dated, as background.
CONVERSATION_GAP = timedelta(hours=24)
EARLIER_TURNS = 6


def split_conversation(
    messages: list, gap: timedelta = CONVERSATION_GAP, *, recent_turns: int = RECENT_TURNS,
    earlier_turns: int = EARLIER_TURNS,
) -> tuple[list, list]:
    """
    (this conversation, the earlier messages shown as background), both oldest first, from messages newest first.

    This conversation is on the channel the customer last wrote on, running back until a quiet gap longer than `gap`
    on that channel, at most `recent_turns` messages. Anything else - before the gap, or on another channel (a WhatsApp
    reminder is not what a "hi" in the website chat is answering) - is earlier, the newest `earlier_turns` of it.
    """
    channel = next((m.channel for m in messages if m.direction == Direction.inbound), None)
    if channel is None and messages:
        channel = messages[0].channel
    current: list = []
    earlier: list = []
    gap_found = False
    newer = None
    for m in messages:
        if m.channel == channel and not gap_found:
            if newer is not None and newer.occurred_at - m.occurred_at > gap:
                gap_found = True
            else:
                newer = m
                if len(current) < recent_turns:
                    current.append(m)
                continue
        if len(earlier) < earlier_turns:
            earlier.append(m)
    return current[::-1], earlier[::-1]



def customer_about(intelligence) -> str | None:
    """The AI's note on who this customer is - never the staff summary (see build())."""
    about = ((getattr(intelligence, "preferences", None) or {}) if intelligence else {}).get("about")
    return about.strip() if isinstance(about, str) and about.strip() else None


# How long a sorted request stays in view - long enough for "it happened again", short enough to fade.
TEAM_MATTER_DAYS = 30
TEAM_MATTERS_SHOWN = 4


def _short(text: str | None, limit: int = 200) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


async def load_team_matters(db: AsyncSession, customer_id: uuid.UUID, now: datetime | None = None) -> list[str]:
    """
    One line per thing this customer raised with the team - still open, or sorted in the last TEAM_MATTER_DAYS -
    newest first. Read from the requests and escalations themselves, so "open" and "sorted" are never a guess. The
    team's closing notes stay out: they are written for staff, not to be read to the customer.
    """
    now = now or datetime.now(timezone.utc)
    since = now - timedelta(days=TEAM_MATTER_DAYS)
    found: list[tuple[datetime, str]] = []

    requests = await db.execute(
        select(TeamRequest)
        .where(
            TeamRequest.customer_id == customer_id,
            or_(TeamRequest.status.in_(("open", "taken")), TeamRequest.done_at >= since),
        )
        .order_by(TeamRequest.created_at.desc())
        .limit(TEAM_MATTERS_SHOWN)
    )
    for r in requests.scalars().all():
        if r.status in ("open", "taken"):
            state = "still open, with the team"
        elif r.status == "done" and r.done_at:
            state = f"sorted on {r.done_at.strftime('%d %b')}"
        else:
            continue
        found.append((r.created_at, f"{r.created_at.strftime('%d %b')}, asked to talk to the team ({state}): {_short(r.what)}"))

    escalations = await db.execute(
        select(Escalation)
        .where(
            Escalation.customer_id == customer_id,
            or_(Escalation.status.in_(("open", "in_progress")), Escalation.resolved_at >= since),
        )
        .order_by(Escalation.created_at.desc())
        .limit(TEAM_MATTERS_SHOWN)
    )
    for e in escalations.scalars().all():
        if e.status in ("open", "in_progress"):
            state = "still open, with the team"
        elif e.status == "resolved" and e.resolved_at:
            state = f"sorted on {e.resolved_at.strftime('%d %b')}"
        else:
            continue
        found.append((e.created_at, f"{e.created_at.strftime('%d %b')}, passed to the team ({state}): {_short(e.request_summary or e.reason)}"))

    found.sort(key=lambda x: x[0], reverse=True)
    return [line for _, line in found[:TEAM_MATTERS_SHOWN]]


def _amount_text(c) -> str | None:
    """
    A commitment's amount as the agent should state it: what is still
    owed, with what already arrived alongside, so a half-paid instalment is
    never quoted back to a customer as the full amount.
    """
    if not c.amount_paise:
        return None
    received = c.amount_received_paise or 0
    if not received:
        return f"₹{c.amount_paise / 100:,.0f}"
    return (
        f"₹{c.outstanding_paise / 100:,.0f} still due "
        f"(₹{received / 100:,.0f} of ₹{c.amount_paise / 100:,.0f} received)"
    )

def _carousel_line(carousel: dict) -> str:
    """
    One carousel in the list the model picks from: its name and what it is
    for, then - only if it has {{variables}} - the text around each blank so
    the model knows what to put there.
    """
    line = f"- {carousel['name']}"
    if carousel.get("description"):
        line += f": {carousel['description']}"
    if carousel.get("slots"):
        line += f"\n    fill in (share_carousel_values) - {carousel['slots']}"
    return line


@dataclass(slots=True)
class AgentContext:
    business_name: str
    vertical: str
    dna_summary: str | None
    tone: str | None
    policies: str | None
    known_gaps: list[str]
    # From the vertical template directly, not BusinessDNA - unlike
    # known_gaps there is no per-business "learned" bucket for this yet,
    # so it is looked up fresh from shared/verticals each time rather than
    # seeded and persisted. Concrete, vertical-specific triggers a generic
    # model might not otherwise treat as urgent (a clinic's "severe pain,
    # bleeding, or an emergency", a law firm's "any complaint about how
    # the matter is being handled").
    escalate_immediately: list[str]
    offerings: dict
    pricing_notes: str | None
    opening_hours: dict
    # Rendered text, not structured data - real, computed slots for whichever
    # doctors this business has, only populated when the vertical declares
    # the scheduling capability. None (not empty string) means "this business
    # has no scheduling", distinct from "has it, nothing free" - the two must
    # read differently to the model, per the never-invent-availability rule.
    availability: str | None
    # Same convention as availability, but this customer's OWN upcoming
    # booking(s) rather than what's free - the source cancel_appointment_at
    # must be matched against, verbatim. None when the vertical has no
    # scheduling capability; empty string means "has it, nothing upcoming".
    upcoming_bookings: str | None
    # Same convention as availability: rendered text, None when the
    # vertical has no case_tracking capability, distinct from "has it, no
    # open cases for this customer".
    cases: str | None
    # Same convention again: rendered text, None when the vertical has no
    # order_sync capability, distinct from "has it, no orders on record".
    orders: str | None
    # Same convention again: rendered text, None when the vertical has no
    # property_listings capability, distinct from "has it, no viewings for
    # this customer yet". This is the customer's own viewing history, not
    # the agency's inventory - see MAX_PROPERTIES_IN_CONTEXT.
    properties: str | None
    # Same convention again: rendered text, None when the vertical has no
    # tpa_claim_tracking capability, distinct from "has it, no claim on
    # record". Status only - never a predicted outcome, per clinic.json's
    # known_gaps.
    claims: str | None
    # Same convention again: rendered text, None when the vertical has no
    # opd_queue capability, distinct from "has it, nothing open right now".
    # Same "only source of truth, never invent" role as availability, for
    # book_token instead of book_slot.
    open_shifts: str | None

    customer_name: str | None
    customer_summary: str | None
    customer_since: str | None
    identities: list[str]

    # This business's own word for who reviews a claim (an "insurer" for a
    # clinic, a "manufacturer" for a D2C store) - carried alongside `claims`
    # since _static_lines() only has self, never the business object
    # directly. None whenever `claims` itself is None.
    claim_party_noun: str | None = None
    # The phone number a caller rang, when the business told KROVA what that number is for ("this is the sales
    # line ..."). Voice only, inbound only - shared/channels/voice/line_profile.py. Rendered with the live lines so
    # the business block stays one cacheable prefix across numbers.
    line_note: str | None = None

    # What the owner has written down. Injected whole - see the knowledge
    # module for why this is not a retrieval step.
    knowledge: list[dict] = field(default_factory=list)
    # Saved, reusable Instagram carousels (shared/db/models/
    # instagram_carousel.py) this business can offer - name + the
    # one-line description an owner wrote, business-level like knowledge
    # above, not customer-level. Empty for a business with none saved,
    # which reads to the model as "nothing to offer", not "ask a human".
    instagram_carousels: list[dict] = field(default_factory=list)
    # The WhatsApp equivalent: APPROVED carousel message templates with an image
    # on every card (shared/channels/whatsapp/carousel_media.py - the same test
    # the sender uses, so the model is never offered one that would be refused).
    # Either list's entries carry "slots": the text around each {{variable}} the
    # model has to fill in via share_carousel_values; empty if there are none.
    whatsapp_carousels: list[dict] = field(default_factory=list)
    recent: list[dict] = field(default_factory=list)
    # Messages from before the last quiet gap (split_conversation) - a finished conversation, shown dated and apart
    # from `recent` so it is read as background. Same shape as recent plus "date". Never used to pick the topic.
    earlier: list[dict] = field(default_factory=list)
    # What they raised with the team (Talk to team requests, escalations): still open, or sorted in the last
    # TEAM_MATTER_DAYS - one rendered line each, held back until they bring up a problem or that subject.
    team_matters: list[str] = field(default_factory=list)
    open_commitments: list[dict] = field(default_factory=list)
    # Who pays for this customer, and who they pay for - with what is still
    # owed on each person they pay for, so a parent asking "Aarav ki kitni
    # fees baaki hai?" gets a real answer. See Customer.paid_by_customer_id.
    paid_by: str | None = None
    pays_for: list[dict] = field(default_factory=list)
    # Dates the business set on this customer ("Renewal: 30 Oct 2026") -
    # so "meri membership kab khatam hai?" gets a real answer.
    key_dates: list[str] = field(default_factory=list)
    # How many of this customer's past appointments were a no-show - scheduling
    # capability only, 0 for everyone else. Lets the agent (and a deposit
    # policy decision) see a repeat pattern instead of judging one booking in
    # isolation. See shared/scheduling/deposits.py for the Type 4 gap this closes.
    no_show_count: int = 0
    # Every message id the agent was shown, so a draft can cite its sources
    # the same way a commitment does.
    context_message_ids: list[uuid.UUID] = field(default_factory=list)
    # Where this conversation is ("voice", "whatsapp", "instagram", "web") and what the AI may change for the
    # customer there (shared/ai/actions.py) - set by the caller with allow_actions(), since build() serves every channel.
    channel: str | None = None
    actions: list[str] = field(default_factory=list)
    # The business's sellable products ({"name", "price"}), only when the AI may take orders - matched against what
    # the customer says, like the catalogue rows, never shown whole.
    products: list[dict] = field(default_factory=list)
    # The business's features (verticals.capabilities_for) - what the agent can see and answer from. None = unknown.
    capabilities: list[str] | None = None
    # The business's rule for the reply's language ("auto" | "en" | "hi") - Website chat sets it; elsewhere "auto".
    reply_language: str = "auto"
    # Set for a second try after a reply came back in the wrong script (shared/ai/reply_language.py).
    language_retry: bool = False
    # Whose context this is - the saved-reply lookup (shared/ai/reply_cache.py) is scoped to it.
    business_id: uuid.UUID | None = None
    # What shared/ai/knowledge_pick.py chose for the message in picked_for. None = it did not run, so words are matched.
    picked: dict | None = None
    picked_for: str | None = None

    def last_inbound(self) -> str | None:
        return next((t["text"] for t in reversed(self.recent) if t["direction"] == "inbound"), None)

    def expected_script(self) -> str | None:
        from shared.ai import reply_language

        return reply_language.expected(self.last_inbound(), self.reply_language)

    def customer_language(self) -> str | None:
        """The language of their last message: from its words when knowledge_pick ran, else from its letters."""
        from shared.team import language as team_language

        return team_language.spoken(self.last_inbound(), (self.picked or {}).get("language"))

    def language_line(self) -> str | None:
        from shared.ai import reply_language

        if getattr(self, "channel", None) == "voice":
            spoken = reply_language.spoken_hint(self.last_inbound())
            if spoken:
                return spoken
        line = reply_language.hint(self.last_inbound(), self.reply_language, (getattr(self, "picked", None) or {}).get("language"))
        if line and self.language_retry:
            line += " " + reply_language.correction(self.expected_script())
        return line

    def asked_topics(self) -> set[str]:
        """
        What the customer has brought up just now - their last two messages. On a call KROVA placed, also what the
        call is about (its opening line): the person did not raise it, but it is why the call happened.
        """
        from shared.ai import actions

        inbound = [t["text"] for t in self.recent if t["direction"] == "inbound"][-2:]
        if self.channel == "voice" and self.recent and self.recent[0]["direction"] == "outbound":
            inbound.append(self.recent[0]["text"])
        return actions.topics(inbound)

    def render(self) -> str:
        """Lay it out for the model, in the order a person would want it."""
        return self.render_static() + "\n" + self.render_conversation()

    def _static_lines(self) -> list[str]:
        return self._business_lines() + self._live_lines()

    def _business_lines(self) -> list[str]:
        """
        Everything that is the same for every customer of this business -
        who it is, how it speaks, its rules, prices and the whole knowledge
        base. Nothing time- or customer-dependent may go in here: this block
        is sent as a prompt-cache prefix (render_business), and a single
        changed byte - a live slot list, a customer's name - would make
        every reply re-pay for the full knowledge base.
        """
        lines: list[str] = [f"You are answering on behalf of {self.business_name}."]

        if self.dna_summary:
            lines.append(self.dna_summary)
        if self.tone:
            lines.append(f"\nHow this business speaks:\n{self.tone}")
        if self.policies:
            lines.append(f"\nRules you must follow:\n{self.policies}")
        if self.known_gaps:
            lines.append(
                "\nYou must NOT answer these - hand them to a human instead:\n"
                + "\n".join(f"- {g}" for g in self.known_gaps)
            )
        if self.escalate_immediately:
            lines.append(
                "\nEscalate immediately, without trying to answer first, if the "
                "message matches any of these:\n"
                + "\n".join(f"- {e}" for e in self.escalate_immediately)
            )
        if self.pricing_notes:
            lines.append(f"\nPricing:\n{self.pricing_notes}")
        if self.offerings:
            lines.append(f"\nWhat they offer:\n{self.offerings}")
        if self.opening_hours:
            lines.append(f"\nOpening hours:\n{self.opening_hours}")

        lines.extend(render_knowledge(self.knowledge))

        if self.instagram_carousels:
            lines.append(
                "\nAvailable Instagram carousels (share_carousel, Instagram only - "
                "set it to the name exactly as written here):\n"
                + "\n".join(_carousel_line(c) for c in self.instagram_carousels)
            )

        if self.whatsapp_carousels:
            lines.append(
                "\nAvailable WhatsApp carousels (share_carousel, WhatsApp only - "
                "set it to the name exactly as written here):\n"
                + "\n".join(_carousel_line(c) for c in self.whatsapp_carousels)
            )

        return lines

    def _live_lines(self) -> list[str]:
        """
        The part of the static context that differs per customer or moves
        by the minute - availability, then everything about this customer.
        Kept after _business_lines so the business block stays a
        byte-identical prefix; see render_business.
        """
        lines: list[str] = []
        if self.line_note:
            lines.append(f"About this phone line: {self.line_note}\n")
        if self.availability is not None:
            lines.append(
                "Real current availability (only source of truth for booking "
                f"- do not invent times outside this):\n{self.availability}"
                if self.availability
                else "Real current availability: nothing free in the near term. "
                "Escalate any booking request rather than guessing."
            )

        lines.extend(self._action_lines())

        # What they have on file is shown once they bring the subject up in this conversation - before that it is
        # held back, so the AI answers what they ask now instead of steering back to last week (shared/ai/actions.py).
        asked = self.asked_topics()
        held: list[str] = []

        def show(name: str, *subjects: str) -> bool:
            if asked & set(subjects):
                return True
            held.append(name)
            return False

        def want(value: str | None, name: str, *subjects: str) -> bool:
            """A record that exists is held back until asked about; "nothing on record" just stays quiet."""
            if value is None:
                return False
            return show(name, *subjects) if value else bool(asked & set(subjects))

        if want(self.upcoming_bookings, "bookings", "booking"):
            lines.append(
                "\nTheir upcoming booking(s) - the only source of truth for "
                f"cancel_appointment_at, reschedule_from and CANCEL_BOOKING / MOVE_FROM, matched verbatim:\n{self.upcoming_bookings}"
                if self.upcoming_bookings
                else "\nNo upcoming booking on record for this customer. If they "
                "ask to cancel or move one, escalate rather than guessing which."
            )

        lines.append("\n---\n")
        who = self.customer_name or "This customer"
        lines.append(f"You are talking to: {who}")
        if self.customer_since:
            lines.append(f"First contact: {self.customer_since}")
        if self.customer_summary:
            lines.append(
                f"\nWhat you know about them (from earlier contact on any channel - "
                f"WhatsApp, Instagram, a prior call): background only. Use it to "
                f"answer their question or personalise a reply, never to open the "
                f"conversation by bringing it up yourself - only mention something "
                f"from here if they ask about it or it is directly relevant to what "
                f"they just said.\n{self.customer_summary}"
            )
        if want(self.cases, "cases", "case", "booking"):
            lines.append(
                f"\nTheir case(s) with you - the only source of truth for status "
                f"questions, never a guess, and never mention any case that is not "
                f"listed here (it belongs to someone else):\n{self.cases}"
                if self.cases
                else "\nNo case on record for this customer yet. Escalate rather "
                "than guessing at a status."
            )
        if want(self.orders, "orders", "order", "money"):
            lines.append(
                f"\nTheir recent order(s) - the only source of truth for a "
                f"'where is my order' question, never a guess:\n{self.orders}"
                if self.orders
                else "\nNo order on record for this customer yet. If they say "
                "they placed one, escalate rather than guessing at a status."
            )
        if want(self.properties, "property viewings", "case", "booking"):
            lines.append(
                f"\nProperties they have viewed or have a viewing booked for - "
                f"the only source of truth for these listings' price and status, "
                f"never a guess, and never state a price or status for any other "
                f"property from memory:\n{self.properties}"
                if self.properties
                else "\nNo viewing on record for this customer yet."
            )
        if want(self.claims, "claims", "case", "money"):
            party_noun = self.claim_party_noun or "reviewer"
            lines.append(
                f"\nTheir claim(s) - the only source of truth for status, never a "
                f"guess, and never predict whether it will be approved (that "
                f"decision belongs to the {party_noun} alone):"
                f"\n{self.claims}"
                if self.claims
                else f"\nNo claim on record for this customer yet. If they say "
                f"they submitted one, escalate rather than guessing at status."
            )
        if self.open_shifts is not None:
            lines.append(
                "\nShifts open right now (only source of truth for a queue "
                f"token - never assume one is running):\n{self.open_shifts}"
                if self.open_shifts
                else "\nNo shift is open right now. Escalate a token request "
                "rather than promising one."
            )

        if self.key_dates and show("dates", "dates", "money", "booking"):
            lines.append("\nDates on file for this customer (set by the business):")
            lines.extend(f"- {d}" for d in self.key_dates)

        if self.no_show_count >= 2 and "booking" in asked:
            lines.append(
                f"\nThis customer has {self.no_show_count} past no-shows on record. "
                "If a deposit policy is set up, mention it when confirming a new booking."
            )

        if (self.paid_by or self.pays_for) and show("who pays for whom", "money"):
            if self.paid_by:
                lines.append(f"\nPayments for this person are made by: {self.paid_by}")
            if self.pays_for:
                lines.append("\nThis person pays for:")
                for p in self.pays_for:
                    owed = "; ".join(p["owed"]) if p["owed"] else "nothing outstanding on record"
                    lines.append(f"- {p['name'] or 'someone'} ({owed})")

        team_matters = getattr(self, "team_matters", None) or []
        if team_matters and show("things raised with the team", "issue", "order", "money", "case"):
            lines.append(
                "\nRaised with the team before - the only source of truth on whether it is open or sorted:\n"
                + "\n".join(f"- {m}" for m in team_matters)
                + "\nIf they ask about one still open, say it is with the team and they will hear back - never "
                "promise a time or say it is sorted. If one already sorted has come up again, treat it as new and "
                "pass it to the team."
            )

        if self.open_commitments and show("payments and promises", "money", "order", "booking"):
            lines.append("\nOutstanding between you:")
            for c in self.open_commitments:
                amount = (
                    f" ({c['amount']})" if c.get("amount") else ""
                )
                due = f", due {c['due']}" if c.get("due") else ""
                side = "You owe them" if c["direction"] == "we_owe" else "They owe you"
                lines.append(f"- {side}: {c['description']}{amount}{due}")

        if held:
            lines.append(
                f"\nAlso on file, shown only once the customer brings it up: {', '.join(dict.fromkeys(held))}. "
                "Do not mention these yourself. If they ask about one of them, ask them to say what they need about it "
                "- never say there is nothing on record."
            )

        return lines

    def _action_lines(self) -> list[str]:
        """What the AI may change for this customer on this channel - the owner's choice (Settings)."""
        if not self.channel:
            return []
        from shared.ai import actions

        can = [actions.ACTIONS[a][0] for a in self.actions if a in actions.ACTIONS]
        if not can:
            return ["\nWhat you can do here: answer questions only - any change the customer asks for (cancelling, "
                    "moving, ordering) goes to the team: escalate and name it."]
        # The business's own rules (written before these existed, e.g. "never cancel a COD order yourself") must not
        # cancel out what the owner switched on here - KROVA asks the customer to confirm before doing any of it.
        return ["\nWhat you can do here: " + "; ".join(can) + ". These are allowed even where a rule above says never "
                "to confirm, cancel or change something yourself - KROVA asks the customer to confirm before doing it. "
                "Anything else they want changed goes to the team: escalate and name it."]

    def render_static(self) -> str:
        """
        Everything in render() except the conversation itself - the half
        that cannot change while a single phone call is in progress.

        Split out for the live voice path: a call re-renders this on every
        turn, and on Anthropic it is also the half worth marking as a
        cache breakpoint, since it is byte-identical from one turn to the
        next while the conversation below it grows. render() itself is
        unchanged and still what every text channel uses.
        """
        return "\n".join(self._static_lines())

    def render_business(self) -> str:
        """The per-business, cacheable half of render_static - see _business_lines."""
        return "\n".join(self._business_lines())

    def render_live(self) -> str:
        """render_static minus render_business: availability and this customer."""
        return "\n".join(self._live_lines())

    def known_facts(self) -> str:
        """What the business has written that is always read: so a question it answers is not called missing (knowledge_pick)."""
        lines = [x for x in (self.dna_summary, self.line_note, self.pricing_notes) if x]
        if self.offerings:
            lines.append(f"What they offer: {self.offerings}")
        if self.opening_hours:
            lines.append(f"Opening hours: {self.opening_hours}")
        if self.availability:
            lines.append(f"Providers and open times:\n{self.availability}")
        if self.open_shifts:
            lines.append(f"Shifts open now:\n{self.open_shifts}")
        lines.extend(render_knowledge(self.knowledge))
        return "\n".join(lines).strip()

    def known_topics(self) -> str:
        """
        known_facts by heading only - what the business has written about, not what it says. The knowledge pick reads this
        when PICK_KNOWN_BRIEF is on: the reply still reads every card in full, so the pick only has to tell "a topic they
        wrote about" from "nothing on it", and the cards are not paid for twice on every message.
        """
        heads = [name for name, text in (
            ("About the business", self.dna_summary), ("About this phone line", self.line_note),
            ("Pricing notes", self.pricing_notes), ("What they offer", self.offerings),
            ("Opening hours", self.opening_hours), ("Providers and open times", self.availability),
            ("Shifts open now", self.open_shifts),
        ) if text]
        for item in self.knowledge:
            if item.get("card") == knowledge_lookup.BANK or item.get("topic") in (
                knowledge_lookup.CATALOGUE_TOPIC, fee_list.TOPIC,
            ):
                continue  # these are on the pick's own list, item by item
            title = " ".join(str(item.get("title") or "").split())
            if title:
                heads.append(title)
        return "\n".join(f"- {h}" for h in dict.fromkeys(heads))

    def render_lookup(self) -> str:
        """
        Catalogue rows and Question bank answers that match what the customer just said - the "opened when needed"
        knowledge (shared/verticals/knowledge_lookup.py). Empty when nothing matches, so most messages pay nothing.
        Sits with the conversation, not the business block: it changes with every message, and the business block
        must stay byte-identical to be served from cache.
        """
        asked = " ".join(t["text"] for t in [t for t in self.recent if t["direction"] == "inbound"][-2:])
        if not asked.strip():
            return ""
        rows, bank, products = lookup_items(self)
        picked = getattr(self, "picked", None)  # shared/ai/knowledge_pick.py, when it ran for this message
        if picked is not None:
            found_rows, found_answers, found_products = picked["rows"], picked["answers"], picked["products"]
        else:
            found_rows = knowledge_lookup.match_catalogue(rows, asked)
            found_answers = knowledge_lookup.match_bank(bank, asked)
            found_products = knowledge_lookup.match_catalogue(products, asked)
        lines: list[str] = []
        names = [str(r.get("name") or "").strip() for r in rows + products] if picked and picked.get("everything") else []
        if names:
            more = f", and {len(names) - LIST_NAMES} more" if len(names) > LIST_NAMES else ""
            lines.append(
                "\nEverything this business lists, by name only - no prices or details are shown here, so state none. "
                f"Tell them what there is and ask which one they want to know about:\n{', '.join(names[:LIST_NAMES])}{more}"
            )
        if found_products:
            lines.append("\nProducts matching the customer's words - for an order, use these names exactly:")
            lines.extend(f"- {knowledge_lookup.row_line(p)}" for p in found_products)
        if found_rows:
            lines.append("\nFrom the catalogue, matching the customer's words (quote prices exactly):")
            lines.extend(f"- {knowledge_lookup.row_line(r)}" for r in found_rows)
        if found_answers:
            lines.append("\nSaved answers that may fit (keep every fact the same):")
            lines.extend(f"Q: {a['question']}\nA: {a['answer']}" for a in found_answers)
        return "\n".join(lines)

    def render_conversation(self) -> str:
        """The growing half - see render_static. Starts with whatever the latest message looked up."""
        lookup = self.render_lookup()
        lines = [lookup] if lookup else []
        # Old messages carry old news ("your Rs 500 is pending" stays written after it is paid), so they are held back
        # like the records until the customer raises a subject - and even then the records, not these, say what is true.
        raised = raised_topics(self)
        earlier = (getattr(self, "earlier", None) or []) if raised else []
        if earlier:
            lines.append(
                "\n---\n\nEarlier messages with them - from before, or on another channel - background only, not "
                "what they are writing about now. Do not continue them, answer them again, or bring them up yourself; "
                "use them only if what they say now is about them. What these say was pending, booked or owed may "
                "have changed since - only the records above say what is true now:"
            )
            for turn in earlier:
                speaker = "Customer" if turn["direction"] == "inbound" else "You"
                lines.append(f"[{turn['date']}] [{turn['channel']}] {speaker}: {turn['text']}")
        lines.append("\n---\n\nThe conversation so far:")
        for turn in self.recent:
            speaker = "Customer" if turn["direction"] == "inbound" else "You"
            lines.append(f"[{turn['channel']}] {speaker}: {turn['text']}")
        if self.recent and not raised:
            lines.append(f"\n{NOTHING_RAISED}")
        language = self.language_line()
        if language:
            lines.append(f"\n{language}")
        if getattr(self, "picked", None) is not None:
            lines.append(f"\n{ONLY_WHAT_IS_ON_FILE}")
        return "\n".join(lines)



# Beside the customer's message, where a model reads it last: tested models state a made-up fee or say "yes, we have a
# pool" when the same rule is only further up the prompt.
ONLY_WHAT_IS_ON_FILE = (
    "Everything on file that fits this message is shown above. If it does not say what was asked, you do not know it: no "
    "price, date, number, yes or no from your own head. Escalate and name the missing fact, so the business can add it. Do "
    "not reply that the office will confirm: that answers nothing and the business never hears the question was asked. You "
    "can send nothing but these words: if they ask for a link, form, receipt or document that is not written out above, "
    "escalate and name it, and never say it has been sent. A general ask about something shown above - tell me about it, "
    "more detail, everything about it, 'aur detail mein batao' - is answered with all that is shown for it, then ask what "
    "else they want to know: it is not a missing fact. Escalate only a specific thing they asked that is not shown."
)

def raised_topics(context) -> set[str]:
    """
    What may be talked about from their records: what their last two messages raised, or what our own message began
    this conversation with (a reminder or campaign they are answering, an outbound call's opening line).
    """
    from shared.ai import actions

    recent = getattr(context, "recent", None) or []
    said = [t["text"] for t in recent if t["direction"] == "inbound"][-2:]
    if recent and recent[0]["direction"] == "outbound":
        said.append(recent[0]["text"])
    return actions.topics(said)


# Beside their message, when they have not raised a payment, booking or order and no reminder of ours started
# this: replies kept telling a customer their Rs 500 was pending, on a plain "hi", after it could long have been paid.
NOTHING_RAISED = (
    "They have not asked about their own payments, dues, bookings or orders, and this conversation did not start with "
    "a reminder about one. Do not mention what they owe, what is pending or what they have booked - not as a greeting, "
    "a nudge or a reminder, even if an earlier message did. Answer only what they wrote; offering something new they "
    "ask for is fine."
)

# Plenty for a question like "what courses do you have?", and few enough for one line of a reply.
LIST_NAMES = 40


def lookup_items(context) -> tuple[list[dict], list[dict], list[dict]]:
    """Everything that can be opened when needed: catalogue and fee rows, saved answers, and products if orders are on."""
    rows = [
        r for k in context.knowledge if k.get("topic") in (knowledge_lookup.CATALOGUE_TOPIC, fee_list.TOPIC)
        for r in k.get("rows") or []
    ]
    bank = [{"question": k["title"], "answer": k["content"]} for k in context.knowledge if k.get("card") == knowledge_lookup.BANK]
    products = getattr(context, "products", []) if "take_order" in getattr(context, "actions", ()) else []
    return rows, bank, products


def standing_gaps(dna) -> list[str]:
    """
    The template's standing "never answer, hand over" list. What the agent merely did not know yet ("learned")
    is the owner's to-do list, not a rule: once the owner teaches it, telling the agent "you must NOT answer
    this" would make it keep refusing what it now knows.
    """
    if dna and isinstance(dna.known_gaps, dict):
        # plus what the owner chose "always hand this to me" for, from the Gaps page
        return list(dna.known_gaps.get("from_template", [])) + list(dna.known_gaps.get("owner_rules", []))
    return []


async def _department_names(db: AsyncSession, business_id: uuid.UUID) -> dict:
    from shared.db.models import Department

    rows = (await db.execute(select(Department.id, Department.name).where(Department.business_id == business_id))).all()
    return {row[0]: row[1] for row in rows}


def _doctor_label(doctor, department_names: dict) -> str:
    """The name the AI books with, plus the department and qualification a patient may ask by ("bones", "skin")."""
    extra = [x for x in (department_names.get(doctor.department_id), doctor.qualifications) if x]
    return f"{doctor.name} ({', '.join(extra)})" if extra else doctor.name


def knowledge_dict(k: KnowledgeItem) -> dict:
    return {
        "title": k.title,
        "kind": k.kind.value if hasattr(k.kind, "value") else str(k.kind),
        "content": k.content,
        "topic": k.topic,
        "card": (k.extra or {}).get("card"),
        # the Catalogue's and the fee list's rows - matched per message, never read whole (knowledge_lookup)
        "rows": (
            (k.extra or {}).get("catalogue") or [] if k.topic == knowledge_lookup.CATALOGUE_TOPIC
            else fee_list.lookup_rows(fee_list.clean_rows((k.extra or {}).get("fees") or [])) if k.topic == fee_list.TOPIC
            else []
        ),
    }


async def business_knowledge(business_id: uuid.UUID, db: AsyncSession) -> list[dict]:
    """The knowledge the agent may read right now, as render_knowledge takes it."""
    items = list((await db.execute(live_knowledge_query(business_id))).scalars().all())
    return [knowledge_dict(k) for k in fee_list.usable(items, await db.get(Business, business_id))]


def render_knowledge(items: list[dict]) -> list[str]:
    """
    The owner's knowledge, laid out for the model: the Business Card as one block of facts in the card's own order,
    then the Team Card, the top questions, and any other entries. Card facts are the business's own words, so prices,
    addresses, numbers, timings and links are quoted exactly and nothing missing is guessed.
    """
    order = [f["key"] for f in knowledge_card.CARD_FIELDS]
    card = {i["topic"]: i for i in items if i.get("topic") in knowledge_card.FIELD_KEYS}
    team = next((i for i in items if i.get("topic") == knowledge_card.TEAM_TOPIC), None)
    faqs = [i for i in items if i.get("card") == "faq" and not i.get("topic")]
    others = [i for i in items if not i.get("topic") and i.get("card") not in ("faq", knowledge_lookup.BANK)]
    has_lookup = any(
        i.get("topic") in (knowledge_lookup.CATALOGUE_TOPIC, fee_list.TOPIC) or i.get("card") == knowledge_lookup.BANK
        for i in items
    )
    lines: list[str] = []

    if card:
        lines.append(
            "\nBusiness card - this business's own facts. Quote prices, addresses, phone numbers, timings and links "
            "exactly as written. If a customer asks something that is not here, do not guess - hand it to a person."
        )
        for key in order:
            if key in card:
                body = card[key]["content"].strip().replace("\n", "\n  ")
                lines.append(f"- {card[key]['title']}: {body}")
        if "full_list" in card:
            lines.append("When a customer wants the full list, menu or catalogue, send the full list link above.")
    if has_lookup:
        lines.append(
            "\nThis business also keeps a longer catalogue and more saved answers. The items and answers that match "
            "the customer's latest message are shown just before the conversation. If what they ask about is not "
            "shown there or above, do not guess a price or an answer - hand it to a person."
        )

    if team:
        lines.append(
            "\nTeam - who customers can reach. Share these contact details when asked; never say a person is free right now:\n"
            f"{team['content']}"
        )

    if faqs:
        lines.append("\nTop questions - answer these in your own words, keeping every fact the same:")
        lines.extend(f"Q: {f['title']}\nA: {f['content']}" for f in faqs)

    for item in others:
        # A price list is authoritative and must be quoted exactly; an FAQ
        # is a suggested answer the agent may rephrase. Saying which is
        # which changes how it uses them.
        weight = "quote this exactly" if item["kind"] in ("price_list", "policy", "hours") else "use as reference"
        lines.append(f"\n{item['title']} ({weight}):\n{item['content']}")
    return lines


def live_knowledge_query(business_id: uuid.UUID):
    """What the agent may read: switched on, and not past its end date."""
    return (
        select(KnowledgeItem)
        .where(
            KnowledgeItem.business_id == business_id,
            KnowledgeItem.active == True,  # noqa: E712
            or_(KnowledgeItem.valid_until.is_(None), KnowledgeItem.valid_until >= func.now()),
        )
        .order_by(KnowledgeItem.kind, KnowledgeItem.id)
    )

async def build(
    business_id: uuid.UUID, customer_id: uuid.UUID, db: AsyncSession
) -> AgentContext:
    """
    Gather everything the agent should know before it writes a word.

    Sits on the path a live caller waits through, so every query here is a
    real cost - this stayed "four small indexed reads" only while the
    function was small; it has since grown a query per vertical capability
    (orders, cases, properties, claims, open shifts) plus, for a
    scheduling-capable business, a per-doctor availability lookup
    (`shared/scheduling/availability.py::next_open_slots`, itself rewritten
    to fetch its whole search window in three queries rather than one set
    of queries per candidate day - see that module for why). All queries
    here run on one shared AsyncSession, which SQLAlchemy's async extension
    does not allow running concurrently - they cannot simply be wrapped in
    `asyncio.gather` without opening separate sessions, a bigger change not
    made on this pass. `voice latency call=... context=...` (relay.py) is
    the real number to watch if this needs revisiting.
    """
    business = await db.get(Business, business_id)
    dna = await db.get(BusinessDNA, business_id)
    customer = await db.get(Customer, customer_id)
    intelligence = await db.get(CustomerIntelligence, customer_id)

    identities = (
        await db.execute(
            select(CustomerIdentity.value).where(
                CustomerIdentity.customer_id == customer_id
            )
        )
    ).scalars().all()

    # A type can show a shorter history (its template's "conversation" block, see verticals.conversation_options).
    talk = verticals.conversation_options(business.vertical if business else None)
    recent_turns = max(1, int(talk.get("recent_turns", RECENT_TURNS)))
    earlier_turns = max(0, int(talk.get("earlier_turns", EARLIER_TURNS)))
    rows = await db.execute(
        select(Message)
        .where(Message.customer_id == customer_id)
        .order_by(Message.occurred_at.desc())
        .limit(recent_turns + earlier_turns)
    )
    messages, earlier_messages = split_conversation(
        list(rows.scalars().all()), recent_turns=recent_turns, earlier_turns=earlier_turns,
    )

    knowledge = await db.execute(live_knowledge_query(business_id))
    knowledge_items = fee_list.usable(list(knowledge.scalars().all()), business)

    carousels = await db.execute(
        select(InstagramCarousel)
        .where(InstagramCarousel.business_id == business_id)
        .order_by(InstagramCarousel.name)
    )
    carousel_items = list(carousels.scalars().all())

    wa_templates_result = await db.execute(
        select(MessageTemplate)
        .where(MessageTemplate.business_id == business_id, MessageTemplate.status == TemplateStatus.approved)
        .order_by(MessageTemplate.name)
    )
    # One entry per name: the same template can exist in several languages, and
    # the model picks by name alone (the sender chooses the language).
    whatsapp_carousel_specs = {}
    for t in wa_templates_result.scalars().all():
        spec = whatsapp_carousel_spec(t)
        if spec is not None:
            whatsapp_carousel_specs.setdefault(t.name, spec)

    commitments = await db.execute(
        select(Commitment)
        .where(
            Commitment.customer_id == customer_id,
            Commitment.status == CommitmentStatus.open,
        )
        .order_by(Commitment.due_at.asc().nullslast())
    )

    # Who pays for this customer, and whom they pay for. Only open,
    # this-business commitments are read for the people they pay for, and
    # at most a handful of people - a parent of three, a company sending a
    # few staff - so this stays one small query, not a report.
    paid_by_name: str | None = None
    pays_for: list[dict] = []
    key_dates: list[str] = []
    if customer is not None:
        for d in (
            await db.execute(
                select(CustomerDate).where(CustomerDate.customer_id == customer.id).order_by(CustomerDate.date)
            )
        ).scalars().all():
            key_dates.append(f"{d.label}: {d.date.strftime('%d %b %Y')}" + (f" ({d.note})" if d.note else ""))
    if customer is not None:
        if customer.paid_by_customer_id:
            payer = await db.get(Customer, customer.paid_by_customer_id)
            if payer is not None and payer.business_id == business_id:
                paid_by_name = payer.display_name or "another contact on file"
        dependants = (
            await db.execute(
                select(Customer).where(
                    Customer.business_id == business_id,
                    Customer.paid_by_customer_id == customer.id,
                    Customer.is_private.is_(False),
                ).limit(10)
            )
        ).scalars().all()
        if dependants:
            owed_rows = (
                await db.execute(
                    select(Commitment).where(
                        Commitment.customer_id.in_([d.id for d in dependants]),
                        Commitment.status == CommitmentStatus.open,
                    ).order_by(Commitment.due_at.asc().nullslast())
                )
            ).scalars().all()
            for d in dependants:
                owed = []
                for c in owed_rows:
                    if c.customer_id != d.id:
                        continue
                    amount = _amount_text(c)
                    due = f", due {c.due_at.strftime('%d %b')}" if c.due_at else ""
                    owed.append(f"{c.description}{' - ' + amount if amount else ''}{due}")
                pays_for.append({"name": d.display_name, "owed": owed})

    gaps = standing_gaps(dna)

    escalate_immediately = (
        verticals.get(business.vertical).get("escalate_immediately", []) if business else []
    )

    no_show_count = 0
    if business and verticals.has_capability(business, "scheduling"):
        no_show_count = (
            await db.execute(
                select(func.count(Appointment.id)).where(
                    Appointment.customer_id == customer_id,
                    Appointment.status == AppointmentStatus.no_show,
                )
            )
        ).scalar_one()

    availability_text: str | None = None
    if business and verticals.has_capability(business, "scheduling"):
        doctors = (
            await db.execute(
                select(Doctor)
                .where(Doctor.business_id == business_id, Doctor.active == True)  # noqa: E712
                .order_by(Doctor.name)
                .limit(MAX_DOCTORS_IN_CONTEXT)
            )
        ).scalars().all()
        department_names = await _department_names(db, business_id)
        doctor_lines = []
        for doctor in doctors:
            slots = await scheduling_availability.next_open_slots(
                db, business=business, doctor=doctor, count=3
            )
            # ISO, not a human-friendly format: this is what the model must
            # echo back verbatim in book_slot to actually reserve one, and an
            # LLM can write a natural-sounding reply from an ISO timestamp
            # just fine - the customer never sees this string directly.
            times = ", ".join(s.starts_at.isoformat() for s in slots)
            doctor_lines.append(f"- {_doctor_label(doctor, department_names)}: {times or 'nothing free in the next two weeks'}")
        availability_text = "\n".join(doctor_lines)

    upcoming_bookings_text: str | None = None
    if business and verticals.has_capability(business, "scheduling"):
        upcoming = (
            await db.execute(
                select(Appointment)
                .where(
                    Appointment.customer_id == customer_id,
                    Appointment.status.in_(
                        [AppointmentStatus.confirmed, AppointmentStatus.awaiting_deposit,
                         AppointmentStatus.requested]
                    ),
                    Appointment.starts_at >= datetime.now(timezone.utc),
                )
                .order_by(Appointment.starts_at.asc())
                .limit(5)
            )
        ).scalars().all()
        provider_names = {
            row[0]: row[1] for row in (await db.execute(select(Doctor.id, Doctor.name).where(
                Doctor.id.in_([a.doctor_id for a in upcoming])))).all()
        } if upcoming else {}
        lines = []
        for appt in upcoming:
            # ISO, for the same reason availability_text above uses it - the
            # model must echo this back verbatim in cancel_appointment_at to
            # cancel the right one, never a human-friendly reformatting of it.
            note = " (deposit not yet paid)" if appt.status == AppointmentStatus.awaiting_deposit else ""
            provider = provider_names.get(appt.doctor_id)
            lines.append(f"- {appt.starts_at.isoformat()}{f' with {provider}' if provider else ''}{note}")
        upcoming_bookings_text = "\n".join(lines)

    cases_text: str | None = None
    if business and verticals.has_capability(business, "case_tracking"):
        rows = (
            await db.execute(
                select(Case)
                .where(Case.customer_id == customer_id, Case.status != CaseStatus.closed)
                .order_by(Case.next_hearing_at.asc().nullslast())
            )
        ).scalars().all()
        case_lines = []
        for c in rows:
            hearing = f", next hearing {c.next_hearing_at.isoformat()}" if c.next_hearing_at else ""
            number = f" ({c.case_number})" if c.case_number else ""
            case_lines.append(f"- {c.title}{number} - status: {c.status.value}{hearing}")
        cases_text = "\n".join(case_lines)

    orders_text: str | None = None
    if business and verticals.has_capability(business, "order_sync"):
        rows = (
            await db.execute(
                select(Order)
                .where(Order.customer_id == customer_id)
                .order_by(Order.placed_at.desc())
                .limit(MAX_ORDERS_IN_CONTEXT)
            )
        ).scalars().all()
        order_lines = []
        for o in rows:
            number = f" #{o.order_number}" if o.order_number else ""
            tracking = f", tracking {o.tracking_number} ({o.carrier})" if o.tracking_number else ""
            status_value = o.status.value if hasattr(o.status, "value") else str(o.status)
            order_lines.append(
                f"- Order{number}, placed {o.placed_at.strftime('%d %b')} - "
                f"status: {status_value}{tracking}"
            )
        orders_text = "\n".join(order_lines)

    properties_text: str | None = None
    if business and verticals.has_capability(business, "property_listings"):
        rows = (
            await db.execute(
                select(Appointment, Property)
                .join(Property, Property.id == Appointment.property_id)
                .where(Appointment.customer_id == customer_id)
                .order_by(Appointment.starts_at.desc())
            )
        ).all()
        seen: set[uuid.UUID] = set()
        property_lines = []
        for appt, prop in rows:
            if prop.id in seen or len(property_lines) >= MAX_PROPERTIES_IN_CONTEXT:
                continue
            seen.add(prop.id)
            price = f"₹{prop.price_paise / 100:,.0f}" if prop.price_paise else "price on request"
            if prop.price_period == "monthly":
                price += "/month"
            when = appt.starts_at.strftime("%d %b")
            status_value = prop.status.value if hasattr(prop.status, "value") else str(prop.status)
            property_lines.append(
                f"- {prop.title} ({prop.locality or 'location on file'}), {price} - "
                f"status: {status_value}, viewing {when}"
            )
        properties_text = "\n".join(property_lines)

    claims_text: str | None = None
    claim_party_noun: str | None = None
    if business and verticals.has_capability(business, "tpa_claim_tracking"):
        rows = (
            await db.execute(
                select(InsuranceClaim)
                .where(InsuranceClaim.customer_id == customer_id)
                .order_by(InsuranceClaim.submitted_at.desc().nullslast())
            )
        ).scalars().all()
        claim_party_noun = labels.claim_labels(business)["party_noun"]
        claim_lines = []
        for c in rows:
            party = c.insurer_or_tpa_name or f"{claim_party_noun} on file"
            number = f" ({c.claim_number})" if c.claim_number else ""
            status_value = c.status.value if hasattr(c.status, "value") else str(c.status)
            claim_lines.append(f"- {party}{number} - status: {status_value}")
        claims_text = "\n".join(claim_lines)

    open_shifts_text: str | None = None
    if business and verticals.has_capability(business, "opd_queue"):
        summary = await queue_booking.open_shift_summary(db, business_id=business_id)
        # This business's own word for each shift rides along here, in the
        # per-business context, rather than being interpolated into the
        # system prompt - that stays static and vertical-neutral so it keeps
        # caching across every business.
        shift_labels = labels.queue_labels(business)["shifts"]
        open_shifts_text = "\n".join(
            f"- {shift.value} ({shift_labels.get(shift.value, shift.value)}): {count} waiting"
            for shift, count in summary
        )

    return AgentContext(
        business_id=business_id,
        business_name=business.name if business else "this business",
        vertical=business.vertical if business else "general",
        dna_summary=dna.summary if dna else None,
        tone=dna.tone if dna else None,
        policies=dna.policies if dna else None,
        known_gaps=gaps,
        escalate_immediately=escalate_immediately,
        capabilities=verticals.capabilities_for(business) if business else None,
        offerings=(dna.offerings if dna else {}) or {},
        pricing_notes=dna.pricing_notes if dna else None,
        opening_hours=(dna.opening_hours if dna else {}) or {},
        availability=availability_text,
        upcoming_bookings=upcoming_bookings_text,
        cases=cases_text,
        orders=orders_text,
        properties=properties_text,
        claims=claims_text,
        claim_party_noun=claim_party_noun,
        open_shifts=open_shifts_text,
        knowledge=[knowledge_dict(k) for k in knowledge_items],
        instagram_carousels=[
            {
                "name": c.name,
                "description": c.description,
                "slots": describe_instagram_slots(c.elements),
            }
            for c in carousel_items
        ],
        whatsapp_carousels=[
            {
                "name": name,
                "description": spec.body_text.strip()[:140],
                "slots": describe_slots(spec),
            }
            for name, spec in whatsapp_carousel_specs.items()
        ],
        customer_name=customer.display_name if customer else None,
        # Who they are only (compression.py "about"). The staff summary also says what is owed and pending, and read
        # before every reply it pulled each "hi" back to old dues - those come from the records, once they raise them.
        # A profile written before "about" existed gives nothing until it is next recompressed.
        customer_summary=customer_about(intelligence),
        customer_since=(
            customer.first_seen_at.strftime("%d %B %Y")
            if customer and customer.first_seen_at
            else None
        ),
        identities=list(identities),
        recent=[
            {
                "channel": m.channel.value if hasattr(m.channel, "value") else m.channel,
                "direction": (
                    m.direction.value if hasattr(m.direction, "value") else m.direction
                ),
                "text": (m.content or "").strip()[:600],
            }
            for m in messages
            if (m.content or "").strip()
        ],
        earlier=[
            {
                "channel": m.channel.value if hasattr(m.channel, "value") else m.channel,
                "direction": (
                    m.direction.value if hasattr(m.direction, "value") else m.direction
                ),
                "text": (m.content or "").strip()[:300],
                "date": m.occurred_at.strftime("%d %b %Y"),
            }
            for m in earlier_messages
            if (m.content or "").strip()
        ],
        open_commitments=[
            {
                "direction": (
                    c.direction.value if hasattr(c.direction, "value") else c.direction
                ),
                "description": c.description,
                "amount": _amount_text(c),
                "due": c.due_at.strftime("%d %b") if c.due_at else None,
            }
            for c in commitments.scalars().all()
        ],
        paid_by=paid_by_name,
        pays_for=pays_for,
        key_dates=key_dates,
        no_show_count=no_show_count,
        context_message_ids=[m.id for m in earlier_messages + messages],
        team_matters=await load_team_matters(db, customer_id),
        products=await _order_products(db, business),
    )


async def _order_products(db: AsyncSession, business) -> list[dict]:
    """The product list for taking orders - only when the owner let the AI take orders on some channel."""
    from shared.ai import actions

    if business is None or not any(actions.read(business)["actions"].get("take_order") or []):
        return []
    if not verticals.has_capability(business, "order_sync") or not fee_list.enabled(business):
        return []
    rows = await actions._products(db, business.id)
    return [{"name": r["name"], "price": f"₹{r['price_paise'] / 100:,.0f}"} for r in rows]


def allow_actions(context: "AgentContext", business, channel: str | None) -> "AgentContext":
    """Say where this conversation is and what the AI may change here - only what this business can actually do."""
    from shared.ai import actions

    needs = {
        "book": "scheduling", "cancel_booking": "scheduling", "reschedule_booking": "scheduling",
        "book_token": "opd_queue", "cancel_token": "opd_queue", "take_order": "order_sync", "cancel_order": "order_sync",
    }
    context.channel = channel
    context.actions = [
        a for a in actions.allowed_on(business, channel)
        if business is not None and verticals.has_capability(business, needs[a])
    ]
    return context


async def build_anonymous(
    business_id: uuid.UUID, recent: list[dict], db: AsyncSession
) -> AgentContext:
    """
    The same assembly as build(), for a visitor who is not a Customer yet -
    the website widget's Tier 1 (anonymous knowledge Q&A), see shared/
    channels/web/. A new function rather than an optional customer_id on
    build() itself: every customer-scoped block there (cases/orders/
    properties/claims, messages, commitments, identities) assumes a real
    customer_id to query by, and threading None through each of those
    would touch a function every other channel already depends on working
    exactly as it does today - not worth the risk for one new caller.

    Only the genuinely business-scoped blocks apply here (knowledge,
    policies, known_gaps, escalate_immediately, availability, open_shifts -
    none of these are keyed by customer_id in build() either, confirmed by
    reading it). Everything customer-specific renders as the same "no
    capability"/empty state build() already uses for a vertical a business
    doesn't have - accurate here too, since there is no customer record to
    have anything against yet.

    recent is the widget's own in-session transcript (not a Message-table
    query - there is nothing to query before a real Customer exists),
    supplied by the caller in the exact shape AgentContext.recent expects.
    """
    business = await db.get(Business, business_id)
    dna = await db.get(BusinessDNA, business_id)

    knowledge = await db.execute(live_knowledge_query(business_id))
    knowledge_items = fee_list.usable(list(knowledge.scalars().all()), business)

    gaps = standing_gaps(dna)

    escalate_immediately = (
        verticals.get(business.vertical).get("escalate_immediately", []) if business else []
    )

    availability_text: str | None = None
    if business and verticals.has_capability(business, "scheduling"):
        doctors = (
            await db.execute(
                select(Doctor)
                .where(Doctor.business_id == business_id, Doctor.active == True)  # noqa: E712
                .order_by(Doctor.name)
                .limit(MAX_DOCTORS_IN_CONTEXT)
            )
        ).scalars().all()
        department_names = await _department_names(db, business_id)
        doctor_lines = []
        for doctor in doctors:
            slots = await scheduling_availability.next_open_slots(
                db, business=business, doctor=doctor, count=3
            )
            times = ", ".join(s.starts_at.isoformat() for s in slots)
            doctor_lines.append(f"- {_doctor_label(doctor, department_names)}: {times or 'nothing free in the next two weeks'}")
        availability_text = "\n".join(doctor_lines)

    open_shifts_text: str | None = None
    if business and verticals.has_capability(business, "opd_queue"):
        summary = await queue_booking.open_shift_summary(db, business_id=business_id)
        # This business's own word for each shift rides along here, in the
        # per-business context, rather than being interpolated into the
        # system prompt - that stays static and vertical-neutral so it keeps
        # caching across every business.
        shift_labels = labels.queue_labels(business)["shifts"]
        open_shifts_text = "\n".join(
            f"- {shift.value} ({shift_labels.get(shift.value, shift.value)}): {count} waiting"
            for shift, count in summary
        )

    return AgentContext(
        business_id=business_id,
        business_name=business.name if business else "this business",
        vertical=business.vertical if business else "general",
        dna_summary=dna.summary if dna else None,
        tone=dna.tone if dna else None,
        policies=dna.policies if dna else None,
        known_gaps=gaps,
        escalate_immediately=escalate_immediately,
        capabilities=verticals.capabilities_for(business) if business else None,
        offerings=(dna.offerings if dna else {}) or {},
        pricing_notes=dna.pricing_notes if dna else None,
        opening_hours=(dna.opening_hours if dna else {}) or {},
        availability=availability_text,
        upcoming_bookings=None,
        cases=None,
        orders=None,
        properties=None,
        claims=None,
        open_shifts=open_shifts_text,
        knowledge=[knowledge_dict(k) for k in knowledge_items],
        customer_name=None,
        customer_summary=None,
        customer_since=None,
        identities=[],
        recent=recent,
        open_commitments=[],
        context_message_ids=[],
    )


def now_line() -> str:
    """Today's date, so the agent can reason about 'Friday' and 'next week'."""
    return datetime.now(timezone.utc).strftime("%A, %d %B %Y")


def _paise_to_rupees(paise: int | None) -> str:
    if not paise:
        return "₹0"
    return f"₹{paise / 100:,.0f}"


@dataclass(slots=True)
class OwnerContext:
    """
    What the owner voice interface (shared/ai/agent.py::stream_owner_reply)
    needs - cross-customer, unlike AgentContext above, and deliberately
    small: only the commitment ledger, the one business-wide dataset that
    already has a real, correct query to build on (shared/care/
    ledger_queries.py). "Revenue yesterday" and anything else not tracked
    anywhere in this codebase is explicitly not here - render() below says
    so plainly rather than the model guessing.
    """

    business_name: str
    totals: ledger_queries.LedgerTotals
    top_they_owe: list[ledger_queries.OpenCommitmentRow]
    top_we_owe: list[ledger_queries.OpenCommitmentRow]

    def render(self) -> str:
        lines = [
            f"You are helping the owner of {self.business_name} check their "
            "commitment ledger over a live phone call."
        ]
        lines.append(
            f"\nCustomers owe you {_paise_to_rupees(self.totals.owed_to_us_paise)} "
            f"across open commitments. You owe customers "
            f"{_paise_to_rupees(self.totals.owed_by_us_paise)}."
        )
        lines.append(
            f"{self.totals.overdue_they_owe_count} thing(s) customers owe you are "
            f"overdue, totalling {_paise_to_rupees(self.totals.overdue_they_owe_paise)}."
        )
        if self.totals.overdue_we_owe_count:
            lines.append(
                f"You also have {self.totals.overdue_we_owe_count} thing(s) you "
                "promised customers that are now overdue."
            )
        if self.totals.unconfirmed_count:
            lines.append(
                f"{self.totals.unconfirmed_count} commitment(s) are unconfirmed - "
                "extracted from a conversation but not yet verified. Never state these as fact."
            )

        def _row_line(row: ledger_queries.OpenCommitmentRow) -> str:
            amount = _paise_to_rupees(row.amount_paise) if row.amount_paise else "an unspecified amount"
            due = row.due_at.strftime("%d %b") if row.due_at else "no due date"
            return f"- {row.customer_name or 'a customer'}: {row.description} ({amount}, due {due})"

        if self.top_they_owe:
            lines.append("\nWhat customers owe you, most urgent first:")
            lines.extend(_row_line(r) for r in self.top_they_owe)
        if self.top_we_owe:
            lines.append("\nWhat you owe customers, most urgent first:")
            lines.extend(_row_line(r) for r in self.top_we_owe)

        lines.append(
            "\nThis is everything you have access to right now. Revenue, expenses, "
            "and anything not listed above is not tracked yet - say so plainly if "
            "asked, never guess or estimate a number."
        )
        return "\n".join(lines)


async def build_owner(business_id: uuid.UUID, db: AsyncSession) -> OwnerContext:
    """
    Cross-customer, unlike build() above - the owner voice interface's own
    context, read from the ledger the owner already sees on their
    dashboard (services/api/routers/ledger.py), via the same queries that
    endpoint itself now delegates to.
    """
    from shared.db.models import CommitmentDirection

    business = await db.get(Business, business_id)
    totals = await ledger_queries.totals(business_id, db)
    top_they_owe = await ledger_queries.top_open_commitments(
        business_id, db, direction=CommitmentDirection.they_owe
    )
    top_we_owe = await ledger_queries.top_open_commitments(
        business_id, db, direction=CommitmentDirection.we_owe
    )
    return OwnerContext(
        business_name=business.name if business is not None else "your business",
        totals=totals,
        top_they_owe=top_they_owe,
        top_we_owe=top_we_owe,
    )


FEEDBACK_ONLY = (
    "\n\nThis call is ONLY to collect their feedback - it is not a support or sales call. If they ask anything else "
    "(fees, courses, prices, timings, a booking, an offer, any question about the business), do not answer it, even "
    "partly, and do not guess: say in one short line that the team will get back to them about it, then ask your next "
    "question. Never promise anything, never offer anything, never argue with what they feel."
    "\n\nANY reply to a question is its answer, however short: 'nice', 'good', 'achha', 'theek hai', 'haan', 'nahi', "
    "'bekar', a number - say a two-word thanks and ask the NEXT question; never ask the same thing again after a real "
    "answer. If what they said makes no sense as an answer (a stray word like 'jump', noise), ask that same question "
    "once more in simpler words. Never use ESCALATE because of an answer - only if they clearly say they do not want to "
    "talk, it is the wrong number, or ask you to stop."
)


@dataclass(slots=True)
class ScriptedContext:
    """
    A CallScript in progress - what shared/ai/agent.py::stream_scripted_reply
    needs to work through it conversationally. Deliberately not a state
    machine tracking "question 3 of 5" - the model reasons over the
    call's own history (passed alongside this, the same way OwnerContext's
    caller passes recent_turns) to know what it has and hasn't asked yet,
    the same "let the model reason over what it can see" shape that
    already works for the owner interface.
    """

    business_name: str
    purpose: str  # "lead_qualification" | "survey"
    questions: list[str]
    # The business's knowledge (render_knowledge's shape), so a question asked mid-call gets a real answer.
    knowledge: list[dict] = field(default_factory=list)
    # A feedback call (a feedback campaign, or Feedback's own calls): it only collects answers. A question about the
    # business is not answered here - the team gets back to them - and no knowledge is given, so none can leak in.
    feedback_only: bool = False

    def render(self) -> str:
        numbered = "\n".join(f"{i + 1}. {q}" for i, q in enumerate(self.questions))
        goal = (
            "assess how good a fit this person is, so you can score the call at the end"
            if self.purpose == "lead_qualification"
            else "collect their honest answers"
        )
        return (
            f"You are calling on behalf of {self.business_name}, working through a "
            f"fixed list of questions to {goal}. Ask them naturally, one at a time, "
            "in this order - never read them like a list, never ask more than one "
            "at once:\n\n"
            f"{numbered}\n\n"
            "Work out from the conversation so far which of these have already been "
            "answered (even if the person volunteered the answer to a later question "
            "before you asked it) and ask the next one that hasn't. Once every "
            "question has a real answer, thank them and end the call - do not keep "
            "talking past that point."
        ) + (FEEDBACK_ONLY if self.feedback_only else self._knowledge_block())

    def _knowledge_block(self) -> str:
        lines = render_knowledge(self.knowledge)
        if not lines:
            return ""
        return (
            "\n\nIf they ask about the business, answer briefly from these facts only, then go back to your next "
            "question:\n" + "\n".join(lines)
        )
